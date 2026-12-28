"""A pretend Frame TV on localhost."""
import asyncio, base64, json, pathlib, ssl, subprocess
import custom_components
import pytest
from aiohttp import web, WSMsgType


# The test plugin has its own custom_components package; add ours to it
_ours = str(pathlib.Path(__file__).parent.parent / "custom_components")
if _ours not in custom_components.__path__:
    custom_components.__path__ = [_ours, *custom_components.__path__]


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    yield


@pytest.fixture
def mock_bluetooth_adapters():
    """Not needed here, and the stock fixture breaks with newer habluetooth."""
    yield


class FakeTV:
    def __init__(self):
        self.power = "on"; self.art = "off"; self.sent = []; self.conns = 0
        self.visible = None; self.rest_launched = []; self.launch_works = True; self.rest_ok = True; self.typed = []; self.prompt_quietly = self.forgot = self.allow = False; self.prompts = 0; self.says_ready = True; self.ws = []

    async def info(self, r):
        if self.power == "gone":
            r.transport.abort(); return web.Response()
        return web.json_response({"id": "x", "device": {"PowerState": self.power, "FrameTVSupport": "true",
            "modelName": "QN43", "wifiMac": "02:00:00:00:00:01", "duid": "uuid:tv"}})

    async def app(self, r):
        a = r.match_info["a"]
        if r.method == "POST":
            if not self.rest_ok: return web.Response(status=404)
            self.rest_launched.append(a); self.visible = a; return web.json_response({})
        return web.json_response({"id": a, "visible": self.visible == a})

    async def channel(self, r):
        ws = web.WebSocketResponse(); await ws.prepare(r); self.ws.append(ws)
        art = r.match_info["c"] == "com.samsung.art-app"
        if not art: self.conns += 1
        if self.forgot and r.query.get("token") != "new":
            self.prompts += 1
            if not self.allow and self.prompt_quietly: await asyncio.sleep(1); return ws
            if not self.allow: await ws.send_json({"event": "ms.channel.timeOut"}); return ws
        await ws.send_json({"event": "ms.channel.connect", "data": {"token": "new" if self.forgot else "tok"}})
        if art and self.says_ready: await ws.send_json({"event": "ms.channel.ready"})
        async for m in ws:
            if m.type != WSMsgType.TEXT: continue
            d = json.loads(m.data); p = d["params"]
            if art:
                q = json.loads(p["data"])
                if q["request"] == "set_artmode_status": self.art = q["value"]
                await ws.send_json({"event": "d2d_service_message", "data": json.dumps({"request_id": q["request_id"], "value": self.art})})
            elif p.get("TypeOfRemote") == "SendInputString":
                self.typed.append(base64.b64decode(p["Cmd"]).decode())
            elif p.get("TypeOfRemote") == "SendInputEnd": self.typed.append("<end>")
            elif d["method"] == "ms.remote.control":
                self.sent.append((p["Cmd"], p["DataOfCmd"]))
                if p["DataOfCmd"] == "KEY_POWER" and self.power == "standby": self.power = "on"
            else:
                a = p["data"]["appId"]; self.sent.append(("launch", a))
                if self.launch_works: self.visible = a
        return ws


@pytest.fixture
async def tv(socket_enabled, tmp_path, monkeypatch):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", tmp_path/"k", "-out", tmp_path/"c", "-subj", "/CN=tv"], check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(tmp_path/"c", tmp_path/"k")
    t = FakeTV(); app = web.Application()
    app.router.add_get("/api/v2/", t.info)
    app.router.add_route("*", "/api/v2/applications/{a}", t.app)
    app.router.add_get("/api/v2/channels/{c}", t.channel)
    run = web.AppRunner(app, shutdown_timeout=0.1); await run.setup()
    s1 = web.TCPSite(run, "127.0.0.1", 0); await s1.start()
    s2 = web.TCPSite(run, "127.0.0.1", 0, ssl_context=ctx); await s2.start()
    import custom_components.samsung_frame.api as api
    monkeypatch.setattr(api, "REST_PORT", s1._server.sockets[0].getsockname()[1])
    monkeypatch.setattr(api, "WS_PORT", s2._server.sockets[0].getsockname()[1])
    yield t
    for w in t.ws: await w.close()
    await run.cleanup()
