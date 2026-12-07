"""Apple HomeKit Accessory Protocol (HAP) TLV8 helpers for HKSV."""
from __future__ import annotations

import struct
from typing import Iterable


def encode_tlv8(items: Iterable[tuple[int, bytes]]) -> bytes:
    """Encode (tag, value) pairs into HAP TLV8 format.

    Values longer than 255 bytes are split into consecutive chunks with the same tag.
    """
    out = bytearray()
    for tag, value in items:
        if not value:
            out.append(tag & 0xFF)
            out.append(0)
            continue
        offset = 0
        while offset < len(value):
            chunk = value[offset : offset + 255]
            out.append(tag & 0xFF)
            out.append(len(chunk))
            out.extend(chunk)
            offset += len(chunk)
    return bytes(out)


def decode_tlv8(data: bytes) -> list[tuple[int, bytes]]:
    """Decode HAP TLV8 bytes into an ordered list of (tag, merged_value) tuples."""
    if not data:
        return []
    result: list[tuple[int, bytes]] = []
    idx = 0
    last_tag: int | None = None
    last_len: int = 0
    while idx + 2 <= len(data):
        tag = data[idx]
        length = data[idx + 1]
        idx += 2
        val = data[idx : idx + length]
        idx += length
        if last_tag == tag and last_len == 255 and result:
            prev_tag, prev_val = result[-1]
            result[-1] = (prev_tag, prev_val + val)
        else:
            result.append((tag, val))
        last_tag = tag
        last_len = length
    return result


def tlv8_dict(data: bytes) -> dict[int, list[bytes]]:
    """Decode TLV8 into a mapping of tag -> list of values."""
    out: dict[int, list[bytes]] = {}
    for tag, val in decode_tlv8(data):
        out.setdefault(tag, []).append(val)
    return out


# HAP HKSV TLV tags
# SupportedCameraRecordingConfiguration
TAG_REC_PREBUFFER_LEN = 0x01  # uint32 (ms), e.g., 4000
TAG_REC_EVENT_TRIGGER = 0x02  # uint64 bitmask (1=motion)
TAG_REC_MEDIA_CONTAINER = 0x03  # nested TLV: 0x01=type (0=fMP4), 0x02=params(0x01=fragment_len_ms)

# SupportedVideoRecordingConfiguration
TAG_VID_CODEC_CONFIG = 0x01
TAG_VID_CODEC_TYPE = 0x01  # 0=H.264
TAG_VID_CODEC_PARAMS = 0x02
TAG_VID_PROFILE_ID = 0x01  # 0=Baseline, 1=Main, 2=High
TAG_VID_LEVEL = 0x02  # 0=3.1, 1=3.2, 2=4.0
TAG_VID_ATTRS = 0x03
TAG_VID_WIDTH = 0x01
TAG_VID_HEIGHT = 0x02
TAG_VID_FRAMERATE = 0x03

# SupportedAudioRecordingConfiguration
TAG_AUD_CODEC_CONFIG = 0x01
TAG_AUD_CODEC_TYPE = 0x01  # 0=AAC-LC, 1=AAC-ELD
TAG_AUD_CODEC_PARAMS = 0x02
TAG_AUD_CHANNELS = 0x01
TAG_AUD_BITRATE_MODE = 0x02  # 0=variable, 1=constant
TAG_AUD_SAMPLERATE = 0x03  # 0=8kHz,1=16kHz,2=24kHz,3=32kHz,4=44.1kHz,5=48kHz
TAG_AUD_MAX_BITRATE = 0x04

# DataStreamTransportManagement
TAG_DS_SUPPORTED_CONFIG = 0x01
TAG_DS_TRANSPORT_TYPE = 0x01  # 0=HomeKitDataStream (TCP)
TAG_DS_SETUP_CMD = 0x01  # 0=StartSession
TAG_DS_SETUP_TYPE = 0x02
TAG_DS_CTRL_SALT = 0x03
TAG_DS_ACC_SALT = 0x04
TAG_DS_STATUS = 0x01  # 0=Success
TAG_DS_SESSION_INFO = 0x02
TAG_DS_TCP_PORT = 0x01


def build_supported_camera_recording_config(
    prebuffer_ms: int = 4000,
    fragment_length_ms: int = 4000,
) -> bytes:
    """Build TLV8 for SupportedCameraRecordingConfiguration (fMP4, 4s prebuffer)."""
    container_params = encode_tlv8([(0x01, struct.pack("<I", fragment_length_ms))])
    media_container = encode_tlv8(
        [
            (0x01, bytes([0x00])),  # fMP4
            (0x02, container_params),
        ]
    )
    return encode_tlv8(
        [
            (TAG_REC_PREBUFFER_LEN, struct.pack("<I", prebuffer_ms)),
            (TAG_REC_EVENT_TRIGGER, struct.pack("<Q", 0x01)),  # Motion trigger
            (TAG_REC_MEDIA_CONTAINER, media_container),
        ]
    )


def build_supported_video_recording_config(
    resolutions: tuple[tuple[int, int, int], ...] = (
        (1920, 1080, 30),
        (1280, 720, 30),
        (1280, 720, 15),
    ),
) -> bytes:
    """Build TLV8 for SupportedVideoRecordingConfiguration (H.264 Main/High)."""
    codec_params = encode_tlv8(
        [
            (TAG_VID_PROFILE_ID, bytes([0x01])),  # Main
            (TAG_VID_PROFILE_ID, bytes([0x02])),  # High
            (TAG_VID_LEVEL, bytes([0x00])),  # 3.1
            (TAG_VID_LEVEL, bytes([0x01])),  # 3.2
            (TAG_VID_LEVEL, bytes([0x02])),  # 4.0
        ]
    )
    items: list[tuple[int, bytes]] = [
        (TAG_VID_CODEC_TYPE, bytes([0x00])),  # H.264
        (TAG_VID_CODEC_PARAMS, codec_params),
    ]
    for width, height, fps in resolutions:
        items.append(
            (
                TAG_VID_ATTRS,
                encode_tlv8(
                    [
                        (TAG_VID_WIDTH, struct.pack("<H", width)),
                        (TAG_VID_HEIGHT, struct.pack("<H", height)),
                        (TAG_VID_FRAMERATE, bytes([fps])),
                    ]
                ),
            )
        )
    return encode_tlv8([(TAG_VID_CODEC_CONFIG, encode_tlv8(items))])


def build_supported_audio_recording_config() -> bytes:
    """Build TLV8 for SupportedAudioRecordingConfiguration (AAC-LC)."""
    codec_params = encode_tlv8(
        [
            (TAG_AUD_CHANNELS, bytes([1])),
            (TAG_AUD_BITRATE_MODE, bytes([0])),  # Variable
            (TAG_AUD_SAMPLERATE, bytes([1])),  # 16kHz
            (TAG_AUD_SAMPLERATE, bytes([5])),  # 48kHz
            (TAG_AUD_MAX_BITRATE, struct.pack("<I", 64000)),
        ]
    )
    audio_cfg = encode_tlv8(
        [
            (TAG_AUD_CODEC_TYPE, bytes([0x00])),  # AAC-LC
            (TAG_AUD_CODEC_PARAMS, codec_params),
        ]
    )
    return encode_tlv8([(TAG_AUD_CODEC_CONFIG, audio_cfg)])


def build_supported_data_stream_config() -> bytes:
    """Advertise HomeKitDataStream over TCP."""
    transport = encode_tlv8([(TAG_DS_TRANSPORT_TYPE, bytes([0x00]))])
    return encode_tlv8([(TAG_DS_SUPPORTED_CONFIG, transport)])
