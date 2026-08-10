"""Tests for the coordinator: remaining time, shadowing, caching and push."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.barco_pulse.const import (
    COOLING_READY_SECONDS,
    DECONDITIONING_SECONDS,
    DEFAULT_POLLING_INTERVAL,
    POLLING_INTERVALS,
    PUSH_POLLING_INTERVAL,
    Phase,
    PowerState,
)
from custom_components.barco_pulse.coordinator import (
    SHADOW_RESTORED,
    SHADOW_SESSION,
    BarcoDataUpdateCoordinator,
)
from custom_components.barco_pulse.exceptions import (
    BarcoConnectionError,
    BarcoStateError,
)

from .conftest import detected_signal, make_device_mock, unavailable_property

# Property names and shapes as returned by a real HDR CS.
ACTIVE_PROPERTIES = {
    "illumination.sources.laser.power": 62.5,
    "illumination.sources.laser.minpower": 14.04494382,
    "illumination.sources.laser.maxpower": 100.0,
    "image.window.main.source": "HDMI",
    "image.brightness": 0.5,
    "image.contrast": 0.5,
    "image.saturation": 0.5,
    "profile.presetassignments": [[1, "HDR 260 HDMI"], [2, "SDR"]],
    "profile.profiles": ["HDR 260 HDMI", "SDR"],
}

INFO_PROPERTIES = {
    "system.serialnumber": "2590381267",
    "system.modelname": "HDR CS",
    "system.firmwareversion": "2.3.19",
}


def property_responder(extra: dict | None = None):
    """Build a get_properties side effect answering from a property table."""
    table = {**INFO_PROPERTIES, **ACTIVE_PROPERTIES, **(extra or {})}

    async def _get_properties(names):
        return {name: table[name] for name in names if name in table}

    return _get_properties


def single_property_responder(extra: dict | None = None):
    """Build a get_property side effect answering from the same table."""
    table = {**INFO_PROPERTIES, **ACTIVE_PROPERTIES, **(extra or {})}

    async def _get_property(name):
        if name not in table:
            raise unavailable_property(name)
        return table[name]

    return _get_property


def wire_properties(device, extra: dict | None = None):
    """Point both property read paths at the same table."""
    device.get_properties = AsyncMock(side_effect=property_responder(extra))
    device.get_property = AsyncMock(side_effect=single_property_responder(extra))
    return device


def make_coordinator(hass, config_entry, device=None, **device_overrides):
    """Build a coordinator wired to a mocked device."""
    device = device or make_device_mock(**device_overrides)
    wire_properties(device)
    return BarcoDataUpdateCoordinator(hass, device, config_entry=config_entry)


async def test_fetch_populates_phase_and_shadow_keys(hass, config_entry):
    """A refresh always publishes phase, remaining and shadow keys."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")

    await coordinator.async_refresh()

    assert coordinator.last_update_success
    assert coordinator.data["phase"] is Phase.ON
    assert coordinator.data["phase_remaining"] is None
    assert coordinator.data["active_profile"] is None
    assert coordinator.data["serial_number"] == "2590381267"


async def test_target_state_is_fetched_and_used(hass, config_entry):
    """The coordinator asks for system.targetstate and resolves ready with it."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="standby")

    await coordinator.async_refresh()

    assert coordinator.data["target_state"] == "standby"
    assert coordinator.data["phase"] is Phase.COOLING


async def test_cooling_remaining_prefers_device_countdown(hass, config_entry):
    """The projector's own ready countdown beats the measured constant."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="standby")
    wire_properties(
        coordinator.device,
        {
            "system.ready.timeout.remaining": 258,
            "system.ready.timeout.duration": 300,
            "system.ready.timeout.enable": True,
        },
    )

    await coordinator.async_refresh()

    assert coordinator.data["phase"] is Phase.COOLING
    assert coordinator.data["phase_remaining"] == 258


async def test_cooling_remaining_falls_back_to_constant(hass, config_entry):
    """Without a live countdown the measured ready duration is used."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="standby")

    await coordinator.async_refresh()

    assert coordinator.data["phase_remaining"] == pytest.approx(
        COOLING_READY_SECONDS, abs=2
    )


async def test_deconditioning_remaining_covers_both_legs(hass, config_entry):
    """Cooling from deconditioning counts the ready window too."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="deconditioning")
    wire_properties(
        coordinator.device,
        {"system.ready.timeout.duration": 300, "system.ready.timeout.enable": True},
    )

    await coordinator.async_refresh()

    assert coordinator.data["phase"] is Phase.COOLING
    assert coordinator.data["phase_remaining"] == pytest.approx(
        DECONDITIONING_SECONDS + 300, abs=2
    )


