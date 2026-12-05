#!/usr/bin/env python3
"""Clean transcript viewer.

Subscribes to the board's cloud topic, reassembles each recording, transcribes it
on this Mac, and serves a calm web page that appends one card per transcript
(newest on top) with a play button. Only the transcripts update — no flicker.

Run:  python3 transcript_server.py   ->  open http://localhost:8000
"""
import base64, json, os, queue, threading, time, wave, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paho.mqtt.client as mqtt
from vosk import Model, KaldiRecognizer, SetLogLevel

SetLogLevel(-1)
TOPIC = "atech/6e5919e7/audio"
MODEL = "/tmp/vosk-model-small-en-us-0.15"
RATE  = 16000
PORT  = 8000
SAVE_DIR = os.path.expanduser("~/Desktop/RemoraDevice/clips")
os.makedirs(SAVE_DIR, exist_ok=True)

print("[server] loading speech model...", flush=True)
model = Model(MODEL)

history = []            # list of transcript dicts
subscribers = set()     # set of queue.Queue for SSE clients
recording = False
clips = {}              # id -> {"chunks": {seq: bytes}}
lock = threading.Lock()

def broadcast(ev: dict):
    data = f"data: {json.dumps(ev)}\n\n".encode()
    with lock:
        dead = []
        for q in subscribers:
            try:
                q.put_nowait(data)
            except Exception:
                dead.append(q)
        for q in dead:
            subscribers.discard(q)

def transcribe(pcm: bytes) -> str:
    rec = KaldiRecognizer(model, RATE)
    rec.AcceptWaveform(pcm)
    return json.loads(rec.FinalResult()).get("text", "")

def finish(cid):
    with lock:
        c = clips.pop(cid, None)
    if not c or not c["chunks"]:
        return
    pcm = b"".join(c["chunks"][s] for s in sorted(c["chunks"]))
    with wave.open(os.path.join(SAVE_DIR, f"clip_{cid}.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes(pcm)
    item = {
        "type": "transcript",
        "id": cid,
        "secs": round(len(pcm) / 2 / RATE, 1),
        "text": transcribe(pcm) or "(no speech recognized)",
        "time": time.strftime("%H:%M:%S"),
    }
    with lock:
        history.append(item)
    broadcast(item)

# ---------- MQTT ----------
def on_connect(c, u, f, rc, props=None):
    c.subscribe(TOPIC)
    print(f"[server] subscribed {TOPIC}", flush=True)

def on_message(c, u, msg):
    global recording
    try:
        d = json.loads(msg.payload)
    except Exception:
        return
    ev = d.get("ev")
    if ev == "audio_start":
        with lock:
            clips[d["id"]] = {"chunks": {}}
            recording = True
        broadcast({"type": "status", "recording": True})
    elif ev == "audio_chunk":
        with lock:
            if d.get("id") in clips:
                clips[d["id"]]["chunks"][d["seq"]] = base64.b64decode(d["b64"])
    elif ev == "audio_end":
        with lock:
            recording = False
        broadcast({"type": "status", "recording": False})
        threading.Thread(target=finish, args=(d.get("id"),), daemon=True).start()

cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
cl.on_connect = on_connect
cl.on_message = on_message
cl.connect("broker.hivemq.com", 1883, 60)
cl.loop_start()

# ---------- HTTP ----------
PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Atech Transcripts</title>
<style>
  :root{--bg:#0d1117;--card:#161b22;--line:#30363d;--fg:#e6edf3;--mut:#8b949e;--acc:#2f81f7;--rec:#f85149}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
  header{position:sticky;top:0;background:rgba(13,17,23,.85);backdrop-filter:blur(8px);
         border-bottom:1px solid var(--line);padding:16px 20px;display:flex;align-items:center;gap:12px}
  header h1{font-size:16px;margin:0;font-weight:600;letter-spacing:.3px}
  .dot{width:10px;height:10px;border-radius:50%;background:var(--mut);transition:.2s}
  .dot.rec{background:var(--rec);box-shadow:0 0 0 0 rgba(248,81,73,.6);animation:p 1.2s infinite}
  @keyframes p{0%{box-shadow:0 0 0 0 rgba(248,81,73,.5)}70%{box-shadow:0 0 0 10px rgba(248,81,73,0)}100%{box-shadow:0 0 0 0 rgba(248,81,73,0)}}
  .status{color:var(--mut);font-size:13px}
  main{max-width:720px;margin:0 auto;padding:20px}
  .empty{color:var(--mut);text-align:center;padding:60px 0}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:0 0 14px;
        animation:in .25s ease}
  @keyframes in{from{opacity:0;transform:translateY(-6px)}to{opacity:1;transform:none}}
  .meta{display:flex;align-items:center;gap:10px;color:var(--mut);font-size:12px;margin-bottom:8px}
  .meta .id{color:var(--acc);font-weight:600}
  .text{font-size:19px;line-height:1.45}
  .muted{color:var(--mut);font-style:italic}
  audio{height:30px;margin-left:auto}
</style></head><body>
<header><span id=dot class=dot></span><h1>ATECH TRANSCRIPTS</h1><span id=st class=status>connecting…</span></header>
<main><div id=list><div class=empty id=empty>No transcripts yet — click the button on the device and speak.</div></div></main>
<script>
const list=document.getElementById('list'),dot=document.getElementById('dot'),
      st=document.getElementById('st'),empty=document.getElementById('empty');
function card(t){
  if(empty)empty.remove();
  const el=document.createElement('div');el.className='card';
  const txt=t.text==='(no speech recognized)'?`<span class=muted>${t.text}</span>`:escapeHtml(t.text);
  el.innerHTML=`<div class=meta><span class=id>#${t.id}</span><span>${t.time}</span>`+
    `<span>${t.secs}s</span><audio controls preload=none src="/clip/${t.id}.wav"></audio></div>`+
    `<div class=text>${txt}</div>`;
  list.insertBefore(el,list.firstChild);
}
function escapeHtml(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
const es=new EventSource('/stream');
es.onopen=()=>st.textContent='listening';
es.onerror=()=>st.textContent='reconnecting…';
es.onmessage=e=>{const m=JSON.parse(e.data);
  if(m.type==='transcript')card(m);
  else if(m.type==='status'){dot.classList.toggle('rec',m.recording);st.textContent=m.recording?'recording…':'listening';}
};
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index"):
            body = PAGE.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/clip/"):
            name = os.path.basename(self.path.split("/clip/")[1])
            path = os.path.join(SAVE_DIR, name)
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
        elif self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = queue.Queue()
            with lock:
                subscribers.add(q)
                backlog = list(history)
                rec_now = recording
            try:
                self.wfile.write(b"retry: 2000\n\n")
                for item in backlog:
                    self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
                self.wfile.write(f"data: {json.dumps({'type':'status','recording':rec_now})}\n\n".encode())
                self.wfile.flush()
                while True:
                    try:
                        data = q.get(timeout=15)
                        self.wfile.write(data)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")  # keep connection warm
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with lock:
                    subscribers.discard(q)
        else:
            self.send_error(404)

srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
url = f"http://localhost:{PORT}"
print(f"[server] open {url}", flush=True)
try:
    webbrowser.open(url)
except Exception:
    pass
try:
    srv.serve_forever()
except KeyboardInterrupt:
    print("\n[server] bye", flush=True)
