"""Local API client for Samsung Frame TVs (Tizen 2018+).

Talks to the TV over three local channels, with no cloud and no extra
Python dependencies (only aiohttp, which ships with Home Assistant):

* REST      http://<host>:8001/api/v2/                 power state, device info, app status
* WebSocket wss://<host>:8002/.../samsung.remote.control  remote keys, app launching
* WebSocket wss://<host>:8002/.../com.samsung.art-app     Art Mode get/set
* UPnP SOAP http://<host>:9197/upnp/control/RenderingControl1  absolute volume / mute
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import socket
import time
import uuid
from collections.abc import Callable
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

REST_PORT = 8001
WS_PORT = 8002
UPNP_PORT = 9197

REMOTE_CHANNEL = "samsung.remote.control"
ART_CHANNEL = "com.samsung.art-app"

EV_CONNECT = "ms.channel.connect"
EV_READY = "ms.channel.ready"
EV_UNAUTHORIZED = "ms.channel.unauthorized"
EV_TIMEOUT = "ms.channel.timeOut"
EV_D2D = "d2d_service_message"

# How long to wait for the art channel's "ready", which some TVs never send
READY_GRACE_SECONDS = 1.5
# A socket idle this long may be half-open (TV slept), so reconnect before sending
REMOTE_IDLE_SECONDS = 120
# Never leave a key stuck down if the release never arrives
MAX_HOLD_SECONDS = 15

RENDERING_CONTROL = "urn:schemas-upnp-org:service:RenderingControl:1"


class FrameTVError(Exception):
    """Generic communication failure."""


class FrameTVUnauthorized(FrameTVError):
    """The pairing prompt on the TV was denied or timed out."""


class FrameTVNoWelcome(FrameTVError):
    """The TV took the connection but never welcomed us.

    It does this while its Allow prompt is on screen, and briefly while waking.
    """


class FrameTV:
    """Async client for one Samsung Frame TV."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        token: str | None = None,
        client_name: str = "Home Assistant",
        on_new_token: Callable[[str], None] | None = None,
    ) -> None:
        self._session = session
        self.host = host
        self.token = token
        self._client_name = base64.b64encode(client_name.encode()).decode()
        self._on_new_token = on_new_token

        self._remote_ws: aiohttp.ClientWebSocketResponse | None = None
        self._remote_reader: asyncio.Task | None = None
        self._remote_used = 0.0
        self._held: dict[str, asyncio.Task] = {}
        self._remote_lock = asyncio.Lock()
        self._art_lock = asyncio.Lock()

    # ------------------------------------------------------------------ REST

    async def device_info(self, timeout: float = 3) -> dict[str, Any] | None:
        """Return /api/v2/ device info, or None if the TV is unreachable."""
        try:
            async with self._session.get(
                f"http://{self.host}:{REST_PORT}/api/v2/",
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def rest_launch(self, app_id: str) -> bool:
        """Launch an app over REST. The 2024 Frame ignores the websocket way."""
        try:
            async with self._session.post(
                f"http://{self.host}:{REST_PORT}/api/v2/applications/{app_id}",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                return resp.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def app_visible(self, app_id: str) -> bool | None:
        """Is the app in the foreground? None if the TV doesn't say."""
        try:
            async with self._session.get(
                f"http://{self.host}:{REST_PORT}/api/v2/applications/{app_id}",
                timeout=aiohttp.ClientTimeout(total=2),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
                return bool(data["visible"]) if "visible" in data else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    # ------------------------------------------------------------- websocket

    def _ws_url(self, channel: str) -> str:
        url = (
            f"wss://{self.host}:{WS_PORT}/api/v2/channels/{channel}"
            f"?name={self._client_name}"
        )
        if self.token:
            url += f"&token={self.token}"
        return url

    async def _open_channel(
        self, channel: str, timeout: float, wait_ready: bool
    ) -> aiohttp.ClientWebSocketResponse:
        """Open a channel and complete the Samsung handshake."""
        try:
            async with asyncio.timeout(8):
                ws = await self._session.ws_connect(
                    self._ws_url(channel),
                    ssl=False,
                    timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=5),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise FrameTVError(f"Cannot connect to {self.host}: {err}") from err

        connected = False
        try:
            async with asyncio.timeout(timeout):
                while True:
                    msg = await ws.receive()
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        raise FrameTVError(f"Channel closed during handshake: {msg.type}")
                    data = json.loads(msg.data)
                    event = data.get("event")
                    _LOGGER.debug("%s handshake: %s", channel, event)
                    if event in (EV_UNAUTHORIZED, EV_TIMEOUT):
                        raise FrameTVUnauthorized(event)
                    if event == EV_CONNECT:
                        new_token = (data.get("data") or {}).get("token")
                        if new_token and new_token != self.token:
                            self.token = new_token
                            if self._on_new_token:
                                self._on_new_token(new_token)
                        connected = True
                        if not wait_ready:
                            return ws
                    elif event == EV_READY and connected:
                        return ws
        except TimeoutError as err:
            await ws.close()
            error = FrameTVError if connected else FrameTVNoWelcome
            raise error("The TV did not answer in time") from err
        except BaseException:
            await ws.close()
            raise

    async def pair(self, timeout: float = 30) -> str | None:
        """Connect once so the TV shows its 'Allow' prompt. Returns the token."""
        ws = await self._open_channel(REMOTE_CHANNEL, timeout, wait_ready=False)
        await ws.close()
        return self.token

    async def _ensure_remote(self) -> aiohttp.ClientWebSocketResponse:
        if self._remote_ws is not None:
            idle = time.monotonic() - self._remote_used
            if not self._remote_ws.closed and idle < REMOTE_IDLE_SECONDS:
                return self._remote_ws
            await self._close_remote()
        ws = await self._open_channel(REMOTE_CHANNEL, 10, wait_ready=False)
        self._remote_ws = ws
        self._remote_reader = asyncio.create_task(self._drain(ws))
        return ws

    async def _drain(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Read and discard incoming messages so the socket stays healthy."""
        with contextlib.suppress(Exception):
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    _LOGGER.debug("remote event: %s", msg.data[:200])

    async def _send_remote(self, payload: dict[str, Any]) -> None:
        """Send one payload on the remote channel, reconnecting once if needed."""
        async with self._remote_lock:
            for attempt in (1, 2):
                try:
                    ws = await self._ensure_remote()
                    await ws.send_str(json.dumps(payload))
                    self._remote_used = time.monotonic()
                    return
                except (aiohttp.ClientError, ConnectionResetError, RuntimeError) as err:
                    await self._close_remote()
                    if attempt == 2:
                        raise FrameTVError(str(err)) from err

    async def _close_remote(self) -> None:
        if self._remote_ws is not None:
            with contextlib.suppress(Exception):
                await self._remote_ws.close()
        if self._remote_reader is not None:
            self._remote_reader.cancel()
        self._remote_ws = None
        self._remote_reader = None

    @staticmethod
    def _key(cmd: str, key: str) -> dict[str, Any]:
        return {
            "method": "ms.remote.control",
            "params": {
                "Cmd": cmd,
                "DataOfCmd": key,
                "Option": "false",
                "TypeOfRemote": "SendRemoteKey",
            },
        }

    async def send_key(self, key: str, hold: float | None = None) -> None:
        """Click a remote key, or press-and-hold it for `hold` seconds."""
        if not hold:
            await self._send_remote(self._key("Click", self.normalize_key(key)))
            return
        await self.key_down(key)
        try:
            await asyncio.sleep(min(hold, MAX_HOLD_SECONDS))
        finally:
            # Always let go, even if the script that asked for this was stopped.
            await asyncio.shield(self.key_up(key))

    @staticmethod
    def normalize_key(key: str) -> str:
        key = key.strip().upper()
        return key if key.startswith("KEY_") else f"KEY_{key}"

    async def key_down(self, key: str) -> None:
        """Press a key and keep it down until key_up (or the safety timeout)."""
        key = self.normalize_key(key)
        if old := self._held.pop(key, None):
            old.cancel()
        await self._send_remote(self._key("Press", key))
        self._held[key] = asyncio.create_task(self._auto_release(key))

    async def key_up(self, key: str) -> None:
        """Let go of a key."""
        key = self.normalize_key(key)
        if guard := self._held.pop(key, None):
            guard.cancel()
        await self._send_remote(self._key("Release", key))

    async def _auto_release(self, key: str) -> None:
        await asyncio.sleep(MAX_HOLD_SECONDS + 1)
        self._held.pop(key, None)
        _LOGGER.warning("%s was held too long, releasing it", key)
        with contextlib.suppress(FrameTVError):
            await self._send_remote(self._key("Release", key))

    async def send_text(self, text: str, submit: bool = False) -> None:
        """Type into the text box that is focused on the TV, replacing its text."""
        await self._send_remote(
            {
                "method": "ms.remote.control",
                "params": {
                    "Cmd": base64.b64encode(text.encode()).decode(),
                    "DataOfCmd": "base64",
                    "TypeOfRemote": "SendInputString",
                },
            }
        )
        if submit:
            await asyncio.sleep(0.3)
            await self._send_remote(
                {
                    "method": "ms.remote.control",
                    "params": {"TypeOfRemote": "SendInputEnd"},
                }
            )

    async def launch_app(self, app_id: str, native: bool = False) -> None:
        await self._send_remote(
            {
                "method": "ms.channel.emit",
                "params": {
                    "event": "ed.apps.launch",
                    "to": "host",
                    "data": {
                        "action_type": "NATIVE_LAUNCH" if native else "DEEP_LINK",
                        "appId": app_id,
                        "metaTag": "",
                    },
                },
            }
        )

    # -------------------------------------------------------------- art mode

    async def _art_request(self, request: dict[str, Any], timeout: float = 6) -> dict:
        async with self._art_lock:
            ws = await self._open_channel(ART_CHANNEL, timeout, wait_ready=False)
            try:
                await self._await_ready(ws)
                req_id = str(uuid.uuid4())
                payload = {**request, "id": req_id, "request_id": req_id}
                await ws.send_str(
                    json.dumps(
                        {
                            "method": "ms.channel.emit",
                            "params": {
                                "event": "art_app_request",
                                "to": "host",
                                "data": json.dumps(payload),
                            },
                        }
                    )
                )
                async with asyncio.timeout(timeout):
                    while True:
                        msg = await ws.receive()
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            raise FrameTVError("Art channel closed")
                        frame = json.loads(msg.data)
                        _LOGGER.debug("art reply: %s", msg.data[:300])
                        if frame.get("event") != EV_D2D:
                            continue
                        data = frame.get("data") or {}
                        if isinstance(data, str):
                            try:
                                data = json.loads(data)
                            except ValueError:
                                continue
                        if data.get("request_id", data.get("id")) != req_id:
                            continue
                        if data.get("event") == "error":
                            raise FrameTVError(f"Art request failed: {data}")
                        return data
            except asyncio.TimeoutError as err:
                raise FrameTVError("Art request timed out") from err
            except (aiohttp.ClientError, ConnectionResetError, ValueError) as err:
                raise FrameTVError(f"Art request failed: {err}") from err
            finally:
                await ws.close()

    @staticmethod
    async def _await_ready(ws: aiohttp.ClientWebSocketResponse) -> None:
        """Give the art channel a moment to say it is ready, then go on anyway."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READY_GRACE_SECONDS
        while (left := deadline - loop.time()) > 0:
            try:
                # receive(timeout=) leaves the socket usable when it runs out
                msg = await ws.receive(timeout=left)
            except TimeoutError:
                return
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise FrameTVError("Art channel closed")
            if json.loads(msg.data).get("event") == EV_READY:
                return

    async def get_art_mode(self) -> bool:
        data = await self._art_request({"request": "get_artmode_status"})
        return str(data.get("value", "")).lower() == "on"

    async def set_art_mode(self, on: bool) -> None:
        await self._art_request(
            {"request": "set_artmode_status", "value": "on" if on else "off"}
        )

    # ------------------------------------------------------------------ UPnP

    async def _soap(self, action: str, args: str = "") -> str | None:
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{RENDERING_CONTROL}">'
            f"<InstanceID>0</InstanceID><Channel>Master</Channel>{args}"
            f"</u:{action}></s:Body></s:Envelope>"
        )
        try:
            async with self._session.post(
                f"http://{self.host}:{UPNP_PORT}/upnp/control/RenderingControl1",
                data=body,
                headers={
                    "Content-Type": 'text/xml; charset="utf-8"',
                    "SOAPACTION": f'"{RENDERING_CONTROL}#{action}"',
                },
                timeout=aiohttp.ClientTimeout(total=3),
            ) as resp:
                if resp.status != 200:
                    return None
                return await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    async def get_volume(self) -> int | None:
        text = await self._soap("GetVolume")
        match = text and re.search(r"<CurrentVolume>(\d+)</CurrentVolume>", text)
        return int(match.group(1)) if match else None

    async def set_volume(self, level: int) -> bool:
        level = max(0, min(100, int(level)))
        return await self._soap("SetVolume", f"<DesiredVolume>{level}</DesiredVolume>") is not None

    async def get_mute(self) -> bool | None:
        text = await self._soap("GetMute")
        match = text and re.search(r"<CurrentMute>(\d)</CurrentMute>", text)
        return match.group(1) == "1" if match else None

    async def set_mute(self, mute: bool) -> bool:
        return (
            await self._soap("SetMute", f"<DesiredMute>{1 if mute else 0}</DesiredMute>")
            is not None
        )

    # ----------------------------------------------------------------- power

    @staticmethod
    def wake_on_lan(mac: str, broadcast: str = "255.255.255.255") -> None:
        mac_bytes = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", mac))
        if len(mac_bytes) != 6:
            return
        packet = b"\xff" * 6 + mac_bytes * 16
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(packet, (broadcast, 9))

    async def close(self) -> None:
        for guard in self._held.values():
            guard.cancel()
        self._held.clear()
        await self._close_remote()
