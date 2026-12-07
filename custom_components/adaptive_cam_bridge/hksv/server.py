"""HAP-python Camera + HomeKit Secure Video (HKSV) Accessory Server."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import io
import logging
import os
import random
import socket
import string
from typing import Any, Callable

from .fmp4 import Fmp4Prebuffer, Fmp4StreamProducer
from .hds import HdsServer, HdsSessionKeys
from .tlv import (
    TAG_DS_ACC_SALT,
    TAG_DS_CTRL_SALT,
    TAG_DS_SESSION_INFO,
    TAG_DS_STATUS,
    TAG_DS_TCP_PORT,
    build_supported_audio_recording_config,
    build_supported_camera_recording_config,
    build_supported_data_stream_config,
    build_supported_video_recording_config,
    encode_tlv8,
    tlv8_dict,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class HksvConfig:
    """Configuration for the built-in HKSV accessory server."""

    camera_name: str
    persist_path: str
    port: int = 0
    pin_code: str = ""
    setup_id: str = ""
    mac: str = ""
    prebuffer_sec: float = 4.0
    postroll_sec: float = 10.0
    pass_through: bool = False
    ffmpeg_path: str = "ffmpeg"


def deterministic_hap_mac(seed: str) -> str:
    """Generate a locally-administered unicast MAC address from an entry ID."""
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    b0 = (digest[0] & 0xFC) | 0x02
    octets = [b0, digest[1], digest[2], digest[3], digest[4], digest[5]]
    return ":".join(f"{b:02X}" for b in octets)


def _detect_local_ip() -> str:
    """Return the local LAN IPv4 address for HomeKit SRTP endpoint advertisement."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.168.1.1", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return "0.0.0.0"


def _find_free_hap_port(preferred: int = 51827) -> int:
    """Return `preferred` if available, else an ephemeral free TCP port."""
    for port in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("0.0.0.0", port))
                return int(sock.getsockname()[1])
        except OSError:
            continue
    return preferred


def generate_pincode() -> str:
    """Generate a valid HomeKit setup PIN (XXX-XX-XXX) avoiding disallowed trivial PINs."""
    disallowed = {
        "000-00-000",
        "111-11-111",
        "222-22-222",
        "333-33-333",
        "444-44-444",
        "555-55-555",
        "666-66-666",
        "777-77-777",
        "888-88-888",
        "999-99-999",
        "123-45-678",
        "876-54-321",
    }
    while True:
        a = random.randint(100, 999)
        b = random.randint(10, 99)
        c = random.randint(100, 999)
        pin = f"{a:03d}-{b:02d}-{c:03d}"
        if pin not in disallowed:
            return pin


def generate_setup_id() -> str:
    """Generate a 4-character alphanumeric HomeKit Setup ID."""
    chars = string.ascii_uppercase + string.digits
    return "".join(random.choice(chars) for _ in range(4))


def generate_xhm_uri(pin_code: str, setup_id: str, category: int = 17) -> str:
    """Compute Apple X-HM:// setup URI for QR pairing (category 17 = IP Camera)."""
    pin_digits = int(pin_code.replace("-", ""))
    flags = 0x02  # IP accessory
    payload = (category & 0xFF) << 31 | (flags & 0x0F) << 27 | (pin_digits & 0x7FFFFFF)
    base36_chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    encoded = []
    val = payload
    for _ in range(9):
        encoded.append(base36_chars[val % 36])
        val //= 36
    payload_str = "".join(reversed(encoded))
    return f"X-HM://{payload_str}{setup_id}"


def render_qr_base64_png(xhm_uri: str) -> str | None:
    """Render an X-HM:// URI as a base64-encoded PNG QR code if `qrcode` is installed."""
    try:
        import qrcode  # type: ignore

        img = qrcode.make(xhm_uri)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


