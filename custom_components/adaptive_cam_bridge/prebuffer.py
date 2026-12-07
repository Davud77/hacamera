"""In-memory HLS segment & MPEG-TS keyframe ring prebuffers for instant playback."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
import os
import tempfile
import time

_LOGGER = logging.getLogger(__name__)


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
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono"])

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
            cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "32k", "-shortest"])
        elif not self.has_audio:
            cmd.append("-an")
        elif self.transcode_aac:
            cmd.extend(["-c:a", "aac", "-ar", "16000", "-ac", "1", "-b:a", "48k"])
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
