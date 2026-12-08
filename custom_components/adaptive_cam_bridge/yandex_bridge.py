"""Yandex Smart Home adaptive ABR HLS bridge & HTTP streaming views."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from aiohttp import web

from .const import API_BASE_PATH, DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from .coordinator import AdaptiveCamCoordinator

_LOGGER = logging.getLogger(__name__)


def _get_http_view_base():
    try:
        from homeassistant.components.http import HomeAssistantView  # type: ignore

        return HomeAssistantView
    except ImportError:
        return object


HomeAssistantViewBase = _get_http_view_base()


class SignedStreamToken:
    """HMAC-SHA256 stateless token signer for external Yandex HLS access."""

    def __init__(self, secret: bytes | None = None) -> None:
        self._secret = secret or os.urandom(32)

    def sign(self, entry_id: str, ttl_seconds: int = 86400) -> str:
        exp = int(time.time()) + ttl_seconds
        msg = f"{entry_id}:{exp}".encode("utf-8")
        sig = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:24]
        return f"{exp}.{sig}"

    def verify(self, entry_id: str, token: str | None) -> bool:
        if not token or "." not in token:
            return False
        exp_str, sig = token.split(".", 1)
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        msg = f"{entry_id}:{exp}".encode("utf-8")
        expected = hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:24]
        return hmac.compare_digest(sig, expected)


def render_yandex_master_playlist(
    entry_id: str,
    fast_res: tuple[int, int] = (1280, 720),
    high_res: tuple[int, int] | None = (1920, 1080),
    has_audio: bool = True,
    token: str = "",
    adaptive_mode: bool = False,
    highest_first: bool = False,
    include_codecs: bool = True,
) -> str:
    """Render a Yandex Smart Home compatible ABR HLS master playlist."""
    # Match FFmpeg -tune zerolatency Constrained Baseline L3.1 / L4.0 output
    codecs_fast = 'avc1.42e01f,mp4a.40.2' if has_audio else 'avc1.42e01f'
    codecs_high = 'avc1.42e028,mp4a.40.2' if has_audio else 'avc1.42e028'
    q = f"?token={token}" if token else ""

    if adaptive_mode:
        target_res = high_res or fast_res
        w = min(1920, max(320, target_res[0]))
        h = min(1080, max(240, target_res[1]))
        return "\n".join(
            [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXT-X-INDEPENDENT-SEGMENTS",
                f'#EXT-X-STREAM-INF:BANDWIDTH=2800000,AVERAGE-BANDWIDTH=1800000,RESOLUTION={w}x{h},CODECS="{codecs_high}"',
                f"{API_BASE_PATH}/{entry_id}/hls/adaptive/playlist.m3u8{q}",
            ]
        ) + "\n"

    fast_entry: list[str] = []
    if not (highest_first and high_res is not None):
        fast_attrs = f"BANDWIDTH=900000,AVERAGE-BANDWIDTH=750000,RESOLUTION={fast_res[0]}x{fast_res[1]}"
        if include_codecs:
            fast_attrs += f',CODECS="{codecs_fast}"'
        fast_entry = [
            f"#EXT-X-STREAM-INF:{fast_attrs}",
            f"{API_BASE_PATH}/{entry_id}/hls/fast/playlist.m3u8{q}",
        ]
    high_entry: list[str] = []
    if high_res is not None:
        w = min(1920, max(320, high_res[0]))
        h = min(1080, max(240, high_res[1]))
        high_attrs = f"BANDWIDTH=3200000,AVERAGE-BANDWIDTH=2600000,RESOLUTION={w}x{h}"
        if include_codecs:
            high_attrs += f',CODECS="{codecs_high}"'
        high_entry = [
            f"#EXT-X-STREAM-INF:{high_attrs}",
            f"{API_BASE_PATH}/{entry_id}/hls/high/playlist.m3u8{q}",
        ]

    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-INDEPENDENT-SEGMENTS"]
    if highest_first and high_entry:
        # Omit silent fast tier when high+audio is already selected/ready so AVPlayer cannot downgrade to silence
        lines.extend(high_entry)
    else:
        lines.extend(fast_entry)
        lines.extend(high_entry)
    return "\n".join(lines) + "\n"


def _req_meta(request: web.Request) -> str:
    """Summarize client IP and User-Agent without leaking auth tokens."""
    remote = getattr(request, "remote", None) or "?"
    ua = ""
    hdrs = getattr(request, "headers", None)
    if hdrs:
        ua = str(hdrs.get("User-Agent", ""))[:70]
        rng = hdrs.get("Range")
        if rng:
            ua += f" Range={rng}"
    return f"ip={remote} ua='{ua}'"


async def _resolve_hls_ring(coord: AdaptiveCamCoordinator, tier: str):
    """Resolve an active or lazy-started HLS ring by tier name."""
    if tier == "high" and coord.engine.high_hls_ring is not None:
        await coord.engine.ensure_high_hls_started()
        return coord.engine.high_hls_ring, 5.0
    extra_rings = getattr(coord.engine, "extra_hls_rings", None) or {}
    if tier in extra_rings:
        ring = await coord.engine.ensure_extra_hls_started(tier)
        return ring, 5.0
    return coord.engine.fast_hls_ring, 2.5


def _get_coordinator(hass: HomeAssistant, entry_id: str) -> AdaptiveCamCoordinator | None:
    domain_data = hass.data.get(DOMAIN, {})
    return domain_data.get("coordinators", {}).get(entry_id)


def _get_signer(hass: HomeAssistant) -> SignedStreamToken:
    domain_data = hass.data.setdefault(DOMAIN, {})
    if "token_signer" not in domain_data:
        secret: bytes | None = None
        try:
            from .yandex_skill import get_skill_state

            secret = get_skill_state(hass).signing_key
        except Exception:
            secret = None
        domain_data["token_signer"] = SignedStreamToken(secret)
    return domain_data["token_signer"]


def register_http_views(hass: HomeAssistant) -> None:
    """Register adaptive HLS, snapshot, WebRTC, and status HTTP views once."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("views_registered"):
        return
    _get_signer(hass)
    hass.http.register_view(YandexMasterPlaylistView(hass))
    hass.http.register_view(HlsVariantPlaylistView(hass))
    hass.http.register_view(HlsSegmentView(hass))
    hass.http.register_view(StreamTsView(hass))
    hass.http.register_view(AdaptiveSnapshotView(hass))
    hass.http.register_view(AdaptiveStatusView(hass))
    hass.http.register_view(WebRtcOfferView(hass))
    from .yandex_skill import register_yandex_skill_views

    register_yandex_skill_views(hass)
    domain_data["views_registered"] = True


CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Origin, Content-Type, Accept, Authorization, Range",
    "Access-Control-Expose-Headers": "Content-Length, Content-Range",
}


class _BaseBridgeView(HomeAssistantViewBase):
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    def _authorized(self, request: web.Request, entry_id: str) -> bool:
        if request.get("hass_user") is not None:
            return True
        # Localhost access (for HA stream component / local players)
        remote = request.remote or ""
        if remote in ("127.0.0.1", "::1", "localhost"):
            return True
        token = request.query.get("token")
        return _get_signer(self.hass).verify(entry_id, token)


class YandexMasterPlaylistView(_BaseBridgeView):
    url = f"{API_BASE_PATH}/{{entry_id}}/yandex/master.m3u8"
    name = f"api:{DOMAIN}:yandex_master"

    async def head(self, request: web.Request, entry_id: str) -> web.Response:
        resp = await self.get(request, entry_id)
        return web.Response(status=resp.status, content_type=resp.content_type, headers=resp.headers)

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        meta = _req_meta(request)
        if not self._authorized(request, entry_id):
            _LOGGER.warning("Unauthorized master.m3u8 for %s (%s)", entry_id, meta)
            return web.Response(status=401, text="Unauthorized")
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            _LOGGER.warning("404 master.m3u8 for %s (%s)", entry_id, meta)
            return web.Response(status=404, text="Camera entry not found")

        fast = coord.engine.fastest_profile
        high = coord.engine.highest_profile or coord.engine.balanced_profile
        if coord.engine.fast_hls_ring:
            await coord.engine.fast_hls_ring.wait_ready(timeout=2.0)
        if coord.engine.high_hls_ring and coord.engine.stream_mode != "fastest":
            await coord.engine.ensure_high_hls_started()
            high_wait = 4.0 if coord.engine.stream_mode == "highest" else 3.5
            await coord.engine.high_hls_ring.wait_ready(timeout=high_wait)

        fast_res = coord.engine.fast_display_size
        high_res = (
            (min(1920, high.width or 1920), min(1080, high.height or 1080))
            if high and high is not fast and coord.engine.high_hls_ring is not None and coord.engine.stream_mode != "fastest"
            else None
        )
        has_audio = bool(
            (fast and fast.has_audio)
            or (high and high.has_audio)
            or (
                coord.engine.fast_hls_ring
                and (coord.engine.fast_hls_ring.has_audio or coord.engine.fast_hls_ring.inject_silent_audio)
            )
        )
        token = request.query.get("token", "")
        variant = str(request.query.get("variant") or "")
        include_codecs = variant != "plain"
        high_ready = bool(coord.engine.high_hls_ring and coord.engine.high_hls_ring.is_ready)
        highest_first = bool(
            high_res is not None
            and (coord.engine.stream_mode == "highest" or high_ready)
        )
        playlist = render_yandex_master_playlist(
            entry_id=entry_id,
            fast_res=fast_res,
            high_res=high_res,
            has_audio=has_audio,
            token=token,
            adaptive_mode=False,
            highest_first=highest_first,
            include_codecs=include_codecs,
        )
        _LOGGER.debug(
            "Served %s master.m3u8 for %s (%s, variant=%s, mode=%s, fast=%s, high=%s, fast_ready=%s, high_ready=%s)",
            getattr(request, "method", "GET"),
            entry_id,
            meta,
            variant or "default",
            coord.engine.stream_mode,
            fast_res,
            high_res,
            coord.engine.fast_hls_ring.is_ready if coord.engine.fast_hls_ring else False,
            coord.engine.high_hls_ring.is_ready if coord.engine.high_hls_ring else False,
        )
        coord.engine.notify_playback_started()
        return web.Response(
            text=playlist,
            content_type="application/vnd.apple.mpegurl",
            headers={**CORS_HEADERS, "Cache-Control": "no-cache, no-store"},
        )


