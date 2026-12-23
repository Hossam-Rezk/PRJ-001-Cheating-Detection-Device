"""Just enough of Supabase for local tests: the two database functions and Realtime
broadcast. Run: uvicorn fake_supabase:app --app-dir tests --port 9100"""
import json

from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect

app = FastAPI()
cars, topics = {}, {}
SECRET = "test-secret"


@app.post("/rest/v1/rpc/{fn}")
def rpc(fn: str, a: dict = Body(...)):
    if a["p_secret"] != SECRET:
        raise HTTPException(403)
    row = cars.get(a["p_id"])
    if fn == "examguard_load":
        if a["p_session"]:
            row = cars.setdefault(a["p_id"], {"state": {}})
            row["session"] = a["p_session"]
        return row and row["state"]
    if row is None or (a["p_session"] and a["p_session"] != row["session"]):
        return False
    row["state"] = a["p_state"]
    return True


@app.websocket("/realtime/v1/websocket")
async def realtime(ws: WebSocket):
    await ws.accept()
    joined = None
    try:
        while True:
            m = json.loads(await ws.receive_text())
            if m["event"] == "phx_join":
                joined = m["topic"]
                topics.setdefault(joined, set()).add(ws)
            if m["event"] == "broadcast":
                for other in list(topics.get(m["topic"], ())):
                    if other is not ws:
                        await other.send_text(json.dumps({"topic": m["topic"], "event": "broadcast", "ref": None,
                                                          "payload": m["payload"]}))
            else:
                await ws.send_text(json.dumps({"topic": m["topic"], "event": "phx_reply", "ref": m["ref"],
                                               "payload": {"status": "ok", "response": {}}}))
    except (WebSocketDisconnect, RuntimeError):
        topics.get(joined, set()).discard(ws)
