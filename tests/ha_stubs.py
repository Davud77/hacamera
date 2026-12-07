"""Minimal Home Assistant & optional dependency stubs for standalone unittest execution."""
from __future__ import annotations

import hashlib
import hmac
import os
import sys
import types


def install_stubs() -> None:
    """Install lightweight stubs for aiohttp, cryptography, voluptuous, and homeassistant if missing."""
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    if "voluptuous" not in sys.modules:
        vol = types.ModuleType("voluptuous")

        class Schema:
            def __init__(self, schema):
                self.schema = schema

        vol.Schema = Schema
        vol.Required = lambda k, default=None: k
        vol.Optional = lambda k, default=None: k
        vol.In = lambda v: v
        vol.Coerce = lambda t: t
        vol.All = lambda *a: a[0]
        vol.Range = lambda **kw: kw
        sys.modules["voluptuous"] = vol

    if "homeassistant" not in sys.modules:
        ha = types.ModuleType("homeassistant")
        cfg_entries = types.ModuleType("homeassistant.config_entries")
        core = types.ModuleType("homeassistant.core")
        data_flow = types.ModuleType("homeassistant.data_entry_flow")
        helpers = types.ModuleType("homeassistant.helpers")
        aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
        dispatcher = types.ModuleType("homeassistant.helpers.dispatcher")
        event = types.ModuleType("homeassistant.helpers.event")
        dev_reg = types.ModuleType("homeassistant.helpers.device_registry")
        ent_plat = types.ModuleType("homeassistant.helpers.entity_platform")
        components = types.ModuleType("homeassistant.components")
        cam_mod = types.ModuleType("homeassistant.components.camera")
        bs_mod = types.ModuleType("homeassistant.components.binary_sensor")
        sel_mod = types.ModuleType("homeassistant.components.select")
        sw_mod = types.ModuleType("homeassistant.components.switch")
        sen_mod = types.ModuleType("homeassistant.components.sensor")
        http_mod = types.ModuleType("homeassistant.components.http")
        const_mod = types.ModuleType("homeassistant.const")

        class _Dummy:
            def __init__(self, *a, **kw):
                pass

            def __init_subclass__(cls, **kwargs):
                super().__init_subclass__()

        cfg_entries.ConfigEntry = _Dummy
        cfg_entries.ConfigFlow = _Dummy
        cfg_entries.OptionsFlow = _Dummy
        cfg_entries.ConfigFlowResult = dict
        core.HomeAssistant = _Dummy
        core.ServiceCall = _Dummy
        core.Event = _Dummy
        core.callback = lambda f: f
        data_flow.FlowResult = dict
        aiohttp_client.async_get_clientsession = lambda hass: None
        dispatcher.async_dispatcher_send = lambda *a, **kw: None
        dispatcher.async_dispatcher_connect = lambda *a, **kw: (lambda: None)
        event.async_track_state_change_event = lambda *a, **kw: (lambda: None)
        event.async_track_time_interval = lambda *a, **kw: (lambda: None)
        dev_reg.DeviceInfo = dict
        ent_plat.AddEntitiesCallback = object
        cam_mod.Camera = _Dummy
        cam_mod.CameraEntityFeature = types.SimpleNamespace(STREAM=1)
        bs_mod.BinarySensorEntity = _Dummy
        bs_mod.BinarySensorDeviceClass = types.SimpleNamespace(MOTION="motion", CONNECTIVITY="connectivity")
        sel_mod.SelectEntity = _Dummy
        sw_mod.SwitchEntity = _Dummy
        sen_mod.SensorEntity = _Dummy
        sen_mod.SensorStateClass = types.SimpleNamespace(MEASUREMENT="measurement")
        http_mod.HomeAssistantView = object
        const_mod.UnitOfTime = types.SimpleNamespace(MILLISECONDS="ms")

        for name, mod in (
            ("homeassistant", ha),
            ("homeassistant.config_entries", cfg_entries),
            ("homeassistant.core", core),
            ("homeassistant.data_entry_flow", data_flow),
            ("homeassistant.helpers", helpers),
            ("homeassistant.helpers.aiohttp_client", aiohttp_client),
            ("homeassistant.helpers.dispatcher", dispatcher),
            ("homeassistant.helpers.event", event),
            ("homeassistant.helpers.device_registry", dev_reg),
            ("homeassistant.helpers.entity_platform", ent_plat),
            ("homeassistant.components", components),
            ("homeassistant.components.camera", cam_mod),
            ("homeassistant.components.binary_sensor", bs_mod),
            ("homeassistant.components.select", sel_mod),
            ("homeassistant.components.switch", sw_mod),
            ("homeassistant.components.sensor", sen_mod),
            ("homeassistant.components.http", http_mod),
            ("homeassistant.const", const_mod),
        ):
            sys.modules[name] = mod

    if "aiohttp" not in sys.modules:
        aiohttp = types.ModuleType("aiohttp")

        class _ClientTimeout:
            def __init__(self, total=None):
                self.total = total

        class _BasicAuth:
            def __init__(self, login, password=""):
                self.login = login
                self.password = password

        class _ClientSession:
            closed = False

            async def close(self):
                self.closed = True

        class _Response:
            def __init__(self, text=None, body=None, content_type="text/plain", status=200, headers=None):
                self.text = text
                self.body = body
                self.content_type = content_type
                self.status = status
                self.headers = headers or {}

        def _json_response(data, status=200):
            return _Response(body=data, content_type="application/json", status=status)

        web = types.ModuleType("aiohttp.web")
        web.Response = _Response
        web.StreamResponse = _Response
        web.json_response = _json_response
        web.Request = object

        aiohttp.ClientTimeout = _ClientTimeout
        aiohttp.BasicAuth = _BasicAuth
        aiohttp.ClientSession = _ClientSession
        aiohttp.web = web
        sys.modules["aiohttp"] = aiohttp
        sys.modules["aiohttp.web"] = web

    if "cryptography" not in sys.modules:
        crypto = types.ModuleType("cryptography")
        hazmat = types.ModuleType("cryptography.hazmat")
        prims = types.ModuleType("cryptography.hazmat.primitives")
        hashes = types.ModuleType("cryptography.hazmat.primitives.hashes")
        ciphers = types.ModuleType("cryptography.hazmat.primitives.ciphers")
        aead = types.ModuleType("cryptography.hazmat.primitives.ciphers.aead")
        kdf = types.ModuleType("cryptography.hazmat.primitives.kdf")
        hkdf_mod = types.ModuleType("cryptography.hazmat.primitives.kdf.hkdf")

        class SHA512:
            name = "sha512"

        class HKDF:
            def __init__(self, algorithm, length, salt, info):
                self.length = length
                self.salt = salt or b"\x00" * 64
                self.info = info or b""

            def derive(self, ikm: bytes) -> bytes:
                prk = hmac.new(self.salt, ikm, hashlib.sha512).digest()
                t = b""
                okm = bytearray()
                i = 1
                while len(okm) < self.length:
                    t = hmac.new(prk, t + self.info + bytes([i]), hashlib.sha512).digest()
                    okm.extend(t)
                    i += 1
                return bytes(okm[: self.length])

        class ChaCha20Poly1305:
            def __init__(self, key: bytes):
                if len(key) != 32:
                    raise ValueError("Key must be 32 bytes")
                self.key = key

            def encrypt(self, nonce: bytes, data: bytes, aad: bytes | None = None) -> bytes:
                stream = self._keystream(nonce, len(data))
                ct = bytes(a ^ b for a, b in zip(data, stream))
                tag = hmac.new(self.key, (aad or b"") + nonce + ct, hashlib.sha256).digest()[:16]
                return ct + tag

            def decrypt(self, nonce: bytes, data: bytes, aad: bytes | None = None) -> bytes:
                ct, tag = data[:-16], data[-16:]
                expected = hmac.new(self.key, (aad or b"") + nonce + ct, hashlib.sha256).digest()[:16]
                if not hmac.compare_digest(tag, expected):
                    raise ValueError("Invalid tag")
                stream = self._keystream(nonce, len(ct))
                return bytes(a ^ b for a, b in zip(ct, stream))

            def _keystream(self, nonce: bytes, length: int) -> bytes:
                out = bytearray()
                ctr = 0
                while len(out) < length:
                    out.extend(hashlib.sha256(self.key + nonce + ctr.to_bytes(4, "little")).digest())
                    ctr += 1
                return bytes(out[:length])

        hashes.SHA512 = SHA512
        hkdf_mod.HKDF = HKDF
        aead.ChaCha20Poly1305 = ChaCha20Poly1305
        sys.modules["cryptography"] = crypto
        sys.modules["cryptography.hazmat"] = hazmat
        sys.modules["cryptography.hazmat.primitives"] = prims
        sys.modules["cryptography.hazmat.primitives.hashes"] = hashes
        sys.modules["cryptography.hazmat.primitives.ciphers"] = ciphers
        sys.modules["cryptography.hazmat.primitives.ciphers.aead"] = aead
        sys.modules["cryptography.hazmat.primitives.kdf"] = kdf
        sys.modules["cryptography.hazmat.primitives.kdf.hkdf"] = hkdf_mod
