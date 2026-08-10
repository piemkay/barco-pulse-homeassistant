"""Tests for the sensor and binary sensor platforms."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN

from custom_components.barco_pulse.const import Phase

from .conftest import make_device_mock
from .test_coordinator import property_responder

PHASE_ENTITY = "sensor.test_projector_phase"
REMAINING_ENTITY = "sensor.test_projector_phase_remaining"
STATE_ENTITY = "sensor.test_projector_state"
INPUT_LOCKED_ENTITY = "binary_sensor.test_projector_input_locked"
POWER_ENTITY = "binary_sensor.test_projector_power"


async def setup_with(hass, config_entry, state, target=None, extra=None, **overrides):
    """Set up the integration with a given projector state."""
    device = make_device_mock(**overrides)
    device.get_state = AsyncMock(return_value=state)
    device.get_target_state = AsyncMock(return_value=target)
    device.get_properties = AsyncMock(side_effect=property_responder(extra))
    device.get_available_sources = AsyncMock(return_value=["HDMI"])

    with patch("custom_components.barco_pulse.BarcoDevice", return_value=device):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    return device


@pytest.mark.parametrize(
    ("state", "target", "expected"),
    [
        ("on", "on", Phase.ON),
        ("standby", "standby", Phase.OFF),
        ("conditioning", "on", Phase.WARMING),
        ("deconditioning", "standby", Phase.COOLING),
        ("ready", "on", Phase.WARMING),
        ("ready", "standby", Phase.COOLING),
    ],
)
async def test_phase_sensor(hass, config_entry, state, target, expected):
    """The phase sensor exposes the resolved phase, not the raw state."""
    await setup_with(hass, config_entry, state, target)

    assert hass.states.get(PHASE_ENTITY).state == expected.value


async def test_phase_sensor_is_an_enum(hass, config_entry):
    """The phase sensor declares its options so automations can rely on them."""
    await setup_with(hass, config_entry, "on", "on")

    attributes = hass.states.get(PHASE_ENTITY).attributes
    assert attributes["device_class"] == SensorDeviceClass.ENUM
    assert set(attributes["options"]) == {phase.value for phase in Phase}


async def test_raw_state_sensor_is_kept(hass, config_entry):
    """The original state sensor is unchanged for existing automations."""
    await setup_with(hass, config_entry, "ready", "standby")

    assert hass.states.get(STATE_ENTITY).state == "ready"


async def test_phase_remaining_counts_down_during_cooldown(hass, config_entry):
    """The remaining sensor reports the projector's own countdown."""
    await setup_with(
        hass,
        config_entry,
        "ready",
        "standby",
        extra={
            "system.ready.timeout.remaining": 258,
            "system.ready.timeout.duration": 300,
            "system.ready.timeout.enable": True,
        },
    )

    state = hass.states.get(REMAINING_ENTITY)
    assert state.state == "258"
    assert state.attributes["unit_of_measurement"] == "s"
    assert state.attributes["device_class"] == SensorDeviceClass.DURATION


async def test_phase_remaining_unknown_when_settled(hass, config_entry):
    """A projector that is simply on is not transitioning."""
    await setup_with(hass, config_entry, "on", "on")

    assert hass.states.get(REMAINING_ENTITY).state == STATE_UNKNOWN


async def test_input_locked_reports_signal(hass, config_entry):
    """Signal lock is reported for the connectors of the active source."""
    await setup_with(
        hass,
        config_entry,
        "on",
        "on",
        extra={"image.connector.hdmi.detectedsignal": {"width": 3840}},
        list_source_connectors=AsyncMock(return_value=["HDMI"]),
    )

    assert hass.states.get(INPUT_LOCKED_ENTITY).state == "on"


async def test_input_locked_unavailable_in_standby(hass, config_entry):
    """Only a powered-up projector can answer, so standby is unavailable."""
    await setup_with(hass, config_entry, "standby", "standby")

    assert hass.states.get(INPUT_LOCKED_ENTITY).state == STATE_UNAVAILABLE


async def test_power_binary_sensor_still_works(hass, config_entry):
    """The pre-existing power sensor is unaffected by the new one."""
    await setup_with(hass, config_entry, "on", "on")

    assert hass.states.get(POWER_ENTITY).state == "on"
