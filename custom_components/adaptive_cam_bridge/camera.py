"""Camera platform for Adaptive Cam Bridge."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    API_BASE_PATH,
    CONF_HA_STREAM_SOURCE,
    DOMAIN,
    HA_SOURCE_HLS_PREBUFFER,
    SIGNAL_STREAM_UPDATED,
)
from .coordinator import AdaptiveCamCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coord: AdaptiveCamCoordinator = hass.data[DOMAIN]["coordinators"][entry.entry_id]
    async_add_entities([AdaptiveBridgeCamera(coord)])


class AdaptiveBridgeCamera(Camera):
    """Home Assistant Camera with instant fast-start, ABR Yandex HLS, and WebRTC."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, coordinator: AdaptiveCamCoordinator) -> None:
        super().__init__()
        self.coordinator = coordinator
        self._attr_unique_id = f"{coordinator.entry_id}_camera"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry_id)},
            name=coordinator.camera_name,
            manufacturer="Adaptive Cam Bridge",
            model="Tiandy / Multi-Stream Bridge",
        )
        self._unsub: Any = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._unsub = async_dispatcher_connect(
            self.hass,
            f"{SIGNAL_STREAM_UPDATED}_{self.coordinator.entry_id}",
            self._handle_update,
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        await super().async_will_remove_from_hass()

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_streaming(self) -> bool:
        return bool(self.coordinator.engine.profiles)

    @property
    def motion_detection_enabled(self) -> bool:
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        diag = self.coordinator.get_diagnostics()
        diag["adaptive_card_status_url"] = f"{API_BASE_PATH}/{self.coordinator.entry_id}/status"
        return diag

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return await self.coordinator.engine.async_get_snapshot()

    async def stream_source(self) -> str | None:
        """Return prebuffered H.264+AAC HLS (for instant Yandex/HA playback) or direct RTSP."""
        engine = self.coordinator.engine
        engine.notify_playback_started()

        mode = engine.stream_mode
        prof = engine.get_active_profile()
        source_pref = str(
            self.coordinator.config.get(CONF_HA_STREAM_SOURCE) or HA_SOURCE_HLS_PREBUFFER
        )

        # In hls_prebuffer mode (default when Yandex is enabled), serve the RAM-buffered
        # MPEG-TS stream (H.264 + AAC) starting immediately on a cached keyframe so HA's
        # stream component and Yandex start in <300ms with zero extra camera RTSP connections.
        if (
            source_pref == HA_SOURCE_HLS_PREBUFFER
            and mode in ("auto", "fastest", "balanced")
            and engine.fast_ts_prebuffer is not None
        ):
            if await engine.fast_ts_prebuffer.wait_ready(timeout=3.5):
                port = getattr(self.hass.http, "server_port", 8123) or 8123
                scheme = "https" if getattr(self.hass.http, "ssl_certificate", None) else "http"
                url = f"{scheme}://127.0.0.1:{port}{API_BASE_PATH}/{self.coordinator.entry_id}/stream.ts"
                _LOGGER.debug("stream_source(%s) -> prebuffered TS %s", self.coordinator.camera_name, url)
                return url

        # Fallback or direct_rtsp mode: prefer a native H.264 stream for auto/fastest/balanced
        if mode in ("auto", "fastest", "balanced"):
            if prof and prof.is_h264:
                return prof.url
            if engine.balanced_profile and engine.balanced_profile.is_h264:
                return engine.balanced_profile.url
            if engine.fastest_profile and engine.fastest_profile.is_h264:
                return engine.fastest_profile.url

        if prof:
            return prof.url

        return None