class HlsVariantPlaylistView(_BaseBridgeView):
    url = f"{API_BASE_PATH}/{{entry_id}}/hls/{{tier}}/playlist.m3u8"
    name = f"api:{DOMAIN}:hls_variant"

    async def head(self, request: web.Request, entry_id: str, tier: str) -> web.Response:
        resp = await self.get(request, entry_id, tier)
        return web.Response(status=resp.status, content_type=resp.content_type, headers=resp.headers)

    async def get(self, request: web.Request, entry_id: str, tier: str) -> web.Response:
        meta = _req_meta(request)
        if not self._authorized(request, entry_id):
            _LOGGER.warning("Unauthorized hls/%s/playlist.m3u8 for %s (%s)", tier, entry_id, meta)
            return web.Response(status=401, text="Unauthorized")
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            _LOGGER.warning("404 hls/%s/playlist.m3u8 for %s (%s)", tier, entry_id, meta)
            return web.Response(status=404, text="Camera entry not found")

        token = request.query.get("token", "")
        suffix = f"?token={token}" if token else ""
        if tier == "adaptive":
            if coord.engine.high_hls_ring is not None and coord.engine.stream_mode != "fastest":
                await coord.engine.ensure_high_hls_started()
            if coord.engine.fast_hls_ring is not None:
                await coord.engine.fast_hls_ring.wait_ready(timeout=2.0)
            elif coord.engine.high_hls_ring is not None:
                await coord.engine.high_hls_ring.wait_ready(timeout=4.0)
            coord.engine.adaptive_hls_session.sync(
                coord.engine.fast_hls_ring,
                coord.engine.high_hls_ring,
                stream_mode=coord.engine.stream_mode,
            )
            if not coord.engine.adaptive_hls_session.has_segments:
                _LOGGER.warning("HLS adaptive playlist empty for %s, returning 503", entry_id)
                return web.Response(
                    status=503,
                    text="HLS adaptive stream warming up",
                    headers={**CORS_HEADERS, "Retry-After": "1"},
                )
            playlist = coord.engine.adaptive_hls_session.render_playlist(suffix=suffix)
            return web.Response(
                text=playlist,
                content_type="application/vnd.apple.mpegurl",
                headers={**CORS_HEADERS, "Cache-Control": "no-cache, no-store"},
            )

        ring, wait_sec = await _resolve_hls_ring(coord, tier)
        if ring is None:
            ring = coord.engine.fast_hls_ring
        if ring is None:
            _LOGGER.warning("HLS %s disabled for %s (%s)", tier, entry_id, meta)
            return web.Response(status=503, text="HLS prebuffer disabled")

        await ring.wait_ready(timeout=wait_sec)
        if not ring.is_ready:
            _LOGGER.warning(
                "HLS %s playlist empty for %s (%s, err=%s), returning 503",
                tier,
                entry_id,
                meta,
                ring.last_error[-200:] if ring.last_error else "warming up",
            )
            return web.Response(
                status=503,
                text="HLS stream warming up",
                headers={**CORS_HEADERS, "Retry-After": "1"},
            )
        # Append token via query on each segment if external client uses signed token
        playlist = ring.render_playlist()
        if suffix:
            lines = [
                f"{line}{suffix}" if line and not line.startswith("#") else line
                for line in playlist.splitlines()
            ]
            playlist = "\n".join(lines) + "\n"

        segs = list(ring._segments)
        seg_summary = f"{segs[0].name}..{segs[-1].name}" if segs else "none"
        _LOGGER.debug(
            "Served %s hls/%s/playlist.m3u8 for %s (seq=%d, segs=%d [%s], %s)",
            getattr(request, "method", "GET"),
            tier,
            entry_id,
            ring._media_sequence,
            len(segs),
            seg_summary,
            meta,
        )
        return web.Response(
            text=playlist,
            content_type="application/vnd.apple.mpegurl",
            headers={**CORS_HEADERS, "Cache-Control": "no-cache, no-store"},
        )


