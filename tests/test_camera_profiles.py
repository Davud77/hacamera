"""Tests for camera profiles, Tiandy TC-C36XN presets, and URL/protocol parsing."""
from __future__ import annotations

import unittest

from tests.ha_stubs import install_stubs

install_stubs()

from custom_components.adaptive_cam_bridge.camera_profiles import (  # noqa: E402
    StreamProfile,
    TIANDY_TC_C36XN_SPEC,
    build_tiandy_candidates,
    build_tiandy_snapshot_candidates,
    detect_protocol,
    inject_credentials,
    parse_extra_streams,
    redact_url,
)


class TestCameraProfiles(unittest.TestCase):
    def test_tiandy_spec_and_candidates(self) -> None:
        self.assertEqual(TIANDY_TC_C36XN_SPEC.max_width, 3200)
        self.assertEqual(TIANDY_TC_C36XN_SPEC.max_height, 1800)

        cands = build_tiandy_candidates("192.168.1.10", 554, "admin", "Davudpass22@@@")
        self.assertIn("rtsp://admin:Davudpass22%40%40%40@192.168.1.10:554/1/1", cands["main"])
        self.assertIn("rtsp://admin:Davudpass22%40%40%40@192.168.1.10:554/1/2", cands["sub"])
        self.assertIn("rtsp://admin:Davudpass22%40%40%40@192.168.1.10:554/1/3", cands["third"])

        snaps = build_tiandy_snapshot_candidates("192.168.1.10", 80, "admin", "Davudpass22@@@")
        self.assertEqual(
            snaps[0],
            "http://admin:Davudpass22%40%40%40@192.168.1.10:80/onvif/getsnapshot/?channel=1",
        )

    def test_credentials_and_redaction(self) -> None:
        raw = "rtsp://192.168.1.10:554/1/1?transmode=unicast"
        authed = inject_credentials(raw, "admin", "p@ss:1")
        self.assertEqual(authed, "rtsp://admin:p%40ss%3A1@192.168.1.10:554/1/1?transmode=unicast")
        self.assertNotIn("p%40ss", redact_url(authed))
        self.assertIn("***:***@192.168.1.10:554", redact_url(authed))

    def test_multi_protocol_parsing(self) -> None:
        raw = "\n".join(
            [
                "rtsp://192.168.1.10:554/1/2",
                "rtmp://192.168.1.10/live/stream",
                "https://cam.local/live/index.m3u8",
                "go2rtc:my_cam_webrtc",
                "ffmpeg:rtsp://192.168.1.10:554/1/1#video=h264",
            ]
        )
        parsed = parse_extra_streams(raw, "admin", "secret")
        self.assertEqual([p.protocol for p in parsed], ["rtsp", "rtmp", "hls", "go2rtc", "ffmpeg"])
        self.assertEqual(detect_protocol("webrtc://host/cam"), "webrtc")

    def test_yandex_and_hksv_compatibility_flags(self) -> None:
        main_hevc = StreamProfile(
            name="main",
            url="rtsp://x/1/1",
            width=3200,
            height=1800,
            fps=25,
            video_codec="hevc",
            audio_codec="pcm_alaw",
            has_audio=True,
            startup_latency_ms=420.0,
        )
        sub_h264 = StreamProfile(
            name="sub",
            url="rtsp://x/1/2",
            width=704,
            height=576,
            fps=25,
            video_codec="h264",
            has_audio=False,
            startup_latency_ms=110.0,
        )
        self.assertFalse(main_hevc.yandex_native_compatible)
        self.assertFalse(main_hevc.hksv_native_compatible)
        self.assertTrue(sub_h264.yandex_native_compatible)
        self.assertTrue(sub_h264.hksv_native_compatible)
        self.assertLess(sub_h264.speed_score, main_hevc.speed_score)
        self.assertGreater(main_hevc.quality_score, sub_h264.quality_score)

    def test_unprobed_offline_fallback_prefers_fastest_tier(self) -> None:
        unprobed_main = StreamProfile(name="tiandy_main_1", url="rtsp://x/1/1", tier="highest")
        unprobed_sub = StreamProfile(name="tiandy_sub_1", url="rtsp://x/1/2", tier="fastest")
        self.assertLess(unprobed_sub.speed_score, unprobed_main.speed_score)


if __name__ == "__main__":
    unittest.main()
