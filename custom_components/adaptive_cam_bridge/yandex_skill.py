"""Direct Yandex Smart Home Dialogs skill (OAuth 2.0 + v1.0 API) bypassing yaha-cloud."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import html
import logging
import os
import secrets
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from aiohttp import web

from .const import API_BASE_PATH, CONF_PASSWORD, CONF_YANDEX_ENABLED, DOMAIN
from .yandex_bridge import HomeAssistantViewBase, SignedStreamToken, _get_coordinator, _get_signer

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

YANDEX_SKILL_BASE = f"{API_BASE_PATH}/yandex_skill"
YANDEX_SKILL_CLIENT_ID = "adaptive-cam-bridge"
TOKEN_TTL_SECONDS = 30 * 24 * 3600
AUTH_CODE_TTL_SECONDS = 300
STORAGE_KEY = f"{DOMAIN}.yandex_skill"
ENABLE_YANDEX_TEST_VARIANTS = False

# Diagnostic camera stream variants exposed alongside the main camera while testing
# suffix -> (suffix label, delivery kind, target path/tier)
YANDEX_TEST_CAMERA_VARIANTS: tuple[tuple[str, str, str, str], ...] = (
    ("v1_fast_direct", "TEST 1 Fast 16:9", "hls", "fast"),
    ("v2_raw_copy", "TEST 2 Raw Copy", "hls", "raw_fast"),
    ("v3_high_1080", "TEST 3 1080p+Звук", "hls", "high"),
    ("v4_high_720", "TEST 4 720p+Звук", "hls", "high720"),
    ("v5_master_plain", "TEST 5 Master NoCodecs", "master", "plain"),
    ("v6_legacy_fast", "TEST 6 Как v1.0.12", "hls", "legacy_fast"),
    ("v7_audio_tone", "TEST 7 Сигнал 440Hz", "hls", "audio_tone"),
    ("v8_high_boost", "TEST 8 720p +20dB", "hls", "high_boost"),
)
YANDEX_TEST_VARIANT_MAP: dict[str, tuple[str, str, str]] = {
    sfx: (label, kind, target) for sfx, label, kind, target in YANDEX_TEST_CAMERA_VARIANTS
}
STORAGE_VERSION = 1


@dataclass(slots=True)
class YandexSkillState:
    """Persisted OAuth credentials and signing secret for direct Yandex skill."""

    signing_key: bytes = field(default_factory=lambda: os.urandom(32))
    client_id: str = YANDEX_SKILL_CLIENT_ID
    client_secret: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    link_pin: str = field(default_factory=lambda: f"{secrets.randbelow(900000) + 100000}")
    codes: dict[str, tuple[float, str, str]] = field(default_factory=dict)


def get_skill_state(hass: HomeAssistant) -> YandexSkillState:
    """Return or initialize the in-memory Yandex skill state."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    state: YandexSkillState | None = domain_data.get("yandex_skill_state")
    if state is None:
        state = YandexSkillState()
        domain_data["yandex_skill_state"] = state
    if "token_signer" not in domain_data:
        domain_data["token_signer"] = SignedStreamToken(state.signing_key)
    return state


