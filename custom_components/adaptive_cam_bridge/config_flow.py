"""Config flow and Options flow for Adaptive Cam Bridge."""
from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback
import voluptuous as vol

from .const import (
    CONF_AUTO_QUALITY,
    CONF_CAMERA_NAME,
    CONF_EXTRA_STREAMS,
    CONF_FFMPEG_PATH,
    CONF_FFPROBE_PATH,
    CONF_GO2RTC_URL,
    CONF_HA_STREAM_SOURCE,
    CONF_HKSV_MODE,
    CONF_HKSV_PASS_THROUGH,
    CONF_HKSV_PORT,
    CONF_HKSV_POSTROLL_SEC,
    CONF_HKSV_PREBUFFER_SEC,
    CONF_HOST,
    CONF_MAIN_STREAM_URL,
    CONF_MOTION_ENTITY_ID,
    CONF_ONVIF_PORT,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_PREBUFFER_ENABLED,
    CONF_PREBUFFER_SECONDS,
    CONF_PRESET,
    CONF_STALL_DOWNGRADE_SEC,
    CONF_STREAM_MODE,
    CONF_SUB_STREAM_URL,
    CONF_THIRD_STREAM_URL,
    CONF_UPGRADE_DELAY_SEC,
    CONF_USERNAME,
    CONF_YANDEX_AUDIO_AAC,
    CONF_YANDEX_ENABLED,
    CONF_YANDEX_MAX_HEIGHT,
    CONF_YANDEX_TRANSCODE,
    DEFAULT_GO2RTC_URL,
    DEFAULT_HKSV_POSTROLL_SEC,
    DEFAULT_ONVIF_PORT,
    DEFAULT_PREBUFFER_SECONDS,
    DEFAULT_RTSP_PORT,
    DEFAULT_STALL_DOWNGRADE_SEC,
    DEFAULT_UPGRADE_DELAY_SEC,
    DEFAULT_YANDEX_MAX_HEIGHT,
    DOMAIN,
    HA_SOURCE_DIRECT_RTSP,
    HA_SOURCE_HLS_PREBUFFER,
    HKSV_MODES,
    HKSV_MODE_BOTH,
    PRESET_HA_CAMERA,
    PRESET_MULTI_STREAM_CUSTOM,
    PRESET_ONVIF_AUTO,
    PRESET_TIANDY_TC_C36XN,
    STREAM_MODES,
    STREAM_MODE_AUTO,
)


class AdaptiveCamBridgeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Adaptive Cam Bridge."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_streams()

        schema = vol.Schema(
            {
                vol.Required(CONF_CAMERA_NAME, default="Tiandy TC-C36XN"): str,
                vol.Required(CONF_PRESET, default=PRESET_TIANDY_TC_C36XN): vol.In(
                    {
                        PRESET_TIANDY_TC_C36XN: "Tiandy TC-C36XN 2ENB-28 (6MP + ONVIF + Sub/Main/Third)",
                        PRESET_ONVIF_AUTO: "ONVIF Auto Discovery (Profile S/T)",
                        PRESET_MULTI_STREAM_CUSTOM: "Custom Multi-Protocol Streams (RTSP/RTMP/HLS/WebRTC/go2rtc)",
                        PRESET_HA_CAMERA: "Wrap Existing Home Assistant Camera",
                    }
                ),
                vol.Optional(CONF_HOST, default=""): str,
                vol.Optional(CONF_PORT, default=DEFAULT_RTSP_PORT): vol.Coerce(int),
                vol.Optional(CONF_ONVIF_PORT, default=DEFAULT_ONVIF_PORT): vol.Coerce(int),
                vol.Optional(CONF_USERNAME, default="admin"): str,
                vol.Optional(CONF_PASSWORD, default=""): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_streams(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data.update(user_input)
            has_host = bool(str(self._data.get(CONF_HOST) or "").strip())
            has_any_url = any(
                bool(str(self._data.get(k) or "").strip())
                for k in (CONF_MAIN_STREAM_URL, CONF_SUB_STREAM_URL, CONF_THIRD_STREAM_URL, CONF_EXTRA_STREAMS)
            )
            if not has_host and not has_any_url:
                errors["base"] = "no_stream_source"
            else:
                return await self.async_step_bridges()

        schema = vol.Schema(
            {
                vol.Optional(CONF_MAIN_STREAM_URL, default=""): str,
                vol.Optional(CONF_SUB_STREAM_URL, default=""): str,
                vol.Optional(CONF_THIRD_STREAM_URL, default=""): str,
                vol.Optional(CONF_EXTRA_STREAMS, default=""): str,
                vol.Optional(CONF_MOTION_ENTITY_ID, default=""): str,
                vol.Optional(CONF_GO2RTC_URL, default=DEFAULT_GO2RTC_URL): str,
            }
        )
        return self.async_show_form(step_id="streams", data_schema=schema, errors=errors)

    async def async_step_bridges(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            cleaned = dict(user_input)
            if CONF_YANDEX_MAX_HEIGHT in cleaned:
                cleaned[CONF_YANDEX_MAX_HEIGHT] = int(cleaned[CONF_YANDEX_MAX_HEIGHT])
            self._data.update(cleaned)
            unique_id = (
                f"{self._data.get(CONF_HOST, '')}_{self._data.get(CONF_CAMERA_NAME, '')}"
                .lower()
                .strip("_")
            )
            await self.async_set_unique_id(unique_id or self._data[CONF_CAMERA_NAME])
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=self._data[CONF_CAMERA_NAME],
                data=self._data,
            )

        schema = vol.Schema(
            {
                vol.Required(CONF_STREAM_MODE, default=STREAM_MODE_AUTO): vol.In(STREAM_MODES),
                vol.Required(CONF_AUTO_QUALITY, default=True): bool,
                vol.Required(CONF_PREBUFFER_ENABLED, default=True): bool,
                vol.Optional(CONF_PREBUFFER_SECONDS, default=DEFAULT_PREBUFFER_SECONDS): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=15)
                ),
                vol.Required(CONF_YANDEX_ENABLED, default=True): bool,
                vol.Required(CONF_YANDEX_TRANSCODE, default=True): bool,
                vol.Optional(
                    CONF_YANDEX_MAX_HEIGHT, default=str(DEFAULT_YANDEX_MAX_HEIGHT)
                ): vol.In({"720": "720p (HD)", "1080": "1080p (Full HD)"}),
                vol.Required(CONF_HKSV_MODE, default=HKSV_MODE_BOTH): vol.In(HKSV_MODES),
                vol.Optional(CONF_HKSV_PORT, default=0): vol.Coerce(int),
                vol.Optional(CONF_HKSV_PASS_THROUGH, default=False): bool,
            }
        )
        return self.async_show_form(step_id="bridges", data_schema=schema)

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> AdaptiveCamBridgeOptionsFlow:
        return AdaptiveCamBridgeOptionsFlow()


class AdaptiveCamBridgeOptionsFlow(config_entries.OptionsFlow):
    """Allow live modification of streams, quality behavior, Yandex, and HKSV settings.

    Uses the Home Assistant Core 2025+/2026.12+ self.config_entry property without
    accepting config_entry in __init__.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            cleaned = dict(user_input)
            if CONF_YANDEX_MAX_HEIGHT in cleaned:
                cleaned[CONF_YANDEX_MAX_HEIGHT] = int(cleaned[CONF_YANDEX_MAX_HEIGHT])
            return self.async_create_entry(title="", data=cleaned)

        cur = {**self.config_entry.data, **self.config_entry.options}
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_STREAM_MODE, default=cur.get(CONF_STREAM_MODE, STREAM_MODE_AUTO)
                ): vol.In(STREAM_MODES),
                vol.Required(
                    CONF_AUTO_QUALITY, default=cur.get(CONF_AUTO_QUALITY, True)
                ): bool,
                vol.Optional(
                    CONF_UPGRADE_DELAY_SEC,
                    default=cur.get(CONF_UPGRADE_DELAY_SEC, DEFAULT_UPGRADE_DELAY_SEC),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=15.0)),
                vol.Optional(
                    CONF_STALL_DOWNGRADE_SEC,
                    default=cur.get(CONF_STALL_DOWNGRADE_SEC, DEFAULT_STALL_DOWNGRADE_SEC),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=15.0)),
                vol.Required(
                    CONF_PREBUFFER_ENABLED, default=cur.get(CONF_PREBUFFER_ENABLED, True)
                ): bool,
                vol.Optional(
                    CONF_PREBUFFER_SECONDS,
                    default=cur.get(CONF_PREBUFFER_SECONDS, DEFAULT_PREBUFFER_SECONDS),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=15)),
                vol.Optional(
                    CONF_MAIN_STREAM_URL, default=cur.get(CONF_MAIN_STREAM_URL, "")
                ): str,
                vol.Optional(
                    CONF_SUB_STREAM_URL, default=cur.get(CONF_SUB_STREAM_URL, "")
                ): str,
                vol.Optional(
                    CONF_THIRD_STREAM_URL, default=cur.get(CONF_THIRD_STREAM_URL, "")
                ): str,
                vol.Optional(
                    CONF_EXTRA_STREAMS, default=cur.get(CONF_EXTRA_STREAMS, "")
                ): str,
                vol.Optional(
                    CONF_MOTION_ENTITY_ID, default=cur.get(CONF_MOTION_ENTITY_ID, "")
                ): str,
                vol.Optional(
                    CONF_GO2RTC_URL, default=cur.get(CONF_GO2RTC_URL, DEFAULT_GO2RTC_URL)
                ): str,
                vol.Required(
                    CONF_YANDEX_ENABLED, default=cur.get(CONF_YANDEX_ENABLED, True)
                ): bool,
                vol.Required(
                    CONF_YANDEX_TRANSCODE, default=cur.get(CONF_YANDEX_TRANSCODE, True)
                ): bool,
                vol.Required(
                    CONF_YANDEX_AUDIO_AAC, default=cur.get(CONF_YANDEX_AUDIO_AAC, True)
                ): bool,
                vol.Optional(
                    CONF_YANDEX_MAX_HEIGHT,
                    default=str(cur.get(CONF_YANDEX_MAX_HEIGHT, DEFAULT_YANDEX_MAX_HEIGHT)),
                ): vol.In({"720": "720p (HD)", "1080": "1080p (Full HD)"}),
                vol.Required(
                    CONF_HA_STREAM_SOURCE,
                    default=cur.get(CONF_HA_STREAM_SOURCE, HA_SOURCE_HLS_PREBUFFER),
                ): vol.In(
                    {
                        HA_SOURCE_HLS_PREBUFFER: "Prebuffered H.264+AAC HLS (Best for Yandex)",
                        HA_SOURCE_DIRECT_RTSP: "Direct RTSP (Native HA go2rtc WebRTC)",
                    }
                ),
                vol.Required(
                    CONF_HKSV_MODE, default=cur.get(CONF_HKSV_MODE, HKSV_MODE_BOTH)
                ): vol.In(HKSV_MODES),
                vol.Optional(
                    CONF_HKSV_PREBUFFER_SEC,
                    default=cur.get(CONF_HKSV_PREBUFFER_SEC, DEFAULT_PREBUFFER_SECONDS),
                ): vol.All(vol.Coerce(int), vol.Range(min=2, max=8)),
                vol.Optional(
                    CONF_HKSV_POSTROLL_SEC,
                    default=cur.get(CONF_HKSV_POSTROLL_SEC, DEFAULT_HKSV_POSTROLL_SEC),
                ): vol.All(vol.Coerce(int), vol.Range(min=3, max=60)),
                vol.Required(
                    CONF_HKSV_PASS_THROUGH, default=cur.get(CONF_HKSV_PASS_THROUGH, False)
                ): bool,
                vol.Optional(
                    CONF_FFMPEG_PATH, default=cur.get(CONF_FFMPEG_PATH, "ffmpeg")
                ): str,
                vol.Optional(
                    CONF_FFPROBE_PATH, default=cur.get(CONF_FFPROBE_PATH, "ffprobe")
                ): str,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
