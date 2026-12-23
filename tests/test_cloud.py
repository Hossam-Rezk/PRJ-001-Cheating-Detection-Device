"""Whole cloud path: phone setup page -> firmware -> server -> Realtime -> dashboard."""
import asyncio
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[1]
SUPA, WEB = "http://127.0.0.1:9100", "http://127.0.0.1:9101"
ENV = {**os.environ, "SUPABASE_URL": SUPA, "SUPABASE_PUBLISHABLE_KEY": "k", "EXAMGUARD_SERVER_SECRET": "test-secret",
       "VERCEL": "1", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
# renew the car's connection after 25 s instead of 4 minutes
SERVER = ("import sys; sys.path.insert(0, '.'); import index, uvicorn; from app import cloud; "
          "cloud.SESSION_S = 25; uvicorn.run(index.app, port=9101, log_level='warning')")


def wait_for(fn, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        try:
            r = fn()
            if r:
                return r
        except (httpx.HTTPError, OSError):
            pass
        time.sleep(0.2)
    raise AssertionError("timed out waiting")


def pico(folder, log):
    return subprocess.Popen([sys.executable, str(ROOT / "tests/pico_stub.py"), str(folder), "127.0.0.1:9101"],
                            env=ENV, stdout=log, stderr=subprocess.STDOUT)


class Dash:
    """What cloud.js does."""
    def __init__(self, ws, topic):
        self.ws, self.topic, self.msgs = ws, topic, []

    async def send(self, obj):
        await self.ws.send(json.dumps({"topic": self.topic, "event": "broadcast", "ref": "1", "payload":
                                       {"type": "broadcast", "event": "up", "payload": obj}}))

    async def read(self):
        async for raw in self.ws:
            m = json.loads(raw)
            if m["event"] == "broadcast":
                self.msgs.append(m["payload"]["payload"])

    async def until(self, test, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            for m in self.msgs:
                if test(m):
                    return m
            await asyncio.sleep(0.05)
        raise AssertionError(f"not received; last: {[m['type'] for m in self.msgs[-5:]]}")

    async def rpc(self, method, path, body=None):
        rid = f"{path}{time.time()}"
        await self.send({"type": "rpc", "id": rid, "method": method, "path": path, "body": body})
        return await self.until(lambda m: m["type"] == "rpc_result" and m["id"] == rid)


async def dashboard(code):
    topic = "realtime:examguard-" + hashlib.sha256(f"examguard-live:{code}".encode()).hexdigest()
    async with websockets.connect("ws://127.0.0.1:9100/realtime/v1/websocket") as ws:
        await ws.send(json.dumps({"topic": topic, "event": "phx_join", "ref": "1", "payload": {}}))
        d = Dash(ws, topic)
        reader = asyncio.create_task(d.read())
        await asyncio.sleep(0.3)
        await d.send({"type": "hello"})
        hello = await d.until(lambda m: m["type"] == "hello")
        assert hello["state"]["connected"] and hello["state"]["model"]["algorithm"] == "random_forest"
        first = await d.until(lambda m: m["type"] == "frame")
        assert first["ml"]["label"] == "clear" and first["fw"] == "3.0"

        assert (await d.rpc("POST", "/api/settings", {"alert_threshold": 0.55}))["data"]["alert_threshold"] == 0.55
        assert "error" in await d.rpc("POST", "/api/nonsense")

        t0 = time.time()
        for _ in range(8):
            await d.send({"type": "drive", "cmd": "F", "speed": 50})
            await asyncio.sleep(0.12)
        assert await d.until(lambda m: m["type"] == "frame" and m["motor"] == "F")
        n = len(d.msgs)
        await asyncio.sleep(1.5)     # commands stopped: the car must stop by itself
        assert [m for m in d.msgs[n:] if m["type"] == "frame"][-1]["motor"] == "S"

        alert = (await d.until(lambda m: m["type"] == "alert" and m["event"] == "raised", 20))["alert"]
        assert alert["ble_device"]["model"].startswith("AirPods")
        r = await d.rpc("POST", f"/api/alerts/{alert['id']}/feedback", {"verdict": "confirmed"})
        assert r["data"]["feedback"] == "confirmed"

        d.msgs.clear()               # connection renewal keeps everything
        await d.until(lambda m: m["type"] == "car_online", 40)
        d.msgs.clear()
        await d.send({"type": "hello"})
        st = (await d.until(lambda m: m["type"] == "hello"))["state"]
        assert st["settings"]["alert_threshold"] == 0.55
        assert any(a["id"] == alert["id"] and a["feedback"] == "confirmed" for a in st["alerts"])
        reader.cancel()
        return alert["id"]


def test_alerts_reach_background_tabs():
    os.environ.setdefault("VERCEL", "1")
    sys.path.insert(0, str(ROOT / "server"))
    from app.cloud import CloudHub
    sent = []
    hub = CloudHub(publish=sent.append)     # no dashboard has said "here"
    hub.broadcast({"type": "frame"})
    hub.broadcast({"type": "alert", "event": "raised", "alert": {"id": 1}})
    assert [m["type"] for m in sent] == ["alert"]


def test_cloud(tmp_path):
    procs = [subprocess.Popen([sys.executable, "-m", "uvicorn", "fake_supabase:app", "--app-dir", "tests", "--port",
                               "9100", "--log-level", "warning"], cwd=ROOT, env=ENV),
             subprocess.Popen([sys.executable, "-c", SERVER], cwd=ROOT, env=ENV)]
    log = open(tmp_path / "pico.log", "w")
    try:
        assert wait_for(lambda: httpx.get(WEB + "/api/config").json())["ready"]

        # 1. first start: setup page
        car = pico(tmp_path / "car", log); procs.append(car)
        phone = "http://127.0.0.1:9180"
        page = wait_for(lambda: httpx.get(phone + "/").text)
        code = "".join(re.search(r"value=(\w{4})-(\w{4})-(\w{4})>", page).groups())
        assert "School &lt;WiFi&gt;" in page
        r = httpx.get(phone + "/generate_204")
        assert r.status_code == 302 and r.headers["location"] == "http://192.168.4.1/"
        q = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); q.settimeout(3)
        q.sendto(b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x03www\x05apple\x03com\x00\x00\x01\x00\x01", ("127.0.0.1", 9153))
        assert q.recv(512).endswith(b"\x00\x04\xc0\xa8\x04\x01")

        # 2. wrong password: the page comes back and says so
        assert "Saved" in httpx.post(phone + "/save", data={"ssid": "School <WiFi>", "password": "nope"}).text
        assert car.wait(10) == 42
        car = pico(tmp_path / "car", log); procs.append(car)
        page = wait_for(lambda: httpx.get(phone + "/").text, 40)
        assert "wrong password" in page and code[:4] in page
        httpx.post(phone + "/save", data={"ssid": "School <WiFi>", "password": "right-password"})
        assert car.wait(10) == 42

        # 3. on-line
        assert httpx.post(WEB + "/api/state", json={"code": code}).json()["known"] is False
        car = pico(tmp_path / "car", log); procs.append(car)
        wait_for(lambda: httpx.post(WEB + "/api/state", json={"code": code}).json()["known"])
        aid = asyncio.run(dashboard(code))
        assert json.loads((tmp_path / "car/examguard.json").read_text())["confirmed"] is True

        pico_log = (tmp_path / "pico.log").read_text()
        assert "Renewing the connection" in pico_log and "Connection error" not in pico_log

        # 4. car off: alerts can still be reviewed
        car.kill(); time.sleep(1.5)
        r = httpx.post(WEB + "/api/offline", json={"code": code, "method": "POST",
                       "path": f"/api/alerts/{aid}/feedback", "body": {"verdict": "false_positive"}})
        assert r.json()["feedback"] == "false_positive"
        st = httpx.post(WEB + "/api/state", json={"code": code}).json()["state"]
        assert st["connected"] is False and st["alerts"][0]["feedback"] == "false_positive"
        assert httpx.post(WEB + "/api/state", json={"code": "short"}).status_code == 400
    finally:
        for p in procs:
            p.kill()
        log.close()
        print((tmp_path / "pico.log").read_text()[-3000:])
