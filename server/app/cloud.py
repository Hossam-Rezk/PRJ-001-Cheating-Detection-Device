"""ExamGuard on Vercel: the same detection pipeline, without a laptop.

    car  --wss /api/car-->  this function (features, model, alerts)
                              |  live data, drive commands
                              v
                        Supabase Realtime  <-->  dashboard in any browser

A function instance only lives as long as the car's connection (5 minutes at most
on Vercel's free plan), so each car's state is kept in Supabase and picked up again
on the next connection. A car is identified by its code, a random secret made on the
car: whoever has the code can see and drive that car.
"""
import asyncio
import hashlib
import json
import os
import re
import time
import uuid

import httpx
import websockets
from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import hub as hubmod
from .config import STATIC_DIR
from .hub import Hub
from .modelstore import ModelStore

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
SERVER_SECRET = os.environ.get("EXAMGUARD_SERVER_SECRET", "").strip()

SESSION_S = 240          # ask the car to reconnect after this, once it is standing still...
SESSION_MAX_S = 280      # ...or at the latest here (Vercel ends the function at 300 s)
FRAME_PUSH_S = 0.24      # dashboard gets ~4 of the car's ~10 frames a second
MAP_PUSH_S = 2.0
VIEWER_TIMEOUT_S = 25    # dashboards say "here" every 10 s; nobody watching = only alerts sent
SAVE_EVERY_S = 10
hubmod.DRIVE_HOLD_S = 0.55   # internet jitter; the car's own 0.6 s dead-man stop still applies

MODELS = ModelStore(portable=True)   # read-only, shared by every car on this instance


# -- car code -------------------------------------------------------------------
def clean_code(code):
    """'abcd-efgh-jkmn' -> 'ABCDEFGHJKMN', or None when it cannot be a car code."""
    code = re.sub(r"[\s-]", "", str(code or "")).upper()
    return code if re.fullmatch(r"[A-Z0-9]{12}", code) else None


def car_id(code):
    return hashlib.sha256(f"examguard-car:{code}".encode()).hexdigest()


def car_topic(code):
    """Realtime channel name: as hard to guess as the code (app.js derives it too)."""
    return "examguard-" + hashlib.sha256(f"examguard-live:{code}".encode()).hexdigest()


# -- Supabase -------------------------------------------------------------------
_http = None


async def _rpc(fn, **args):
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=6)
    r = await _http.post(f"{SUPABASE_URL}/rest/v1/rpc/{fn}", headers={"apikey": SUPABASE_KEY},
                         json={"p_secret": SERVER_SECRET, **args})
    r.raise_for_status()
    return r.json()


async def load_state(code, session=None):
    return await _rpc("examguard_load", p_id=car_id(code), p_session=session)


async def save_state(code, state, session=None):
    return await _rpc("examguard_save", p_id=car_id(code), p_state=json.loads(json.dumps(state, default=float)),
                      p_session=session)


class Channel:
    """Minimal Supabase Realtime broadcast client; reconnects by itself."""

    def __init__(self, topic, on_message):
        self.topic, self.on_message = f"realtime:{topic}", on_message
        self.out = asyncio.Queue(maxsize=100)

    def send(self, payload):
        if self.out.full():
            self.out.get_nowait()   # connection stalled: drop the oldest
        self.out.put_nowait(payload)

    async def run(self):
        url = SUPABASE_URL.replace("http", "ws", 1) + f"/realtime/v1/websocket?apikey={SUPABASE_KEY}&vsn=1.0.0"
        while True:
            try:
                async with websockets.connect(url, open_timeout=6, close_timeout=1, max_size=300_000) as ws:
                    await self._session(ws)
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as e:
                print("[realtime]", type(e).__name__, e)
            await asyncio.sleep(1)

    async def _session(self, ws):
        def msg(topic, event, payload):
            return json.dumps({"topic": topic, "event": event, "payload": payload, "ref": "1", "join_ref": "1"})

        await ws.send(msg(self.topic, "phx_join", {"config": {"broadcast": {"self": False, "ack": False},
                                                              "presence": {"enabled": False}, "private": False}}))
        joined = asyncio.Event()

        async def beat():
            while True:
                await asyncio.sleep(20)
                await ws.send(msg("phoenix", "heartbeat", {}))

        async def pump():
            await joined.wait()
            while True:
                p = await self.out.get()
                await ws.send(msg(self.topic, "broadcast", {"type": "broadcast", "event": "down", "payload": p}))

        tasks = [asyncio.create_task(beat()), asyncio.create_task(pump())]
        try:
            async for raw in ws:
                m = json.loads(raw)
                if m.get("topic") != self.topic:
                    continue
                if m["event"] == "phx_reply" and not joined.is_set():
                    if m["payload"].get("status") != "ok":
                        print("[realtime] join refused:", m["payload"])
                        return
                    joined.set()
                elif m["event"] in ("phx_error", "phx_close"):
                    return
                elif m["event"] == "broadcast" and m["payload"].get("event") == "up":
                    try:
                        self.on_message(m["payload"].get("payload") or {})
                    except Exception as e:  # a malformed message must not stop the car
                        print("[realtime] bad message:", repr(e))
        finally:
            for t in tasks:
                t.cancel()


