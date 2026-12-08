"""Multi-stream prober, go2rtc bridge, and instant-start adaptive quality engine."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import time
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp

from .camera_profiles import (
    StreamProfile,
    build_tiandy_candidates,
    build_tiandy_snapshot_candidates,
    detect_protocol,
    inject_credentials,
    parse_extra_streams,
    redact_url,
)
from .const import (
    CONF_AUTO_QUALITY,
    CONF_EXTRA_STREAMS,
    CONF_FFMPEG_PATH,
    CONF_FFPROBE_PATH,
    CONF_GO2RTC_URL,
    CONF_HOST,
    CONF_MAIN_STREAM_URL,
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
    CONF_YANDEX_MAX_HEIGHT,
    CONF_YANDEX_TRANSCODE,
    DEFAULT_GO2RTC_URL,
    DEFAULT_ONVIF_PORT,
    DEFAULT_PREBUFFER_SECONDS,
    DEFAULT_RTSP_PORT,
    DEFAULT_STALL_DOWNGRADE_SEC,
    DEFAULT_UPGRADE_DELAY_SEC,
    DEFAULT_YANDEX_MAX_HEIGHT,
    PRESET_ONVIF_AUTO,
    PRESET_TIANDY_TC_C36XN,
    STREAM_MODE_AUTO,
    STREAM_MODE_BALANCED,
    STREAM_MODE_CUSTOM,
    STREAM_MODE_FASTEST,
    STREAM_MODE_HIGHEST,
)
from .onvif_client import AsyncOnvifClient
from .prebuffer import AdaptiveHlsSession, HlsSegmentRing, TsGopPrebuffer

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class QualityTelemetry:
    """Real-time adaptive streaming telemetry."""

    active_tier: str = "fastest"
    active_profile_name: str = ""
    startup_latency_ms: float = 0.0
    upgrade_count: int = 0
    downgrade_count: int = 0
    go2rtc_active: bool = False
    last_switch_reason: str = "initial"


class StreamProber:
    """Probes video/audio codecs, resolution, FPS, and handshake latency via ffprobe."""

    def __init__(self, ffprobe_path: str = "ffprobe") -> None:
        self.ffprobe_path = ffprobe_path

    async def probe(self, profile: StreamProfile, timeout_sec: float = 5.0) -> StreamProfile:
        cmd = [
            self.ffprobe_path,
            "-v",
            "quiet",
            "-probesize",
            "500000",
            "-analyzeduration",
            "1500000",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
        ]
        if profile.url.lower().startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.append(profile.url)

        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            if proc.returncode != 0 or not stdout:
                profile.is_available = False
                return profile

            data = json.loads(stdout.decode("utf-8", errors="replace"))
            streams = data.get("streams", [])
            fmt = data.get("format", {})
            profile.is_available = False
            profile.has_audio = False
            profile.audio_codec = ""
            profile.startup_latency_ms = elapsed_ms

            for st in streams:
                codec_type = st.get("codec_type")
                if codec_type == "video":
                    profile.is_available = True
                    profile.video_codec = str(st.get("codec_name") or profile.video_codec)
                    profile.width = int(st.get("width") or profile.width or 0)
                    profile.height = int(st.get("height") or profile.height or 0)
                    r_fps = str(st.get("avg_frame_rate") or st.get("r_frame_rate") or "0/1")
                    if "/" in r_fps:
                        num, den = r_fps.split("/", 1)
                        if float(den or 1) > 0:
                            profile.fps = float(num) / float(den)
                    if st.get("bit_rate"):
                        profile.bitrate_kbps = int(int(st["bit_rate"]) / 1000)
                elif codec_type == "audio":
                    profile.has_audio = True
                    profile.audio_codec = str(st.get("codec_name") or profile.audio_codec)
                    if st.get("sample_rate"):
                        profile.audio_sample_rate = int(st["sample_rate"])

            if not profile.bitrate_kbps and fmt.get("bit_rate"):
                profile.bitrate_kbps = int(int(fmt["bit_rate"]) / 1000)
            return profile
        except Exception as err:
            _LOGGER.debug("ffprobe failed for %s: %s", redact_url(profile.url), err)
            profile.is_available = False
            return profile


class Go2RtcBridge:
    """Optional go2rtc client for sub-200ms WebRTC & single-connection stream multiplexing."""

    def __init__(self, base_url: str, session: aiohttp.ClientSession | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._session = session
        self.available = False

    async def check_available(self) -> bool:
        if not self.base_url or not self._session:
            self.available = False
            return False
        try:
            async with self._session.get(
                f"{self.base_url}/api",
                timeout=aiohttp.ClientTimeout(total=1.5),
            ) as resp:
                self.available = resp.status == 200
        except Exception:
            self.available = False
        return self.available

    async def register_stream(self, name: str, sources: list[str]) -> bool:
        if not self.available or not self._session or not sources:
            return False
        try:
            params = [("name", name)] + [("src", s) for s in sources]
            async with self._session.put(
                f"{self.base_url}/api/streams",
                params=params,
                timeout=aiohttp.ClientTimeout(total=3.0),
            ) as resp:
                return resp.status in (200, 201, 204)
        except Exception as err:
            _LOGGER.debug("go2rtc register_stream error: %s", err)
            return False

    async def exchange_webrtc_offer(self, stream_name: str, offer_sdp: str) -> str | None:
        if not self.available or not self._session:
            return None
        try:
            url = f"{self.base_url}/api/webrtc?src={quote(stream_name, safe='')}"
            async with self._session.post(
                url,
                data=offer_sdp,
                headers={"Content-Type": "application/sdp"},
                timeout=aiohttp.ClientTimeout(total=4.0),
            ) as resp:
                if resp.status in (200, 201):
                    return await resp.text()
        except Exception as err:
            _LOGGER.debug("go2rtc WebRTC offer error: %s", err)
        return None


class AdaptiveStreamEngine:
    """Orchestrates multi-protocol stream discovery, prebuffering, and adaptive switching."""

    def __init__(
        self,
        entry_id: str,
        config: dict[str, Any],
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.config = dict(config)
        self.session = session

        self.ffmpeg_path = str(config.get(CONF_FFMPEG_PATH) or "ffmpeg")
        self.ffprobe_path = str(config.get(CONF_FFPROBE_PATH) or "ffprobe")
        self.prober = StreamProber(self.ffprobe_path)
        self.go2rtc = Go2RtcBridge(str(config.get(CONF_GO2RTC_URL) or DEFAULT_GO2RTC_URL), session)

        self.profiles: list[StreamProfile] = []
        self.fastest_profile: StreamProfile | None = None
        self.balanced_profile: StreamProfile | None = None
        self.highest_profile: StreamProfile | None = None
        self.selected_custom_profile: str = ""

        self.stream_mode: str = str(config.get(CONF_STREAM_MODE) or STREAM_MODE_AUTO)
        self.auto_quality: bool = bool(config.get(CONF_AUTO_QUALITY, True))
        self.telemetry = QualityTelemetry()

        self.fast_ts_prebuffer: TsGopPrebuffer | None = None
        self.fast_hls_ring: HlsSegmentRing | None = None
        self.high_hls_ring: HlsSegmentRing | None = None
        self.extra_hls_rings: dict[str, HlsSegmentRing] = {}
        self.adaptive_hls_session = AdaptiveHlsSession(window_size=6)
        self.fast_display_size: tuple[int, int] = (1024, 576)
        self.snapshot_urls: list[str] = []
        self.onvif_client: AsyncOnvifClient | None = None
        self._last_snapshot: bytes | None = None
        self._last_snapshot_ts: float = 0.0
        self._upgrade_task: asyncio.Task[None] | None = None
        self._high_hls_last_used: float = 0.0
        self._high_hls_idle_task: asyncio.Task[None] | None = None
        self._extra_hls_last_used: dict[str, float] = {}
        self._extra_hls_idle_tasks: dict[str, asyncio.Task[None]] = {}
        self._audio_diag_task: asyncio.Task[None] | None = None

    async def async_initialize(self) -> None:
        """Discover streams, probe codecs/latencies, rank tiers, and start prebuffers."""
        await self.go2rtc.check_available()
        self.telemetry.go2rtc_active = self.go2rtc.available

        candidates = await self._collect_candidate_profiles()
        probed = await asyncio.gather(*(self.prober.probe(p) for p in candidates))
        available = [p for p in probed if p.is_available]

        # If ffprobe is not present or camera is temporarily offline, retain explicit URLs
        if not available:
            for p in candidates:
                if p.url:
                    p.is_available = True
                    available.append(p)

        self.profiles = self._assign_tiers(available)
        self._select_initial_tier()
        for prof in self.profiles:
            _LOGGER.info(
                "Engine %s profile[%s]: %s %dx%d@%.1ffps v=%s a=%s(%s)",
                self.entry_id,
                prof.tier,
                prof.name,
                prof.width,
                prof.height,
                prof.fps,
                prof.video_codec or "?",
                prof.audio_codec or "none",
                "audio" if prof.has_audio else "no-audio",
            )

        if self.go2rtc.available:
            await self._sync_go2rtc_streams()

        if self.config.get(CONF_PREBUFFER_ENABLED, True):
            await self._start_hls_prebuffers()
            if self.highest_profile and self.highest_profile.has_audio:
                self._audio_diag_task = asyncio.create_task(
                    self._run_audio_diagnostic(self.highest_profile.url),
                    name=f"acb_audio_diag_{self.entry_id}",
                )

    async def async_shutdown(self) -> None:
        if self._upgrade_task and not self._upgrade_task.done():
            self._upgrade_task.cancel()
        if self._audio_diag_task and not self._audio_diag_task.done():
            self._audio_diag_task.cancel()
        if self._high_hls_idle_task and not self._high_hls_idle_task.done():
            self._high_hls_idle_task.cancel()
        for task in self._extra_hls_idle_tasks.values():
            if not task.done():
                task.cancel()
        if self.fast_ts_prebuffer:
            await self.fast_ts_prebuffer.stop()
        if self.fast_hls_ring:
            await self.fast_hls_ring.stop()
        if self.high_hls_ring:
            await self.high_hls_ring.stop()
        for ring in self.extra_hls_rings.values():
            await ring.stop()
        if self.onvif_client:
            await self.onvif_client.close()

    async def _collect_candidate_profiles(self) -> list[StreamProfile]:
        preset = self.config.get(CONF_PRESET, PRESET_TIANDY_TC_C36XN)
        host = str(self.config.get(CONF_HOST) or "").strip()
        port = int(self.config.get(CONF_PORT) or DEFAULT_RTSP_PORT)
        onvif_port = int(self.config.get(CONF_ONVIF_PORT) or DEFAULT_ONVIF_PORT)
        username = str(self.config.get(CONF_USERNAME) or "")
        password = str(self.config.get(CONF_PASSWORD) or "")

        profiles: list[StreamProfile] = []
        seen_urls: set[str] = set()

        def add_profile(prof: StreamProfile) -> None:
            if prof.url and prof.url not in seen_urls:
                seen_urls.add(prof.url)
                profiles.append(prof)

        # 1. Explicit user-supplied URLs take top priority
        for key, name, tier in (
            (CONF_SUB_STREAM_URL, "sub_stream", "fastest"),
            (CONF_THIRD_STREAM_URL, "third_stream", "fastest"),
            (CONF_MAIN_STREAM_URL, "main_stream", "highest"),
        ):
            raw = str(self.config.get(key) or "").strip()
            if raw:
                url = inject_credentials(raw, username, password)
                add_profile(StreamProfile(name=name, url=url, tier=tier, protocol=detect_protocol(url)))

        # 2. Extra multi-protocol streams
        for extra in parse_extra_streams(self.config.get(CONF_EXTRA_STREAMS), username, password):
            add_profile(extra)

        # 3. ONVIF Profile S/T auto-discovery
        if host and preset in (PRESET_TIANDY_TC_C36XN, PRESET_ONVIF_AUTO):
            self.onvif_client = AsyncOnvifClient(
                host=host,
                port=onvif_port,
                username=username,
                password=password,
                session=self.session,
            )
            onvif_res = await self.onvif_client.discover_streams()
            for p in onvif_res.profiles:
                add_profile(p)
            if onvif_res.snapshot_url:
                self.snapshot_urls.append(onvif_res.snapshot_url)

        # 4. Tiandy TC-C36XN 2ENB-28 smart fallback paths if ONVIF didn't yield everything
        if host and preset == PRESET_TIANDY_TC_C36XN:
            cand = build_tiandy_candidates(host, port, username, password)
            if not profiles:
                for tier_key, urls in cand.items():
                    is_sub = tier_key in ("sub", "third")
                    for idx, url in enumerate(urls):
                        add_profile(
                            StreamProfile(
                                name=f"tiandy_{tier_key}_{idx + 1}",
                                url=url,
                                tier="fastest" if is_sub else "highest",
                                protocol="rtsp",
                                width=704 if is_sub else 3200,
                                height=576 if is_sub else 1800,
                                fps=10.0 if is_sub else 25.0,
                                video_codec="h264" if is_sub else "hevc",
                                audio_codec="" if is_sub else "pcm_alaw",
                                has_audio=not is_sub,
                            )
                        )
            self.snapshot_urls.extend(build_tiandy_snapshot_candidates(host, onvif_port, username, password))

        return profiles

    def _assign_tiers(self, available: list[StreamProfile]) -> list[StreamProfile]:
        """Rank available streams into fastest, balanced, and highest quality tiers."""
        if not available:
            self.fastest_profile = self.balanced_profile = self.highest_profile = None
            return []

        by_speed = sorted(available, key=lambda p: p.speed_score)
        by_quality = sorted(available, key=lambda p: p.quality_score, reverse=True)

        self.fastest_profile = by_speed[0]
        self.highest_profile = by_quality[0]

        # Balanced: prefer <=1080p H.264 stream if multiple exist, otherwise middle ranked
        h264_1080 = [p for p in by_quality if p.is_h264 and (p.height == 0 or p.height <= 1080)]
        if h264_1080:
            self.balanced_profile = h264_1080[0]
        elif len(by_quality) >= 3:
            self.balanced_profile = by_quality[1]
        else:
            self.balanced_profile = self.highest_profile

        self.fastest_profile.tier = "fastest"
        if self.highest_profile is not self.fastest_profile:
            self.highest_profile.tier = "highest"
        if self.balanced_profile not in (self.fastest_profile, self.highest_profile):
            self.balanced_profile.tier = "balanced"

        return available

    def _select_initial_tier(self) -> None:
        if self.stream_mode == STREAM_MODE_HIGHEST and self.highest_profile:
            self.telemetry.active_tier = "highest"
            self.telemetry.active_profile_name = self.highest_profile.name
        elif self.stream_mode == STREAM_MODE_BALANCED and self.balanced_profile:
            self.telemetry.active_tier = "balanced"
            self.telemetry.active_profile_name = self.balanced_profile.name
        elif self.stream_mode == STREAM_MODE_CUSTOM and self.selected_custom_profile:
            self.telemetry.active_tier = "custom"
            self.telemetry.active_profile_name = self.selected_custom_profile
        elif self.fastest_profile:
            self.telemetry.active_tier = "fastest"
            self.telemetry.active_profile_name = self.fastest_profile.name
            self.telemetry.startup_latency_ms = self.fastest_profile.startup_latency_ms

    def get_active_profile(self) -> StreamProfile | None:
        if self.stream_mode == STREAM_MODE_CUSTOM and self.selected_custom_profile:
            for p in self.profiles:
                if p.name == self.selected_custom_profile:
                    return p
        tier = self.telemetry.active_tier
        if tier == "highest" and self.highest_profile:
            return self.highest_profile
        if tier == "balanced" and self.balanced_profile:
            return self.balanced_profile
        if self.fastest_profile:
            return self.fastest_profile
        return self.profiles[0] if self.profiles else None

    def get_profile_by_tier(self, tier: str) -> StreamProfile | None:
        if tier == "highest":
            return self.highest_profile or self.balanced_profile or self.fastest_profile
        if tier == "balanced":
            return self.balanced_profile or self.highest_profile or self.fastest_profile
        return self.fastest_profile or self.balanced_profile or self.highest_profile

    def set_stream_mode(self, mode: str, reason: str = "user_setting") -> None:
        self.stream_mode = mode
        if mode == STREAM_MODE_FASTEST:
            self.telemetry.active_tier = "fastest"
        elif mode == STREAM_MODE_BALANCED:
            self.telemetry.active_tier = "balanced"
        elif mode == STREAM_MODE_HIGHEST:
            self.telemetry.active_tier = "highest"
        elif mode == STREAM_MODE_AUTO:
            self.telemetry.active_tier = "fastest"
        elif mode == STREAM_MODE_CUSTOM:
            self.telemetry.active_tier = "custom"

        prof = self.get_active_profile()
        if prof:
            self.telemetry.active_profile_name = prof.name
        self.telemetry.last_switch_reason = reason

    def set_custom_profile(self, profile_name: str) -> None:
        self.selected_custom_profile = profile_name
        self.set_stream_mode(STREAM_MODE_CUSTOM, reason=f"selected_{profile_name}")

    def notify_playback_started(self) -> None:
        """Start instant-fast, then automatically upgrade quality if auto_quality is on."""
        if not self.auto_quality or self.stream_mode != STREAM_MODE_AUTO:
            return
        self.telemetry.active_tier = "fastest"
        if self.fastest_profile:
            self.telemetry.active_profile_name = self.fastest_profile.name
        self.telemetry.last_switch_reason = "instant_fast_start"

        if self._upgrade_task and not self._upgrade_task.done():
            self._upgrade_task.cancel()
        self._upgrade_task = asyncio.create_task(self._auto_upgrade_coro(), name=f"acb_upgrade_{self.entry_id}")

    def report_playback_stall(self, stall_seconds: float) -> None:
        """Downgrade stream tier if player stalls beyond threshold."""
        if not self.auto_quality:
            return
        threshold = float(self.config.get(CONF_STALL_DOWNGRADE_SEC, DEFAULT_STALL_DOWNGRADE_SEC))
        if stall_seconds < threshold:
            return
        if self.telemetry.active_tier == "highest":
            if self.balanced_profile and self.balanced_profile is not self.fastest_profile:
                self.telemetry.active_tier = "balanced"
            else:
                self.telemetry.active_tier = "fastest"
        elif self.telemetry.active_tier == "balanced":
            self.telemetry.active_tier = "fastest"
        else:
            return
        self.telemetry.downgrade_count += 1
        prof = self.get_active_profile()
        if prof:
            self.telemetry.active_profile_name = prof.name
        self.telemetry.last_switch_reason = f"stall_{stall_seconds:.1f}s"

    async def _auto_upgrade_coro(self) -> None:
        delay = float(self.config.get(CONF_UPGRADE_DELAY_SEC, DEFAULT_UPGRADE_DELAY_SEC))
        await asyncio.sleep(delay)
        if self.stream_mode != STREAM_MODE_AUTO or not self.auto_quality:
            return
        target = self.balanced_profile or self.highest_profile
        if target and target is not self.fastest_profile:
            self.telemetry.active_tier = "balanced" if target is self.balanced_profile else "highest"
            self.telemetry.active_profile_name = target.name
            self.telemetry.upgrade_count += 1
            self.telemetry.last_switch_reason = "auto_upgrade_step1"

        if self.highest_profile and self.highest_profile is not target:
            await asyncio.sleep(delay)
            if self.stream_mode == STREAM_MODE_AUTO and self.auto_quality:
                self.telemetry.active_tier = "highest"
                self.telemetry.active_profile_name = self.highest_profile.name
                self.telemetry.upgrade_count += 1
                self.telemetry.last_switch_reason = "auto_upgrade_highest"

    async def _sync_go2rtc_streams(self) -> None:
        base_name = f"acb_{self.entry_id}"
        for tier_name, prof in (
            ("fast", self.fastest_profile),
            ("balanced", self.balanced_profile),
            ("high", self.highest_profile),
        ):
            if not prof:
                continue
            sources = [prof.url]
            if not prof.is_h264:
                sources.append(f"ffmpeg:{prof.url}#video=h264#audio=opus")
            elif prof.has_audio and prof.audio_codec.lower() not in {"opus", "aac"}:
                sources.append(f"ffmpeg:{prof.url}#audio=opus")
            await self.go2rtc.register_stream(f"{base_name}_{tier_name}", sources)

        # Register adaptive fallback chain in go2rtc (fastest first, then high)
        chain: list[str] = []
        if self.fastest_profile:
            chain.append(self.fastest_profile.url)
        if self.highest_profile and self.highest_profile is not self.fastest_profile:
            chain.append(self.highest_profile.url)
        if chain:
            await self.go2rtc.register_stream(f"{base_name}_adaptive", chain)

    async def _start_hls_prebuffers(self) -> None:
        window = int(self.config.get(CONF_PREBUFFER_SECONDS, DEFAULT_PREBUFFER_SECONDS)) + 1
        yandex_transcode = bool(self.config.get(CONF_YANDEX_TRANSCODE, True))
        yandex_aac = bool(self.config.get(CONF_YANDEX_AUDIO_AAC, True))
        max_h = int(self.config.get(CONF_YANDEX_MAX_HEIGHT, DEFAULT_YANDEX_MAX_HEIGHT))

        high = self.highest_profile or self.balanced_profile
        any_audio = bool(
            (self.fastest_profile and self.fastest_profile.has_audio)
            or (high and high.has_audio)
        )

        if self.fastest_profile:
            fw = self.fastest_profile.width
            fh = self.fastest_profile.height
            high_wide = bool(high and high.width > 0 and high.height > 0 and (high.width / high.height) >= 1.6)
            fast_anamorphic = fw > 0 and fh > 0 and (fw / fh) < 1.45
            fast_target_w: int | None = None
            fast_max_h = min(max_h, 720)
            if fast_anamorphic and (high_wide or (fw == 704 and fh == 576)):
                # Stretch PAL/NTSC D1 4:3/5:4 substreams (e.g. 704x576) to exact 16:9 square pixels
                fast_target_w = 1024
                fast_max_h = 576
                self.fast_display_size = (1024, 576)
            elif fw > 0 and fh > 0:
                self.fast_display_size = (fw, fh)

            need_h264 = yandex_transcode and (
                not self.fastest_profile.is_h264
                or self.fastest_profile.height > max_h
                or not self.fastest_profile.has_audio
                or fast_target_w is not None
                or (0 < self.fastest_profile.fps < 15)
            )
            need_aac = yandex_aac and self.fastest_profile.has_audio and not self.fastest_profile.is_aac
            # Single-connection RAM-only MPEG-TS GOP prebuffer feeds both /stream.ts and fast_hls_ring
            self.fast_hls_ring = HlsSegmentRing(
                name=f"{self.entry_id}_fast",
                source_url=self.fastest_profile.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=need_h264,
                transcode_aac=need_aac,
                max_height=fast_max_h,
                target_bitrate="900k",
                segment_time=1,
                window_size=window,
                has_audio=self.fastest_profile.has_audio,
                inject_silent_audio=yandex_aac and not self.fastest_profile.has_audio,
                target_width=fast_target_w,
            )
            self.fast_ts_prebuffer = TsGopPrebuffer(
                name=f"{self.entry_id}_fast",
                source_url=self.fastest_profile.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=need_h264,
                transcode_aac=need_aac,
                max_height=fast_max_h,
                target_bitrate="900k",
                has_audio=self.fastest_profile.has_audio,
                inject_silent_audio=yandex_aac and not self.fastest_profile.has_audio,
                hls_ring=self.fast_hls_ring,
                segment_time=1.0,
                target_width=fast_target_w,
            )
            await self.fast_ts_prebuffer.start()

        if high and high is not self.fastest_profile:
            need_h264 = yandex_transcode and (not high.is_h264 or high.height > max_h)
            need_aac = yandex_aac and high.has_audio and not high.is_aac
            # Configured lazily: started only when high-tier ABR HLS is actively requested
            # so the camera RTSP server is not overloaded by idle transcode connections.
            self.high_hls_ring = HlsSegmentRing(
                name=f"{self.entry_id}_high",
                source_url=high.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=need_h264,
                transcode_aac=need_aac,
                max_height=max_h,
                target_bitrate="2800k",
                segment_time=1,
                window_size=window,
                has_audio=high.has_audio,
                inject_silent_audio=yandex_aac and not high.has_audio,
                audio_gain_db=12.0 if high.has_audio else 0.0,
            )
            self.extra_hls_rings["high720"] = HlsSegmentRing(
                name=f"{self.entry_id}_high720",
                source_url=high.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=True,
                transcode_aac=need_aac,
                max_height=720,
                target_bitrate="1600k",
                segment_time=1,
                window_size=window,
                has_audio=high.has_audio,
                inject_silent_audio=yandex_aac and not high.has_audio,
                audio_gain_db=12.0 if high.has_audio else 0.0,
            )
            self.extra_hls_rings["high_boost"] = HlsSegmentRing(
                name=f"{self.entry_id}_high_boost",
                source_url=high.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=True,
                transcode_aac=need_aac,
                max_height=720,
                target_bitrate="1600k",
                segment_time=1,
                window_size=window,
                has_audio=high.has_audio,
                inject_silent_audio=yandex_aac and not high.has_audio,
                audio_gain_db=20.0,
            )

        if self.fastest_profile:
            self.extra_hls_rings["audio_tone"] = HlsSegmentRing(
                name=f"{self.entry_id}_audio_tone",
                source_url=self.fastest_profile.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=True,
                transcode_aac=False,
                max_height=576,
                target_width=1024,
                target_bitrate="900k",
                segment_time=1,
                window_size=window,
                has_audio=False,
                inject_silent_audio=False,
                audio_test_tone=True,
            )
            self.extra_hls_rings["raw_fast"] = HlsSegmentRing(
                name=f"{self.entry_id}_raw_fast",
                source_url=self.fastest_profile.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=False,
                transcode_aac=yandex_aac and self.fastest_profile.has_audio and not self.fastest_profile.is_aac,
                max_height=720,
                target_bitrate="900k",
                segment_time=1,
                window_size=window,
                has_audio=self.fastest_profile.has_audio,
                inject_silent_audio=yandex_aac and not self.fastest_profile.has_audio,
            )
            self.extra_hls_rings["legacy_fast"] = HlsSegmentRing(
                name=f"{self.entry_id}_legacy_fast",
                source_url=self.fastest_profile.url,
                ffmpeg_path=self.ffmpeg_path,
                transcode_h264=yandex_transcode and (not self.fastest_profile.is_h264 or not self.fastest_profile.has_audio),
                transcode_aac=yandex_aac and self.fastest_profile.has_audio and not self.fastest_profile.is_aac,
                max_height=720,
                target_bitrate="900k",
                segment_time=1,
                window_size=window,
                has_audio=self.fastest_profile.has_audio,
                inject_silent_audio=yandex_aac and not self.fastest_profile.has_audio,
            )

    async def ensure_high_hls_started(self, idle_timeout_sec: float = 90.0) -> None:
        """Start high-quality HLS ring on demand and stop it when idle."""
        if not self.high_hls_ring:
            return
        self._high_hls_last_used = time.monotonic()
        if not self.high_hls_ring._running:
            await self.high_hls_ring.start()
        if self._high_hls_idle_task is None or self._high_hls_idle_task.done():
            self._high_hls_idle_task = asyncio.create_task(
                self._ring_idle_watchdog(self.high_hls_ring, lambda: self._high_hls_last_used, idle_timeout_sec),
                name=f"acb_high_hls_idle_{self.entry_id}",
            )

    async def ensure_extra_hls_started(self, tier: str, idle_timeout_sec: float = 45.0) -> HlsSegmentRing | None:
        """Start an optional diagnostic HLS ring on demand and stop it when idle."""
        ring = self.extra_hls_rings.get(tier)
        if ring is None:
            return None
        self._extra_hls_last_used[tier] = time.monotonic()
        if not ring._running:
            await ring.start()
        task = self._extra_hls_idle_tasks.get(tier)
        if task is None or task.done():
            self._extra_hls_idle_tasks[tier] = asyncio.create_task(
                self._ring_idle_watchdog(ring, lambda t=tier: self._extra_hls_last_used.get(t, 0.0), idle_timeout_sec),
                name=f"acb_extra_hls_idle_{self.entry_id}_{tier}",
            )
        return ring

    async def _ring_idle_watchdog(self, ring: HlsSegmentRing, last_used_fn, idle_timeout_sec: float) -> None:
        try:
            while ring._running:
                await asyncio.sleep(10.0)
                if time.monotonic() - last_used_fn() >= idle_timeout_sec:
                    _LOGGER.info("Stopping idle HLS ring %s after %.0fs", ring.name, idle_timeout_sec)
                    await ring.stop()
                    return
        except asyncio.CancelledError:
            raise

    async def _run_audio_diagnostic(self, source_url: str) -> None:
        """Probe 3 seconds of camera audio via volumedetect to verify whether mic is silent."""
        cmd = [self.ffmpeg_path, "-hide_banner"]
        if source_url.lower().startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(["-i", source_url, "-t", "3", "-vn", "-af", "volumedetect", "-f", "null", "-"])
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, err_bytes = await asyncio.wait_for(proc.communicate(), timeout=8.0)
            text = (err_bytes or b"").decode("utf-8", errors="replace")
            interesting = [
                ln.strip()
                for ln in text.splitlines()
                if any(tok in ln for tok in ("Audio:", "mean_volume", "max_volume", "n_samples", "does not contain"))
            ]
            _LOGGER.info(
                "Audio diagnostic for %s: %s",
                self.entry_id,
                " | ".join(interesting) if interesting else f"no audio metrics (tail={text[-200:]!r})",
            )
        except asyncio.CancelledError:
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        except Exception as err:
            _LOGGER.warning("Audio diagnostic failed for %s: %s", self.entry_id, err)
            if proc and proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def _fetch_http_with_auth(self, url: str) -> bytes | None:
        """Fetch an HTTP snapshot URL supporting both Basic and Digest authentication."""
        if not self.session:
            return None
        parsed = urlparse(url)
        username = parsed.username or str(self.config.get(CONF_USERNAME) or "")
        password = parsed.password or str(self.config.get(CONF_PASSWORD) or "")
        clean_host = parsed.hostname or ""
        if parsed.port:
            clean_host = f"{clean_host}:{parsed.port}"
        clean_url = parsed._replace(netloc=clean_host).geturl()

        async with self.session.get(clean_url, timeout=aiohttp.ClientTimeout(total=2.5)) as resp:
            if resp.status == 200:
                return await resp.read()
            if resp.status != 401 or not username:
                return None
            www_auth = resp.headers.get("WWW-Authenticate", "")

        if www_auth.lower().startswith("digest"):
            params = dict(re.findall(r'(\w+)="([^"]*)"', www_auth))
            realm = params.get("realm", "")
            nonce = params.get("nonce", "")
            qop = params.get("qop", "")
            uri = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            cnonce = os.urandom(8).hex()
            nc = "00000001"
            ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode()).hexdigest()
            ha2 = hashlib.md5(f"GET:{uri}".encode()).hexdigest()
            if qop:
                qop_val = "auth" if "auth" in qop else qop.split(",")[0].strip()
                resp_hash = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop_val}:{ha2}".encode()).hexdigest()
                auth_hdr = (
                    f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
                    f'uri="{uri}", qop={qop_val}, nc={nc}, cnonce="{cnonce}", response="{resp_hash}"'
                )
            else:
                resp_hash = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
                auth_hdr = (
                    f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
                    f'uri="{uri}", response="{resp_hash}"'
                )
            async with self.session.get(
                clean_url,
                headers={"Authorization": auth_hdr},
                timeout=aiohttp.ClientTimeout(total=2.5),
            ) as resp2:
                if resp2.status == 200:
                    return await resp2.read()
        else:
            auth = aiohttp.BasicAuth(username, password)
            async with self.session.get(
                clean_url,
                auth=auth,
                timeout=aiohttp.ClientTimeout(total=2.5),
            ) as resp2:
                if resp2.status == 200:
                    return await resp2.read()
        return None

    async def async_get_snapshot(self) -> bytes | None:
        """Fetch JPEG snapshot rapidly (cached <=1s, HTTP Digest/Basic CGI, or FFmpeg frame)."""
        now = time.monotonic()
        if self._last_snapshot and now - self._last_snapshot_ts < 1.0:
            return self._last_snapshot

        if self.session:
            for url in self.snapshot_urls:
                try:
                    data = await self._fetch_http_with_auth(url)
                    if data and data[:2] == b"\xff\xd8":
                        self._last_snapshot = data
                        self._last_snapshot_ts = now
                        return data
                except Exception:
                    continue

        # Fallback: extract single JPEG frame via FFmpeg from fastest stream
        prof = self.fastest_profile or self.get_active_profile()
        if not prof:
            return self._last_snapshot

        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        if prof.url.lower().startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(["-i", prof.url, "-vframes", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"])
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=4.0)
            if stdout and stdout[:2] == b"\xff\xd8":
                self._last_snapshot = stdout
                self._last_snapshot_ts = now
                return stdout
        except Exception as err:
            _LOGGER.debug("FFmpeg snapshot fallback failed: %s", err)
        return self._last_snapshot
