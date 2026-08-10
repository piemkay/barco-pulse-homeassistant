"""Barco Pulse select platform."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.select import SelectEntity

from .const import ATTR_SHADOW_SOURCE, ATTR_VERIFIED, PRESET_MAX_NUMBER, PowerState
from .entity import BarcoEntity
from .helpers import (
    format_preset_display,
    handle_api_errors,
    parse_preset_display,
    safe_refresh,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import BarcoDataUpdateCoordinator
    from .data import BarcoRuntimeData

_LOGGER = logging.getLogger(__name__)

# States in which the projector accepts source, profile and preset changes
SELECTABLE_STATES = (PowerState.ON, PowerState.READY)


class BarcoShadowedSelectMixin:
    """
    Mixin for selects whose current value cannot be read back.

    Activating a profile or preset just applies a bundle of settings; the
    projector has nothing to report afterwards. These entities therefore
    surface the last value this integration activated, flagged as unverified
    so consumers can tell a shadow from a real readback.
    """

    coordinator: BarcoDataUpdateCoordinator

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Mark the reported option as a shadow rather than a readback."""
        return {
            ATTR_VERIFIED: False,
            ATTR_SHADOW_SOURCE: self.coordinator.data.get("shadow_origin"),
        }


class BarcoSourceSelect(BarcoEntity, SelectEntity):
    """Barco Pulse source select entity."""

    _attr_translation_key = "source"
    _attr_icon = "mdi:video-input-hdmi"

    def __init__(self, coordinator: BarcoDataUpdateCoordinator) -> None:
        """Initialize the source select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}_source"

    @property
    def current_option(self) -> str | None:
        """Return the current selected source."""
        return self.coordinator.data.get("source")

    @property
    def options(self) -> list[str]:
        """Return the list of available sources."""
        sources = self.coordinator.data.get("available_sources") or []
        return list(sources)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # An empty option list would make every selection fail validation, so
        # report unavailable rather than offering a placeholder option.
        return super().available and bool(self.options)

    async def async_select_option(self, option: str) -> None:
        """Select a new source with validation and error handling."""
        await self._select_with_validation(option, "set_source")

    @handle_api_errors
    async def _select_with_validation(self, option: str, method_name: str) -> None:
        """Validate and select option with proper error handling."""
        # Validate option
        if option not in self.options:
            msg = f"Invalid option: {option}"
            _LOGGER.error("%s validation failed: %s", method_name, msg)
            raise ValueError(msg)

        # Call the device method
        method = getattr(self.coordinator.device, method_name)
        await method(option)

        # Request refresh
        await safe_refresh(self.coordinator, method_name)


class BarcoPresetSelect(BarcoShadowedSelectMixin, BarcoEntity, SelectEntity):
    """Barco Pulse preset select entity."""

    _attr_translation_key = "preset"
    _attr_icon = "mdi:palette"

    def __init__(self, coordinator: BarcoDataUpdateCoordinator) -> None:
        """Initialize the preset select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}_preset"

    @property
    def current_option(self) -> str | None:
        """Return the last preset this integration activated."""
        preset = self.coordinator.active_preset
        return None if preset is None else format_preset_display(preset)

    @property
    def options(self) -> list[str]:
        """Return the list of available presets."""
        # Presets are numbered 0-29 (30 total slots)
        # Always show all presets; users can assign profiles to any slot
        return [format_preset_display(num) for num in range(PRESET_MAX_NUMBER + 1)]

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Only available when projector is powered on
        state = self.coordinator.data.get("state")
        return super().available and state in SELECTABLE_STATES

    async def async_select_option(self, option: str) -> None:
        """Select and activate a preset with validation and error handling."""
        await self._activate_preset(option)

    @handle_api_errors
    async def _activate_preset(self, option: str) -> None:
        """Parse, validate and activate preset with proper error handling."""
        # Parse preset number from display format
        preset_num = parse_preset_display(option)

        if preset_num is None:
            msg = f"Invalid preset option: {option}"
            _LOGGER.error("Preset validation failed: %s", msg)
            raise ValueError(msg)

        # Execute preset activation
        await self.coordinator.device.activate_preset(preset_num)

        # The projector cannot report which preset is active, so remember it
        self.coordinator.note_preset_activated(preset_num)

        # Request refresh
        await safe_refresh(self.coordinator, "activate_preset")


class BarcoProfileSelect(BarcoShadowedSelectMixin, BarcoEntity, SelectEntity):
    """Barco Pulse profile select entity."""

    _attr_translation_key = "profile"
    _attr_icon = "mdi:image-filter-hdr"

    def __init__(self, coordinator: BarcoDataUpdateCoordinator) -> None:
        """Initialize the profile select."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id}_profile"

    @property
    def current_option(self) -> str | None:
        """Return the last profile this integration activated."""
        profile = self.coordinator.active_profile
        # Never report a profile that is no longer offered - it would fail
        # validation on the way back in.
        return profile if profile in self.options else None

    @property
    def options(self) -> list[str]:
        """Return the list of available profiles."""
        profiles = self.coordinator.data.get("profiles") or []
        return list(profiles)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        # Only available when powered on and there is something to select
        state = self.coordinator.data.get("state")
        return super().available and state in SELECTABLE_STATES and bool(self.options)

    async def async_select_option(self, option: str) -> None:
        """Select and activate a profile with validation and error handling."""
        await self._activate_profile(option)

    @handle_api_errors
    async def _activate_profile(self, option: str) -> None:
        """Validate and activate profile with proper error handling."""
        # Validate option
        if option not in self.options:
            msg = f"Invalid profile option: {option}"
            _LOGGER.error("Profile validation failed: %s", msg)
            raise ValueError(msg)

        # Execute profile activation
        await self.coordinator.device.activate_profile(option)

        # The projector cannot report which profile is active, so remember it
        self.coordinator.note_profile_activated(option)

        # Request refresh
        await safe_refresh(self.coordinator, "activate_profile")


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Barco Pulse select from a config entry."""
    runtime_data: BarcoRuntimeData = entry.runtime_data
    coordinator = runtime_data.coordinator

    entities = [
        BarcoSourceSelect(coordinator),
        BarcoPresetSelect(coordinator),
        BarcoProfileSelect(coordinator),
    ]

    async_add_entities(entities)
