"""Tests for HKSV TLV8, fMP4 parser & prebuffer (with real FFmpeg), and HDS crypto/framing."""
from __future__ import annotations

import asyncio
import os
import shutil
import unittest

from tests.ha_stubs import install_stubs

install_stubs()

from custom_components.adaptive_cam_bridge.hksv.fmp4 import (  # noqa: E402
    Fmp4Prebuffer,
    Fmp4StreamProducer,
    parse_mp4_boxes,
)
from custom_components.adaptive_cam_bridge.hksv.hds import (  # noqa: E402
    HdsSessionKeys,
    decode_hds_message,
    decode_hds_value,
    decrypt_hds_frame,
    encode_hds_message,
    encode_hds_value,
    encrypt_hds_frame,
)
from custom_components.adaptive_cam_bridge.hksv.server import (  # noqa: E402
    generate_pincode,
    generate_setup_id,
    generate_xhm_uri,
)
from custom_components.adaptive_cam_bridge.hksv.tlv import (  # noqa: E402
    build_supported_audio_recording_config,
    build_supported_camera_recording_config,
    build_supported_data_stream_config,
    build_supported_video_recording_config,
    decode_tlv8,
    encode_tlv8,
)

FFMPEG_BIN = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


class TestHksvProtocol(unittest.TestCase):
    def test_tlv8_chunking_over_255_bytes(self) -> None:
        big_payload = b"A" * 600
        encoded = encode_tlv8([(0x01, big_payload), (0x02, b"\x05")])
        decoded = decode_tlv8(encoded)
        self.assertEqual(len(decoded), 2)
        self.assertEqual(decoded[0], (0x01, big_payload))
        self.assertEqual(decoded[1], (0x02, b"\x05"))

    def test_hksv_tlv_builders(self) -> None:
        cam_cfg = decode_tlv8(build_supported_camera_recording_config())
        vid_cfg = decode_tlv8(build_supported_video_recording_config())
        aud_cfg = decode_tlv8(build_supported_audio_recording_config())
        ds_cfg = decode_tlv8(build_supported_data_stream_config())
        self.assertTrue(cam_cfg and vid_cfg and aud_cfg and ds_cfg)

    def test_hds_binary_codec_and_encrypted_frames(self) -> None:
        sample = {
            "streamId": 1,
            "metadata": {
                "dataType": "mediaFragment",
                "dataSequenceNumber": 7,
                "isLastDataChunk": True,
            },
            "data": b"\x00\x00\x00\x08moof",
            "flags": [True, False, None, -1, 42, 1024],
        }
        raw_val = encode_hds_value(sample)
        self.assertEqual(decode_hds_value(raw_val), sample)

        msg = encode_hds_message({"protocol": "dataSend", "event": "data"}, sample)
        hdr, body = decode_hds_message(msg)
        self.assertEqual(hdr["protocol"], "dataSend")
        self.assertEqual(body["streamId"], 1)

        keys = HdsSessionKeys.derive(b"S" * 32, b"C" * 32, b"A" * 32)
        frame = encrypt_hds_frame(keys.accessory_to_controller, 3, msg)
        header, ct = frame[:4], frame[4:]
        decrypted = decrypt_hds_frame(keys.accessory_to_controller, 3, header, ct)
        self.assertEqual(decrypted, msg)

    def test_xhm_qr_generation(self) -> None:
        pin = generate_pincode()
        setup_id = generate_setup_id()
        uri = generate_xhm_uri(pin, setup_id)
        self.assertTrue(uri.startswith("X-HM://"))
        self.assertEqual(len(uri), len("X-HM://") + 9 + 4)

    @unittest.skipUnless(os.path.exists(FFMPEG_BIN), "ffmpeg required for fMP4 test")
    def test_real_ffmpeg_fmp4_parsing_and_prebuffer(self) -> None:
        async def _run() -> None:
            prebuf = Fmp4Prebuffer(max_seconds=4.0)
            proc = await asyncio.create_subprocess_exec(
                FFMPEG_BIN,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=15",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=16000",
                "-t",
                "2.5",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-g",
                "15",
                "-c:a",
                "aac",
                "-f",
                "mp4",
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof",
                "-frag_duration",
                "500000",
                "pipe:1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            self.assertEqual(proc.returncode, 0, stderr.decode(errors="replace"))

            buf = bytearray(stdout)
            boxes = parse_mp4_boxes(buf)
            self.assertEqual(len(buf), 0)
            for btype, bbytes in boxes:
                prebuf.feed_box(btype, bbytes)

            init_seg, frags = prebuf.snapshot_preroll()
            self.assertIsNotNone(init_seg)
            self.assertIn(b"ftyp", init_seg[:16])
            self.assertIn(b"moov", init_seg)
            self.assertGreaterEqual(len(frags), 2)
            self.assertIn(b"moof", frags[0].data)
            self.assertIn(b"mdat", frags[0].data)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
