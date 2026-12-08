"""Camera profiles, Tiandy TC-C36XN 2ENB-28 preset, and multi-protocol stream descriptors."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlparse

from .const import (
    DEFAULT_RTSP_PORT,
    PRESET_TIANDY_TC_C36XN,
    SUPPORTED_PROTOCOLS,
)


@dataclass(slots=True)
class StreamProfile:
    """Represents a single video stream tier for a camera."""

    name: str
    url: str
    tier: str = "custom"  # "fastest", "balanced", "highest", "custom"
    protocol: str = "rtsp"
    width: int = 0
    height: int = 0
    fps: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    audio_sample_rate: int = 0
    bitrate_kbps: int = 0
    startup_latency_ms: float = 9999.0
    has_audio: bool = False
    is_available: bool = True
    onvif_token: str = ""
    snapshot_url: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def is_h264(self) -> bool:
        return self.video_codec.lower() in {"h264", "avc", "avc1", "h.264"}

    @property
    def is_h265(self) -> bool:
        return self.video_codec.lower() in {"hevc", "h265", "h.265", "s+265"}

    @property
    def is_aac(self) -> bool:
        return self.audio_codec.lower() in {"aac", "aac_latm", "mp4a"}

    @property
    def yandex_native_compatible(self) -> bool:
        """Yandex Smart Home requires HLS H.264 + AAC (optional) <= 1080p."""
        if not self.is_h264:
            return False
        if self.height > 1080 or self.width > 1920:
            return False
        if self.has_audio and not self.is_aac:
            return False
        return True

    @property
    def hksv_native_compatible(self) -> bool:
        """HKSV requires H.264 video and AAC/Opus audio (or no audio)."""
        if not self.is_h264:
            return False
        if self.has_audio and self.audio_codec.lower() not in {"aac", "aac_latm", "opus"}:
            return False
        return True

    @property
    def speed_score(self) -> float:
        """Lower is faster to start, decode, and render."""
        # Weight measured handshake latency alongside pixel/codec weight so GOP jitter
        # during probing never causes a heavy 6MP HEVC stream to outrank a light H.264 substream.
        base = min(self.startup_latency_ms, 5000.0) * 0.4
        if self.tier == "highest":
            base += 3000.0
        if self.pixels > 0:
            base += (self.pixels / 1_000_000) * 900.0
        if self.is_h265:
            base += 1500.0
        if self.protocol in {"webrtc", "go2rtc"}:
            base -= 250.0
        return max(1.0, base)

    @property
    def quality_score(self) -> float:
        """Higher means better visual quality."""
        pix = self.pixels if self.pixels > 0 else 640 * 360
        fps_bonus = min(self.fps or 15.0, 60.0) * 1000.0
        bitrate_bonus = min(self.bitrate_kbps or 1000, 12000) * 10.0
        return float(pix) + fps_bonus + bitrate_bonus

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "tier": self.tier,
            "protocol": self.protocol,
            "width": self.width,
            "height": self.height,
            "fps": round(self.fps, 1),
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "bitrate_kbps": self.bitrate_kbps,
            "startup_latency_ms": round(self.startup_latency_ms, 1),
            "has_audio": self.has_audio,
            "is_available": self.is_available,
            "yandex_native_compatible": self.yandex_native_compatible,
            "hksv_native_compatible": self.hksv_native_compatible,
        }


@dataclass(frozen=True)
class CameraHardwareSpec:
    """Hardware capability metadata for known camera models."""

    model_id: str
    display_name: str
    max_width: int
    max_height: int
    max_fps: int
    supported_video_codecs: tuple[str, ...]
    supported_audio_codecs: tuple[str, ...]
    audio_sample_rate: int
    has_onvif: bool
    has_color_maker_light: bool
    has_smart_ir: bool
    default_onvif_port: int = 80
    default_rtsp_port: int = 554


TIANDY_TC_C36XN_SPEC = CameraHardwareSpec(
    model_id=PRESET_TIANDY_TC_C36XN,
    display_name="Tiandy TC-C36XN 2ENB-28 (6MP Color Maker)",
    max_width=3200,
    max_height=1800,
    max_fps=30,
    supported_video_codecs=("S+265", "H.265", "H.264H", "H.264M", "H.264B"),
    supported_audio_codecs=("G.711A", "G.711U"),
    audio_sample_rate=8000,
    has_onvif=True,
    has_color_maker_light=True,
    has_smart_ir=True,
    default_onvif_port=80,
    default_rtsp_port=554,
)


def detect_protocol(url: str) -> str:
    """Detect stream protocol from URL or prefix."""
    stripped = url.strip()
    lower = stripped.lower()
    if lower.startswith("ffmpeg:"):
        return "ffmpeg"
    if lower.startswith("go2rtc:"):
        return "go2rtc"
    parsed = urlparse(stripped)
    scheme = (parsed.scheme or "").lower()
    if scheme in SUPPORTED_PROTOCOLS:
        if scheme in {"http", "https"} and ".m3u8" in lower:
            return "hls"
        return scheme
    return "rtsp"


def inject_credentials(url: str, username: str | None, password: str | None) -> str:
    """Safely inject username/password into an RTSP/HTTP URL if not already present."""
    if not username:
        return url
    lower = url.lower()
    if lower.startswith(("ffmpeg:", "go2rtc:")):
        return url
    parsed = urlparse(url)
    if parsed.username:
        return url
    user_enc = quote(username, safe="")
    pass_enc = quote(password or "", safe="")
    auth = f"{user_enc}:{pass_enc}@" if password else f"{user_enc}@"
    netloc = f"{auth}{parsed.hostname}"
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return parsed._replace(netloc=netloc).geturl()


def redact_url(url: str) -> str:
    """Return URL with credentials masked for logs and diagnostics."""
    lower = url.lower()
    if lower.startswith(("ffmpeg:", "go2rtc:")):
        return url
    parsed = urlparse(url)
    if not parsed.username and not parsed.password:
        return url
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return parsed._replace(netloc=f"***:***@{host}").geturl()


def build_tiandy_candidates(
    host: str,
    port: int = DEFAULT_RTSP_PORT,
    username: str = "admin",
    password: str = "",
) -> dict[str, list[str]]:
    """Build ordered RTSP candidate URLs for Tiandy TC-C36XN 2ENB-28 and Tiandy series.

    Tiandy cameras expose main (/1/1), sub (/1/2), and third (/1/3) streams,
    with some firmware variants using Dahua-compatible or /h264_stream paths.
    """
    auth = ""
    if username:
        user_enc = quote(username, safe="")
        pass_enc = quote(password or "", safe="")
        auth = f"{user_enc}:{pass_enc}@" if password else f"{user_enc}@"

    base = f"rtsp://{auth}{host}:{port}"
    return {
        "main": [
            f"{base}/1/1",
            f"{base}/cam/realmonitor?channel=1&subtype=0",
            f"{base}/h264_stream",
            f"{base}/live/ch0",
        ],
        "sub": [
            f"{base}/1/2",
            f"{base}/cam/realmonitor?channel=1&subtype=1",
            f"{base}/live/ch1",
        ],
        "third": [
            f"{base}/1/3",
            f"{base}/cam/realmonitor?channel=1&subtype=2",
        ],
    }


def build_tiandy_snapshot_candidates(
    host: str,
    http_port: int = 80,
    username: str = "admin",
    password: str = "",
) -> list[str]:
    """Return HTTP snapshot candidate URLs for Tiandy cameras."""
    auth = ""
    if username:
        user_enc = quote(username, safe="")
        pass_enc = quote(password or "", safe="")
        auth = f"{user_enc}:{pass_enc}@" if password else f"{user_enc}@"

    base = f"http://{auth}{host}:{http_port}"
    return [
        f"{base}/onvif/getsnapshot/?channel=1",
        f"{base}/cgi-bin/snapshot.cgi",
        f"{base}/onvif/snapshot",
        f"{base}/snapshot.jpg",
    ]


def parse_extra_streams(
    raw_streams: str | list[str] | None,
    username: str | None = None,
    password: str | None = None,
) -> list[StreamProfile]:
    """Parse newline- or comma-separated extra stream URLs of any protocol."""
    if not raw_streams:
        return []
    if isinstance(raw_streams, str):
        items = [line.strip() for line in raw_streams.replace(",", "\n").splitlines() if line.strip()]
    else:
        items = [str(item).strip() for item in raw_streams if str(item).strip()]

    profiles: list[StreamProfile] = []
    for idx, item in enumerate(items, start=1):
        name = f"extra_{idx}"
        url = item
        if "=" in item and not item.lower().startswith(("http://", "https://", "rtsp://", "rtmp://")):
            left, right = item.split("=", 1)
            if "://" in right or right.startswith(("ffmpeg:", "go2rtc:")):
                name = left.strip() or name
                url = right.strip()
        url = inject_credentials(url, username, password)
        profiles.append(
            StreamProfile(
                name=name,
                url=url,
                tier="custom",
                protocol=detect_protocol(url),
            )
        )
    return profiles