class HlsSegmentView(_BaseBridgeView):
    url = f"{API_BASE_PATH}/{{entry_id}}/hls/{{tier}}/{{segment}}"
    name = f"api:{DOMAIN}:hls_segment"

    async def head(self, request: web.Request, entry_id: str, tier: str, segment: str) -> web.Response:
        resp = await self.get(request, entry_id, tier, segment)
        return web.Response(status=resp.status, content_type=resp.content_type, headers=resp.headers)

    async def get(self, request: web.Request, entry_id: str, tier: str, segment: str) -> web.Response:
        meta = _req_meta(request)
        if not self._authorized(request, entry_id):
            _LOGGER.warning("Unauthorized segment %s/%s for %s (%s)", tier, segment, entry_id, meta)
            return web.Response(status=401, text="Unauthorized")
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            return web.Response(status=404, text="Camera entry not found")

        if tier == "adaptive":
            data = coord.engine.adaptive_hls_session.get_segment(segment)
            if data is None:
                _LOGGER.warning("404 adaptive segment %s for %s (%s)", segment, entry_id, meta)
                return web.Response(status=404, text="Adaptive segment expired or missing")
            _LOGGER.info("Served segment adaptive/%s for %s (%d bytes, %s)", segment, entry_id, len(data), meta)
            return web.Response(
                body=data,
                content_type="video/mp2t",
                headers={**CORS_HEADERS, "Cache-Control": "max-age=10"},
            )

        ring, _ = await _resolve_hls_ring(coord, tier)
        if ring is None:
            _LOGGER.warning("404 segment %s/%s: ring not active (%s)", tier, segment, meta)
            return web.Response(status=404, text="Ring not active")

        data = ring.get_segment(segment)
        if data is None:
            _LOGGER.warning("404 segment %s/%s expired/missing (%s)", tier, segment, meta)
            return web.Response(status=404, text="Segment expired or missing")

        _LOGGER.debug(
            "Served %s segment %s/%s for %s (%d bytes, %s)",
            getattr(request, "method", "GET"),
            tier,
            segment,
            entry_id,
            len(data),
            meta,
        )
        return web.Response(
            body=data,
            content_type="video/mp2t",
            headers={**CORS_HEADERS, "Cache-Control": "max-age=10"},
        )


