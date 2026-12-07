"""Lightweight async ONVIF Profile S/T & PullPoint event client."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import logging
import os
import xml.etree.ElementTree as ET

import aiohttp

from .camera_profiles import StreamProfile, inject_credentials

_LOGGER = logging.getLogger(__name__)

SOAP_ENV_NS = "http://www.w3.org/2003/05/soap-envelope"
WSSE_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
TRT_NS = "http://www.onvif.org/ver10/media/wsdl"
TT_NS = "http://www.onvif.org/ver10/schema"
TEV_NS = "http://www.onvif.org/ver10/events/wsdl"
TPTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
TIMG_NS = "http://www.onvif.org/ver20/imaging/wsdl"


@dataclass(slots=True)
class OnvifDiscoveryResult:
    """Discovered ONVIF streams and capabilities."""

    profiles: list[StreamProfile]
    snapshot_url: str | None = None
    event_supported: bool = False
    imaging_supported: bool = False


class AsyncOnvifClient:
    """Minimal, dependency-free ONVIF Profile S/T & PullPoint client."""

    def __init__(
        self,
        host: str,
        port: int = 80,
        username: str = "",
        password: str = "",
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self._external_session = session
        self._own_session: aiohttp.ClientSession | None = None
        self.base_url = f"http://{host}:{port}"
        self.media_url = f"{self.base_url}/onvif/media_service"
        self.event_url = f"{self.base_url}/onvif/event_service"
        self.imaging_url = f"{self.base_url}/onvif/imaging_service"
        self._subscription_url: str | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._external_session is not None:
            return self._external_session
        if self._own_session is None or self._own_session.closed:
            timeout = aiohttp.ClientTimeout(total=6)
            self._own_session = aiohttp.ClientSession(timeout=timeout)
        return self._own_session

    async def close(self) -> None:
        if self._own_session is not None and not self._own_session.closed:
            await self._own_session.close()
            self._own_session = None

    def _build_wsse_header(self) -> str:
        if not self.username:
            return ""
        nonce_raw = os.urandom(16)
        nonce_b64 = base64.b64encode(nonce_raw).decode("ascii")
        created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        digest_src = nonce_raw + created.encode("utf-8") + (self.password or "").encode("utf-8")
        digest_b64 = base64.b64encode(hashlib.sha1(digest_src).digest()).decode("ascii")
        return (
            f'<s:Header>'
            f'<Security s:mustUnderstand="1" xmlns="{WSSE_NS}">'
            f'<UsernameToken>'
            f'<Username>{self.username}</Username>'
            f'<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{digest_b64}</Password>'
            f'<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{nonce_b64}</Nonce>'
            f'<Created xmlns="{WSU_NS}">{created}</Created>'
            f'</UsernameToken>'
            f'</Security>'
            f'</s:Header>'
        )

    async def _soap_call(self, url: str, body_xml: str, timeout_sec: float = 5.0) -> ET.Element | None:
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>'
            f'<s:Envelope xmlns:s="{SOAP_ENV_NS}" '
            f'xmlns:trt="{TRT_NS}" xmlns:tt="{TT_NS}" '
            f'xmlns:tev="{TEV_NS}" xmlns:timg="{TIMG_NS}">'
            f'{self._build_wsse_header()}'
            f'<s:Body>{body_xml}</s:Body>'
            f'</s:Envelope>'
        )
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        session = await self._get_session()
        try:
            async with session.post(
                url,
                data=envelope.encode("utf-8"),
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_sec),
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    _LOGGER.debug("ONVIF SOAP HTTP %s from %s: %s", resp.status, url, text[:300])
                    return None
                return ET.fromstring(text)
        except Exception as err:
            _LOGGER.debug("ONVIF SOAP error calling %s: %s", url, err)
            return None

    async def discover_capabilities(self) -> None:
        """Query ONVIF GetCapabilities to learn exact media/event/imaging URLs."""
        body = (
            '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl">'
            '<Category>All</Category>'
            '</GetCapabilities>'
        )
        for endpoint in (f"{self.base_url}/onvif/device_service", f"{self.base_url}/onvif/devices"):
            root = await self._soap_call(endpoint, body)
            if root is None:
                continue
            for tag, attr in (("Media", "media_url"), ("Events", "event_url"), ("Imaging", "imaging_url")):
                elem = root.find(f".//{{{TT_NS}}}{tag}/{{{TT_NS}}}XAddr")
                if elem is not None and elem.text:
                    setattr(self, attr, elem.text.strip())
            return

    async def discover_streams(self) -> OnvifDiscoveryResult:
        """Discover all ONVIF media profiles and RTSP/Snapshot URIs."""
        await self.discover_capabilities()
        root = await self._soap_call(self.media_url, "<trt:GetProfiles/>")
        if root is None:
            return OnvifDiscoveryResult(profiles=[])

        profiles: list[StreamProfile] = []
        first_snapshot: str | None = None

        for idx, prof_elem in enumerate(root.findall(f".//{{{TRT_NS}}}Profiles")):
            token = prof_elem.attrib.get("token", f"profile_{idx}")
            name_elem = prof_elem.find(f"{{{TT_NS}}}Name")
            name = name_elem.text.strip() if name_elem is not None and name_elem.text else token

            venc = prof_elem.find(f"{{{TT_NS}}}VideoEncoderConfiguration")
            width = height = bitrate = 0
            fps = 0.0
            codec = ""
            if venc is not None:
                enc_elem = venc.find(f"{{{TT_NS}}}Encoding")
                if enc_elem is not None and enc_elem.text:
                    codec = enc_elem.text.strip().lower()
                res_elem = venc.find(f"{{{TT_NS}}}Resolution")
                if res_elem is not None:
                    w_el = res_elem.find(f"{{{TT_NS}}}Width")
                    h_el = res_elem.find(f"{{{TT_NS}}}Height")
                    width = int(w_el.text) if w_el is not None and w_el.text else 0
                    height = int(h_el.text) if h_el is not None and h_el.text else 0
                rate_elem = venc.find(f"{{{TT_NS}}}RateControl")
                if rate_elem is not None:
                    fps_el = rate_elem.find(f"{{{TT_NS}}}FrameRateLimit")
                    br_el = rate_elem.find(f"{{{TT_NS}}}BitrateLimit")
                    fps = float(fps_el.text) if fps_el is not None and fps_el.text else 0.0
                    bitrate = int(br_el.text) if br_el is not None and br_el.text else 0

            aenc = prof_elem.find(f"{{{TT_NS}}}AudioEncoderConfiguration")
            audio_codec = ""
            has_audio = aenc is not None
            if aenc is not None:
                ac_el = aenc.find(f"{{{TT_NS}}}Encoding")
                if ac_el is not None and ac_el.text:
                    audio_codec = ac_el.text.strip().lower()

            uri = await self._get_stream_uri(token)
            if not uri:
                continue
            snap_uri = await self._get_snapshot_uri(token)
            if snap_uri and not first_snapshot:
                first_snapshot = snap_uri

            profiles.append(
                StreamProfile(
                    name=name,
                    url=inject_credentials(uri, self.username, self.password),
                    tier="custom",
                    protocol="rtsp",
                    width=width,
                    height=height,
                    fps=fps,
                    video_codec=codec,
                    audio_codec=audio_codec,
                    bitrate_kbps=bitrate,
                    has_audio=has_audio,
                    onvif_token=token,
                    snapshot_url=snap_uri or "",
                )
            )

        return OnvifDiscoveryResult(
            profiles=profiles,
            snapshot_url=first_snapshot,
            event_supported=bool(profiles),
            imaging_supported=bool(profiles),
        )

    async def _get_stream_uri(self, profile_token: str) -> str | None:
        body = (
            "<trt:GetStreamUri>"
            "<trt:StreamSetup>"
            "<tt:Stream>RTP-Unicast</tt:Stream>"
            "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport>"
            "</trt:StreamSetup>"
            f"<trt:ProfileToken>{profile_token}</trt:ProfileToken>"
            "</trt:GetStreamUri>"
        )
        root = await self._soap_call(self.media_url, body)
        if root is None:
            return None
        uri_el = root.find(f".//{{{TT_NS}}}Uri")
        return uri_el.text.strip() if uri_el is not None and uri_el.text else None

    async def _get_snapshot_uri(self, profile_token: str) -> str | None:
        body = (
            "<trt:GetSnapshotUri>"
            f"<trt:ProfileToken>{profile_token}</trt:ProfileToken>"
            "</trt:GetSnapshotUri>"
        )
        root = await self._soap_call(self.media_url, body)
        if root is None:
            return None
        uri_el = root.find(f".//{{{TT_NS}}}Uri")
        if uri_el is not None and uri_el.text:
            return inject_credentials(uri_el.text.strip(), self.username, self.password)
        return None

    async def ensure_pull_point(self) -> bool:
        """Create an ONVIF PullPoint subscription for motion & smart AI events."""
        if self._subscription_url:
            return True
        body = (
            "<tev:CreatePullPointSubscription>"
            "<tev:InitialTerminationTime>PT600S</tev:InitialTerminationTime>"
            "</tev:CreatePullPointSubscription>"
        )
        root = await self._soap_call(self.event_url, body)
        if root is None:
            return False
        addr_el = root.find(".//{http://www.w3.org/2005/08/addressing}Address")
        if addr_el is not None and addr_el.text:
            self._subscription_url = addr_el.text.strip()
            return True
        return False

    async def pull_motion_events(self) -> tuple[bool | None, list[str]]:
        """Poll ONVIF PullPoint for motion / smart AI events.

        Returns (motion_state_or_None_if_no_change, list_of_event_topics).
        """
        if not await self.ensure_pull_point():
            return None, []

        body = (
            "<tev:PullMessages>"
            "<tev:Timeout>PT2S</tev:Timeout>"
            "<tev:MessageLimit>20</tev:MessageLimit>"
            "</tev:PullMessages>"
        )
        root = await self._soap_call(self._subscription_url or self.event_url, body, timeout_sec=4.0)
        if root is None:
            # Reset subscription so it re-subscribes on next cycle
            self._subscription_url = None
            return None, []

        motion_state: bool | None = None
        topics: list[str] = []

        for notif in root.findall(".//{http://docs.oasis-open.org/wsn/b-2}NotificationMessage"):
            topic_el = notif.find(".//{http://docs.oasis-open.org/wsn/b-2}Topic")
            topic_text = (topic_el.text or "").strip() if topic_el is not None else ""
            if topic_text:
                topics.append(topic_text)

            topic_lower = topic_text.lower()
            is_motion_topic = any(
                kw in topic_lower
                for kw in ("motion", "cellmotion", "linedetector", "fielddetector", "intrusion", "human", "vehicle")
            )
            if not is_motion_topic:
                continue

            for item in notif.findall(f".//{{{TT_NS}}}SimpleItem"):
                name = item.attrib.get("Name", "")
                val = item.attrib.get("Value", "").lower()
                if name in {"IsMotion", "State", "LogicalState", "Active"}:
                    if val in {"true", "1"}:
                        motion_state = True
                    elif val in {"false", "0"} and motion_state is None:
                        motion_state = False

        return motion_state, topics

    async def set_night_vision_ir(self, video_source_token: str, enabled: bool) -> bool:
        """Toggle IR cut filter mode (AUTO/ON vs OFF) via ONVIF Imaging service."""
        ir_mode = "AUTO" if enabled else "OFF"
        body = (
            "<timg:SetImagingSettings>"
            f"<timg:VideoSourceToken>{video_source_token}</timg:VideoSourceToken>"
            "<timg:ImagingSettings>"
            f"<tt:IrCutFilter>{ir_mode}</tt:IrCutFilter>"
            "</timg:ImagingSettings>"
            "</timg:SetImagingSettings>"
        )
        root = await self._soap_call(self.imaging_url, body)
        return root is not None