async def async_load_yandex_skill_state(hass: HomeAssistant) -> YandexSkillState:
    """Load persisted OAuth secrets from HA .storage, creating them on first run."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("yandex_skill_loaded") and "yandex_skill_state" in domain_data:
        return domain_data["yandex_skill_state"]

    state = get_skill_state(hass)
    try:
        from homeassistant.helpers.storage import Store  # type: ignore

        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        stored = await store.async_load()
        if isinstance(stored, dict) and stored.get("signing_key_hex") and stored.get("client_secret"):
            state.signing_key = bytes.fromhex(stored["signing_key_hex"])
            state.client_id = str(stored.get("client_id") or YANDEX_SKILL_CLIENT_ID)
            state.client_secret = str(stored["client_secret"])
            state.link_pin = str(stored.get("link_pin") or state.link_pin)
        else:
            await store.async_save(
                {
                    "signing_key_hex": state.signing_key.hex(),
                    "client_id": state.client_id,
                    "client_secret": state.client_secret,
                    "link_pin": state.link_pin,
                }
            )
    except Exception as err:
        _LOGGER.debug("Yandex skill storage fallback to memory: %s", err)

    domain_data["token_signer"] = SignedStreamToken(state.signing_key)
    domain_data["yandex_skill_loaded"] = True
    return state


async def async_publish_yandex_skill_notification(hass: HomeAssistant, base_origin: str = "https://home.davud.ru") -> None:
    """Create a persistent HA notification with ready-to-paste Yandex Dialogs settings."""
    if not hasattr(hass, "services") or hass.services is None:
        return
    state = await async_load_yandex_skill_state(hass)
    origin = base_origin.rstrip("/")
    try:
        from homeassistant.helpers import network  # type: ignore

        ext_url = network.get_url(hass, allow_internal=False)
        if ext_url and ext_url.lower().startswith("https://"):
            origin = ext_url.rstrip("/")
    except Exception:
        pass

    msg = (
        "Данные для создания приватного навыка Умного дома в **Яндекс Диалогах** (без `yaha-cloud.ru`):\n\n"
        f"- **Backend URL:** `{origin}{YANDEX_SKILL_BASE}`\n"
        f"- **URL авторизации:** `{origin}{YANDEX_SKILL_BASE}/oauth/authorize`\n"
        f"- **URL для получения токена:** `{origin}{YANDEX_SKILL_BASE}/oauth/token`\n"
        f"- **URL для обновления токена:** `{origin}{YANDEX_SKILL_BASE}/oauth/token`\n"
        f"- **Идентификатор приложения (Client ID):** `{state.client_id}`\n"
        f"- **Секрет приложения (Client Secret):** `{state.client_secret}`\n"
        f"- **PIN для связки аккаунтов (или пароль камеры):** `{state.link_pin}`"
    )
    try:
        await hass.services.async_call(
            "persistent_notification",
            "create",
            {
                "title": "Яндекс Диалоги: Прямой навык Adaptive Cam Bridge",
                "message": msg,
                "notification_id": f"{DOMAIN}_yandex_skill_info",
            },
        )
    except Exception as err:
        _LOGGER.debug("Could not create Yandex skill notification: %s", err)


def _sign_oauth_token(signing_key: bytes, kind: str, ttl_seconds: int = TOKEN_TTL_SECONDS) -> str:
    exp = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(8)
    payload = f"{kind}.{exp}.{nonce}"
    sig = hmac.new(signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def _verify_oauth_token(signing_key: bytes, token: str | None, expected_kind: str) -> bool:
    if not token or token.count(".") != 3:
        return False
    kind, exp_str, nonce, sig = token.split(".", 3)
    if kind != expected_kind:
        return False
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    payload = f"{kind}.{exp}.{nonce}"
    expected_sig = hmac.new(signing_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(sig, expected_sig)


def _extract_bearer(request: web.Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _extract_client_credentials(request: web.Request, form: Any) -> tuple[str, str]:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth[6:].strip()).decode("utf-8")
            if ":" in decoded:
                cid, csec = decoded.split(":", 1)
                return cid, csec
        except Exception:
            pass
    return str(form.get("client_id") or ""), str(form.get("client_secret") or "")


def _external_https_origin(hass: HomeAssistant, request: web.Request) -> str:
    fwd_host = request.headers.get("X-Forwarded-Host") or request.host
    if fwd_host and not fwd_host.startswith(("127.0.0.1", "localhost", "192.168.", "10.")):
        return f"https://{fwd_host}"
    try:
        from homeassistant.helpers import network  # type: ignore

        ext_url = network.get_url(hass, allow_internal=False)
        if ext_url:
            if ext_url.startswith("http://"):
                ext_url = "https://" + ext_url[7:]
            return ext_url.rstrip("/")
    except Exception:
        pass
    host = fwd_host or "home.davud.ru"
    return f"https://{host}"


def _is_allowed_redirect(redirect_uri: str) -> bool:
    return redirect_uri.startswith("https://social.yandex.net/")


def _verify_authorize_secret(hass: HomeAssistant, state: YandexSkillState, secret: str) -> bool:
    if not secret:
        return False
    if hmac.compare_digest(secret, state.link_pin):
        return True
    coords = hass.data.get(DOMAIN, {}).get("coordinators", {})
    for coord in coords.values():
        cam_pass = str(coord.config.get(CONF_PASSWORD) or "")
        if cam_pass and hmac.compare_digest(secret, cam_pass):
            return True
    return False


def _render_authorize_html(
    *,
    client_id: str,
    redirect_uri: str,
    state_param: str,
    scope: str,
    error: str = "",
) -> str:
    err_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return f"""<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Связка аккаунта — Adaptive Cam Bridge</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background:#0f172a; color:#e2e8f0; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:16px; }}
    .card {{ background:#1e293b; border:1px solid #334155; border-radius:16px; padding:24px; max-width:380px; width:100%; box-shadow:0 12px 32px rgba(0,0,0,0.4); }}
    h1 {{ font-size:19px; margin:0 0 8px; }}
    p {{ font-size:14px; color:#94a3b8; line-height:1.45; }}
    .err {{ color:#fca5a5; background:#7f1d1d44; border:1px solid #ef444466; border-radius:8px; padding:8px 12px; }}
    input {{ width:100%; box-sizing:border-box; padding:12px; border-radius:10px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:15px; margin:12px 0; }}
    button {{ width:100%; padding:12px; border-radius:10px; border:none; background:#3b82f6; color:#fff; font-weight:600; font-size:15px; cursor:pointer; }}
    button:hover {{ background:#2563eb; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>Подключение камеры к Яндексу</h1>
    <p>Введите PIN из уведомлений Home Assistant или пароль камеры, чтобы привязать <b>Adaptive Cam Bridge</b> к «Дому с Алисой».</p>
    {err_html}
    <form method="post">
      <input type="hidden" name="client_id" value="{html.escape(client_id)}" />
      <input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}" />
      <input type="hidden" name="state" value="{html.escape(state_param)}" />
      <input type="hidden" name="scope" value="{html.escape(scope)}" />
      <input type="password" name="pin" placeholder="PIN или пароль камеры" required autofocus />
      <button type="submit">Подключить</button>
    </form>
  </div>
</body>
</html>"""


class _SkillViewBase(HomeAssistantViewBase):
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    def _check_bearer(self, request: web.Request) -> bool:
        state = get_skill_state(self.hass)
        return _verify_oauth_token(state.signing_key, _extract_bearer(request), "at")


class YandexOAuthAuthorizeView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/oauth/authorize"
    name = f"api:{DOMAIN}:yandex_skill_oauth_authorize"

    async def get(self, request: web.Request) -> web.Response:
        state = get_skill_state(self.hass)
        client_id = str(request.query.get("client_id") or "")
        redirect_uri = str(request.query.get("redirect_uri") or "")
        state_param = str(request.query.get("state") or "")
        scope = str(request.query.get("scope") or "")

        if client_id != state.client_id or not _is_allowed_redirect(redirect_uri):
            return web.Response(status=400, text="Invalid client_id or redirect_uri")

        page = _render_authorize_html(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state_param=state_param,
            scope=scope,
        )
        return web.Response(text=page, content_type="text/html")

    async def post(self, request: web.Request) -> web.Response:
        state = get_skill_state(self.hass)
        form = await request.post()
        client_id = str(form.get("client_id") or request.query.get("client_id") or "")
        redirect_uri = str(form.get("redirect_uri") or request.query.get("redirect_uri") or "")
        state_param = str(form.get("state") or request.query.get("state") or "")
        scope = str(form.get("scope") or request.query.get("scope") or "")
        pin = str(form.get("pin") or "").strip()

        if client_id != state.client_id or not _is_allowed_redirect(redirect_uri):
            return web.Response(status=400, text="Invalid client_id or redirect_uri")

        if not _verify_authorize_secret(self.hass, state, pin):
            page = _render_authorize_html(
                client_id=client_id,
                redirect_uri=redirect_uri,
                state_param=state_param,
                scope=scope,
                error="Неверный PIN или пароль камеры.",
            )
            return web.Response(status=403, text=page, content_type="text/html")

        now = time.time()
        # Prune expired codes
        state.codes = {k: v for k, v in state.codes.items() if v[0] > now}
        code = secrets.token_urlsafe(24)
        state.codes[code] = (now + AUTH_CODE_TTL_SECONDS, client_id, redirect_uri)

        params: dict[str, str] = {"code": code, "state": state_param, "client_id": client_id}
        if scope:
            params["scope"] = scope
        sep = "&" if "?" in redirect_uri else "?"
        return web.Response(status=302, headers={"Location": f"{redirect_uri}{sep}{urlencode(params)}"})


class YandexOAuthTokenView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/oauth/token"
    name = f"api:{DOMAIN}:yandex_skill_oauth_token"

    async def post(self, request: web.Request) -> web.Response:
        state = get_skill_state(self.hass)
        if request.content_type == "application/json":
            form = await request.json()
        else:
            form = await request.post()

        client_id, client_secret = _extract_client_credentials(request, form)
        if client_id != state.client_id or not hmac.compare_digest(client_secret, state.client_secret):
            return web.json_response({"error": "invalid_client"}, status=401)

        grant_type = str(form.get("grant_type") or "")
        if grant_type == "authorization_code":
            code = str(form.get("code") or "")
            entry = state.codes.pop(code, None)
            if not entry or entry[0] < time.time() or entry[1] != client_id:
                return web.json_response({"error": "invalid_grant"}, status=400)
        elif grant_type == "refresh_token":
            rt = str(form.get("refresh_token") or "")
            if not _verify_oauth_token(state.signing_key, rt, "rt"):
                return web.json_response({"error": "invalid_grant"}, status=400)
        else:
            return web.json_response({"error": "unsupported_grant_type"}, status=400)

        _LOGGER.info("YandexSkill OAuth token issued grant_type=%s ip=%s", grant_type, request.remote)
        return web.json_response(
            {
                "access_token": _sign_oauth_token(state.signing_key, "at", TOKEN_TTL_SECONDS),
                "refresh_token": _sign_oauth_token(state.signing_key, "rt", TOKEN_TTL_SECONDS * 6),
                "token_type": "bearer",
                "expires_in": TOKEN_TTL_SECONDS,
            }
        )


class YandexSkillHealthView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/v1.0"
    name = f"api:{DOMAIN}:yandex_skill_health"

    async def head(self, request: web.Request) -> web.Response:
        _LOGGER.info("YandexSkill HEAD /v1.0 ip=%s", request.remote)
        return web.Response(status=200)

    async def get(self, request: web.Request) -> web.Response:
        _LOGGER.info("YandexSkill GET /v1.0 ip=%s", request.remote)
        return web.json_response({"status": "ok"})


class YandexSkillUnlinkView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/v1.0/user/unlink"
    name = f"api:{DOMAIN}:yandex_skill_unlink"

    async def post(self, request: web.Request) -> web.Response:
        if not self._check_bearer(request):
            _LOGGER.warning("YandexSkill unlink 401 ip=%s", request.remote)
            return web.Response(status=401, text="Unauthorized")
        req_id = request.headers.get("X-Request-Id", "")
        _LOGGER.info("YandexSkill unlink req=%s ip=%s", req_id, request.remote)
        return web.json_response({"request_id": req_id})


def _camera_device_dict(dev_id: str, name: str, dev_info: dict[str, str]) -> dict[str, Any]:
    return {
        "id": dev_id,
        "name": name,
        "type": "devices.types.camera",
        "capabilities": [
            {
                "type": "devices.capabilities.video_stream",
                "retrievable": False,
                "reportable": False,
                "parameters": {"protocols": ["hls"]},
            }
        ],
        "device_info": dev_info,
    }


class YandexSkillDevicesView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/v1.0/user/devices"
    name = f"api:{DOMAIN}:yandex_skill_devices"

    async def get(self, request: web.Request) -> web.Response:
        if not self._check_bearer(request):
            _LOGGER.warning("YandexSkill devices 401 ip=%s", request.remote)
            return web.Response(status=401, text="Unauthorized")

        req_id = request.headers.get("X-Request-Id", "")
        coords = self.hass.data.get(DOMAIN, {}).get("coordinators", {})
        devices: list[dict[str, Any]] = []
        for entry_id, coord in coords.items():
            if not coord.config.get(CONF_YANDEX_ENABLED, True):
                continue
            dev_info = {
                "manufacturer": "Adaptive Cam Bridge",
                "model": "Tiandy / Multi-Stream Bridge",
            }
            devices.append(_camera_device_dict(entry_id, coord.camera_name, dev_info))
            if ENABLE_YANDEX_TEST_VARIANTS:
                for sfx, label, _, _ in YANDEX_TEST_CAMERA_VARIANTS:
                    devices.append(
                        _camera_device_dict(f"{entry_id}:{sfx}", f"{coord.camera_name} [{label}]", dev_info)
                    )
            devices.append(
                {
                    "id": f"{entry_id}:ir",
                    "name": f"Ночная подсветка {coord.camera_name}",
                    "type": "devices.types.switch",
                    "capabilities": [
                        {
                            "type": "devices.capabilities.on_off",
                            "retrievable": True,
                            "reportable": False,
                        }
                    ],
                    "device_info": dev_info,
                }
            )
            devices.append(
                {
                    "id": f"{entry_id}:motion",
                    "name": f"Датчик движения {coord.camera_name}",
                    "type": "devices.types.sensor.motion",
                    "properties": [
                        {
                            "type": "devices.properties.event",
                            "retrievable": True,
                            "reportable": False,
                            "parameters": {
                                "instance": "motion",
                                "events": [{"value": "detected"}, {"value": "not_detected"}],
                            },
                        }
                    ],
                    "device_info": dev_info,
                }
            )
        _LOGGER.debug("YandexSkill devices list req=%s count=%d ip=%s", req_id, len(devices), request.remote)
        return web.json_response(
            {
                "request_id": req_id,
                "payload": {"user_id": YANDEX_SKILL_CLIENT_ID, "devices": devices},
            }
        )


class YandexSkillQueryView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/v1.0/user/devices/query"
    name = f"api:{DOMAIN}:yandex_skill_query"

    async def post(self, request: web.Request) -> web.Response:
        if not self._check_bearer(request):
            return web.Response(status=401, text="Unauthorized")

        req_id = request.headers.get("X-Request-Id", "")
        body = await request.json()
        devices_out: list[dict[str, Any]] = []
        for item in body.get("devices", []):
            dev_id = str(item.get("id") or "")
            base_id, suffix = (dev_id.split(":", 1) + [""])[:2]
            coord = _get_coordinator(self.hass, base_id)
            if coord is None:
                devices_out.append({"id": dev_id, "error_code": "DEVICE_NOT_FOUND"})
            elif suffix == "ir":
                devices_out.append(
                    {
                        "id": dev_id,
                        "capabilities": [
                            {
                                "type": "devices.capabilities.on_off",
                                "state": {"instance": "on", "value": bool(getattr(coord, "night_vision", False))},
                            }
                        ],
                    }
                )
            elif suffix == "motion":
                devices_out.append(
                    {
                        "id": dev_id,
                        "properties": [
                            {
                                "type": "devices.properties.event",
                                "state": {
                                    "instance": "motion",
                                    "value": "detected" if getattr(coord, "motion_detected", False) else "not_detected",
                                },
                            }
                        ],
                    }
                )
            else:
                devices_out.append({"id": dev_id, "capabilities": []})
        return web.json_response({"request_id": req_id, "payload": {"devices": devices_out}})


class YandexSkillActionView(_SkillViewBase):
    url = f"{YANDEX_SKILL_BASE}/v1.0/user/devices/action"
    name = f"api:{DOMAIN}:yandex_skill_action"

    async def post(self, request: web.Request) -> web.Response:
        if not self._check_bearer(request):
            _LOGGER.warning("YandexSkill action 401 ip=%s", request.remote)
            return web.Response(status=401, text="Unauthorized")

        req_id = request.headers.get("X-Request-Id", "")
        body = await request.json()
        origin = _external_https_origin(self.hass, request)
        signer: SignedStreamToken = _get_signer(self.hass)
        _LOGGER.debug("YandexSkill action req=%s ip=%s body=%s", req_id, request.remote, body)

        devices_out: list[dict[str, Any]] = []
        for dev in body.get("payload", {}).get("devices", []):
            dev_id = str(dev.get("id") or "")
            base_id, suffix = (dev_id.split(":", 1) + [""])[:2]
            coord = _get_coordinator(self.hass, base_id)
            caps_out: list[dict[str, Any]] = []

            for cap in dev.get("capabilities", []):
                ctype = cap.get("type")
                cstate = cap.get("state", {})
                inst = cstate.get("instance")
                is_cam_stream = ctype == "devices.capabilities.video_stream" and inst == "get_stream" and (
                    not suffix or suffix in YANDEX_TEST_VARIANT_MAP
                )
                if is_cam_stream:
                    if coord is None:
                        caps_out.append(
                            {
                                "type": ctype,
                                "state": {
                                    "instance": inst,
                                    "action_result": {"status": "ERROR", "error_code": "DEVICE_NOT_FOUND"},
                                },
                            }
                        )
                        continue
                    coord.engine.notify_playback_started()
                    stream_token = signer.sign(base_id, ttl_seconds=86400)
                    if not suffix:
                        if hasattr(coord.engine, "ensure_high_hls_started"):
                            await coord.engine.ensure_high_hls_started()
                        if coord.engine.fast_hls_ring:
                            await coord.engine.fast_hls_ring.wait_ready(timeout=1.5)
                        stream_path = f"{API_BASE_PATH}/{base_id}/yandex/master.m3u8?token={stream_token}"
                    else:
                        _, kind, target = YANDEX_TEST_VARIANT_MAP[suffix]
                        if kind == "master":
                            if hasattr(coord.engine, "ensure_high_hls_started"):
                                await coord.engine.ensure_high_hls_started()
                            if coord.engine.fast_hls_ring:
                                await coord.engine.fast_hls_ring.wait_ready(timeout=1.5)
                            stream_path = (
                                f"{API_BASE_PATH}/{base_id}/yandex/master.m3u8?variant={target}&token={stream_token}"
                            )
                        else:
                            if target == "high" and hasattr(coord.engine, "ensure_high_hls_started"):
                                await coord.engine.ensure_high_hls_started()
                                if coord.engine.high_hls_ring:
                                    await coord.engine.high_hls_ring.wait_ready(timeout=4.0)
                            elif target in getattr(coord.engine, "extra_hls_rings", {}):
                                ring = await coord.engine.ensure_extra_hls_started(target)
                                if ring:
                                    await ring.wait_ready(timeout=4.0)
                            elif coord.engine.fast_hls_ring:
                                await coord.engine.fast_hls_ring.wait_ready(timeout=2.0)
                            stream_path = f"{API_BASE_PATH}/{base_id}/hls/{target}/playlist.m3u8?token={stream_token}"

                    stream_url = f"{origin}{stream_path}"
                    _LOGGER.debug(
                        "YandexSkill get_stream dev=%s -> %s",
                        dev_id,
                        stream_url.split("token=")[0] + "token=***",
                    )
                    caps_out.append(
                        {
                            "type": ctype,
                            "state": {
                                "instance": inst,
                                "value": {"stream_url": stream_url, "protocol": "hls"},
                                "action_result": {"status": "DONE"},
                            },
                        }
                    )
                elif ctype == "devices.capabilities.on_off" and inst == "on" and suffix == "ir":
                    if coord is None:
                        caps_out.append(
                            {
                                "type": ctype,
                                "state": {
                                    "instance": inst,
                                    "action_result": {"status": "ERROR", "error_code": "DEVICE_NOT_FOUND"},
                                },
                            }
                        )
                        continue
                    val = bool(cstate.get("value"))
                    await coord.async_set_night_vision(val)
                    caps_out.append(
                        {
                            "type": ctype,
                            "state": {
                                "instance": inst,
                                "value": val,
                                "action_result": {"status": "DONE"},
                            },
                        }
                    )
                else:
                    caps_out.append(
                        {
                            "type": ctype,
                            "state": {
                                "instance": inst,
                                "action_result": {"status": "ERROR", "error_code": "INVALID_ACTION"},
                            },
                        }
                    )
            devices_out.append({"id": dev_id, "capabilities": caps_out})

        return web.json_response({"request_id": req_id, "payload": {"devices": devices_out}})


def register_yandex_skill_views(hass: HomeAssistant) -> None:
    """Register direct Yandex Dialogs OAuth & Smart Home v1.0 HTTP endpoints."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get("skill_views_registered"):
        return
    get_skill_state(hass)
    for view_cls in (
        YandexOAuthAuthorizeView,
        YandexOAuthTokenView,
        YandexSkillHealthView,
        YandexSkillUnlinkView,
        YandexSkillDevicesView,
        YandexSkillQueryView,
        YandexSkillActionView,
    ):
        hass.http.register_view(view_cls(hass))
    domain_data["skill_views_registered"] = True
