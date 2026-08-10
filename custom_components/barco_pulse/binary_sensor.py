"""Binary sensor platform for Barco Pulse integration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)

from .const import ACTIVE_STATES, PowerState
from .entity import BarcoEntity

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import BarcoDataUpdateCoordinator
    from .data import BarcoRuntimeData


def _is_power_on(data: dict[str, Any]) -> bool:
    """Check if projector power is on based on state."""
    state = data.get("state")
    try:
        return PowerState(state) in ACTIVE_STATES
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True, kw_only=True)
class BarcoBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describe Barco binary sensor entity."""

    value_fn: Callable[[dict[str, Any]], bool | None]
    available_fn: Callable[[dict[str, Any]], bool] | None = None


BINARY_SENSORS: tuple[BarcoBinarySensorEntityDescription, ...] = (
    BarcoBinarySensorEntityDescription(
        key="power",
        translation_key="power",
        device_class=BinarySensorDeviceClass.POWER,
        value_fn=_is_power_on,
    ),
    BarcoBinarySensorEntityDescription(
        # "on" is reached seconds after a power-on, long before the projector
        # is displaying anything. This tells the two apart.
        key="input_locked",
        translation_key="input_locked",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        value_fn=lambda data: data.get("input_locked"),
        # Only the powered-up projector can report signal lock. While it is
        # up but cannot answer, the value stays unknown rather than false.
        available_fn=_is_power_on,
    ),
)


class BarcoBinarySensor(BarcoEntity, BinarySensorEntity):
    """Barco Pulse binary sensor entity."""

    entity_description: BarcoBinarySensorEntityDescription

    def __init__(
        self,
        coordinator: BarcoDataUpdateCoordinator,
        description: BarcoBinarySensorEntityDescription,
    ) -> None:
        """Initialize binary sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.unique_id}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        """Return true if the binary sensor is on."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        if not super().available:
            return False
        available_fn = self.entity_description.available_fn
        return available_fn is None or available_fn(self.coordinator.data)


async def async_setup_entry(
    _hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Barco Pulse binary sensors."""
    runtime_data: BarcoRuntimeData = entry.runtime_data
    coordinator = runtime_data.coordinator

    entities = [
        BarcoBinarySensor(coordinator, description) for description in BINARY_SENSORS
    ]

    async_add_entities(entities)
