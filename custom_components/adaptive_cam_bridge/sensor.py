"""Diagnostic sensor platform for stream latency, tier, resolution, codec, and HKSV."""
from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_HKSV_STATE_UPDATED, SIGNAL_STREAM_UPDATED
from .coordinator import AdaptiveCamCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: AdaptiveCamCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities(
        [
            StartupLatencySensor(coord),
            ActiveTierSensor(coord),
            ActiveResolutionSensor(coord),
            ActiveCodecSensor(coord),
            HksvStatusSensor(coord),
        ]
    )


class _BaseBridgeSensor(SensorEntity):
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


class StartupLatencySensor(_BaseBridgeSensor):
    _attr_name = "Fast-Start Latency"
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:speedometer"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_latency"

    @property
    def native_value(self) -> float:
        return round(self.coordinator.engine.telemetry.startup_latency_ms, 1)


class ActiveTierSensor(_BaseBridgeSensor):
    _attr_name = "Active Quality Tier"
    _attr_icon = "mdi:layers"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_active_tier"

    @property
    def native_value(self) -> str:
        return self.coordinator.engine.telemetry.active_tier


class ActiveResolutionSensor(_BaseBridgeSensor):
    _attr_name = "Active Resolution"
    _attr_icon = "mdi:monitor-screenshot"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_active_resolution"

    @property
    def native_value(self) -> str:
        prof = self.coordinator.engine.get_active_profile()
        if not prof or not prof.width:
            return "unknown"
        fps_str = f" @ {round(prof.fps)}fps" if prof.fps else ""
        return f"{prof.width}x{prof.height}{fps_str}"


class ActiveCodecSensor(_BaseBridgeSensor):
    _attr_name = "Active Codec"
    _attr_icon = "mdi:video-box"

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_active_codec"

    @property
    def native_value(self) -> str:
        prof = self.coordinator.engine.get_active_profile()
        if not prof:
            return "unknown"
        v = prof.video_codec or "?"
        a = prof.audio_codec or "none"
        return f"{v} / {a}"


class HksvStatusSensor(_BaseBridgeSensor):
    _attr_name = "HKSV Status"
    _attr_icon = "mdi:apple"
    _signal = SIGNAL_HKSV_STATE_UPDATED

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.entry_id}_hksv_status"

    @property
    def native_value(self) -> str:
        srv = self.coordinator.hksv_server
        if not srv or not srv.is_running:
            return "disabled"
        if srv.is_paired:
            return "paired"
        return f"pairing (PIN: {srv.config.pin_code})"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        srv = self.coordinator.hksv_server
        if not srv:
            return {}
        return {
            "pin": srv.config.pin_code,
            "xhm_uri": srv.xhm_uri,
            "hds_port": srv.hds_server.port,
            "preroll_fragments": len(srv.prebuffer._fragments),
        }