async def test_no_remaining_when_ready_timeout_disabled(hass, config_entry):
    """A projector that will sit in ready forever has no knowable end."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="standby")
    wire_properties(
        coordinator.device,
        {"system.ready.timeout.remaining": 120, "system.ready.timeout.enable": False},
    )

    await coordinator.async_refresh()

    assert coordinator.data["phase"] is Phase.COOLING
    assert coordinator.data["phase_remaining"] is None


async def test_remaining_counts_down_with_elapsed_time(hass, config_entry):
    """The fallback countdown shrinks as the projector sits in the state."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="standby")

    await coordinator.async_refresh()
    first = coordinator.data["phase_remaining"]

    # Pretend the projector entered ready a minute earlier than it did.
    coordinator._state_entered -= 60
    await coordinator.async_refresh()

    assert coordinator.data["phase_remaining"] == pytest.approx(first - 60, abs=2)


async def test_warming_remaining_is_reported(hass, config_entry):
    """Warming reports a short countdown rather than nothing."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="on")

    await coordinator.async_refresh()

    assert coordinator.data["phase"] is Phase.WARMING
    assert coordinator.data["phase_remaining"] is not None


# ----------------------------------------------------------------------
# Shadowed selection
# ----------------------------------------------------------------------


async def test_profile_shadow_is_reported(hass, config_entry):
    """The last activated profile is readable, flagged as a session value."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    coordinator.note_profile_activated("HDR 260 HDMI")
    await coordinator.async_refresh()

    assert coordinator.active_profile == "HDR 260 HDMI"
    assert coordinator.data["active_profile"] == "HDR 260 HDMI"
    assert coordinator.data["shadow_origin"] == SHADOW_SESSION


async def test_profile_shadow_infers_preset(hass, config_entry):
    """An unambiguous preset assignment is shadowed alongside the profile."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    coordinator.note_profile_activated("SDR")

    assert coordinator.active_preset == 2


async def test_preset_shadow_infers_profile(hass, config_entry):
    """Activating a preset shadows the profile it is assigned to."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    coordinator.note_preset_activated(1)

    assert coordinator.active_profile == "HDR 260 HDMI"
    assert coordinator.active_preset == 1


async def test_shadow_cleared_on_power_cycle(hass, config_entry):
    """Reaching standby invalidates whatever the projector was told to apply."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()
    coordinator.note_profile_activated("HDR 260 HDMI")

    coordinator.device.get_state = AsyncMock(return_value="standby")
    await coordinator.async_refresh()

    assert coordinator.active_profile is None
    assert coordinator.data["active_profile"] is None
    assert coordinator.data["shadow_origin"] is None


async def test_shadow_survives_a_restart(hass, config_entry):
    """A restarted integration reads the shadow back out of storage."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_prepare()
    await coordinator.async_refresh()
    coordinator.note_profile_activated("HDR 260 HDMI")
    # Flush the delayed save the way a shutdown would.
    await coordinator._store.async_save({"profile": "HDR 260 HDMI", "preset": 1})

    restarted = make_coordinator(hass, config_entry)
    restarted.device.get_state = AsyncMock(return_value="on")
    await restarted.async_prepare()
    await restarted.async_refresh()

    assert restarted.active_profile == "HDR 260 HDMI"
    assert restarted.data["shadow_origin"] == SHADOW_RESTORED


async def test_restored_shadow_dropped_if_projector_is_off(hass, config_entry):
    """A projector found in standby was power cycled; the shadow is void."""
    coordinator = make_coordinator(hass, config_entry)
    await coordinator.async_prepare()
    await coordinator._store.async_save({"profile": "SDR", "preset": 2})

    restarted = make_coordinator(hass, config_entry)
    restarted.device.get_state = AsyncMock(return_value="standby")
    await restarted.async_prepare()
    assert restarted.active_profile == "SDR"

    await restarted.async_refresh()

    assert restarted.active_profile is None


# ----------------------------------------------------------------------
# Caching
# ----------------------------------------------------------------------


