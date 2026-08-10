"""Tests for phase resolution (FR-140)."""

from __future__ import annotations

import pytest

from custom_components.barco_pulse.const import Phase, PowerState
from custom_components.barco_pulse.coordinator import as_power_state, resolve_phase


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("standby", Phase.OFF),
        ("eco", Phase.OFF),
        ("boot", Phase.OFF),
        ("conditioning", Phase.WARMING),
        ("on", Phase.ON),
        ("service", Phase.ON),
        ("deconditioning", Phase.COOLING),
        ("error", Phase.ERROR),
    ],
)
def test_unambiguous_states_need_no_history(state, expected):
    """Every state except ``ready`` maps onto a phase on its own."""
    assert resolve_phase(state) is expected


def test_unknown_state_reports_error():
    """A state the integration does not know about is not silently mapped."""
    assert resolve_phase("hyperdrive") is Phase.ERROR


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("on", Phase.WARMING),
        ("conditioning", Phase.WARMING),
        ("standby", Phase.COOLING),
        ("eco", Phase.COOLING),
        ("boot", Phase.COOLING),
    ],
)
def test_target_state_disambiguates_ready(target, expected):
    """``system.targetstate`` alone resolves ``ready`` in either direction."""
    assert resolve_phase("ready", target) is expected


def test_target_state_beats_stale_history():
    """The projector's own target wins over a contradicting predecessor."""
    phase = resolve_phase(
        "ready",
        "standby",
        previous_state=PowerState.CONDITIONING,
        previous_phase=Phase.WARMING,
    )
    assert phase is Phase.COOLING


@pytest.mark.parametrize(
    ("previous", "expected"),
    [
        (PowerState.STANDBY, Phase.WARMING),
        (PowerState.ECO, Phase.WARMING),
        (PowerState.BOOT, Phase.WARMING),
        (PowerState.CONDITIONING, Phase.WARMING),
        (PowerState.ON, Phase.COOLING),
        (PowerState.DECONDITIONING, Phase.COOLING),
    ],
)
def test_predecessor_disambiguates_ready_without_target(previous, expected):
    """Without a target state, the previous raw state decides."""
    assert resolve_phase("ready", None, previous_state=previous) is expected


def test_ready_target_falls_through_to_history():
    """A target of ``ready`` says nothing about direction, so history decides."""
    phase = resolve_phase("ready", "ready", previous_state=PowerState.DECONDITIONING)
    assert phase is Phase.COOLING


def test_parked_in_ready_keeps_its_phase():
    """Sitting in ``ready`` must not flip the phase once it is resolved."""
    phase = resolve_phase(
        "ready",
        "ready",
        previous_state=PowerState.READY,
        previous_phase=Phase.WARMING,
    )
    assert phase is Phase.WARMING


def test_unknown_ready_is_treated_as_cooling():
    """
    With no target and no history, ``ready`` reads as cooling.

    This is the integration-just-started case. Guessing ``warming`` would
    declare a projector ready that may be minutes from standby.
    """
    assert resolve_phase("ready") is Phase.COOLING


def test_cooling_ready_survives_a_restart():
    """
    Reproduce the 2026-08-05 observation.

    A projector four minutes into the cooling ``ready`` window must not be
    reported as warming just because the integration lost its history.
    """
    assert resolve_phase("ready", "standby", previous_state=None) is Phase.COOLING


def test_warmup_sequence():
    """Walk a full standby -> ready -> on power-on."""
    assert resolve_phase("standby") is Phase.OFF
    warming = resolve_phase("ready", "on", previous_state=PowerState.STANDBY)
    assert warming is Phase.WARMING
    assert resolve_phase("on", "on", previous_state=PowerState.READY) is Phase.ON


def test_cooldown_sequence():
    """Walk a full on -> deconditioning -> ready -> standby power-off."""
    assert resolve_phase("on") is Phase.ON
    assert resolve_phase("deconditioning", "standby") is Phase.COOLING
    cooling = resolve_phase(
        "ready", "standby", previous_state=PowerState.DECONDITIONING
    )
    assert cooling is Phase.COOLING
    assert resolve_phase("standby", "standby") is Phase.OFF


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("on", PowerState.ON),
        ("ON", PowerState.ON),
        ("Deconditioning", PowerState.DECONDITIONING),
        (None, None),
        ("", None),
        ("nonsense", None),
    ],
)
def test_as_power_state(value, expected):
    """Raw state strings are normalised case-insensitively."""
    assert as_power_state(value) is expected


