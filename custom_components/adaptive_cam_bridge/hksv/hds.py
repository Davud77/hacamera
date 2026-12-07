"""HomeKit Data Stream (HDS) encrypted transport & dataSend protocol for HKSV."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import struct
from typing import Any
import uuid

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .fmp4 import Fmp4Fragment, Fmp4Prebuffer

_LOGGER = logging.getLogger(__name__)

# HDS frame types
HDS_FRAME_DATA = 0x01

# HDS binary format tags (Apple HAP DataStreamParser / OPACK-like compact encoding)
TAG_TERMINATOR = 0x00
TAG_TRUE = 0x01
TAG_FALSE = 0x02
TAG_NULL = 0x04
TAG_UUID = 0x05
TAG_DATE = 0x06
TAG_INT_MINUS1 = 0x08
TAG_INT_ZERO = 0x09
TAG_INT_38 = 0x2F
TAG_INT8 = 0x30
TAG_INT16 = 0x31
TAG_INT32 = 0x32
TAG_INT64 = 0x33
TAG_FLOAT32 = 0x35
TAG_FLOAT64 = 0x36
TAG_STR_BASE = 0x40
TAG_STR_LEN8 = 0x61
TAG_STR_LEN16 = 0x62
TAG_STR_LEN32 = 0x63
TAG_STR_LEN64 = 0x64
TAG_STR_TERM = 0x6F
TAG_BYTES_BASE = 0x70
TAG_BYTES_LEN8 = 0x91
TAG_BYTES_LEN16 = 0x92
TAG_BYTES_LEN32 = 0x93
TAG_BYTES_LEN64 = 0x94
TAG_BYTES_TERM = 0x9F
TAG_ARRAY_BASE = 0xD0
TAG_ARRAY_TERM = 0xDF
TAG_DICT_BASE = 0xE0
TAG_DICT_TERM = 0xEF


@dataclass(slots=True)
class HdsSessionKeys:
    """Symmetric ChaCha20-Poly1305 session keys derived from HAP pair-verify."""

    controller_to_accessory: bytes
    accessory_to_controller: bytes

    @classmethod
    def derive(
        cls,
        shared_secret: bytes,
        controller_salt: bytes,
        accessory_salt: bytes,
    ) -> HdsSessionKeys:
        """Derive 32-byte read/write keys using HKDF-SHA512 per HAP HDS spec."""
        salt = controller_salt + accessory_salt
        c2a = HKDF(
            algorithm=hashes.SHA512(),
            length=32,
            salt=salt,
            info=b"HDS-Read-Encryption-Key",
        ).derive(shared_secret)
        a2c = HKDF(
            algorithm=hashes.SHA512(),
            length=32,
            salt=salt,
            info=b"HDS-Write-Encryption-Key",
        ).derive(shared_secret)
        return cls(controller_to_accessory=c2a, accessory_to_controller=a2c)


def _encode_hds_into(value: Any, out: bytearray) -> None:
    if value is None:
        out.append(TAG_NULL)
    elif isinstance(value, bool):
        out.append(TAG_TRUE if value else TAG_FALSE)
    elif isinstance(value, uuid.UUID):
        out.append(TAG_UUID)
        out.extend(value.bytes)
    elif isinstance(value, int):
        if -1 <= value <= 38:
            out.append(TAG_INT_ZERO + value)
        elif -128 <= value <= 127:
            out.append(TAG_INT8)
            out.extend(struct.pack("<b", value))
        elif -32768 <= value <= 32767:
            out.append(TAG_INT16)
            out.extend(struct.pack("<h", value))
        elif -2147483648 <= value <= 2147483647:
            out.append(TAG_INT32)
            out.extend(struct.pack("<i", value))
        else:
            out.append(TAG_INT64)
            out.extend(struct.pack("<q", value))
    elif isinstance(value, float):
        out.append(TAG_FLOAT64)
        out.extend(struct.pack("<d", value))
    elif isinstance(value, str):
        raw = value.encode("utf-8")
        ln = len(raw)
        if ln <= 32:
            out.append(TAG_STR_BASE + ln)
        elif ln <= 0xFF:
            out.append(TAG_STR_LEN8)
            out.append(ln)
        elif ln <= 0xFFFF:
            out.append(TAG_STR_LEN16)
            out.extend(struct.pack("<H", ln))
        else:
            out.append(TAG_STR_LEN32)
            out.extend(struct.pack("<I", ln))
        out.extend(raw)
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        ln = len(raw)
        if ln <= 32:
            out.append(TAG_BYTES_BASE + ln)
        elif ln <= 0xFF:
            out.append(TAG_BYTES_LEN8)
            out.append(ln)
        elif ln <= 0xFFFF:
            out.append(TAG_BYTES_LEN16)
            out.extend(struct.pack("<H", ln))
        else:
            out.append(TAG_BYTES_LEN32)
            out.extend(struct.pack("<I", ln))
        out.extend(raw)
    elif isinstance(value, (list, tuple)):
        ln = len(value)
        if ln <= 14:
            out.append(TAG_ARRAY_BASE + ln)
            for item in value:
                _encode_hds_into(item, out)
        else:
            out.append(TAG_ARRAY_TERM)
            for item in value:
                _encode_hds_into(item, out)
            out.append(TAG_TERMINATOR)
    elif isinstance(value, dict):
        ln = len(value)
        if ln <= 14:
            out.append(TAG_DICT_BASE + ln)
            for k, v in value.items():
                _encode_hds_into(str(k), out)
                _encode_hds_into(v, out)
        else:
            out.append(TAG_DICT_TERM)
            for k, v in value.items():
                _encode_hds_into(str(k), out)
                _encode_hds_into(v, out)
            out.append(TAG_TERMINATOR)
    else:
        raise TypeError(f"Unsupported HDS value type: {type(value)!r}")


def encode_hds_value(value: Any) -> bytes:
    """Serialize Python value into HAP DataStream binary format."""
    out = bytearray()
    _encode_hds_into(value, out)
    return bytes(out)


def _decode_hds_at(buf: bytes, pos: int) -> tuple[Any, int]:
    if pos >= len(buf):
        raise ValueError("Unexpected EOF decoding HDS value")
    tag = buf[pos]
    pos += 1

    if tag == TAG_TRUE:
        return True, pos
    if tag == TAG_FALSE:
        return False, pos
    if tag == TAG_NULL:
        return None, pos
    if tag == TAG_UUID:
        return uuid.UUID(bytes=buf[pos : pos + 16]), pos + 16
    if TAG_INT_MINUS1 <= tag <= TAG_INT_38:
        return tag - TAG_INT_ZERO, pos
    if tag == TAG_INT8:
        return struct.unpack_from("<b", buf, pos)[0], pos + 1
    if tag == TAG_INT16:
        return struct.unpack_from("<h", buf, pos)[0], pos + 2
    if tag == TAG_INT32:
        return struct.unpack_from("<i", buf, pos)[0], pos + 4
    if tag == TAG_INT64:
        return struct.unpack_from("<q", buf, pos)[0], pos + 8
    if tag == TAG_FLOAT32:
        return struct.unpack_from("<f", buf, pos)[0], pos + 4
    if tag == TAG_FLOAT64:
        return struct.unpack_from("<d", buf, pos)[0], pos + 8
    if TAG_STR_BASE <= tag <= TAG_STR_BASE + 32:
        ln = tag - TAG_STR_BASE
        return buf[pos : pos + ln].decode("utf-8"), pos + ln
    if tag in (TAG_STR_LEN8, TAG_STR_LEN16, TAG_STR_LEN32):
        if tag == TAG_STR_LEN8:
            ln = buf[pos]
            pos += 1
        elif tag == TAG_STR_LEN16:
            ln = struct.unpack_from("<H", buf, pos)[0]
            pos += 2
        else:
            ln = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
        return buf[pos : pos + ln].decode("utf-8"), pos + ln
    if TAG_BYTES_BASE <= tag <= TAG_BYTES_BASE + 32:
        ln = tag - TAG_BYTES_BASE
        return buf[pos : pos + ln], pos + ln
    if tag in (TAG_BYTES_LEN8, TAG_BYTES_LEN16, TAG_BYTES_LEN32):
        if tag == TAG_BYTES_LEN8:
            ln = buf[pos]
            pos += 1
        elif tag == TAG_BYTES_LEN16:
            ln = struct.unpack_from("<H", buf, pos)[0]
            pos += 2
        else:
            ln = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
        return buf[pos : pos + ln], pos + ln
    if TAG_ARRAY_BASE <= tag < TAG_ARRAY_TERM:
        ln = tag - TAG_ARRAY_BASE
        arr = []
        for _ in range(ln):
            val, pos = _decode_hds_at(buf, pos)
            arr.append(val)
        return arr, pos
    if tag == TAG_ARRAY_TERM:
        arr = []
        while buf[pos] != TAG_TERMINATOR:
            val, pos = _decode_hds_at(buf, pos)
            arr.append(val)
        return arr, pos + 1
    if TAG_DICT_BASE <= tag < TAG_DICT_TERM:
        ln = tag - TAG_DICT_BASE
        d = {}
        for _ in range(ln):
            k, pos = _decode_hds_at(buf, pos)
            v, pos = _decode_hds_at(buf, pos)
            d[k] = v
        return d, pos
    if tag == TAG_DICT_TERM:
        d = {}
        while buf[pos] != TAG_TERMINATOR:
            k, pos = _decode_hds_at(buf, pos)
            v, pos = _decode_hds_at(buf, pos)
            d[k] = v
        return d, pos + 1

    raise ValueError(f"Unknown HDS binary tag: 0x{tag:02x}")


def decode_hds_value(data: bytes) -> Any:
    """Deserialize HAP DataStream binary payload into Python object."""
    val, _ = _decode_hds_at(data, 0)
    return val


def encode_hds_message(header: dict[str, Any], body: dict[str, Any]) -> bytes:
    """Encode an HDS message (1-byte header length + header + body)."""
    hdr_bytes = encode_hds_value(header)
    body_bytes = encode_hds_value(body)
    if len(hdr_bytes) > 255:
        raise ValueError("HDS header exceeds 255 bytes")
    return bytes([len(hdr_bytes)]) + hdr_bytes + body_bytes


def decode_hds_message(payload: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
    """Decode an HDS message into (header_dict, body_dict)."""
    if not payload:
        raise ValueError("Empty HDS payload")
    hdr_len = payload[0]
    hdr_raw = payload[1 : 1 + hdr_len]
    body_raw = payload[1 + hdr_len :]
    header = decode_hds_value(hdr_raw)
    body = decode_hds_value(body_raw) if body_raw else {}
    return header, body


def encrypt_hds_frame(key: bytes, seq: int, plaintext: bytes, frame_type: int = HDS_FRAME_DATA) -> bytes:
    """Encrypt a single HDS frame with ChaCha20-Poly1305 and 4-byte AAD header."""
    length = len(plaintext)
    header = bytes([frame_type]) + length.to_bytes(3, "big")
    nonce = b"\x00\x00\x00\x00" + struct.pack("<Q", seq)
    cipher = ChaCha20Poly1305(key)
    ciphertext_with_tag = cipher.encrypt(nonce, plaintext, header)
    return header + ciphertext_with_tag


def decrypt_hds_frame(key: bytes, seq: int, header: bytes, ciphertext_with_tag: bytes) -> bytes:
    """Decrypt a single HDS frame verifying the 4-byte header as AAD."""
    nonce = b"\x00\x00\x00\x00" + struct.pack("<Q", seq)
    cipher = ChaCha20Poly1305(key)
    return cipher.decrypt(nonce, ciphertext_with_tag, header)


class HdsServer:
    """TCP server implementing Apple HomeKit Data Stream (HDS) dataSend for HKSV clips."""

    def __init__(self, prebuffer: Fmp4Prebuffer, host: str = "0.0.0.0", port: int = 0) -> None:
        self.prebuffer = prebuffer
        self.host = host
        self.port = port
        self._server: asyncio.AbstractServer | None = None
        self._pending_keys: HdsSessionKeys | None = None
        self._active_writer: asyncio.StreamWriter | None = None
        self._active_keys: HdsSessionKeys | None = None
        self._send_seq: int = 0
        self._recv_seq: int = 0
        self._next_request_id: int = 1
        self._stream_counter: int = 1
        self._recording_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def set_pending_session_keys(self, keys: HdsSessionKeys) -> None:
        self._pending_keys = keys

    async def start(self) -> int:
        if self._server is not None:
            return self.port
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        _LOGGER.debug("HKSV HDS server listening on %s:%s", self.host, self.port)
        return self.port

    async def stop(self) -> None:
        if self._recording_task and not self._recording_task.done():
            self._recording_task.cancel()
        if self._active_writer is not None:
            self._active_writer.close()
            self._active_writer = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        keys = self._pending_keys
        if keys is None:
            _LOGGER.warning("HDS connection rejected: no negotiated session keys")
            writer.close()
            return
        self._active_writer = writer
        self._active_keys = keys
        self._send_seq = 0
        self._recv_seq = 0

        try:
            while True:
                header = await reader.readexactly(4)
                length = int.from_bytes(header[1:4], "big")
                ciphertext = await reader.readexactly(length + 16)
                plaintext = decrypt_hds_frame(keys.controller_to_accessory, self._recv_seq, header, ciphertext)
                self._recv_seq += 1
                msg_hdr, msg_body = decode_hds_message(plaintext)
                await self._dispatch_message(msg_hdr, msg_body)
        except asyncio.IncompleteReadError:
            _LOGGER.debug("HDS controller disconnected")
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug("HDS connection error: %s", err)
        finally:
            if self._active_writer is writer:
                self._active_writer = None
                self._active_keys = None
            writer.close()

    async def _send_message(self, header: dict[str, Any], body: dict[str, Any]) -> bool:
        async with self._lock:
            if self._active_writer is None or self._active_keys is None:
                return False
            payload = encode_hds_message(header, body)
            frame = encrypt_hds_frame(self._active_keys.accessory_to_controller, self._send_seq, payload)
            self._send_seq += 1
            self._active_writer.write(frame)
            await self._active_writer.drain()
            return True

    async def _dispatch_message(self, header: dict[str, Any], body: dict[str, Any]) -> None:
        protocol = header.get("protocol")
        topic = header.get("event") or header.get("request")
        req_id = header.get("id")

        if protocol == "control" and topic == "hello" and req_id is not None:
            await self._send_message(
                {"protocol": "control", "response": "hello", "id": req_id, "status": 0},
                {},
            )
            return

        if protocol == "dataSend" and topic == "ack":
            _LOGGER.debug("HDS dataSend ack received: %s", body)

    async def stream_motion_recording(
        self,
        motion_active_fn: Any,
        postroll_sec: float = 10.0,
        chunk_size: int = 262144,
    ) -> None:
        """Stream fMP4 init + 4s pre-roll + live fragments over HDS dataSend."""
        if self._active_writer is None:
            _LOGGER.debug("HKSV recording skipped: no active Home Hub HDS session")
            return

        stream_id = self._stream_counter
        self._stream_counter += 1
        req_id = self._next_request_id
        self._next_request_id += 1

        opened = await self._send_message(
            {"protocol": "dataSend", "request": "open", "id": req_id},
            {"streamId": stream_id, "target": "controller", "type": "ipcamera.recording", "reason": "motion"},
        )
        if not opened:
            return

        init_seg, _ = self.prebuffer.snapshot_preroll()
        if init_seg:
            await self._send_data_object(stream_id, "mediaInitialization", init_seg, seq_num=0, chunk_size=chunk_size)

        data_seq = 1
        motion_ended_at: float | None = None
        loop = asyncio.get_running_loop()

        async for frag in self.prebuffer.subscribe_live():
            await self._send_fragment(stream_id, frag, data_seq, chunk_size)
            data_seq += 1

            if motion_active_fn():
                motion_ended_at = None
            else:
                if motion_ended_at is None:
                    motion_ended_at = loop.time()
                elif loop.time() - motion_ended_at >= postroll_sec:
                    break

        await self._send_message(
            {"protocol": "dataSend", "event": "close"},
            {"streamId": stream_id, "reason": "normal"},
        )

    async def _send_fragment(
        self,
        stream_id: int,
        frag: Fmp4Fragment,
        seq_num: int,
        chunk_size: int,
    ) -> None:
        await self._send_data_object(stream_id, "mediaFragment", frag.data, seq_num=seq_num, chunk_size=chunk_size)

    async def _send_data_object(
        self,
        stream_id: int,
        data_type: str,
        payload: bytes,
        seq_num: int,
        chunk_size: int,
    ) -> None:
        total = len(payload)
        offset = 0
        chunk_idx = 0
        while offset < total:
            part = payload[offset : offset + chunk_size]
            offset += len(part)
            is_last = offset >= total
            packet: dict[str, Any] = {
                "data": part,
                "metadata": {
                    "dataType": data_type,
                    "dataSequenceNumber": seq_num,
                    "dataChunkSequenceNumber": chunk_idx,
                    "isLastDataChunk": is_last,
                },
            }
            if chunk_idx == 0:
                packet["metadata"]["dataTotalSize"] = total
            await self._send_message(
                {"protocol": "dataSend", "event": "data"},
                {"streamId": stream_id, "packets": [packet]},
            )
            chunk_idx += 1