async def test_option_lists_survive_standby(hass, config_entry):
    """Profiles and sources stay known once the projector has reported them."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.get_available_sources = AsyncMock(return_value=["HDMI", "SDI"])
    await coordinator.async_refresh()

    coordinator.device.get_state = AsyncMock(return_value="standby")
    await coordinator.async_refresh()

    assert coordinator.data["profiles"] == ["HDR 260 HDMI", "SDR"]
    assert coordinator.data["available_sources"] == ["HDMI", "SDI"]
    assert coordinator.data["preset_assignments"] == {1: "HDR 260 HDMI", 2: "SDR"}


# ----------------------------------------------------------------------
# Input lock
# ----------------------------------------------------------------------


async def test_input_locked_reports_signal(hass, config_entry):
    """Signal on a connector of the active source reads as locked."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.list_source_connectors = AsyncMock(return_value=["HDMI"])
    wire_properties(
        coordinator.device,
        {"image.connector.hdmi.detectedsignal": detected_signal(active=True)},
    )

    await coordinator.async_refresh()

    assert coordinator.data["input_locked"] is True


async def test_input_locked_false_without_signal(hass, config_entry):
    """
    A populated descriptor with active=false means no signal.

    The projector returns every field whether or not anything is connected, so
    "the dict is non-empty" is not evidence of a signal - it is always
    non-empty.
    """
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.list_source_connectors = AsyncMock(return_value=["HDMI"])
    wire_properties(
        coordinator.device,
        {"image.connector.hdmi.detectedsignal": detected_signal(active=False)},
    )

    await coordinator.async_refresh()

    assert coordinator.data["input_locked"] is False


async def test_input_locked_unknown_when_unsupported(hass, config_entry):
    """Firmware without connector listing leaves the value unknown."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.list_source_connectors = AsyncMock(
        side_effect=BarcoStateError("not available")
    )

    await coordinator.async_refresh()

    assert coordinator.data["input_locked"] is None


async def test_connector_list_is_cached(hass, config_entry):
    """The source-to-connector mapping is only discovered once per source."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.list_source_connectors = AsyncMock(return_value=["HDMI"])

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert coordinator.device.list_source_connectors.await_count == 1


# ----------------------------------------------------------------------
# Push
# ----------------------------------------------------------------------


async def test_push_setup_subscribes(hass, config_entry):
    """Setting up push subscribes and switches to the safety-net interval."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    assert await coordinator.async_setup_push() is True

    coordinator.device.subscribe_available_properties.assert_awaited()
    assert coordinator.push_active is True
    assert coordinator.update_interval == PUSH_POLLING_INTERVAL


async def test_push_setup_falls_back_to_polling(hass, config_entry):
    """Firmware that rejects subscriptions keeps the polling behaviour."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.subscribe_available_properties = AsyncMock(return_value=set())
    await coordinator.async_refresh()

    assert await coordinator.async_setup_push() is False
    assert coordinator.push_active is False
    assert coordinator.update_interval == POLLING_INTERVALS[PowerState.ON]


async def test_pushed_state_applies_immediately(hass, config_entry):
    """A pushed state change updates the phase without waiting for a poll."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()
    await coordinator.async_setup_push()

    coordinator._handle_property_changes(
        {"system.state": "deconditioning", "system.targetstate": "standby"}
    )

    assert coordinator.data["state"] == "deconditioning"
    assert coordinator.data["phase"] is Phase.COOLING


async def test_pushed_transition_restores_fast_polling(hass, config_entry):
    """While transitioning, polling speeds up so the countdown stays fresh."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()
    await coordinator.async_setup_push()
    assert coordinator.update_interval == PUSH_POLLING_INTERVAL

    coordinator._handle_property_changes(
        {"system.state": "deconditioning", "system.targetstate": "standby"}
    )

    assert coordinator.update_interval == POLLING_INTERVALS[PowerState.DECONDITIONING]


async def test_pushed_laser_power_and_source(hass, config_entry):
    """Non-state properties are merged in place."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    coordinator._handle_property_changes(
        {
            "illumination.sources.laser.power": 80,
            "image.window.main.source": "DisplayPort 1",
        }
    )

    assert coordinator.data["laser_power"] == 80.0
    assert coordinator.data["source"] == "DisplayPort 1"


async def test_pushed_power_off_clears_shadow(hass, config_entry):
    """A pushed drop to standby invalidates the shadow immediately."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()
    coordinator.note_profile_activated("SDR")

    coordinator._handle_property_changes({"system.state": "standby"})

    assert coordinator.active_profile is None


