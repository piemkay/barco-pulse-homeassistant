"""Tests for the select platform: shadowed values and option lists."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError

from custom_components.barco_pulse.const import ATTR_SHADOW_SOURCE, ATTR_VERIFIED

from .conftest import make_device_mock
from .test_coordinator import property_responder

PROFILE_ENTITY = "select.test_projector_profile"
PRESET_ENTITY = "select.test_projector_preset"
SOURCE_ENTITY = "select.test_projector_input_source"


async def setup_integration(hass, config_entry, state="on", **overrides):
    """Set up the integration against a mocked device."""
    device = make_device_mock(**overrides)
    device.get_state = AsyncMock(return_value=state)
    device.get_properties = AsyncMock(side_effect=property_responder())
    device.get_available_sources = AsyncMock(return_value=["HDMI", "SDI"])

    with patch("custom_components.barco_pulse.BarcoDevice", return_value=device):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    return device


@pytest.fixture
async def integration(hass, config_entry):
    """Set up the integration with the projector powered on."""
    return await setup_integration(hass, config_entry)


async def test_profile_starts_unknown(hass, integration):
    """With nothing activated yet there is no value to report."""
    state = hass.states.get(PROFILE_ENTITY)
    assert state is not None
    assert state.state == STATE_UNKNOWN
    assert state.attributes["options"] == ["HDR 260 HDMI", "SDR"]


async def test_profile_reports_what_was_activated(hass, config_entry, integration):
    """Selecting a profile makes it readable afterwards - this is FR-143."""
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": PROFILE_ENTITY, "option": "HDR 260 HDMI"},
        blocking=True,
    )
    await hass.async_block_till_done()

    integration.activate_profile.assert_awaited_once_with("HDR 260 HDMI")
    state = hass.states.get(PROFILE_ENTITY)
    assert state.state == "HDR 260 HDMI"


async def test_profile_value_is_flagged_unverified(hass, integration):
    """Consumers must be able to tell a shadow from a readback."""
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": PROFILE_ENTITY, "option": "SDR"},
        blocking=True,
    )
    await hass.async_block_till_done()

    state = hass.states.get(PROFILE_ENTITY)
    assert state.attributes[ATTR_VERIFIED] is False
    assert state.attributes[ATTR_SHADOW_SOURCE] == "session"


async def test_preset_reports_what_was_activated(hass, integration):
    """The same shadowing applies to presets."""
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": PRESET_ENTITY, "option": "Preset 1"},
        blocking=True,
    )
    await hass.async_block_till_done()

    integration.activate_preset.assert_awaited_once_with(1)
    assert hass.states.get(PRESET_ENTITY).state == "Preset 1"


async def test_invalid_profile_is_rejected(hass, integration):
    """An option outside the list never reaches the projector."""
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": PROFILE_ENTITY, "option": "Nonexistent"},
            blocking=True,
        )

    integration.activate_profile.assert_not_awaited()


async def test_no_sentinel_option_when_no_profiles(hass, config_entry):
    """
    An empty profile list must not become a fake option.

    Offering "No profiles configured" makes every validation error confusing
    and lets a consumer believe it is a real choice (finding B2).
    """
    device = make_device_mock()
    device.get_state = AsyncMock(return_value="on")
    device.get_available_sources = AsyncMock(return_value=[])

    async def _no_profiles(names):
        table = {
            "system.serialnumber": "2590381267",
            "system.modelname": "HDR CS",
            "system.firmwareversion": "2.3.19",
            "profile.profiles": [],
        }
        return {name: table[name] for name in names if name in table}

    device.get_properties = AsyncMock(side_effect=_no_profiles)

    with patch("custom_components.barco_pulse.BarcoDevice", return_value=device):
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    state = hass.states.get(PROFILE_ENTITY)
    assert state.state == STATE_UNAVAILABLE
    assert "No profiles configured" not in state.attributes.get("options", [])


async def test_no_sentinel_option_when_no_sources(hass, config_entry):
    """The same applies to the source list's "Unknown" sentinel."""
    device = await setup_integration(hass, config_entry)
    device.get_available_sources = AsyncMock(return_value=[])

    state = hass.states.get(SOURCE_ENTITY)
    assert "Unknown" not in state.attributes.get("options", [])


async def test_profile_unavailable_in_standby(hass, config_entry):
    """A profile cannot be activated below on/ready, so it reports unavailable."""
    await setup_integration(hass, config_entry, state="standby")

    assert hass.states.get(PROFILE_ENTITY).state == STATE_UNAVAILABLE
    assert hass.states.get(PRESET_ENTITY).state == STATE_UNAVAILABLE


async def test_remote_profile_command_updates_shadow(hass, integration):
    """The remote entity activates profiles too, so it must shadow them."""
    await hass.services.async_call(
        "remote",
        "send_command",
        {
            "entity_id": "remote.test_projector_remote_control",
            "command": "profile_SDR",
        },
        blocking=True,
    )
    await hass.async_block_till_done()

    integration.activate_profile.assert_awaited_once_with("SDR")
    assert hass.states.get(PROFILE_ENTITY).state == "SDR"
