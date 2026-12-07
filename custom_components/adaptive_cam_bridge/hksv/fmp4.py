"""Streaming ISO BMFF (fMP4 / CMAF) atom parser & 4-second pre-roll buffer for HKSV."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
import struct
import time
from typing import AsyncIterator

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class Fmp4Fragment:
    """A single HKSV media fragment (moof + mdat pair)."""

    sequence: int
    data: bytes
    duration_sec: float
    timestamp: float


def parse_mp4_boxes(buffer: bytearray) -> list[tuple[str, bytes]]:
    """Extract all complete top-level ISO BMFF boxes from `buffer`, consuming them in-place."""
    boxes: list[tuple[str, bytes]] = []
    offset = 0
    total = len(buffer)

    while offset + 8 <= total:
        size = struct.unpack_from(">I", buffer, offset)[0]
        box_type = bytes(buffer[offset + 4 : offset + 8]).decode("latin-1", errors="replace")
        header_len = 8

        if size == 1:
            if offset + 16 > total:
                break
            size = struct.unpack_from(">Q", buffer, offset + 8)[0]
            header_len = 16
        elif size == 0:
            # Box extends to EOF, cannot stream-parse without EOF
            break

        if size < header_len or offset + size > total:
            break

        box_bytes = bytes(buffer[offset : offset + size])
        boxes.append((box_type, box_bytes))
        offset += size

    if offset > 0:
        del buffer[:offset]
    return boxes


class Fmp4Prebuffer:
    """Maintains an init segment (ftyp + moov) and rolling pre-roll fMP4 fragments."""

    def __init__(self, max_seconds: float = 4.5) -> None:
        self.max_seconds = max(1.0, max_seconds)
        self.init_segment: bytes | None = None
        self._ftyp: bytes = b""
        self._moov: bytes = b""
        self._pending_moof: bytes | None = None
        self._fragments: deque[Fmp4Fragment] = deque()
        self._seq: int = 0
        self._last_fragment_ts: float = 0.0
        self._subscribers: set[asyncio.Queue[Fmp4Fragment | None]] = set()

    def reset(self) -> None:
        self.init_segment = None
        self._ftyp = b""
        self._moov = b""
        self._pending_moof = None
        self._fragments.clear()

    def feed_box(self, box_type: str, box_bytes: bytes) -> Fmp4Fragment | None:
        """Feed one ISO BMFF top-level box and return an Fmp4Fragment when moof+mdat complete."""
        now = time.monotonic()
        if box_type == "ftyp":
            self._ftyp = box_bytes
            return None
        if box_type == "moov":
            self._moov = box_bytes
            self.init_segment = self._ftyp + self._moov
            return None
        if box_type == "moof":
            self._pending_moof = box_bytes
            return None
        if box_type == "mdat" and self._pending_moof is not None:
            combined = self._pending_moof + box_bytes
            self._pending_moof = None
            self._seq += 1
            dur = (now - self._last_fragment_ts) if self._last_fragment_ts > 0 else 1.0
            dur = min(max(dur, 0.25), 5.0)
            self._last_fragment_ts = now
            frag = Fmp4Fragment(sequence=self._seq, data=combined, duration_sec=dur, timestamp=now)
            self._append_fragment(frag)
            return frag
        return None

    def _append_fragment(self, frag: Fmp4Fragment) -> None:
        self._fragments.append(frag)
        while self._total_duration() > self.max_seconds and len(self._fragments) > 1:
            self._fragments.popleft()
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(frag)

    def _total_duration(self) -> float:
        return sum(item.duration_sec for item in self._fragments)

    def snapshot_preroll(self) -> tuple[bytes | None, list[Fmp4Fragment]]:
        """Return (init_segment, buffered_preroll_fragments)."""
        return self.init_segment, list(self._fragments)

    async def subscribe_live(self) -> AsyncIterator[Fmp4Fragment]:
        """Yield buffered pre-roll fragments followed by real-time fragments."""
        queue: asyncio.Queue[Fmp4Fragment | None] = asyncio.Queue(maxsize=32)
        self._subscribers.add(queue)
        try:
            last_sent_seq = 0
            for frag in list(self._fragments):
                last_sent_seq = frag.sequence
                yield frag
            while True:
                item = await queue.get()
                if item is None:
                    break
                if item.sequence > last_sent_seq:
                    last_sent_seq = item.sequence
                    yield item
        finally:
            self._subscribers.discard(queue)

    def close_subscribers(self) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass


class Fmp4StreamProducer:
    """Runs FFmpeg to produce continuous CMAF/fMP4 fragments for HKSV."""

    def __init__(
        self,
        source_url: str,
        prebuffer: Fmp4Prebuffer,
        ffmpeg_path: str = "ffmpeg",
        pass_through: bool = False,
        max_width: int = 1920,
        max_height: int = 1080,
        has_audio: bool = True,
    ) -> None:
        self.source_url = source_url
        self.prebuffer = prebuffer
        self.ffmpeg_path = ffmpeg_path
        self.pass_through = pass_through
        self.max_width = max_width
        self.max_height = max_height
        self.has_audio = has_audio
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._running = False

    def build_ffmpeg_command(self) -> list[str]:
        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer+genpts",
            "-flags",
            "low_delay",
        ]
        if self.source_url.lower().startswith("rtsp://"):
            cmd.extend(["-rtsp_transport", "tcp"])
        cmd.extend(["-i", self.source_url])

        if self.pass_through:
            cmd.extend(["-c:v", "copy"])
        else:
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-tune",
                    "zerolatency",
                    "-profile:v",
                    "main",
                    "-level",
                    "4.0",
                    "-pix_fmt",
                    "yuv420p",
                    "-g",
                    "30",
                    "-keyint_min",
                    "30",
                    "-sc_threshold",
                    "0",
                    "-vf",
                    f"scale='min({self.max_width},iw)':'min({self.max_height},ih)':force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2",
                    "-b:v",
                    "2500k",
                    "-maxrate",
                    "3000k",
                    "-bufsize",
                    "3000k",
                ]
            )

        if self.has_audio:
            cmd.extend(["-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "32k"])
        else:
            cmd.append("-an")

        cmd.extend(
            [
                "-f",
                "mp4",
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof",
                "-frag_duration",
                "1000000",
                "pipe:1",
            ]
        )
        return cmd

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="hksv_fmp4_producer")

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
        self.prebuffer.close_subscribers()

    async def update_source(self, new_url: str, pass_through: bool | None = None) -> None:
        if new_url == self.source_url and (pass_through is None or pass_through == self.pass_through):
            return
        self.source_url = new_url
        if pass_through is not None:
            self.pass_through = pass_through
        if self._running:
            await self.stop()
            self.prebuffer.reset()
            await self.start()

    async def _run_loop(self) -> None:
        while self._running:
            cmd = self.build_ffmpeg_command()
            buf = bytearray()
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                assert self._proc.stdout is not None
                while self._running:
                    chunk = await self._proc.stdout.read(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    for box_type, box_bytes in parse_mp4_boxes(buf):
                        self.prebuffer.feed_box(box_type, box_bytes)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.warning("HKSV fMP4 producer error: %s", err)
            finally:
                if self._proc and self._proc.returncode is None:
                    self._proc.kill()
                    await self._proc.wait()

            if self._running:
                await asyncio.sleep(3.0)