async def test_push_ignored_before_first_refresh(hass, config_entry):
    """A notification arriving before any data exists is harmless."""
    coordinator = make_coordinator(hass, config_entry)

    coordinator._handle_property_changes({"system.state": "on"})

    assert coordinator.data is None


async def test_disconnect_reverts_to_state_polling(hass, config_entry):
    """Losing the push link restores the per-state polling interval."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="standby")
    await coordinator.async_refresh()
    await coordinator.async_setup_push()
    assert coordinator.update_interval == PUSH_POLLING_INTERVAL

    coordinator._handle_disconnect()

    assert coordinator.push_active is False
    assert coordinator.update_interval == POLLING_INTERVALS[PowerState.STANDBY]


# ----------------------------------------------------------------------
# Polling intervals and failures
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("on", POLLING_INTERVALS[PowerState.ON]),
        ("standby", POLLING_INTERVALS[PowerState.STANDBY]),
        ("deconditioning", POLLING_INTERVALS[PowerState.DECONDITIONING]),
        ("hyperdrive", DEFAULT_POLLING_INTERVAL),
    ],
)
async def test_polling_interval_follows_state(hass, config_entry, state, expected):
    """Without push, the interval tracks the raw state as before."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value=state)

    await coordinator.async_refresh()

    assert coordinator.update_interval == expected


async def test_connection_error_becomes_update_failed(hass, config_entry):
    """Connection problems are reported as a failed update, not a crash."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(
        side_effect=BarcoConnectionError("no route to host")
    )

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)


async def test_unique_id_prefers_serial_number(hass, config_entry):
    """The serial number is the stable identity once it is known."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")

    fallback = coordinator.unique_id
    await coordinator.async_refresh()

    assert fallback != "2590381267"
    assert coordinator.unique_id == "2590381267"


async def test_state_history_is_tracked_across_refreshes(hass, config_entry):
    """The previous raw state is remembered for phase resolution."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="deconditioning")
    await coordinator.async_refresh()

    # No target state this time; only history can disambiguate ready.
    coordinator.device.get_state = AsyncMock(return_value="ready")
    await coordinator.async_refresh()

    assert coordinator.data["phase"] is Phase.COOLING


async def test_state_entry_timestamp_resets_on_change(hass, config_entry):
    """Entering a new state restarts the clock used for the countdown."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="deconditioning")
    await coordinator.async_refresh()

    entered = coordinator._state_entered
    coordinator.device.get_state = AsyncMock(return_value="ready")
    await coordinator.async_refresh()

    assert coordinator._state_entered >= entered
    assert coordinator._previous_state is PowerState.DECONDITIONING


