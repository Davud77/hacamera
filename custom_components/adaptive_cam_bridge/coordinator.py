"""Coordinator managing stream engine, HKSV server, ONVIF events, and HA state."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import os
from typing import Any, Callable

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from .const import (
    CONF_CAMERA_NAME,
    CONF_FFMPEG_PATH,
    CONF_HKSV_MODE,
    CONF_HKSV_PASS_THROUGH,
    CONF_HKSV_PIN,
    CONF_HKSV_PORT,
    CONF_HKSV_POSTROLL_SEC,
    CONF_HKSV_PREBUFFER_SEC,
    CONF_MOTION_ENTITY_ID,
    CONF_YANDEX_ENABLED,
    DEFAULT_HKSV_POSTROLL_SEC,
    DEFAULT_PREBUFFER_SECONDS,
    DOMAIN,
    HKSV_MODE_BOTH,
    HKSV_MODE_BUILTIN,
    SIGNAL_HKSV_STATE_UPDATED,
    SIGNAL_MOTION_UPDATED,
    SIGNAL_STREAM_UPDATED,
)
from .hksv.server import HksvAccessoryServer, HksvConfig
from .stream_engine import AdaptiveStreamEngine

_LOGGER = logging.getLogger(__name__)


class AdaptiveCamCoordinator:
    """Central coordinator for a single camera bridge entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str, config: dict[str, Any]) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.config = dict(config)
        self.camera_name = str(config.get(CONF_CAMERA_NAME) or f"Camera {entry_id[:6]}")

        session = async_get_clientsession(hass)
        self.engine = AdaptiveStreamEngine(entry_id=entry_id, config=self.config, session=session)
        self.hksv_server: HksvAccessoryServer | None = None

        self.motion_detected: bool = False
        self.last_motion_topics: list[str] = []
        self.yandex_enabled: bool = bool(config.get(CONF_YANDEX_ENABLED, True))
        self.hksv_mode: str = str(config.get(CONF_HKSV_MODE) or HKSV_MODE_BOTH)
        self.night_vision: bool = False

        self._unsub_motion: Callable[[], None] | None = None
        self._unsub_timer: Callable[[], None] | None = None
        self._onvif_task: asyncio.Task[None] | None = None
        self._running = False

    async def async_start(self) -> None:
        """Initialize streams, start HKSV server if enabled, and subscribe to motion events."""
        self._running = True
        await self.engine.async_initialize()

        if self.hksv_mode in (HKSV_MODE_BOTH, HKSV_MODE_BUILTIN):
            await self._start_hksv()

        self._setup_motion_listeners()
        self._unsub_timer = async_track_time_interval(
            self.hass,
            self._async_periodic_refresh,
            timedelta(minutes=5),
        )
        self._notify_stream_updated()

    async def async_stop(self) -> None:
        self._running = False
        if self._unsub_motion:
            self._unsub_motion()
            self._unsub_motion = None
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        if self._onvif_task and not self._onvif_task.done():
            self._onvif_task.cancel()
        if self.hksv_server:
            await self.hksv_server.stop()
            self.hksv_server = None
        await self.engine.async_shutdown()

    async def _start_hksv(self) -> None:
        persist_dir = self.hass.config.path(".storage", DOMAIN)
        persist_file = os.path.join(persist_dir, f"hksv_{self.entry_id}.state")
        cfg = HksvConfig(
            camera_name=self.camera_name,
            persist_path=persist_file,
            port=int(self.config.get(CONF_HKSV_PORT) or 0),
            pin_code=str(self.config.get(CONF_HKSV_PIN) or ""),
            prebuffer_sec=float(self.config.get(CONF_HKSV_PREBUFFER_SEC) or DEFAULT_PREBUFFER_SECONDS),
            postroll_sec=float(self.config.get(CONF_HKSV_POSTROLL_SEC) or DEFAULT_HKSV_POSTROLL_SEC),
            pass_through=bool(self.config.get(CONF_HKSV_PASS_THROUGH, False)),
            ffmpeg_path=str(self.config.get(CONF_FFMPEG_PATH) or "ffmpeg"),
        )
        self.hksv_server = HksvAccessoryServer(
            config=cfg,
            get_fast_stream_url=self._get_hksv_fast_url,
            get_record_stream_url=self._get_hksv_record_url,
            get_snapshot_bytes=self.engine.async_get_snapshot,
            get_zeroconf_instance=self._async_get_zeroconf,
        )
        await self.hksv_server.start()
        self._publish_pairing_notification()
        async_dispatcher_send(self.hass, f"{SIGNAL_HKSV_STATE_UPDATED}_{self.entry_id}")

    async def _async_get_zeroconf(self) -> Any:
        from homeassistant.components import zeroconf  # type: ignore

        return await zeroconf.async_get_async_instance(self.hass)

    def _get_hksv_fast_url(self) -> str:
        if self.engine.fast_ts_prebuffer is not None:
            port = getattr(self.hass.http, "server_port", 8123) or 8123
            scheme = "https" if getattr(self.hass.http, "ssl_certificate", None) else "http"
            return f"{scheme}://127.0.0.1:{port}/api/{DOMAIN}/{self.entry_id}/stream.ts"
        prof = self.engine.fastest_profile or self.engine.get_active_profile()
        return prof.url if prof else ""

    def _get_hksv_record_url(self) -> str:
        prof = self.engine.balanced_profile or self.engine.highest_profile or self.engine.fastest_profile
        return prof.url if prof else ""

    def _publish_pairing_notification(self) -> None:
        if not self.hksv_server or self.hksv_server.is_paired:
            return
        pin = self.hksv_server.config.pin_code
        uri = self.hksv_server.xhm_uri
        qr_b64 = self.hksv_server.qr_base64
        qr_img = (
            f"\n\n![HomeKit QR](data:image/png;base64,{qr_b64})"
            if qr_b64
            else ""
        )
        message = (
            f"Камера **{self.camera_name}** готова к добавлению в Apple Home (HKSV).\n\n"
            f"- **Код сопряжения (PIN):** `{pin}`\n"
            f"- **Setup URI:** `{uri}`"
            f"{qr_img}"
        )
        self.hass.async_create_task(
            self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": f"Apple Home HKSV: {self.camera_name}",
                    "message": message,
                    "notification_id": f"{DOMAIN}_hksv_pair_{self.entry_id}",
                },
            )
        )

    def _setup_motion_listeners(self) -> None:
        motion_entity = str(self.config.get(CONF_MOTION_ENTITY_ID) or "").strip()
        if motion_entity:
            @callback
            def _on_motion_entity(event: Event) -> None:
                new_state = event.data.get("new_state")
                if new_state is None:
                    return
                self.set_motion_state(new_state.state == "on", source=motion_entity)

            self._unsub_motion = async_track_state_change_event(
                self.hass, [motion_entity], _on_motion_entity
            )

        if self.engine.onvif_client is not None:
            self._onvif_task = asyncio.create_task(
                self._onvif_event_loop(),
                name=f"acb_onvif_events_{self.entry_id}",
            )

    async def _onvif_event_loop(self) -> None:
        while self._running and self.engine.onvif_client is not None:
            try:
                motion, topics = await self.engine.onvif_client.pull_motion_events()
                if topics:
                    self.last_motion_topics = topics[-5:]
                if motion is not None:
                    self.set_motion_state(motion, source="onvif")
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug("ONVIF event poll error: %s", err)
                await asyncio.sleep(5.0)
            await asyncio.sleep(0.5)

    @callback
    def set_motion_state(self, detected: bool, source: str = "manual") -> None:
        if detected == self.motion_detected:
            return
        self.motion_detected = detected
        _LOGGER.debug("Motion state for %s -> %s (source=%s)", self.camera_name, detected, source)
        if self.hksv_server:
            self.hksv_server.set_motion(detected)
        async_dispatcher_send(self.hass, f"{SIGNAL_MOTION_UPDATED}_{self.entry_id}")

    async def async_set_hksv_enabled(self, enabled: bool) -> None:
        if enabled and self.hksv_server is None:
            await self._start_hksv()
        elif not enabled and self.hksv_server is not None:
            await self.hksv_server.stop()
            self.hksv_server = None
        async_dispatcher_send(self.hass, f"{SIGNAL_HKSV_STATE_UPDATED}_{self.entry_id}")

    async def async_set_night_vision(self, enabled: bool) -> None:
        self.night_vision = enabled
        if self.hksv_server:
            self.hksv_server.set_night_vision(enabled)
        if self.engine.onvif_client and self.engine.profiles:
            token = self.engine.profiles[0].onvif_token or "VideoSourceToken_1"
            await self.engine.onvif_client.set_night_vision_ir(token, enabled)
        self._notify_stream_updated()

    async def async_refresh_streams(self) -> None:
        await self.engine.async_initialize()
        if self.hksv_server:
            await self.hksv_server.update_streams()
        self._notify_stream_updated()

    async def _async_periodic_refresh(self, _now: Any) -> None:
        # Refresh telemetry / verify active profile availability without disrupting playback
        if self.hksv_server and self.hksv_server.is_paired:
            await self.hass.services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": f"{DOMAIN}_hksv_pair_{self.entry_id}"},
            )

    def _notify_stream_updated(self) -> None:
        async_dispatcher_send(self.hass, f"{SIGNAL_STREAM_UPDATED}_{self.entry_id}")

    def get_diagnostics(self) -> dict[str, Any]:
        active = self.engine.get_active_profile()
        return {
            "entry_id": self.entry_id,
            "camera_name": self.camera_name,
            "stream_mode": self.engine.stream_mode,
            "auto_quality": self.engine.auto_quality,
            "active_tier": self.engine.telemetry.active_tier,
            "active_profile": active.to_dict() if active else None,
            "profiles": [p.to_dict() for p in self.engine.profiles],
            "startup_latency_ms": round(self.engine.telemetry.startup_latency_ms, 1),
            "upgrade_count": self.engine.telemetry.upgrade_count,
            "downgrade_count": self.engine.telemetry.downgrade_count,
            "last_switch_reason": self.engine.telemetry.last_switch_reason,
            "go2rtc_active": self.engine.telemetry.go2rtc_active,
            "yandex_enabled": self.yandex_enabled,
            "hksv_mode": self.hksv_mode,
            "hksv_running": bool(self.hksv_server and self.hksv_server.is_running),
            "hksv_paired": bool(self.hksv_server and self.hksv_server.is_paired),
            "hksv_pin": self.hksv_server.config.pin_code if self.hksv_server else None,
            "motion_detected": self.motion_detected,
        }