class StreamTsView(_BaseBridgeView):
    """Continuous H.264+AAC MPEG-TS endpoint with instant byte-0 GOP keyframe."""

    url = f"{API_BASE_PATH}/{{entry_id}}/stream.ts"
    name = f"api:{DOMAIN}:stream_ts"

    async def get(self, request: web.Request, entry_id: str) -> web.StreamResponse:
        meta = _req_meta(request)
        if not self._authorized(request, entry_id):
            _LOGGER.warning("Unauthorized stream.ts for %s (%s)", entry_id, meta)
            return web.Response(status=401, text="Unauthorized")
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            return web.Response(status=404, text="Camera entry not found")

        prebuf = coord.engine.fast_ts_prebuffer
        if prebuf is None:
            return web.Response(status=503, text="TS prebuffer disabled")

        if not await prebuf.wait_ready(timeout=6.0):
            _LOGGER.warning(
                "StreamTsView 503 for %s (%s, err=%s)",
                entry_id,
                meta,
                prebuf._last_error[-200:] if prebuf._last_error else "warming up",
            )
            return web.Response(status=503, text="TS prebuffer not ready yet")
        _LOGGER.info("StreamTsView 200 started for %s (%s)", entry_id, meta)
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "video/mp2t",
                "Cache-Control": "no-cache, no-store",
            },
        )
        await resp.prepare(request)
        coord.engine.notify_playback_started()
        try:
            async for chunk in prebuf.subscribe_stream():
                await resp.write(chunk)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception as err:
            _LOGGER.debug("StreamTsView closed for %s: %s", entry_id, err)
        return resp


class AdaptiveSnapshotView(_BaseBridgeView):
    url = f"{API_BASE_PATH}/{{entry_id}}/snapshot.jpg"
    name = f"api:{DOMAIN}:snapshot"

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        if not self._authorized(request, entry_id):
            return web.Response(status=401, text="Unauthorized")
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            return web.Response(status=404, text="Camera entry not found")

        data = await coord.engine.async_get_snapshot()
        if not data:
            return web.Response(status=503, text="Snapshot unavailable")
        return web.Response(body=data, content_type="image/jpeg")


class AdaptiveStatusView(HomeAssistantViewBase):
    url = f"{API_BASE_PATH}/{{entry_id}}/status"
    name = f"api:{DOMAIN}:status"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def get(self, request: web.Request, entry_id: str) -> web.Response:
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            return web.json_response({"error": "not_found"}, status=404)
        token = _get_signer(self.hass).sign(entry_id, ttl_seconds=3600)
        payload: dict[str, Any] = coord.get_diagnostics()
        payload["yandex_master_url"] = f"{API_BASE_PATH}/{entry_id}/yandex/master.m3u8?token={token}"
        payload["fast_hls_url"] = f"{API_BASE_PATH}/{entry_id}/hls/fast/playlist.m3u8?token={token}"
        payload["high_hls_url"] = f"{API_BASE_PATH}/{entry_id}/hls/high/playlist.m3u8?token={token}"
        payload["webrtc_url"] = f"{API_BASE_PATH}/{entry_id}/webrtc"
        payload["snapshot_url"] = f"{API_BASE_PATH}/{entry_id}/snapshot.jpg?token={token}"
        return web.json_response(payload)


class WebRtcOfferView(HomeAssistantViewBase):
    url = f"{API_BASE_PATH}/{{entry_id}}/webrtc"
    name = f"api:{DOMAIN}:webrtc"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request, entry_id: str) -> web.Response:
        coord = _get_coordinator(self.hass, entry_id)
        if not coord:
            return web.json_response({"error": "not_found"}, status=404)
        body = await request.json()
        offer_sdp = body.get("sdp", "")
        tier = body.get("tier", "fast")
        stream_name = f"acb_{entry_id}_{tier}"
        answer = await coord.engine.go2rtc.exchange_webrtc_offer(stream_name, offer_sdp)
        if not answer:
            return web.json_response({"error": "webrtc_unavailable"}, status=503)
        return web.json_response({"sdp": answer, "type": "answer", "tier": tier})
