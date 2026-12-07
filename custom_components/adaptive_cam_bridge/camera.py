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

from .const import API_BASE_PATH, DOMAIN, SIGNAL_STREAM_UPDATED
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
        """Return instant-start adaptive HLS URL when prebuffered, else active RTSP/stream URL."""
        engine = self.coordinator.engine
        engine.notify_playback_started()

        if (
            self.coordinator.yandex_enabled
            and engine.fast_hls_ring is not None
            and engine.fast_hls_ring.is_ready
        ):
            port = getattr(self.hass.http, "server_port", 8123)
            scheme = "https" if getattr(self.hass.http, "ssl_certificate", None) else "http"
            return f"{scheme}://127.0.0.1:{port}{API_BASE_PATH}/{self.coordinator.entry_id}/yandex/master.m3u8"

        prof = engine.get_active_profile()
        return prof.url if prof else None

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: Any
    ) -> None:
        """Handle HA 2026.x native WebRTC offer via go2rtc starting on the fastest tier."""
        engine = self.coordinator.engine
        if engine.go2rtc.available:
            engine.notify_playback_started()
            stream_name = f"acb_{self.coordinator.entry_id}_fast"
            answer = await engine.go2rtc.exchange_webrtc_offer(stream_name, offer_sdp)
            if answer:
                try:
                    from homeassistant.components.camera import WebRTCAnswer  # type: ignore

                    send_message(WebRTCAnswer(answer))
                    return
                except Exception:
                    pass

        try:
            await super().async_handle_async_webrtc_offer(offer_sdp, session_id, send_message)
        except NotImplementedError:
            try:
                from homeassistant.components.camera import WebRTCError  # type: ignore

                send_message(WebRTCError("webrtc_unavailable", "WebRTC provider unavailable"))
            except Exception:
                pass
