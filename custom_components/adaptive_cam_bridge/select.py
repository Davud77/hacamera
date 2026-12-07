"""Select platform for manual/automatic stream tier and profile switching."""
from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_STREAM_UPDATED, STREAM_MODES
from .coordinator import AdaptiveCamCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: AdaptiveCamCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities(
        [
            StreamModeSelect(coord),
            ActiveProfileSelect(coord),
        ]
    )


class StreamModeSelect(SelectEntity):
    """Allows choosing Auto (Instant+Upgrade), Fastest, Balanced, Highest, or Custom."""

    _attr_has_entity_name = True
    _attr_name = "Stream Mode"
    _attr_icon = "mdi:tune-variant"
    _attr_options = STREAM_MODES

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_stream_mode"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.entry_id)})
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
    def current_option(self) -> str:
        return self.coordinator.engine.stream_mode

    async def async_select_option(self, option: str) -> None:
        self.coordinator.engine.set_stream_mode(option, reason="ha_select")
        self.coordinator._notify_stream_updated()


class ActiveProfileSelect(SelectEntity):
    """Allows selecting a specific discovered stream profile (main, sub, third, etc.)."""

    _attr_has_entity_name = True
    _attr_name = "Active Stream Profile"
    _attr_icon = "mdi:video-switch"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_active_profile"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.entry_id)})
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
    def options(self) -> list[str]:
        names = [p.name for p in self.coordinator.engine.profiles]
        return names or ["default"]

    @property
    def current_option(self) -> str:
        prof = self.coordinator.engine.get_active_profile()
        if prof and prof.name in self.options:
            return prof.name
        return self.options[0]

    async def async_select_option(self, option: str) -> None:
        self.coordinator.engine.set_custom_profile(option)
        self.coordinator._notify_stream_updated()