# -- one car's state --------------------------------------------------------------
class CloudHub(Hub):
    def __init__(self, saved=None, publish=lambda m: None):
        self._saved = saved or {}
        self.publish = publish
        self.dirty = False
        self.viewer_seen = self.last_push = self.last_map = 0.0
        super().__init__()
        self._restore_map(self._saved.get("map"))
        del self._saved

    def load_saved(self):
        return self._saved

    def make_models(self):
        return MODELS

    def save_settings(self):
        self.settings["ignored_macs"] = sorted(self.ignored_macs)
        self.dirty = True

    def save_alerts(self):
        self.dirty = True

    save_calibrations = save_alerts

    def export(self):
        lo = self.loc
        return {"settings": self.settings, "calibrations": self.calibrations[-20:],
                "alerts": self.detector.history[-200:],
                "map": {"pose": [lo.x, lo.y, lo.th], "driven": lo.driven, "trail": list(lo.trail),
                        "heat": [[*k, round(v, 3)] for k, v in lo.heat.items()],
                        "ble": {m: list(q)[-60:] for m, q in list(lo.ble_obs.items())[-12:]}}}

    def _restore_map(self, m):
        if m:
            lo = self.loc
            lo.reset(*m["pose"])
            lo.driven = m["driven"]
            lo.trail.extend(tuple(p) for p in m["trail"])
            lo.heat = {(i, j): v for i, j, v in m["heat"]}
            for mac, obs in m["ble"].items():
                lo.ble_obs[mac] = hubmod.deque((tuple(o) for o in obs), maxlen=300)

    def map_view(self):
        m = self.loc.snapshot(self.settings)
        step = len(m["trail"]) // 300 + 1
        m["trail"] = m["trail"][::step] + m["trail"][-1:]
        return m

    def state(self):
        st = super().state()
        st["calibrations"] = []
        st["history"] = st["history"][-600::3]
        st["alerts"] = st["alerts"][:50]
        return st

    def broadcast(self, msg):
        now = time.time()
        if msg["type"] in ("map", "frame") and now - self.viewer_seen > VIEWER_TIMEOUT_S:
            return   # alerts always go out: a dashboard in a background tab must still beep
        if msg["type"] == "map":
            if now - self.last_map < MAP_PUSH_S:
                return
            self.last_map = now
            msg = {"type": "map", **self.map_view()}
        elif msg["type"] == "frame":
            if now - self.last_push < FRAME_PUSH_S:
                return
            self.last_push = now
        self.publish(json.loads(json.dumps(msg, default=float)))   # plain copy: no numpy, no later changes

    # -- requests from the dashboard (same paths as the local REST API) ----------
    def handle(self, method, path, body):
        body = body or {}
        if path == "/api/map":
            return self.map_view()
        if path == "/api/settings":
            self.update_settings(body)
            return self.settings
        if path == "/api/ble/ignore":
            (self.ignored_macs.add if body.get("ignore", True) else self.ignored_macs.discard)(str(body["mac"])[:32])
            self.save_settings()
            return {"ignored": sorted(self.ignored_macs)}
        if path == "/api/alerts" and method == "DELETE":
            self.detector.history = [a for a in self.detector.history if a is self.detector.active]
            self.save_alerts()
            return {"ok": True}
        m = re.fullmatch(r"/api/alerts/(\d+)/feedback", path)
        if m:
            verdict = body.get("verdict")
            if verdict not in ("confirmed", "false_positive", None):
                raise ValueError("unknown verdict")
            return self.alert_feedback(int(m[1]), verdict)
        if path == "/api/pose":
            if body.get("reset_map"):
                self.loc.reset()
            else:
                self.loc.set_pose(float(body["x"]), float(body["y"]))
            self.dirty = True
            return self.map_view()
        if path == "/api/calibrate":
            if not self.connected:
                raise ValueError("The car is off")
            self.start_calibration(min(10.0, float(body.get("seconds", 4))), float(body.get("k", 5)))
            return {"started": True}
        raise ValueError("unknown request")

    def on_browser(self, m):
        kind = m.get("type")
        self.viewer_seen = time.time()
        if kind == "hello":
            self.publish(json.loads(json.dumps({"type": "hello", "state": self.state(), "map": self.map_view()},
                                               default=float)))
        elif kind == "drive":
            self.set_drive(m.get("cmd", "S"), m.get("speed", 60))
        elif kind == "alert_ack":
            self.alert_ack(m.get("id"))
        elif kind == "rpc":
            reply = {"type": "rpc_result", "id": m.get("id")}
            try:
                reply["data"] = self.handle(m.get("method"), m.get("path", ""), m.get("body"))
            except (KeyError, ValueError, TypeError) as e:
                reply["error"] = str(e) or "bad request"
            self.publish(json.loads(json.dumps(reply, default=float)))


