// Hosted version: live data comes through Supabase Realtime instead of a
// WebSocket to a laptop. On a laptop, /api/config does not exist and this stays off.
const Cloud = {
  on: false, cfg: null, code: null, topic: null, ws: null, onMessage: null,
  waiting: new Map(), lastFrame: 0, seq: 0, timer: null, retry: null,

  async start(onMessage) {
    const cfg = await fetch("/api/config").then((r) => (r.ok ? r.json() : null)).catch(() => null);
    if (!cfg || !cfg.cloud) return false;
    this.on = true; this.cfg = cfg; this.onMessage = onMessage;
    $("#changeCar").classList.remove("hidden");
    $("#changeCar").onclick = () => { localStorage.removeItem("examguard.car"); location.hash = ""; location.reload(); };
    $("#codeForm").onsubmit = (e) => { e.preventDefault(); this.open($("#codeInput").value); };
    // The setup page links to /#car=CODE. The part after # is never sent to a server.
    const linked = /car=([\w-]+)/.exec(location.hash);
    if (linked) history.replaceState(null, "", "/");
    let saved = null;
    try { saved = localStorage.getItem("examguard.car"); } catch (_) {}
    if (!cfg.ready) this.ask("The server is not fully set up yet (missing Supabase settings).");
    else if (linked || saved) await this.open(linked ? linked[1] : saved);
    else this.ask();
    return true;
  },

  ask(msg) {
    $("#connect").classList.remove("hidden"); $("#dash").classList.add("hidden");
    $("#codeMsg").textContent = msg || ""; $("#codeMsg").classList.toggle("hidden", !msg);
  },

  async open(text) {
    const code = text.replace(/[\s-]/g, "").toUpperCase();
    if (!/^[A-Z0-9]{12}$/.test(code)) return this.ask("A car code has 12 letters and numbers.");
    this.code = code;
    let r;
    try { r = await this.post("/api/state", {}); } catch (e) { return this.ask("Could not reach the server: " + e.message); }
    if (!r.known) return this.ask("No car with this code has connected yet. Check the code, and that the car's light is green.");
    try { localStorage.setItem("examguard.car", code); } catch (_) {}
    $("#connect").classList.add("hidden"); $("#dash").classList.remove("hidden");
    this.onMessage({ type: "hello", state: r.state, map: r.map });
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("examguard-live:" + code));
    this.topic = "realtime:examguard-" + [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join("");
    this.connect();
    let n = 0;
    // Ticks come from a worker: browsers slow timers down in background tabs, and
    // without heartbeats the live channel (and with it the alerts) would drop.
    if (this.timer) this.timer.terminate();
    this.timer = new Worker(URL.createObjectURL(new Blob(["setInterval(() => postMessage(0), 1000)"])));
    this.timer.onmessage = () => {
      // No frames for a while = car off. Short gaps are normal: the car renews its connection every few minutes.
      if (S.connected && !document.hidden && Date.now() - this.lastFrame > 8000) setConn(false);
      if (++n % 10 === 0 && !document.hidden) this.send({ type: S.connected ? "here" : "hello" });
      if (n % 20 === 0) this.raw("phoenix", "heartbeat", {});
    };
    document.addEventListener("visibilitychange", () => { if (document.hidden) return; this.lastFrame = Date.now(); this.send({ type: "hello" }); });
  },

  async post(path, body) {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: this.code, ...body }) });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : r.statusText || "server error");
    return data;
  },

  // ---- Realtime (Phoenix channel protocol) ----
  connect() {
    const ws = (this.ws = new WebSocket(`${this.cfg.url.replace(/^http/, "ws")}/realtime/v1/websocket?apikey=${encodeURIComponent(this.cfg.key)}&vsn=1.0.0`));
    ws.onopen = () => this.raw(this.topic, "phx_join", { config: { broadcast: { self: false, ack: false }, presence: { enabled: false }, private: false } });
    ws.onmessage = (ev) => {
      const m = JSON.parse(ev.data);
      if (m.topic !== this.topic) return;
      if (m.event === "phx_reply" && !ws.joined) {
        if (m.payload.status !== "ok") return ws.close();
        ws.joined = true; this.send({ type: "hello" });
      } else if (m.event === "phx_error" || m.event === "phx_close") ws.close();
      else if (m.event === "broadcast" && m.payload.event === "down") this.receive(m.payload.payload);
    };
    ws.onclose = () => { clearTimeout(this.retry); this.retry = setTimeout(() => this.connect(), 2000); };
  },
  raw(topic, event, payload) {
    if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify({ topic, event, payload, ref: String(++this.seq), join_ref: "1" }));
  },
  send(obj) {
    if (this.ws && this.ws.joined) this.raw(this.topic, "broadcast", { type: "broadcast", event: "up", payload: obj });
  },
  receive(m) {
    if (m.type === "car_online") return this.send({ type: "hello" });
    if (m.type === "rpc_result") {
      const w = this.waiting.get(m.id); if (!w) return;
      this.waiting.delete(m.id); clearTimeout(w.t);
      return m.error ? w.no(new Error(m.error)) : w.ok(m.data);
    }
    if (m.type === "frame" || m.type === "hello") this.lastFrame = Date.now();
    this.onMessage(m);
  },

  // Dashboard request: answered by the car's live session, or by the saved state when the car is off.
  request(path, method, body) {
    if (!S.connected) return this.post("/api/offline", { method, path, body });
    const id = crypto.randomUUID();
    return new Promise((ok, no) => {
      const t = setTimeout(() => { this.waiting.delete(id); no(new Error("The car did not answer. Try again.")); }, 6000);
      this.waiting.set(id, { ok, no, t });
      this.send({ type: "rpc", id, method, path, body });
    });
  },
};