async def test_update_interval_is_a_timedelta(hass, config_entry):
    """Guard against accidentally assigning raw seconds."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    assert isinstance(coordinator.update_interval, timedelta)


# ----------------------------------------------------------------------
# Behaviours verified against a real HDR CS (firmware 2.3.19)
# ----------------------------------------------------------------------


async def test_ready_duration_survives_uninitialised_remaining(hass, config_entry):
    """
    The configured duration must not be lost with the countdown.

    On real hardware `system.ready.timeout.remaining` is uninitialised unless
    the timer is running, and a batched read is all-or-nothing - so fetching
    it together with the duration loses both.
    """
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="deconditioning")

    table = {
        **INFO_PROPERTIES,
        **ACTIVE_PROPERTIES,
        "system.ready.timeout.duration": 300,
        "system.ready.timeout.enable": True,
    }

    async def _get_properties(names):
        if "system.ready.timeout.remaining" in names:
            raise unavailable_property("system.ready.timeout.remaining")
        return {name: table[name] for name in names if name in table}

    async def _get_property(name):
        if name == "system.ready.timeout.remaining":
            raise unavailable_property(name)
        return table.get(name)

    coordinator.device.get_properties = AsyncMock(side_effect=_get_properties)
    coordinator.device.get_property = AsyncMock(side_effect=_get_property)

    await coordinator.async_refresh()

    assert coordinator.data["ready_timeout_duration"] == 300
    # 180s deconditioning + the projector's own 300s ready window, not the
    # 312s fallback constant.
    assert coordinator.data["phase_remaining"] == pytest.approx(480, abs=2)


async def test_active_properties_survive_one_missing_property(hass, config_entry):
    """
    One unavailable property must not empty the whole batch.

    A batched property.get is all-or-nothing on the projector, so without a
    per-property fallback a single missing value takes the profile list, the
    source and the laser power with it.
    """
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="ready")
    coordinator.device.get_target_state = AsyncMock(return_value="on")

    table = {**INFO_PROPERTIES, **ACTIVE_PROPERTIES}

    async def _get_properties(names):
        if "image.brightness" in names:
            raise unavailable_property("image.brightness")
        return {name: table[name] for name in names if name in table}

    async def _get_property(name):
        if name in ("image.brightness", "system.ready.timeout.remaining"):
            raise unavailable_property(name)
        return table.get(name)

    coordinator.device.get_properties = AsyncMock(side_effect=_get_properties)
    coordinator.device.get_property = AsyncMock(side_effect=_get_property)

    await coordinator.async_refresh()

    assert coordinator.data["profiles"] == ["HDR 260 HDMI", "SDR"]
    assert coordinator.data["source"] == "HDMI"
    assert coordinator.data["laser_power"] == 62.5
    assert coordinator.data.get("brightness") is None


async def test_push_enabled_even_when_projector_is_in_standby(hass, config_entry):
    """
    Push must survive a Home Assistant restart while the projector is off.

    In standby the projector exposes no `illumination` or `image` object, so
    subscribing to the full set in one batch fails and would silently leave
    the integration polling forever - the common case, not the edge case.
    """
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="standby")

    async def _subscribe(names):
        available = {n for n in names if n.startswith("system.")}
        if not available:
            return set()
        return available

    coordinator.device.subscribe_available_properties = AsyncMock(
        side_effect=_subscribe
    )
    await coordinator.async_refresh()

    assert await coordinator.async_setup_push() is True
    assert coordinator.push_active is True


async def test_active_subscriptions_retried_when_projector_powers_up(
    hass, config_entry
):
    """The properties missing in standby are subscribed once they appear."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="standby")
    coordinator.device.subscribe_available_properties = AsyncMock(
        side_effect=lambda names: {n for n in names if n.startswith("system.")}
    )
    await coordinator.async_refresh()
    await coordinator.async_setup_push()

    attempted = [
        call.args[0]
        for call in coordinator.device.subscribe_available_properties.await_args_list
    ]
    assert any("illumination.sources.laser.power" in a for a in attempted)

    coordinator.device.subscribe_available_properties.reset_mock()
    coordinator.device.get_state = AsyncMock(return_value="on")
    await coordinator.async_refresh()

    retried = [
        call.args[0]
        for call in coordinator.device.subscribe_available_properties.await_args_list
    ]
    assert any("illumination.sources.laser.power" in a for a in retried)


async def test_input_locked_ignores_a_populated_empty_descriptor(hass, config_entry):
    """
    A descriptor full of zeroes is not a signal.

    Verified on real hardware with nothing connected: detectedsignal returns
    29 populated fields with active=false. Treating "non-empty" as a lock
    would report every input as permanently locked.
    """
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.list_source_connectors = AsyncMock(return_value=["L1 HDMI"])
    wire_properties(
        coordinator.device,
        {"image.connector.l1hdmi.detectedsignal": detected_signal(active=False)},
    )

    await coordinator.async_refresh()

    assert coordinator.data["input_locked"] is False


async def test_laser_limits_use_the_real_property_names(hass, config_entry):
    """
    The limits are minpower/maxpower, not power.min/power.max.

    The dotted names do not exist on the projector, and because a batched read
    is all-or-nothing they took the whole active batch down with them - which
    is why laser power, the source and the profile list all read empty.
    """
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")

    await coordinator.async_refresh()

    requested = {
        name
        for call in coordinator.device.get_properties.await_args_list
        for name in call.args[0]
    }
    assert "illumination.sources.laser.minpower" in requested
    assert "illumination.sources.laser.power.min" not in requested
    assert coordinator.data["laser_min"] == pytest.approx(14.04, abs=0.01)
    assert coordinator.data["laser_max"] == 100.0
    assert coordinator.data["laser_power"] == 62.5