class HksvAccessoryServer:
    """Manages HAP Camera + HKSV services, HDS recording, and SRTP live view."""

    def __init__(
        self,
        config: HksvConfig,
        get_fast_stream_url: Callable[[], str],
        get_record_stream_url: Callable[[], str],
        get_snapshot_bytes: Callable[[], Any],
        get_zeroconf_instance: Callable[[], Any] | None = None,
    ) -> None:
        self.config = config
        self._get_fast_stream_url = get_fast_stream_url
        self._get_record_stream_url = get_record_stream_url
        self._get_snapshot_bytes = get_snapshot_bytes
        self._get_zeroconf_instance = get_zeroconf_instance

        if not self.config.pin_code:
            self.config.pin_code = generate_pincode()
        if not self.config.setup_id:
            self.config.setup_id = generate_setup_id()

        self.prebuffer = Fmp4Prebuffer(max_seconds=self.config.prebuffer_sec)
        self.fmp4_producer: Fmp4StreamProducer | None = None
        self.hds_server = HdsServer(prebuffer=self.prebuffer)

        self._driver: Any = None
        self._accessory: Any = None
        self._hap_xhm_uri: str | None = None
        self._motion_char: Any = None
        self._recording_active_char: Any = None
        self._night_vision_char: Any = None
        self._motion_detected = False
        self._recording_enabled = True
        self._night_vision = False
        self._active_recording_task: asyncio.Task[None] | None = None
        self._running = False
        self._last_shared_secret: bytes = b""
        self._cached_snapshot: bytes = b""
        self._snapshot_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def xhm_uri(self) -> str:
        if self._hap_xhm_uri:
            return self._hap_xhm_uri
        return generate_xhm_uri(self.config.pin_code, self.config.setup_id, category=17)

    @property
    def qr_base64(self) -> str | None:
        return render_qr_base64_png(self.xhm_uri)

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_paired(self) -> bool:
        if self._driver and getattr(self._driver, "state", None):
            return bool(getattr(self._driver.state, "paired", False))
        return False

    async def start(self) -> None:
        """Start the HKSV fMP4 prebuffer, HDS server, and HAP AccessoryDriver."""
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        # Warm snapshot cache immediately so Apple Home gets instant JPEG on first poll
        try:
            snap = await self._get_snapshot_bytes()
            if snap:
                self._cached_snapshot = snap
        except Exception:
            pass

        await self.hds_server.start()

        rec_url = self._get_record_stream_url()
        if rec_url:
            self.fmp4_producer = Fmp4StreamProducer(
                source_url=rec_url,
                prebuffer=self.prebuffer,
                ffmpeg_path=self.config.ffmpeg_path,
                pass_through=self.config.pass_through,
            )
            await self.fmp4_producer.start()

        try:
            await self._start_hap_driver()
        except ImportError:
            _LOGGER.warning("HAP-python not installed; HKSV HAP server running in HDS/fMP4-only mode")
        except Exception:
            _LOGGER.exception("Failed to start HKSV HAP driver")

        self._running = True
        self._snapshot_task = asyncio.create_task(self._snapshot_refresh_loop(), name="hksv_snap_refresh")

    async def stop(self) -> None:
        """Gracefully stop HKSV accessory server and fMP4 producer."""
        self._running = False
        if self._snapshot_task and not self._snapshot_task.done():
            self._snapshot_task.cancel()
        if self._active_recording_task and not self._active_recording_task.done():
            self._active_recording_task.cancel()
        if self.fmp4_producer:
            await self.fmp4_producer.stop()
        await self.hds_server.stop()
        if self._driver is not None:
            try:
                await self._driver.async_stop()
            except Exception:
                pass
            self._driver = None

    async def update_streams(self) -> None:
        """Update fMP4 producer when active quality tier changes."""
        rec_url = self._get_record_stream_url()
        if self.fmp4_producer and rec_url:
            await self.fmp4_producer.update_source(rec_url, pass_through=self.config.pass_through)

    def set_motion(self, detected: bool) -> None:
        """Push motion state into HomeKit MotionSensor and trigger HKSV clip upload."""
        changed = detected != self._motion_detected
        self._motion_detected = detected
        if self._motion_char is not None:
            try:
                self._motion_char.set_value(detected)
            except Exception as err:
                _LOGGER.debug("Failed to update HAP MotionDetected: %s", err)

        if detected and changed and self._recording_enabled:
            if self._active_recording_task is None or self._active_recording_task.done():
                self._active_recording_task = asyncio.create_task(
                    self.hds_server.stream_motion_recording(
                        motion_active_fn=lambda: self._motion_detected,
                        postroll_sec=self.config.postroll_sec,
                    ),
                    name=f"hksv_rec_{self.config.camera_name}",
                )

    def set_night_vision(self, enabled: bool) -> None:
        self._night_vision = enabled
        if self._night_vision_char is not None:
            try:
                self._night_vision_char.set_value(enabled)
            except Exception:
                pass

    async def _snapshot_refresh_loop(self) -> None:
        while self._running:
            try:
                snap = await self._get_snapshot_bytes()
                if snap:
                    self._cached_snapshot = snap
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(8.0)

    def _get_snapshot_sync(self) -> bytes:
        """Synchronous snapshot getter required by pyhap Camera.get_snapshot."""
        if self._loop is not None:
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is None:
                try:
                    fut = asyncio.run_coroutine_threadsafe(self._get_snapshot_bytes(), self._loop)
                    snap = fut.result(timeout=2.0)
                    if snap:
                        self._cached_snapshot = snap
                        return snap
                except Exception:
                    pass
            elif self._loop is running:
                # Trigger non-blocking refresh for next HomeKit poll and return cached JPEG immediately
                self._loop.create_task(self._refresh_snapshot_once())
        return self._cached_snapshot

    async def _refresh_snapshot_once(self) -> None:
        try:
            snap = await self._get_snapshot_bytes()
            if snap:
                self._cached_snapshot = snap
        except Exception:
            pass

    async def _start_hap_driver(self) -> None:
        from pyhap import camera as hap_camera  # type: ignore
        from pyhap.accessory_driver import AccessoryDriver  # type: ignore
        from pyhap.camera import Camera as HapCamera  # type: ignore
        from pyhap.const import CATEGORY_CAMERA  # type: ignore
        from pyhap.loader import Loader  # type: ignore

        loop = asyncio.get_running_loop()
        await asyncio.to_thread(
            os.makedirs, os.path.dirname(self.config.persist_path), exist_ok=True
        )
        hap_port = self.config.port or _find_free_hap_port(51827)
        lan_ip = _detect_local_ip()
        async_zc = None
        if self._get_zeroconf_instance is not None:
            try:
                async_zc = await self._get_zeroconf_instance()
            except Exception as err:
                _LOGGER.debug("Could not acquire shared HA Zeroconf: %s", err)

        # Pre-load HAP characteristics/services JSON and AccessoryDriver off the event loop
        loader = await asyncio.to_thread(Loader)
        driver_kwargs: dict[str, Any] = {
            "port": hap_port,
            "persist_file": self.config.persist_path,
            "pincode": self.config.pin_code.encode("utf-8"),
            "loader": loader,
            "loop": loop,
            "advertised_address": lan_ip if lan_ip != "0.0.0.0" else None,
            "mac": self.config.mac or deterministic_hap_mac(self.config.persist_path),
        }
        if async_zc is not None:
            driver_kwargs["async_zeroconf_instance"] = async_zc

        driver = await asyncio.to_thread(AccessoryDriver, **driver_kwargs)
        if getattr(driver, "state", None) and getattr(driver.state, "pincode", None):
            saved_pin = driver.state.pincode
            if isinstance(saved_pin, (bytes, bytearray)):
                self.config.pin_code = saved_pin.decode("utf-8", errors="ignore")

        fast_url = self._get_fast_stream_url()
        rtsp_flag = "-rtsp_transport tcp " if fast_url.lower().startswith("rtsp://") else ""
        camera_options = {
            "video": {
                "codec": {
                    "profiles": [
                        hap_camera.VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["BASELINE"],
                        hap_camera.VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["MAIN"],
                        hap_camera.VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["HIGH"],
                    ],
                    "levels": [
                        hap_camera.VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_1"],
                        hap_camera.VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_2"],
                        hap_camera.VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE4_0"],
                    ],
                },
                "resolutions": [
                    [1920, 1080, 30],
                    [1280, 720, 30],
                    [640, 360, 15],
                    [320, 240, 15],
                ],
            },
            "audio": {
                "codecs": [
                    {"type": "OPUS", "samplerate": 24},
                    {"type": "AAC-eld", "samplerate": 16},
                ],
            },
            "srtp": True,
            "address": lan_ip,
            "start_stream_cmd": (
                f"{self.config.ffmpeg_path} -hide_banner -loglevel error "
                "-fflags nobuffer -flags low_delay "
                "-probesize 150000 -analyzeduration 500000 "
                f"{rtsp_flag}-i {fast_url} "
                "-an -sn -dn -c:v libx264 -preset ultrafast -tune zerolatency "
                "-pix_fmt yuv420p -g 15 -r {fps} -vf scale={width}:{height} "
                "-b:v {v_max_bitrate}k -bufsize {v_max_bitrate}k "
                "-payload_type 99 -ssrc {v_ssrc} -f rtp "
                "-srtp_out_suite AES_CM_128_HMAC_SHA1_80 -srtp_out_params {v_srtp_key} "
                "srtp://{address}:{v_port}?rtcpport={v_port}&localrtcpport={v_port}&pkt_size=1316"
            ),
        }

        parent = self

        class BridgeHapCamera(HapCamera):  # type: ignore[misc]
            def get_snapshot(self, image_size: dict[str, int]) -> bytes:
                return parent._get_snapshot_sync()

        acc = BridgeHapCamera(camera_options, driver, self.config.camera_name)
        acc.category = CATEGORY_CAMERA

        # Attach MotionSensor service
        motion_srv = acc.add_preload_service("MotionSensor")
        self._motion_char = motion_srv.get_characteristic("MotionDetected")

        # Attach HKSV services (CameraOperatingMode, CameraRecordingManagement, DataStreamTransportManagement)
        self._attach_hksv_services(acc, driver)

        self._accessory = acc
        self._driver = driver
        await asyncio.to_thread(driver.add_accessory, acc)

        # Sync exact setup_id, pincode, and X-HM URI generated/loaded by pyhap
        if getattr(driver, "state", None):
            saved_pin = getattr(driver.state, "pincode", None)
            if isinstance(saved_pin, (bytes, bytearray)):
                self.config.pin_code = saved_pin.decode("utf-8", errors="ignore")
            saved_setup_id = getattr(driver.state, "setup_id", None)
            if isinstance(saved_setup_id, str) and len(saved_setup_id) == 4:
                self.config.setup_id = saved_setup_id
        if hasattr(acc, "xhm_uri"):
            try:
                self._hap_xhm_uri = str(acc.xhm_uri())
            except Exception:
                self._hap_xhm_uri = None

        await driver.async_start()
        _LOGGER.info(
            "HKSV HAP server started for %s on port %s (PIN: %s, URI: %s)",
            self.config.camera_name,
            driver.state.port,
            self.config.pin_code,
            self.xhm_uri,
        )

    def _attach_hksv_services(self, acc: Any, driver: Any) -> None:
        """Attach CameraOperatingMode, CameraRecordingManagement & DataStreamTransportManagement."""
        try:
            op_srv = acc.add_preload_service(
                "CameraOperatingMode",
                chars=[
                    "EventSnapshotsActive",
                    "HomeKitCameraActive",
                    "PeriodicSnapshotsActive",
                    "NightVision",
                ],
            )
            op_srv.get_characteristic("EventSnapshotsActive").set_value(1)
            op_srv.get_characteristic("HomeKitCameraActive").set_value(1)
            op_srv.get_characteristic("PeriodicSnapshotsActive").set_value(1)
            self._night_vision_char = op_srv.get_characteristic("NightVision")
        except Exception as err:
            _LOGGER.debug("CameraOperatingMode not in HAP loader: %s", err)

        try:
            rec_srv = acc.add_preload_service(
                "CameraRecordingManagement",
                chars=[
                    "Active",
                    "SupportedCameraRecordingConfiguration",
                    "SupportedVideoRecordingConfiguration",
                    "SupportedAudioRecordingConfiguration",
                    "SelectedCameraRecordingConfiguration",
                    "RecordingAudioActive",
                ],
            )
            self._recording_active_char = rec_srv.get_characteristic("Active")
            self._recording_active_char.set_value(1)
            self._recording_active_char.setter_callback = self._on_recording_active_set
            rec_srv.get_characteristic("RecordingAudioActive").set_value(1)
            rec_srv.get_characteristic("SupportedCameraRecordingConfiguration").set_value(
                base64.b64encode(build_supported_camera_recording_config()).decode("ascii")
            )
            rec_srv.get_characteristic("SupportedVideoRecordingConfiguration").set_value(
                base64.b64encode(build_supported_video_recording_config()).decode("ascii")
            )
            rec_srv.get_characteristic("SupportedAudioRecordingConfiguration").set_value(
                base64.b64encode(build_supported_audio_recording_config()).decode("ascii")
            )
        except Exception as err:
            _LOGGER.debug("CameraRecordingManagement not in HAP loader: %s", err)

        try:
            ds_srv = acc.add_preload_service(
                "DataStreamTransportManagement",
                chars=[
                    "SupportedDataStreamTransportConfiguration",
                    "SetupDataStreamTransport",
                    "Version",
                ],
            )
            ds_srv.get_characteristic("Version").set_value("1.0")
            ds_srv.get_characteristic("SupportedDataStreamTransportConfiguration").set_value(
                base64.b64encode(build_supported_data_stream_config()).decode("ascii")
            )
            setup_char = ds_srv.get_characteristic("SetupDataStreamTransport")
            setup_char.setter_callback = lambda val: self._on_setup_data_stream(val, driver, setup_char)
        except Exception as err:
            _LOGGER.debug("DataStreamTransportManagement not in HAP loader: %s", err)

    def _on_recording_active_set(self, value: int) -> None:
        self._recording_enabled = bool(value)
        _LOGGER.info("HKSV recording toggled via Apple Home: %s", self._recording_enabled)

    def _on_setup_data_stream(self, b64_val: str, driver: Any, setup_char: Any) -> None:
        try:
            raw = base64.b64decode(b64_val)
            tlvs = tlv8_dict(raw)
            ctrl_salt = tlvs.get(TAG_DS_CTRL_SALT, [b"\x00" * 32])[0]
            acc_salt = os.urandom(32)
            shared_secret = getattr(driver, "last_shared_secret", None) or self._last_shared_secret or os.urandom(32)
            keys = HdsSessionKeys.derive(shared_secret, ctrl_salt, acc_salt)
            self.hds_server.set_pending_session_keys(keys)
            resp = encode_tlv8(
                [
                    (TAG_DS_STATUS, bytes([0x00])),
                    (TAG_DS_SESSION_INFO, encode_tlv8([(TAG_DS_TCP_PORT, self.hds_server.port.to_bytes(2, "little"))])),
                    (TAG_DS_ACC_SALT, acc_salt),
                ]
            )
            setup_char.set_value(base64.b64encode(resp).decode("ascii"))
        except Exception as err:
            _LOGGER.error("SetupDataStreamTransport error: %s", err)
