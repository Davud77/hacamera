"""Tests for direct Yandex Smart Home Dialogs skill (OAuth 2.0 + v1.0 API)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlparse

from aiohttp import web

from tests.ha_stubs import install_stubs

install_stubs()

from custom_components.adaptive_cam_bridge.const import DOMAIN  # noqa: E402
from custom_components.adaptive_cam_bridge.yandex_bridge import SignedStreamToken  # noqa: E402
from custom_components.adaptive_cam_bridge.yandex_skill import (  # noqa: E402
    YandexOAuthAuthorizeView,
    YandexOAuthTokenView,
    YandexSkillActionView,
    YandexSkillDevicesView,
    YandexSkillHealthView,
    YandexSkillQueryView,
    YandexSkillUnlinkView,
    get_skill_state,
)


class _DummyRequest:
    def __init__(
        self,
        *,
        method: str = "GET",
        query: dict[str, str] | None = None,
        post_data: dict[str, str] | None = None,
        json_data: dict | None = None,
        headers: dict[str, str] | None = None,
        host: str = "home.davud.ru",
        content_type: str = "application/x-www-form-urlencoded",
    ) -> None:
        self.method = method
        self.query = query or {}
        self._post_data = post_data or {}
        self._json_data = json_data or {}
        self.headers = headers or {}
        self.host = host
        self.content_type = content_type
        self.remote = "1.2.3.4"

    async def post(self) -> dict[str, str]:
        return self._post_data

    async def json(self) -> dict:
        return self._json_data


class _DummyHass:
    def __init__(self) -> None:
        self.data: dict = {}
        self.services = None


class _DummyEngine:
    def __init__(self) -> None:
        self.fast_hls_ring = None
        self.playback_started = False

    def notify_playback_started(self) -> None:
        self.playback_started = True


class _DummyCoordinator:
    def __init__(self, entry_id: str, name: str) -> None:
        self.entry_id = entry_id
        self.camera_name = name
        self.config = {"yandex_enabled": True, "password": "cam-secret"}
        self.engine = _DummyEngine()
        self.night_vision = False
        self.motion_detected = True

    async def async_set_night_vision(self, enabled: bool) -> None:
        self.night_vision = enabled


def _read_json(resp) -> dict:
    if isinstance(resp.body, dict):
        return resp.body
    raw = resp.text if getattr(resp, "text", None) is not None else resp.body
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    return json.loads(raw)


class TestYandexDirectSkill(unittest.TestCase):
    def test_skill_views_do_not_conflict_with_cors(self) -> None:
        for view_cls in (
            YandexOAuthAuthorizeView,
            YandexOAuthTokenView,
            YandexSkillHealthView,
            YandexSkillUnlinkView,
            YandexSkillDevicesView,
            YandexSkillQueryView,
            YandexSkillActionView,
        ):
            self.assertFalse(hasattr(view_cls, "options"))
            self.assertFalse(view_cls.requires_auth)

    def test_oauth_and_smart_home_v1_end_to_end(self) -> None:
        async def _run() -> None:
            hass = _DummyHass()
            state = get_skill_state(hass)
            coord = _DummyCoordinator("entry_abc123", "Tiandy TC-C36XN")
            hass.data[DOMAIN]["coordinators"] = {"entry_abc123": coord}

            # 1. Health check HEAD /v1.0
            health_resp = await YandexSkillHealthView(hass).head(_DummyRequest(method="HEAD"))
            self.assertEqual(health_resp.status, 200)

            # 2. OAuth GET authorize page
            auth_view = YandexOAuthAuthorizeView(hass)
            redir = "https://social.yandex.net/broker/redirect"
            get_resp = await auth_view.get(
                _DummyRequest(
                    query={
                        "client_id": state.client_id,
                        "redirect_uri": redir,
                        "state": "xyz_state",
                        "scope": "home",
                    }
                )
            )
            self.assertEqual(get_resp.status, 200)
            self.assertIn("Подключение камеры к Яндексу", get_resp.text)

            # Reject wrong PIN/password
            bad_post = await auth_view.post(
                _DummyRequest(
                    method="POST",
                    post_data={
                        "client_id": state.client_id,
                        "redirect_uri": redir,
                        "state": "xyz_state",
                        "scope": "home",
                        "pin": "wrong",
                    },
                )
            )
            self.assertEqual(bad_post.status, 403)

            # Accept valid link_pin and redirect with code + state + client_id + scope
            ok_post = await auth_view.post(
                _DummyRequest(
                    method="POST",
                    post_data={
                        "client_id": state.client_id,
                        "redirect_uri": redir,
                        "state": "xyz_state",
                        "scope": "home",
                        "pin": state.link_pin,
                    },
                )
            )
            self.assertEqual(ok_post.status, 302)
            loc = ok_post.headers["Location"]
            self.assertTrue(loc.startswith(redir))
            q = parse_qs(urlparse(loc).query)
            self.assertEqual(q["state"][0], "xyz_state")
            self.assertEqual(q["client_id"][0], state.client_id)
            code = q["code"][0]

            # 3. Exchange code for access_token & refresh_token
            tok_view = YandexOAuthTokenView(hass)
            tok_resp = await tok_view.post(
                _DummyRequest(
                    method="POST",
                    post_data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": state.client_id,
                        "client_secret": state.client_secret,
                    },
                )
            )
            self.assertEqual(tok_resp.status, 200)
            tok_json = _read_json(tok_resp)
            access_token = tok_json["access_token"]
            refresh_token = tok_json["refresh_token"]
            self.assertEqual(tok_json["token_type"], "bearer")

            # Refresh token exchange
            ref_resp = await tok_view.post(
                _DummyRequest(
                    method="POST",
                    post_data={
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                        "client_id": state.client_id,
                        "client_secret": state.client_secret,
                    },
                )
            )
            self.assertEqual(ref_resp.status, 200)
            access_token = _read_json(ref_resp)["access_token"]

            auth_headers = {
                "Authorization": f"Bearer {access_token}",
                "X-Request-Id": "req-1",
                "X-Forwarded-Host": "home.davud.ru",
            }

            # 4. GET /v1.0/user/devices
            dev_resp = await YandexSkillDevicesView(hass).get(_DummyRequest(headers=auth_headers))
            self.assertEqual(dev_resp.status, 200)
            dev_json = _read_json(dev_resp)
            self.assertEqual(dev_json["request_id"], "req-1")
            devs = dev_json["payload"]["devices"]
            devs_by_id = {d["id"]: d for d in devs}
            self.assertIn("entry_abc123", devs_by_id)
            self.assertIn("entry_abc123:ir", devs_by_id)
            self.assertIn("entry_abc123:motion", devs_by_id)
            for sfx in ("v1_fast_direct", "v2_raw_copy", "v3_high_1080", "v4_high_720", "v5_master_plain", "v6_legacy_fast", "v7_audio_tone", "v8_high_boost"):
                self.assertIn(f"entry_abc123:{sfx}", devs_by_id)
            self.assertEqual(devs_by_id["entry_abc123"]["type"], "devices.types.camera")
            self.assertEqual(devs_by_id["entry_abc123"]["capabilities"][0]["parameters"]["protocols"], ["hls"])

            # 5. POST /v1.0/user/devices/query
            q_resp = await YandexSkillQueryView(hass).post(
                _DummyRequest(
                    method="POST",
                    headers=auth_headers,
                    json_data={"devices": [{"id": "entry_abc123"}, {"id": "entry_abc123:ir"}, {"id": "entry_abc123:motion"}, {"id": "missing"}]},
                )
            )
            self.assertEqual(q_resp.status, 200)
            q_json = _read_json(q_resp)
            self.assertEqual(q_json["payload"]["devices"][0]["id"], "entry_abc123")
            self.assertFalse(q_json["payload"]["devices"][1]["capabilities"][0]["state"]["value"])
            self.assertEqual(q_json["payload"]["devices"][2]["properties"][0]["state"]["value"], "detected")
            self.assertEqual(q_json["payload"]["devices"][3]["error_code"], "DEVICE_NOT_FOUND")

            # Toggle night vision IR
            ir_resp = await YandexSkillActionView(hass).post(
                _DummyRequest(
                    method="POST",
                    headers=auth_headers,
                    json_data={
                        "payload": {
                            "devices": [
                                {
                                    "id": "entry_abc123:ir",
                                    "capabilities": [
                                        {
                                            "type": "devices.capabilities.on_off",
                                            "state": {"instance": "on", "value": True},
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                )
            )
            self.assertEqual(ir_resp.status, 200)
            self.assertTrue(coord.night_vision)

            # 6. POST /v1.0/user/devices/action (get_stream)
            act_resp = await YandexSkillActionView(hass).post(
                _DummyRequest(
                    method="POST",
                    headers=auth_headers,
                    json_data={
                        "payload": {
                            "devices": [
                                {
                                    "id": "entry_abc123",
                                    "capabilities": [
                                        {
                                            "type": "devices.capabilities.video_stream",
                                            "state": {"instance": "get_stream", "value": {"protocols": ["hls"]}},
                                        }
                                    ],
                                }
                            ]
                        }
                    },
                )
            )
            self.assertEqual(act_resp.status, 200)
            act_json = _read_json(act_resp)
            cap_state = act_json["payload"]["devices"][0]["capabilities"][0]["state"]
            self.assertEqual(cap_state["action_result"]["status"], "DONE")
            stream_url = cap_state["value"]["stream_url"]
            self.assertTrue(stream_url.startswith("https://home.davud.ru/api/adaptive_cam_bridge/entry_abc123/yandex/master.m3u8?token="))
            self.assertTrue(coord.engine.playback_started)

            # Verify token signed by persisted signer
            stream_token = parse_qs(urlparse(stream_url).query)["token"][0]

            # Test diagnostic variant stream URLs
            var_resp = await YandexSkillActionView(hass).post(
                _DummyRequest(
                    method="POST",
                    headers=auth_headers,
                    json_data={
                        "payload": {
                            "devices": [
                                {
                                    "id": "entry_abc123:v1_fast_direct",
                                    "capabilities": [
                                        {
                                            "type": "devices.capabilities.video_stream",
                                            "state": {"instance": "get_stream", "value": {"protocols": ["hls"]}},
                                        }
                                    ],
                                },
                                {
                                    "id": "entry_abc123:v5_master_plain",
                                    "capabilities": [
                                        {
                                            "type": "devices.capabilities.video_stream",
                                            "state": {"instance": "get_stream", "value": {"protocols": ["hls"]}},
                                        }
                                    ],
                                },
                            ]
                        }
                    },
                )
            )
            self.assertEqual(var_resp.status, 200)
            var_json = _read_json(var_resp)
            u1 = var_json["payload"]["devices"][0]["capabilities"][0]["state"]["value"]["stream_url"]
            u5 = var_json["payload"]["devices"][1]["capabilities"][0]["state"]["value"]["stream_url"]
            self.assertIn("/hls/fast/playlist.m3u8?token=", u1)
            self.assertIn("/yandex/master.m3u8?variant=plain&token=", u5)
            signer: SignedStreamToken = hass.data[DOMAIN]["token_signer"]
            self.assertTrue(signer.verify("entry_abc123", stream_token))

            # 7. Unlink
            u_resp = await YandexSkillUnlinkView(hass).post(_DummyRequest(method="POST", headers=auth_headers))
            self.assertEqual(u_resp.status, 200)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
