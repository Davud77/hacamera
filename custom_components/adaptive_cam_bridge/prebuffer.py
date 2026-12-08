"""In-memory HLS segment & MPEG-TS keyframe ring prebuffers for instant playback."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
import os
import tempfile
import time
from typing import AsyncIterator

_LOGGER = logging.getLogger(__name__)

TS_PACKET_SIZE = 188


@dataclass(slots=True)
class HlsSegment:
    """Single HLS media segment cached in RAM."""

    name: str
    duration: float
    data: bytes
    created_at: float


class HlsSegmentRing:
    """Maintains an in-memory rolling window of HLS MPEG-TS segments via FFmpeg."""

    def __init__(
        self,
        name: str,
        source_url: str,
        ffmpeg_path: str = "ffmpeg",
        transcode_h264: bool = False,
        transcode_aac: bool = True,
        max_height: int = 1080,
        target_bitrate: str = "2200k",
        segment_time: int = 1,
        window_size: int = 5,
        has_audio: bool = True,
        inject_silent_audio: bool = False,
    ) -> None:
        self.name = name
        self.source_url = source_url
        self.ffmpeg_path = ffmpeg_path
        self.transcode_h264 = transcode_h264
        self.transcode_aac = transcode_aac
        self.max_height = max_height
        self.target_bitrate = target_bitrate
        self.segment_time = max(1, segment_time)
        self.window_size = max(3, window_size)
        self.has_audio = has_audio
        self.inject_silent_audio = inject_silent_audio

        self._segments: deque[HlsSegment] = deque(maxlen=self.window_size)
        self._segment_map: dict[str, HlsSegment] = {}
        self._media_sequence: int = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._ready_event = asyncio.Event()
        self._last_error: str = ""
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None

    @property
    def is_ready(self) -> bool:
        return len(self._segments) > 0

    @property
    def last_error(self) -> str:
        return self._last_error

    def build_ffmpeg_command(self, playlist_path: str, seg_pattern: str) -> list[str]:
        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer+genpts+discardcorrupt",
            "-flags",
            "low_delay",
        ]
        if self.source_url.lower().startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(["-i", self.source_url])
        if not self.has_audio and self.inject_silent_audio:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])

        if self.transcode_h264:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-profile:v",
                    "main",
                    "-pix_fmt",
                    "yuv420p",
                    "-g",
                    "25",
                    "-keyint_min",
                    "25",
                    "-sc_threshold",
                    "0",
                    "-vf",
                    f"scale=-2:'min({self.max_height},ih)'",
                    "-b:v",
                    self.target_bitrate,
                    "-maxrate",
                    self.target_bitrate,
                    "-bufsize",
                    self.target_bitrate,
                ]
            )
        else:
            cmd.extend(["-c:v", "copy"])

        if not self.has_audio and self.inject_silent_audio:
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "64k", "-shortest"])
        elif not self.has_audio:
            cmd.append("-an")
        elif self.transcode_aac:
            cmd.extend(["-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "64k"])
        else:
            cmd.extend(["-c:a", "copy"])

        cmd.extend(
            [
                "-f",
                "hls",
                "-hls_time",
                str(self.segment_time),
                "-hls_list_size",
                str(self.window_size),
                "-hls_flags",
                "delete_segments+independent_segments+split_by_time",
                "-hls_segment_filename",
                seg_pattern,
                playlist_path,
            ]
        )
        return cmd

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name=f"hls_ring_{self.name}")

    async def stop(self) -> None:
        self._running = False
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except Exception:
                self._proc.kill()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._tmpdir is not None:
            tmpdir = self._tmpdir
            self._tmpdir = None
            await asyncio.to_thread(tmpdir.cleanup)

    async def wait_ready(self, timeout: float = 3.0) -> bool:
        if self.is_ready:
            return True
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return self.is_ready

    def render_playlist(self, base_url_prefix: str = "") -> str:
        """Render a live HLS media playlist from in-memory segments."""
        segs = list(self._segments)
        target_dur = max([int(round(s.duration)) for s in segs], default=self.segment_time)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{max(1, target_dur)}",
            f"#EXT-X-MEDIA-SEQUENCE:{self._media_sequence}",
            "#EXT-X-INDEPENDENT-SEGMENTS",
        ]
        for seg in segs:
            lines.append(f"#EXTINF:{seg.duration:.3f},")
            lines.append(f"{base_url_prefix}{seg.name}")
        return "\n".join(lines) + "\n"

    def get_segment(self, name: str) -> bytes | None:
        seg = self._segment_map.get(name)
        return seg.data if seg is not None else None

    def add_segment(self, name: str, duration: float, data: bytes) -> None:
        """Add or update a segment in the rolling RAM ring (used by runner & tests)."""
        if name in self._segment_map:
            return
        if len(self._segments) == self.window_size:
            evicted = self._segments.popleft()
            self._segment_map.pop(evicted.name, None)
            self._media_sequence += 1
        seg = HlsSegment(name=name, duration=duration, data=data, created_at=time.monotonic())
        self._segments.append(seg)
        self._segment_map[name] = seg
        self._ready_event.set()

    async def _run_loop(self) -> None:
        while self._running:
            self._tmpdir = await asyncio.to_thread(
                tempfile.TemporaryDirectory, prefix=f"acb_hls_{self.name}_"
            )
            workdir = self._tmpdir.name
            playlist_path = os.path.join(workdir, "index.m3u8")
            seg_pattern = os.path.join(workdir, "seg_%05d.ts")
            cmd = self.build_ffmpeg_command(playlist_path, seg_pattern)
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                while self._running and self._proc.returncode is None:
                    await asyncio.to_thread(self._sync_from_disk, workdir, playlist_path)
                    await asyncio.sleep(0.25)
                if self._proc.stderr:
                    err_bytes = await self._proc.stderr.read()
                    if err_bytes:
                        self._last_error = err_bytes.decode("utf-8", errors="replace").strip()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._last_error = str(err)
                _LOGGER.debug("HLS ring %s error: %s", self.name, err)
            finally:
                if self._proc and self._proc.returncode is None:
                    self._proc.kill()
                    await self._proc.wait()
                if self._tmpdir is not None:
                    tmpdir = self._tmpdir
                    self._tmpdir = None
                    await asyncio.to_thread(tmpdir.cleanup)

            if self._running:
                await asyncio.sleep(2.0)

    def _sync_from_disk(self, workdir: str, playlist_path: str) -> None:
        if not os.path.exists(playlist_path):
            return
        try:
            with open(playlist_path, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return

        pending_dur = float(self.segment_time)
        for line in lines:
            line = line.strip()
            if line.startswith("#EXTINF:"):
                try:
                    pending_dur = float(line.split(":", 1)[1].rstrip(","))
                except ValueError:
                    pending_dur = float(self.segment_time)
            elif line and not line.startswith("#"):
                seg_path = os.path.join(workdir, line)
                if line not in self._segment_map and os.path.exists(seg_path):
                    try:
                        with open(seg_path, "rb") as sf:
                            data = sf.read()
                        if data:
                            self.add_segment(line, pending_dur, data)
                    except OSError:
                        pass


class TsGopPrebuffer:
    """Single-connection in-memory MPEG-TS GOP prebuffer & zero-disk HLS segmenter.

    Maintains one persistent FFmpeg `-f mpegts pipe:1` process:
    1. Buffers the latest complete GOP (starting at PAT + PMT + keyframe) in RAM so
       HA `stream` / Yandex gets byte-0 video+audio immediately (<50ms).
    2. Slices the same TS stream into 1s `HlsSegment` objects in RAM for `HlsSegmentRing`
       with zero disk I/O and no extra RTSP connections to the camera.
    """

    def __init__(
        self,
        name: str,
        source_url: str,
        ffmpeg_path: str = "ffmpeg",
        transcode_h264: bool = False,
        transcode_aac: bool = True,
        max_height: int = 720,
        target_bitrate: str = "900k",
        has_audio: bool = False,
        inject_silent_audio: bool = True,
        hls_ring: HlsSegmentRing | None = None,
        segment_time: float = 1.0,
    ) -> None:
        self.name = name
        self.source_url = source_url
        self.ffmpeg_path = ffmpeg_path
        self.transcode_h264 = transcode_h264
        self.transcode_aac = transcode_aac
        self.max_height = max_height
        self.target_bitrate = target_bitrate
        self.has_audio = has_audio
        self.inject_silent_audio = inject_silent_audio
        self.hls_ring = hls_ring
        self.segment_time = max(1.0, segment_time)

        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._ready_event = asyncio.Event()
        self._last_error: str = ""

        self._last_pat: bytes = b""
        self._last_pmt: bytes = b""
        self._pmt_pid: int | None = None
        self._seen_video_keyframe: bool = False
        self._gops: deque[bytes] = deque(maxlen=3)
        self._current_gop = bytearray()
        self._seg_buf = bytearray()
        self._seg_start_ts: float = 0.0
        self._seg_seq: int = 0
        self._subscribers: set[asyncio.Queue[bytes | None]] = set()

    @property
    def is_ready(self) -> bool:
        return len(self._gops) > 0

    def build_ffmpeg_command(self) -> list[str]:
        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer+genpts+discardcorrupt",
            "-flags",
            "low_delay",
        ]
        if self.source_url.lower().startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(["-i", self.source_url])
        if not self.has_audio and self.inject_silent_audio:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])

        if self.transcode_h264:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-profile:v",
                    "main",
                    "-pix_fmt",
                    "yuv420p",
                    "-g",
                    "25",
                    "-keyint_min",
                    "25",
                    "-sc_threshold",
                    "0",
                    "-vf",
                    f"scale=-2:'min({self.max_height},ih)'",
                    "-b:v",
                    self.target_bitrate,
                    "-maxrate",
                    self.target_bitrate,
                    "-bufsize",
                    self.target_bitrate,
                ]
            )
        else:
            cmd.extend(["-c:v", "copy"])

        if not self.has_audio and self.inject_silent_audio:
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "64k", "-shortest"])
        elif not self.has_audio:
            cmd.append("-an")
        elif self.transcode_aac:
            cmd.extend(["-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "64k"])
        else:
            cmd.extend(["-c:a", "copy"])

        cmd.extend(["-f", "mpegts", "-mpegts_flags", "resend_headers", "pipe:1"])
        return cmd

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name=f"ts_prebuf_{self.name}")

    async def stop(self) -> None:
        self._running = False
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except Exception:
                self._proc.kill()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def wait_ready(self, timeout: float = 3.0) -> bool:
        if self.is_ready:
            return True
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return self.is_ready

    def feed_ts_bytes(self, data: bytes) -> None:
        """Process aligned 188-byte MPEG-TS packets into rolling IDR GOPs and HLS segments."""
        now = time.monotonic()
        if self._seg_start_ts <= 0.0:
            self._seg_start_ts = now

        offset = 0
        total = len(data)
        while offset + TS_PACKET_SIZE <= total:
            pkt = data[offset : offset + TS_PACKET_SIZE]
            if pkt[0] != 0x47:
                sync_idx = data.find(b"\x47", offset + 1)
                if sync_idx == -1:
                    break
                offset = sync_idx
                continue

            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            pusi = bool(pkt[1] & 0x40)
            afc = (pkt[3] & 0x30) >> 4
            has_payload = afc in (1, 3)

            # Cache latest PAT and PMT tables so byte-0 always starts cleanly
            if pid == 0x0000 and pusi:
                self._last_pat = pkt
                if has_payload:
                    p_off = 4 + ((1 + pkt[4]) if afc == 3 else 0)
                    if p_off + 12 < TS_PACKET_SIZE:
                        # Pointer field + table header (8 bytes) + program_number (2) + pmt_pid (2)
                        ptr = pkt[p_off]
                        pmt_off = p_off + 1 + ptr + 10
                        if pmt_off + 2 <= TS_PACKET_SIZE:
                            self._pmt_pid = ((pkt[pmt_off] & 0x1F) << 8) | pkt[pmt_off + 1]
            elif self._pmt_pid is not None and pid == self._pmt_pid and pusi:
                self._last_pmt = pkt

            # Detect true VIDEO keyframe: must be a video PES packet (stream_id 0xE0..0xEF)
            # with random_access_indicator or H.264 SPS/IDR NAL unit.
            # (Ignore AAC audio packets which also carry random_access_indicator in MPEG-TS!)
            is_video_keyframe = False
            if pusi and has_payload and pid not in (0x0000, self._pmt_pid):
                pes_off = 4 + ((1 + pkt[4]) if afc == 3 else 0)
                if pes_off + 4 <= TS_PACKET_SIZE and pkt[pes_off : pes_off + 3] == b"\x00\x00\x01":
                    stream_id = pkt[pes_off + 3]
                    if 0xE0 <= stream_id <= 0xEF:
                        is_random_access = bool((afc == 3) and pkt[4] > 0 and (pkt[5] & 0x40))
                        is_video_keyframe = is_random_access or (
                            b"\x00\x00\x00\x01\x67" in pkt
                            or b"\x00\x00\x01\x67" in pkt
                            or b"\x00\x00\x00\x01\x65" in pkt
                            or b"\x00\x00\x01\x65" in pkt
                        )

            if is_video_keyframe:
                if not self._seen_video_keyframe:
                    # Discard pre-keyframe audio/partial frames and start clean at first IDR keyframe
                    self._seen_video_keyframe = True
                    self._current_gop.clear()
                    if self._last_pat:
                        self._current_gop.extend(self._last_pat)
                    if self._last_pmt:
                        self._current_gop.extend(self._last_pmt)
                    self._seg_buf.clear()
                    if self._last_pat:
                        self._seg_buf.extend(self._last_pat)
                    if self._last_pmt:
                        self._seg_buf.extend(self._last_pmt)
                    self._seg_start_ts = now
                elif len(self._current_gop) > TS_PACKET_SIZE * 10:
                    self._gops.append(bytes(self._current_gop))
                    self._current_gop.clear()
                    if self._last_pat:
                        self._current_gop.extend(self._last_pat)
                    if self._last_pmt:
                        self._current_gop.extend(self._last_pmt)
                    self._ready_event.set()

                    if self.hls_ring is not None and now - self._seg_start_ts >= self.segment_time:
                        seg_dur = min(max(now - self._seg_start_ts, 0.5), 6.0)
                        self._seg_seq += 1
                        self.hls_ring.add_segment(
                            f"seg_{self._seg_seq:05d}.ts",
                            seg_dur,
                            bytes(self._seg_buf),
                        )
                        self._seg_buf.clear()
                        if self._last_pat:
                            self._seg_buf.extend(self._last_pat)
                        if self._last_pmt:
                            self._seg_buf.extend(self._last_pmt)
                        self._seg_start_ts = now

            self._current_gop.extend(pkt)
            if len(self._current_gop) > 4 * 1024 * 1024:
                self._gops.append(bytes(self._current_gop))
                self._current_gop.clear()
                self._ready_event.set()

            if self.hls_ring is not None:
                self._seg_buf.extend(pkt)
            offset += TS_PACKET_SIZE

        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(data)

    async def subscribe_stream(self) -> AsyncIterator[bytes]:
        """Yield buffered IDR GOPs immediately, followed by live MPEG-TS chunks."""
        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        try:
            initial = b"".join(self._gops) + bytes(self._current_gop)
            if not initial:
                initial = bytes(self._current_gop)
            if initial:
                if self._last_pat and not initial.startswith(self._last_pat):
                    initial = self._last_pat + self._last_pmt + initial
                yield initial
            while True:
                chunk = await q.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            self._subscribers.discard(q)

    async def _run_loop(self) -> None:
        while self._running:
            cmd = self.build_ffmpeg_command()
            carry = bytearray()
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                assert self._proc.stdout is not None
                while self._running:
                    raw = await self._proc.stdout.read(65536)
                    if not raw:
                        break
                    carry.extend(raw)
                    aligned_len = (len(carry) // TS_PACKET_SIZE) * TS_PACKET_SIZE
                    if aligned_len > 0:
                        chunk = bytes(carry[:aligned_len])
                        del carry[:aligned_len]
                        self.feed_ts_bytes(chunk)
                if self._proc.stderr:
                    err_bytes = await self._proc.stderr.read()
                    if err_bytes:
                        self._last_error = err_bytes.decode("utf-8", errors="replace").strip()
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self._last_error = str(err)
                _LOGGER.debug("TS prebuffer %s error: %s", self.name, err)
            finally:
                if self._proc and self._proc.returncode is None:
                    self._proc.kill()
                    await self._proc.wait()

            if self._running:
                await asyncio.sleep(2.0)
