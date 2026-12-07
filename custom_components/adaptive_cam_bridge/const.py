"""Constants for Adaptive Cam Bridge."""
from __future__ import annotations

DOMAIN = "adaptive_cam_bridge"
PLATFORMS = ["camera", "binary_sensor", "select", "switch", "sensor"]

# Camera presets
PRESET_TIANDY_TC_C36XN = "tiandy_tc_c36xn"
PRESET_ONVIF_AUTO = "onvif_auto"
PRESET_MULTI_STREAM_CUSTOM = "multi_stream_custom"
PRESET_HA_CAMERA = "ha_camera"

# Config keys
CONF_CAMERA_NAME = "camera_name"
CONF_PRESET = "preset"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_ONVIF_PORT = "onvif_port"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_MAIN_STREAM_URL = "main_stream_url"
CONF_SUB_STREAM_URL = "sub_stream_url"
CONF_THIRD_STREAM_URL = "third_stream_url"
CONF_EXTRA_STREAMS = "extra_streams"
CONF_SOURCE_ENTITY_ID = "source_entity_id"
CONF_MOTION_ENTITY_ID = "motion_entity_id"
CONF_GO2RTC_URL = "go2rtc_url"
CONF_FFMPEG_PATH = "ffmpeg_path"
CONF_FFPROBE_PATH = "ffprobe_path"

# Stream quality & switching behavior
CONF_STREAM_MODE = "stream_mode"
CONF_AUTO_QUALITY = "auto_quality"
CONF_UPGRADE_DELAY_SEC = "upgrade_delay_sec"
CONF_STALL_DOWNGRADE_SEC = "stall_downgrade_sec"
CONF_PREBUFFER_ENABLED = "prebuffer_enabled"
CONF_PREBUFFER_SECONDS = "prebuffer_seconds"

# Yandex Smart Home options
CONF_YANDEX_ENABLED = "yandex_enabled"
CONF_YANDEX_TRANSCODE = "yandex_transcode"
CONF_YANDEX_MAX_HEIGHT = "yandex_max_height"
CONF_YANDEX_AUDIO_AAC = "yandex_audio_aac"
CONF_HA_STREAM_SOURCE = "ha_stream_source"

HA_SOURCE_HLS_PREBUFFER = "hls_prebuffer"
HA_SOURCE_DIRECT_RTSP = "direct_rtsp"
HA_STREAM_SOURCES = [HA_SOURCE_HLS_PREBUFFER, HA_SOURCE_DIRECT_RTSP]

# Apple Home / HKSV options
CONF_HKSV_MODE = "hksv_mode"
CONF_HKSV_PORT = "hksv_port"
CONF_HKSV_PIN = "hksv_pin"
CONF_HKSV_PREBUFFER_SEC = "hksv_prebuffer_sec"
CONF_HKSV_POSTROLL_SEC = "hksv_postroll_sec"
CONF_HKSV_PASS_THROUGH = "hksv_pass_through"
CONF_HKSV_MOTION_FALLBACK = "hksv_motion_fallback"

# Stream modes
STREAM_MODE_AUTO = "auto"
STREAM_MODE_FASTEST = "fastest"
STREAM_MODE_BALANCED = "balanced"
STREAM_MODE_HIGHEST = "highest"
STREAM_MODE_CUSTOM = "custom"

STREAM_MODES = [
    STREAM_MODE_AUTO,
    STREAM_MODE_FASTEST,
    STREAM_MODE_BALANCED,
    STREAM_MODE_HIGHEST,
    STREAM_MODE_CUSTOM,
]

# HKSV modes
HKSV_MODE_BOTH = "both"
HKSV_MODE_BUILTIN = "builtin_hksv"
HKSV_MODE_NATIVE_HA = "native_ha_homekit"
HKSV_MODE_DISABLED = "disabled"

HKSV_MODES = [
    HKSV_MODE_BOTH,
    HKSV_MODE_BUILTIN,
    HKSV_MODE_NATIVE_HA,
    HKSV_MODE_DISABLED,
]

# Defaults
DEFAULT_RTSP_PORT = 554
DEFAULT_ONVIF_PORT = 80
DEFAULT_GO2RTC_URL = "http://127.0.0.1:1984"
DEFAULT_PREBUFFER_SECONDS = 4
DEFAULT_UPGRADE_DELAY_SEC = 2.0
DEFAULT_STALL_DOWNGRADE_SEC = 2.5
DEFAULT_YANDEX_MAX_HEIGHT = 1080
DEFAULT_HKSV_POSTROLL_SEC = 10

# Protocols supported
SUPPORTED_PROTOCOLS = (
    "rtsp",
    "rtsps",
    "rtmp",
    "rtmps",
    "http",
    "https",
    "webrtc",
    "go2rtc",
    "ffmpeg",
    "onvif",
    "srt",
    "udp",
    "tcp",
)

# HTTP endpoints
API_BASE_PATH = f"/api/{DOMAIN}"
FRONTEND_BASE_PATH = f"/{DOMAIN}"

# Events & Signals
SIGNAL_STREAM_UPDATED = f"{DOMAIN}_stream_updated"
SIGNAL_MOTION_UPDATED = f"{DOMAIN}_motion_updated"
SIGNAL_HKSV_STATE_UPDATED = f"{DOMAIN}_hksv_state_updated"
