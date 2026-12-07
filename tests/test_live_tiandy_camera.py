"""Live hardware verification test against the user's Tiandy TC-C36XN camera.

Run explicitly with:
  TIANDY_LIVE_TEST=1 /opt/homebrew/bin/python3.14 -m unittest tests.test_live_tiandy_camera -v
"""
from __future__ import annotations

import asyncio
import os
import shutil
import unittest

from tests.ha_stubs import install_stubs

install_stubs()

from custom_components.adaptive_cam_bridge.camera_profiles import StreamProfile  # noqa: E402
from custom_components.adaptive_cam_bridge.hksv.fmp4 import (  # noqa: E402
    Fmp4Prebuffer,
    Fmp4StreamProducer,
)
from custom_components.adaptive_cam_bridge.prebuffer import (  # noqa: E402
    HlsSegmentRing,
    TsGopPrebuffer,
)
from custom_components.adaptive_cam_bridge.stream_engine import StreamProber  # noqa: E402

FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
FFPROBE_BIN = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"

TIANDY_MAIN = "rtsp://admin:Davudpass22%40%40%40@192.168.1.10:554/1/1?transmode=unicast&profile=va"
TIANDY_SUB = "rtsp://admin:Davudpass22%40%40%40@192.168.1.10:554/1/2?transmode=unicast&profile=va"


@unittest.skipUnless(os.environ.get("TIANDY_LIVE_TEST") == "1", "Live camera test disabled")
class TestLiveTiandyCamera(unittest.TestCase):
    def test_probe_live_main_and_sub_streams(self) -> None:
        async def _run() -> None:
            prober = StreamProber(FFPROBE_BIN)
            p_main = await prober.probe(StreamProfile(name="main", url=TIANDY_MAIN), timeout_sec=8.0)
            p_sub = await prober.probe(StreamProfile(name="sub", url=TIANDY_SUB), timeout_sec=8.0)

            self.assertTrue(p_main.is_available)
            self.assertEqual((p_main.width, p_main.height), (3200, 1800))
            self.assertEqual(p_main.video_codec, "hevc")
            self.assertTrue(p_main.has_audio)
            self.assertEqual(p_main.audio_codec, "pcm_alaw")

            self.assertTrue(p_sub.is_available)
            self.assertEqual((p_sub.width, p_sub.height), (704, 576))
            self.assertEqual(p_sub.video_codec, "h264")
            self.assertFalse(p_sub.has_audio)
            self.assertLess(p_sub.speed_score, p_main.speed_score)

        asyncio.run(_run())

    def test_live_yandex_hls_and_hksv_fmp4_pipelines(self) -> None:
        async def _run() -> None:
            # 1. Single-connection live TS GOP prebuffer + zero-disk HLS from /1/2 + silent AAC
            ring = HlsSegmentRing(
                name="live_tiandy_fast",
                source_url=TIANDY_SUB,
                ffmpeg_path=FFMPEG_BIN,
                has_audio=False,
                inject_silent_audio=True,
                segment_time=1,
                window_size=3,
            )
            ts_buf = TsGopPrebuffer(
                name="live_tiandy_ts",
                source_url=TIANDY_SUB,
                ffmpeg_path=FFMPEG_BIN,
                transcode_h264=False,
                transcode_aac=False,
                has_audio=False,
                inject_silent_audio=True,
                hls_ring=ring,
                segment_time=1.0,
            )
            await ts_buf.start()
            try:
                ok = await ts_buf.wait_ready(timeout=8.0)
                self.assertTrue(ok, f"Live TS prebuffer failed: {ts_buf._last_error}")
                sub = ts_buf.subscribe_stream()
                first_chunk = await asyncio.wait_for(sub.__anext__(), timeout=2.0)
                self.assertEqual(first_chunk[0], 0x47)
                hls_ok = await ring.wait_ready(timeout=4.0)
                self.assertTrue(hls_ok, "Zero-disk HLS ring did not receive segments")
                self.assertIn("#EXT-X-MEDIA-SEQUENCE:", ring.render_playlist())
            finally:
                await ts_buf.stop()

            # 2. HKSV fMP4 producer from live main stream (HEVC -> H.264 Main + AAC 16kHz)
            prebuf = Fmp4Prebuffer(max_seconds=4.0)
            producer = Fmp4StreamProducer(
                source_url=TIANDY_MAIN,
                prebuffer=prebuf,
                ffmpeg_path=FFMPEG_BIN,
                pass_through=False,
                max_width=1920,
                max_height=1080,
                has_audio=True,
            )
            await producer.start()
            try:
                for _ in range(30):
                    init_seg, frags = prebuf.snapshot_preroll()
                    if init_seg and len(frags) >= 1:
                        break
                    await asyncio.sleep(0.25)
                init_seg, frags = prebuf.snapshot_preroll()
                self.assertIsNotNone(init_seg)
                self.assertGreaterEqual(len(frags), 1)
            finally:
                await producer.stop()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
