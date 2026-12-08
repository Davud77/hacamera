"""Tests for AdaptiveStreamEngine, HLS prebuffer, and Yandex ABR master playlists."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest

from tests.ha_stubs import install_stubs

install_stubs()

from custom_components.adaptive_cam_bridge.const import DOMAIN  # noqa: E402
from custom_components.adaptive_cam_bridge.camera_profiles import StreamProfile  # noqa: E402
from custom_components.adaptive_cam_bridge.const import (  # noqa: E402
    CONF_AUTO_QUALITY,
    CONF_FFMPEG_PATH,
    CONF_FFPROBE_PATH,
    CONF_STREAM_MODE,
    CONF_UPGRADE_DELAY_SEC,
    STREAM_MODE_AUTO,
    STREAM_MODE_FASTEST,
    STREAM_MODE_HIGHEST,
)
from custom_components.adaptive_cam_bridge.prebuffer import (  # noqa: E402
    AdaptiveHlsSession,
    HlsSegmentRing,
    TsGopPrebuffer,
)
from custom_components.adaptive_cam_bridge.stream_engine import AdaptiveStreamEngine  # noqa: E402
from custom_components.adaptive_cam_bridge.yandex_bridge import (  # noqa: E402
    HlsVariantPlaylistView,
    SignedStreamToken,
    YandexMasterPlaylistView,
    render_yandex_master_playlist,
)

FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE_BIN = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"


class TestAdaptiveEngineAndYandex(unittest.TestCase):
    def test_signed_token_roundtrip(self) -> None:
        signer = SignedStreamToken(secret=b"test_secret_32_bytes_long_enough")
        tok = signer.sign("cam_entry_1", ttl_seconds=60)
        self.assertTrue(signer.verify("cam_entry_1", tok))
        self.assertFalse(signer.verify("other_entry", tok))
        self.assertFalse(signer.verify("cam_entry_1", "1.invalid"))

    def test_yandex_master_playlist_fast_variant_first(self) -> None:
        m3u8 = render_yandex_master_playlist(
            entry_id="tiandy1",
            fast_res=(704, 576),
            high_res=(3200, 1800),  # Must clamp to 1920x1080 per Yandex spec
            has_audio=True,
            token="abc.def",
        )
        lines = m3u8.splitlines()
        stream_infs = [ln for ln in lines if ln.startswith("#EXT-X-STREAM-INF")]
        self.assertEqual(len(stream_infs), 2)
        self.assertIn("RESOLUTION=704x576", stream_infs[0])
        self.assertIn("RESOLUTION=1920x1080", stream_infs[1])
        self.assertIn("mp4a.40.2", stream_infs[0])
        self.assertIn("/hls/fast/playlist.m3u8?token=abc.def", m3u8)
        self.assertIn("/hls/high/playlist.m3u8?token=abc.def", m3u8)

    def test_tier_assignment_and_adaptive_upgrade_downgrade(self) -> None:
        async def _run() -> None:
            engine = AdaptiveStreamEngine(
                entry_id="test1",
                config={
                    CONF_STREAM_MODE: STREAM_MODE_AUTO,
                    CONF_AUTO_QUALITY: True,
                    CONF_UPGRADE_DELAY_SEC: 0.05,
                    CONF_FFMPEG_PATH: FFMPEG_BIN,
                    CONF_FFPROBE_PATH: FFPROBE_BIN,
                },
            )
            p_fast = StreamProfile(
                name="sub",
                url="rtsp://x/1/2",
                width=704,
                height=576,
                fps=25,
                video_codec="h264",
                startup_latency_ms=90.0,
            )
            p_high = StreamProfile(
                name="main",
                url="rtsp://x/1/1",
                width=3200,
                height=1800,
                fps=25,
                video_codec="hevc",
                audio_codec="pcm_alaw",
                has_audio=True,
                startup_latency_ms=350.0,
            )
            engine.profiles = engine._assign_tiers([p_high, p_fast])
            engine._select_initial_tier()

            # Instant start always chooses fastest first
            self.assertEqual(engine.get_active_profile().name, "sub")
            engine.notify_playback_started()
            self.assertEqual(engine.telemetry.active_tier, "fastest")

            await asyncio.sleep(0.15)
            # Upgraded to highest
            self.assertEqual(engine.telemetry.active_tier, "highest")
            self.assertEqual(engine.get_active_profile().name, "main")

            # Stall forces downgrade back down
            engine.report_playback_stall(3.0)
            self.assertEqual(engine.telemetry.active_tier, "fastest")

            # Manual modes override auto
            engine.set_stream_mode(STREAM_MODE_HIGHEST)
            self.assertEqual(engine.get_active_profile().name, "main")
            engine.set_stream_mode(STREAM_MODE_FASTEST)
            self.assertEqual(engine.get_active_profile().name, "sub")

        asyncio.run(_run())

    @unittest.skipUnless(os.path.exists(FFMPEG_BIN), "ffmpeg required for HLS ring test")
    def test_hls_segment_ring_synthetic_stream(self) -> None:
        async def _run() -> None:
            ring = HlsSegmentRing(
                name="unit_fast",
                source_url="testsrc2=size=640x360:rate=15",
                ffmpeg_path=FFMPEG_BIN,
                transcode_h264=True,
                transcode_aac=False,
                has_audio=False,
                inject_silent_audio=True,
                segment_time=1,
                window_size=4,
            )
            # Patch input format to lavfi for synthetic test
            orig_build = ring.build_ffmpeg_command

            def _lavfi_cmd(playlist_path: str, seg_pattern: str) -> list[str]:
                cmd = orig_build(playlist_path, seg_pattern)
                idx = cmd.index("-i")
                cmd.insert(idx, "lavfi")
                cmd.insert(idx, "-f")
                return cmd

            ring.build_ffmpeg_command = _lavfi_cmd  # type: ignore[method-assign]
            await ring.start()
            try:
                ready = await ring.wait_ready(timeout=6.0)
                self.assertTrue(ready, f"HLS ring failed to become ready: {ring.last_error}")
                playlist = ring.render_playlist()
                self.assertIn("#EXTM3U", playlist)
                self.assertIn("seg_", playlist)
            finally:
                await ring.stop()

        asyncio.run(_run())

    @unittest.skipUnless(os.path.exists(FFMPEG_BIN), "ffmpeg required for TS GOP prebuffer test")
    def test_ts_gop_prebuffer_and_zero_disk_hls_slicing(self) -> None:
        async def _run() -> None:
            hls_ring = HlsSegmentRing(
                name="ts_attached",
                source_url="unused",
                window_size=4,
            )
            ts_buf = TsGopPrebuffer(
                name="unit_ts",
                source_url="testsrc2=size=640x360:rate=15",
                ffmpeg_path=FFMPEG_BIN,
                transcode_h264=True,
                transcode_aac=False,
                has_audio=False,
                inject_silent_audio=True,
                hls_ring=hls_ring,
                segment_time=1.0,
            )
            orig_build = ts_buf.build_ffmpeg_command

            def _lavfi_cmd() -> list[str]:
                cmd = orig_build()
                idx = cmd.index("-i")
                cmd.insert(idx, "lavfi")
                cmd.insert(idx, "-f")
                return cmd

            ts_buf.build_ffmpeg_command = _lavfi_cmd  # type: ignore[method-assign]
            await ts_buf.start()
            try:
                ready = await ts_buf.wait_ready(timeout=6.0)
                self.assertTrue(ready, f"TS prebuffer failed: {ts_buf._last_error}")
                # Verify subscriber immediately receives byte-0 GOP sync (0x47)
                sub = ts_buf.subscribe_stream()
                first_chunk = await asyncio.wait_for(sub.__anext__(), timeout=2.0)
                self.assertEqual(first_chunk[0], 0x47)
                # Wait briefly for at least 1 HLS slice in RAM
                await hls_ring.wait_ready(timeout=3.0)
                self.assertIn("seg_", hls_ring.render_playlist())
            finally:
                await ts_buf.stop()

        asyncio.run(_run())

    @unittest.skipUnless(
        os.path.exists(FFMPEG_BIN) and os.path.exists(FFPROBE_BIN),
        "ffmpeg and ffprobe required for A/V sync test",
    )
    def test_ts_gop_prebuffer_av_sync_and_fmp4_compat(self) -> None:
        """Silent-AAC injection on an offset 10fps stream must stay A/V-aligned for MSE/fMP4."""
        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "cam_offset.mkv")
            subprocess.run(
                [
                    FFMPEG_BIN,
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=704x576:rate=10:duration=4",
                    "-c:v",
                    "libx264",
                    "-g",
                    "20",
                    "-pix_fmt",
                    "yuv420p",
                    "-output_ts_offset",
                    "50.0",
                    src,
                ],
                check=True,
            )

            ts_buf = TsGopPrebuffer(
                name="sync_check",
                source_url=src,
                ffmpeg_path=FFMPEG_BIN,
                transcode_h264=True,
                transcode_aac=False,
                max_height=720,
                target_bitrate="900k",
                has_audio=False,
                inject_silent_audio=True,
                segment_time=1.0,
            )
            raw_ts = subprocess.check_output(ts_buf.build_ffmpeg_command())
            ts_buf.feed_ts_bytes(raw_ts)
            self.assertGreaterEqual(len(ts_buf._gops), 1)

            ts_path = os.path.join(tmpdir, "out.ts")
            fmp4_path = os.path.join(tmpdir, "out.mp4")
            with open(ts_path, "wb") as f:
                f.write(b"".join(ts_buf._gops) + bytes(ts_buf._current_gop))

            subprocess.run(
                [
                    FFMPEG_BIN,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    ts_path,
                    "-c",
                    "copy",
                    "-bsf:a",
                    "aac_adtstoasc",
                    "-movflags",
                    "frag_keyframe+empty_moov+default_base_moof",
                    fmp4_path,
                ],
                check=True,
            )
            probe = json.loads(
                subprocess.check_output(
                    [
                        FFPROBE_BIN,
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type,codec_name,sample_aspect_ratio,start_time,duration",
                        "-of",
                        "json",
                        fmp4_path,
                    ]
                )
            )
            streams = {s["codec_type"]: s for s in probe["streams"]}
            self.assertIn("video", streams)
            self.assertIn("audio", streams)
            self.assertEqual(streams["video"]["codec_name"], "h264")
            self.assertEqual(streams["video"]["sample_aspect_ratio"], "1:1")
            self.assertEqual(streams["audio"]["codec_name"], "aac")
            v_start = float(streams["video"]["start_time"])
            a_start = float(streams["audio"]["start_time"])
            self.assertLess(abs(v_start - a_start), 0.25)

    def test_adaptive_hls_session_fast_to_high_discontinuity_upgrade(self) -> None:
        fast = HlsSegmentRing(name="fast", source_url="x", window_size=4)
        high = HlsSegmentRing(name="high", source_url="y", window_size=4)
        fast.add_segment("seg_00010.ts", 1.0, b"fast1")
        fast.add_segment("seg_00011.ts", 1.0, b"fast2")

        sess = AdaptiveHlsSession(window_size=6)
        sess.sync(fast, high, stream_mode="auto")
        pl1 = sess.render_playlist(suffix="?token=tok")
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:0", pl1)
        self.assertNotIn("#EXT-X-DISCONTINUITY", pl1)
        self.assertIn("a_000001_f.ts?token=tok", pl1)
        self.assertEqual(sess.get_segment("a_000001_f.ts"), b"fast1")

        # High ring becomes ready -> must insert #EXT-X-DISCONTINUITY and keep monotonic sequence
        high.add_segment("seg_00000.ts", 1.0, b"high1")
        high.add_segment("seg_00001.ts", 1.0, b"high2")
        sess.sync(fast, high, stream_mode="auto")
        pl2 = sess.render_playlist(suffix="?token=tok")
        self.assertIn("#EXT-X-DISCONTINUITY", pl2)
        self.assertIn("a_000003_h.ts?token=tok", pl2)
        self.assertEqual(sess.get_segment("a_000003_h.ts"), b"high1")

        master = render_yandex_master_playlist(
            entry_id="tiandy1",
            fast_res=(1024, 576),
            high_res=(1920, 1080),
            has_audio=True,
            token="tok",
            adaptive_mode=True,
        )
        self.assertIn("RESOLUTION=1920x1080", master)
        self.assertIn("/hls/adaptive/playlist.m3u8?token=tok", master)

        # Pushing enough high segments evicts the discontinuity item -> emits DISCONTINUITY-SEQUENCE:1
        for i in range(2, 8):
            high.add_segment(f"seg_{i:05d}.ts", 1.0, b"hi")
            sess.sync(fast, high, stream_mode="auto")
        pl3 = sess.render_playlist()
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:1", pl3)

    def test_yandex_views_use_standard_abr_and_503_when_warming_up(self) -> None:
        async def _scenario() -> None:
            fast_ring = HlsSegmentRing(name="fast", source_url="x", window_size=4)
            high_ring = HlsSegmentRing(name="high", source_url="y", window_size=4)

            async def _noop() -> None:
                return None

            async def _not_ready(timeout: float = 0.0) -> bool:
                return False

            fast_ring.wait_ready = _not_ready  # type: ignore[method-assign]
            high_ring.wait_ready = _not_ready  # type: ignore[method-assign]

            engine = SimpleNamespace(
                fastest_profile=StreamProfile(name="sub", url="rtsp://x/2", tier="fastest", video_codec="h264", width=704, height=576, has_audio=False),
                highest_profile=StreamProfile(name="main", url="rtsp://x/1", tier="highest", video_codec="hevc", width=3200, height=1800, has_audio=True),
                balanced_profile=None,
                fast_hls_ring=fast_ring,
                high_hls_ring=high_ring,
                fast_display_size=(1024, 576),
                stream_mode="auto",
                adaptive_hls_session=AdaptiveHlsSession(),
                ensure_high_hls_started=_noop,
                notify_playback_started=lambda: None,
            )
            hass = SimpleNamespace(data={DOMAIN: {"coordinators": {"cam1": SimpleNamespace(engine=engine)}}})

            def _req(query: dict[str, str] | None = None):
                return SimpleNamespace(remote="127.0.0.1", query=query or {}, get=lambda _k, default=None: default)

            # Empty rings must return 503 Retry-After (never an empty 200 OK playlist)
            var_view = HlsVariantPlaylistView(hass)
            resp_503 = await var_view.get(_req(), "cam1", "high")
            self.assertEqual(resp_503.status, 503)
            self.assertEqual(resp_503.headers.get("Retry-After"), "1")

            resp_adap_503 = await var_view.get(_req(), "cam1", "adaptive")
            self.assertEqual(resp_adap_503.status, 503)

            # Master playlist in auto mode serves standard 2-variant ABR with 16:9 fast first
            master_view = YandexMasterPlaylistView(hass)
            resp_master = await master_view.get(_req({"token": "t"}), "cam1")
            self.assertEqual(resp_master.status, 200)
            self.assertIn("RESOLUTION=1024x576", resp_master.text)
            self.assertIn("/hls/fast/playlist.m3u8?token=t", resp_master.text)
            self.assertIn("/hls/high/playlist.m3u8?token=t", resp_master.text)
            self.assertLess(
                resp_master.text.index("/hls/fast/playlist.m3u8"),
                resp_master.text.index("/hls/high/playlist.m3u8"),
            )

            # highest stream_mode puts 1080p high variant first
            engine.stream_mode = "highest"
            resp_highest = await master_view.get(_req({"token": "t"}), "cam1")
            self.assertLess(
                resp_highest.text.index("/hls/high/playlist.m3u8"),
                resp_highest.text.index("/hls/fast/playlist.m3u8"),
            )

            # HEAD + variant=plain omits CODECS and returns 200
            head_master = await master_view.head(_req({"token": "t", "variant": "plain"}), "cam1")
            self.assertEqual(head_master.status, 200)
            resp_plain = await master_view.get(_req({"token": "t", "variant": "plain"}), "cam1")
            self.assertNotIn("CODECS=", resp_plain.text)

            # Extra diagnostic tier high720 serves segments cleanly
            extra_ring = HlsSegmentRing(name="high720", source_url="y", window_size=4)
            extra_ring.add_segment("seg_00001.ts", 1.0, b"ts720")
            engine.extra_hls_rings = {"high720": extra_ring}
            async def _ensure_extra(tier: str):
                return engine.extra_hls_rings.get(tier)
            engine.ensure_extra_hls_started = _ensure_extra
            resp_720 = await var_view.get(_req(), "cam1", "high720")
            self.assertEqual(resp_720.status, 200)
            self.assertIn("seg_00001.ts", resp_720.text)

            # High ready in auto mode -> puts 1080p+live audio first in master.m3u8
            engine.stream_mode = "auto"
            for i in range(1, 8):
                high_ring.add_segment(f"seg_{i:05d}.ts", 1.0, f"hi{i}".encode())
            resp_auto_high = await master_view.get(_req({"token": "t"}), "cam1")
            self.assertLess(
                resp_auto_high.text.index("/hls/high/playlist.m3u8"),
                resp_auto_high.text.index("/hls/fast/playlist.m3u8"),
            )
            # Evicted segment seg_00001.ts must stay cached in RAM ring to prevent iOS 404 stalls
            self.assertNotIn("seg_00001.ts", high_ring.render_playlist())
            self.assertEqual(high_ring.get_segment("seg_00001.ts"), b"hi1")

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
