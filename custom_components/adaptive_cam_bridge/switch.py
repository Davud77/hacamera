"""Switch platform for auto quality, HKSV, Yandex transcode, and night vision."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_YANDEX_TRANSCODE,
    DOMAIN,
    SIGNAL_HKSV_STATE_UPDATED,
    SIGNAL_STREAM_UPDATED,
)
from .coordinator import AdaptiveCamCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: AdaptiveCamCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities(
        [
            AutoQualitySwitch(coord),
            HksvEnabledSwitch(coord),
            YandexTranscodeSwitch(coord),
            NightVisionSwitch(coord),
        ]
    )


class _BaseBridgeSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _signal = SIGNAL_STREAM_UPDATED

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        self.coordinator = coordinator
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, coordinator.entry_id)})
        self._unsub: Any = None

    async def async_added_to_hass(self) -> None:
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{self._signal}_{self.coordinator.entry_id}",
            self._handle_update,
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()


class AutoQualitySwitch(_BaseBridgeSwitch):
    _attr_name = "Auto Adaptive Quality"
    _attr_icon = "mdi:auto-fix"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_auto_quality"

    @property
    def is_on(self) -> bool:
        return self.coordinator.engine.auto_quality

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.engine.auto_quality = True
        self.coordinator._notify_stream_updated()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.engine.auto_quality = False
        self.coordinator._notify_stream_updated()


class HksvEnabledSwitch(_BaseBridgeSwitch):
    _attr_name = "Apple HKSV Server"
    _attr_icon = "mdi:home-lock"
    _signal = SIGNAL_HKSV_STATE_UPDATED

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_hksv_enabled"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.hksv_server and self.coordinator.hksv_server.is_running)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_hksv_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_hksv_enabled(False)


class YandexTranscodeSwitch(_BaseBridgeSwitch):
    _attr_name = "Yandex H.264/AAC Safe Transcode"
    _attr_icon = "mdi:cast-connected"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_yandex_transcode"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.config.get(CONF_YANDEX_TRANSCODE, True))

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.config[CONF_YANDEX_TRANSCODE] = True
        self.coordinator.engine.config[CONF_YANDEX_TRANSCODE] = True
        await self.coordinator.async_refresh_streams()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.config[CONF_YANDEX_TRANSCODE] = False
        self.coordinator.engine.config[CONF_YANDEX_TRANSCODE] = False
        await self.coordinator.async_refresh_streams()


class NightVisionSwitch(_BaseBridgeSwitch):
    _attr_name = "Night Vision IR"
    _attr_icon = "mdi:weather-night"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_night_vision"

    @property
    def is_on(self) -> bool:
        return self.coordinator.night_vision

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_night_vision(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_night_vision(False)
