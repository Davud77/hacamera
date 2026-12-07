"""Binary sensor platform for Adaptive Cam Bridge (Motion & Stream Connectivity)."""
from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_MOTION_UPDATED, SIGNAL_STREAM_UPDATED
from .coordinator import AdaptiveCamCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: AdaptiveCamCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities(
        [
            AdaptiveMotionBinarySensor(coord),
            AdaptiveStreamOnlineBinarySensor(coord),
        ]
    )


class AdaptiveMotionBinarySensor(BinarySensorEntity):
    """Motion sensor entity bridged to ONVIF events, HKSV, and native HA HomeKit."""

    _attr_has_entity_name = True
    _attr_name = "Motion"
    _attr_device_class = BinarySensorDeviceClass.MOTION

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_motion"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry_id)},
        )
        self._unsub: Any = None

    async def async_added_to_hass(self) -> None:
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{SIGNAL_MOTION_UPDATED}_{self.coordinator.entry_id}",
            self._handle_update,
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return self.coordinator.motion_detected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"last_onvif_topics": self.coordinator.last_motion_topics}


class AdaptiveStreamOnlineBinarySensor(BinarySensorEntity):
    """Indicates whether at least one camera stream profile is active."""

    _attr_has_entity_name = True
    _attr_name = "Stream Online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_online"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry_id)},
        )
        self._unsub: Any = None

    async def async_added_to_hass(self) -> None:
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{SIGNAL_STREAM_UPDATED}_{self.coordinator.entry_id}",
            self._handle_update,
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return any(p.is_available for p in self.coordinator.engine.profiles)