# -- web app ------------------------------------------------------------------------
app = FastAPI(title="ExamGuard Rover", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/config")
def config():
    return {"cloud": True, "url": SUPABASE_URL, "key": SUPABASE_KEY,
            "ready": bool(SUPABASE_URL and SUPABASE_KEY and SERVER_SECRET),
            "model": MODELS.meta and MODELS.meta["version"]}


def _need_code(body):
    code = clean_code(body.get("code"))
    if not code:
        raise HTTPException(400, "A car code has 12 letters and numbers")
    return code


@app.post("/api/state")
async def offline_state(body: dict = Body(...)):
    """What the dashboard shows while the car is off."""
    saved = await load_state(_need_code(body))
    hub = CloudHub(saved)
    return {"known": saved is not None, "state": json.loads(json.dumps(hub.state(), default=float)),
            "map": hub.map_view()}


@app.post("/api/offline")
async def offline_request(body: dict = Body(...)):
    """Dashboard changes while the car is off (review alerts, change settings)."""
    code = _need_code(body)
    saved = await load_state(code)
    if saved is None:
        raise HTTPException(404, "No car with this code has connected yet")
    hub = CloudHub(saved)
    try:
        out = hub.handle(body.get("method"), str(body.get("path")), body.get("body"))
    except (KeyError, ValueError, TypeError) as e:
        raise HTTPException(400, str(e) or "bad request")
    if hub.dirty:
        await save_state(code, hub.export())
    return json.loads(json.dumps(out, default=float))


@app.websocket("/api/car")
async def car(sock: WebSocket):
    """The car's connection. First message {"code": ...}, then one frame per message;
    every frame is answered with newline-separated commands (as on the local link)."""
    await sock.accept()
    try:
        first = json.loads(await asyncio.wait_for(sock.receive_text(), 10))
        code = clean_code(first.get("code"))
    except (asyncio.TimeoutError, WebSocketDisconnect, ValueError, AttributeError, KeyError):
        code = None
    if not code:
        return await _close(sock, 1008)

    session = uuid.uuid4().hex
    try:
        saved = await load_state(code, session)
    except httpx.HTTPError as e:
        print("[db] load failed:", repr(e))
        return await _close(sock, 1011)

    chan = Channel(car_topic(code), lambda m: hub.on_browser(m))
    hub = CloudHub(saved, chan.send)
    hub.viewer_seen = time.time()    # tell dashboards that are already open
    hub.connected = True
    hub.pending.append(f"Z {int(hub.settings['buzzer'])}")
    chan.send({"type": "car_online"})
    link = asyncio.create_task(chan.run())

    async def save():
        hub.dirty = False
        try:
            return await save_state(code, hub.export(), session)
        except httpx.HTTPError as e:
            hub.dirty = True
            print("[db] save failed:", repr(e))
            return True

    async def autosave():
        last, driven = time.time(), hub.loc.driven
        while True:
            await asyncio.sleep(1)
            if hub.dirty or (time.time() - last > SAVE_EVERY_S and hub.loc.driven != driven):
                last, driven = time.time(), hub.loc.driven
                if not await save():
                    return   # the car has a newer connection

    saver = asyncio.create_task(autosave())
    started = time.time()
    try:
        await sock.send_text("OK")
        while True:
            text = await asyncio.wait_for(sock.receive_text(), 10)
            frame = json.loads(text)
            if not isinstance(frame, dict):
                continue
            lines = hub.on_frame(frame, time.time())
            age = time.time() - started
            idle = frame.get("motor", "S") == "S" and time.time() > hub.drive[2] and not hub.calib_job
            if age > SESSION_MAX_S or (age > SESSION_S and idle):
                saver.cancel()
                await save()          # the next connection starts from this
                await sock.send_text("S\nX")
                break
            await sock.send_text("\n".join(lines))
    except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, RuntimeError):
        pass
    finally:
        saver.cancel()
        link.cancel()
        if hub.dirty or time.time() - started < SESSION_S:
            await save()
        await _close(sock, 1000)


async def _close(sock, code):
    try:
        await sock.close(code)
    except RuntimeError:
        pass   # already closed