# ----------------------------------------------------------------------
# Behaviours observed on a real HDR CS (firmware 2.3.19)
# ----------------------------------------------------------------------


def test_power_on_is_visible_before_the_state_moves():
    """
    A projector told to start reads as warming, not off.

    Observed: `system.targetstate` went to `ready` within 8s of the power-on,
    but `system.state` stayed `standby` for another ~50s. Reporting `off` for
    that minute is exactly the dead time the phase sensor exists to remove.
    """
    assert resolve_phase("standby", "ready") is Phase.WARMING


def test_target_state_is_a_next_step_not_a_destination():
    """
    Walk the observed power-on sequence.

    The target runs one step ahead of the state rather than naming the final
    destination, so direction has to be read by comparing the two.
    """
    assert resolve_phase("standby", "ready") is Phase.WARMING
    assert resolve_phase("ready", "conditioning") is Phase.WARMING
    assert resolve_phase("conditioning", "on") is Phase.WARMING
    assert resolve_phase("on", "on") is Phase.ON


def test_shutdown_is_visible_before_the_state_moves():
    """The mirror case: still `on`, but already heading down."""
    assert resolve_phase("on", "deconditioning") is Phase.COOLING
    assert resolve_phase("on", "standby") is Phase.COOLING


def test_settled_states_ignore_a_matching_target():
    """A target equal to the state says nothing; the state decides."""
    assert resolve_phase("standby", "standby") is Phase.OFF
    assert resolve_phase("on", "on") is Phase.ON
    assert resolve_phase("eco", "eco") is Phase.OFF


def test_eco_to_standby_is_not_a_warm_up():
    """Moving between two off states must not read as warming."""
    assert resolve_phase("eco", "standby") is Phase.WARMING
    assert resolve_phase("standby", "eco") is Phase.COOLING


def test_cooling_ready_window_reports_no_target_movement():
    """
    The observed cooling window, which the target does NOT disambiguate.

    Measured on a real cooldown: the projector sat in `ready` with a target of
    `ready` for 300s, and only switched the target to `standby` 13s before
    actually dropping. So for almost the whole window the target says nothing,
    and the phase has to come from history or from the safe default.
    """
    # Mid-window, with history: the predecessor settles it.
    assert (
        resolve_phase("ready", "ready", previous_state=PowerState.DECONDITIONING)
        is Phase.COOLING
    )
    # Mid-window after a restart, with no history at all: the safe default is
    # what keeps this correct - not the target state.
    assert resolve_phase("ready", "ready") is Phase.COOLING
    # The last few seconds, once the target finally moves.
    assert resolve_phase("ready", "standby") is Phase.COOLING


def test_warming_and_cooling_ready_are_distinguishable_by_target():
    """
    The asymmetry that makes `ready` resolvable at all.

    Warming `ready` carries a target of `conditioning` almost immediately
    (observed within 40ms), while cooling `ready` keeps a target of `ready`.
    So a target that has moved means warming, and one that has not means
    cooling - which is also the safe default.
    """
    assert resolve_phase("ready", "conditioning") is Phase.WARMING
    assert resolve_phase("ready", "ready") is Phase.COOLING


def test_full_observed_cooldown_sequence():
    """Walk the cooldown exactly as the projector performed it."""
    previous = None
    phases = []
    for state, target in [
        ("on", "on"),
        ("on", "deconditioning"),
        ("deconditioning", "deconditioning"),
        ("deconditioning", "ready"),
        ("ready", "ready"),
        ("ready", "standby"),
        ("standby", "standby"),
    ]:
        phases.append(resolve_phase(state, target, previous_state=previous))
        previous = as_power_state(state)

    assert phases == [
        Phase.ON,
        Phase.COOLING,  # visible before the state moves
        Phase.COOLING,
        Phase.COOLING,
        Phase.COOLING,  # 300s window the target does not describe
        Phase.COOLING,
        Phase.OFF,
    ]
