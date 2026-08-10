"""Tests for integration setup, push wiring and unload."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState

from custom_components.barco_pulse.const import (
    ACTIVE_SUBSCRIBED_PROPERTIES,
    CORE_SUBSCRIBED_PROPERTIES,
    PUSH_POLLING_INTERVAL,
)
from custom_components.barco_pulse.exceptions import (
    BarcoConnectionError,
)

from .conftest import make_device_mock
from .test_coordinator import wire_properties


async def setup_entry(hass, config_entry, device):
    """Set up the config entry against a given device mock."""
    with patch("custom_components.barco_pulse.BarcoDevice", return_value=device):
        result = await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
    return result


def make_device(state="on", **overrides):
    """Build a device mock that answers a normal refresh."""
    device = make_device_mock(**overrides)
    device.get_state = AsyncMock(return_value=state)
    wire_properties(device)
    return device


async def test_setup_subscribes_to_state_properties(hass, config_entry):
    """Setup asks the projector to push the properties the phase depends on."""
    device = make_device()

    assert await setup_entry(hass, config_entry, device) is True
    assert config_entry.state is ConfigEntryState.LOADED

    attempted = [
        call.args[0] for call in device.subscribe_available_properties.await_args_list
    ]
    assert CORE_SUBSCRIBED_PROPERTIES in attempted
    assert ACTIVE_SUBSCRIBED_PROPERTIES in attempted
    coordinator = config_entry.runtime_data.coordinator
    assert coordinator.push_active is True
    assert coordinator.update_interval == PUSH_POLLING_INTERVAL


async def test_setup_survives_unsupported_subscriptions(hass, config_entry):
    """Firmware without property.subscribe still loads, just by polling."""
    # Firmware that does not expose system.state for subscription at all.
    device = make_device(subscribe_available_properties=AsyncMock(return_value=set()))

    assert await setup_entry(hass, config_entry, device) is True
    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.coordinator.push_active is False


async def test_setup_retries_when_projector_unreachable(hass, config_entry):
    """A projector that is not answering yields a retry, not a hard failure."""
    device = make_device()
    device.connect = AsyncMock(side_effect=BarcoConnectionError("timed out"))

    await setup_entry(hass, config_entry, device)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload_disconnects(hass, config_entry):
    """Unloading tears down the listeners and closes the socket."""
    device = make_device()
    await setup_entry(hass, config_entry, device)

    assert await hass.config_entries.async_unload(config_entry.entry_id) is True
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.NOT_LOADED
    device.disconnect.assert_awaited()


async def test_pushed_change_updates_entities(hass, config_entry):
    """A notification from the projector reaches the entity state machine."""
    device = make_device(state="on")
    listeners = []
    device.add_property_listener = lambda callback: (
        listeners.append(callback),
        lambda: None,
    )[1]

    await setup_entry(hass, config_entry, device)
    assert listeners
    assert hass.states.get("sensor.test_projector_phase").state == "on"

    # The projector reports the change, and the follow-up poll confirms it.
    device.get_state = AsyncMock(return_value="deconditioning")
    device.get_target_state = AsyncMock(return_value="standby")
    listeners[0]({"system.state": "deconditioning", "system.targetstate": "standby"})
    await hass.async_block_till_done()

    assert hass.states.get("sensor.test_projector_phase").state == "cooling"
