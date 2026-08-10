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

from .conftest import make_device_mock

ACTIVE_PROPERTIES = {
    "illumination.sources.laser.power": 62.5,
    "illumination.sources.laser.power.min": 20.0,
    "illumination.sources.laser.power.max": 100.0,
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


def make_coordinator(hass, config_entry, device=None, **device_overrides):
    """Build a coordinator wired to a mocked device."""
    device = device or make_device_mock(**device_overrides)
    device.get_properties = AsyncMock(side_effect=property_responder())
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
    coordinator.device.get_properties = AsyncMock(
        side_effect=property_responder(
            {
                "system.ready.timeout.remaining": 258,
                "system.ready.timeout.duration": 300,
                "system.ready.timeout.enable": True,
            }
        )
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
    coordinator.device.get_properties = AsyncMock(
        side_effect=property_responder(
            {
                "system.ready.timeout.duration": 300,
                "system.ready.timeout.enable": True,
            }
        )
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
    coordinator.device.get_properties = AsyncMock(
        side_effect=property_responder(
            {
                "system.ready.timeout.remaining": 120,
                "system.ready.timeout.enable": False,
            }
        )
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
    coordinator.device.get_properties = AsyncMock(
        side_effect=property_responder(
            {"image.connector.hdmi.detectedsignal": {"width": 3840, "height": 2160}}
        )
    )

    await coordinator.async_refresh()

    assert coordinator.data["input_locked"] is True


async def test_input_locked_false_without_signal(hass, config_entry):
    """An empty descriptor means no signal, not unknown."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.list_source_connectors = AsyncMock(return_value=["HDMI"])
    coordinator.device.get_properties = AsyncMock(
        side_effect=property_responder({"image.connector.hdmi.detectedsignal": {}})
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

    coordinator.device.subscribe_properties.assert_awaited_once()
    assert coordinator.push_active is True
    assert coordinator.update_interval == PUSH_POLLING_INTERVAL


async def test_push_setup_falls_back_to_polling(hass, config_entry):
    """Firmware that rejects subscriptions keeps the polling behaviour."""
    coordinator = make_coordinator(hass, config_entry)
    coordinator.device.get_state = AsyncMock(return_value="on")
    coordinator.device.subscribe_properties = AsyncMock(
        side_effect=BarcoStateError("unsupported")
    )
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
