#!/usr/bin/env python3
"""Live recording dashboard on your Mac.

Subscribes to the board's cloud topic and shows, live:
  - connection + state (IDLE / RECORDING / UPLOADING)
  - a real-time microphone level meter
  - the speech-to-text transcript of each clip as it completes

Run it in a terminal:   python3 dashboard.py
Press Ctrl-C to quit.
"""
import base64, json, threading, time, wave, os, sys
import paho.mqtt.client as mqtt
from vosk import Model, KaldiRecognizer, SetLogLevel

SetLogLevel(-1)
TOPIC = "atech/6e5919e7/audio"
MODEL = "/tmp/vosk-model-small-en-us-0.15"
RATE  = 16000
LEVEL_FULL = 4000        # meter full-scale (RMS); speech peaks well above this
SAVE_DIR = os.path.expanduser("~/Desktop/RemoraDevice/clips")

STATE_NAMES = {0: "IDLE", 1: "RECORDING", 2: "UPLOADING"}
STATE_COLOR = {0: "\033[36m", 1: "\033[31m", 2: "\033[34m"}  # cyan / red / blue

os.makedirs(SAVE_DIR, exist_ok=True)

S = {
    "connected": False,
    "state": 0,
    "level": 0,
    "peak": 0,
    "last_msg": 0.0,
    "clips": {},          # id -> {"chunks": {seq: bytes}}
    "transcripts": [],    # (id, secs, text)
    "recording_id": None,
}
lock = threading.Lock()

print("[dashboard] loading speech model...", flush=True)
model = Model(MODEL)

def transcribe(pcm: bytes) -> str:
    rec = KaldiRecognizer(model, RATE)
    rec.AcceptWaveform(pcm)
    return json.loads(rec.FinalResult()).get("text", "")

def finish(cid):
    c = S["clips"].pop(cid, None)
    if not c or not c["chunks"]:
        return
    pcm = b"".join(c["chunks"][s] for s in sorted(c["chunks"]))
    path = os.path.join(SAVE_DIR, f"clip_{cid}.wav")
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes(pcm)
    secs = len(pcm) / 2 / RATE
    text = transcribe(pcm)
    with lock:
        S["transcripts"].append((cid, secs, text or "(no speech recognized)"))
        S["transcripts"] = S["transcripts"][-8:]

def on_connect(c, u, f, rc, props=None):
    with lock:
        S["connected"] = True
    c.subscribe(TOPIC)

def on_disconnect(c, u, *a):
    with lock:
        S["connected"] = False

def on_message(c, u, msg):
    try:
        d = json.loads(msg.payload)
    except Exception:
        return
    with lock:
        S["last_msg"] = time.time()
        ev = d.get("ev")
        if ev == "level":
            S["level"] = d.get("v", 0)
            S["state"] = d.get("state", S["state"])
            S["peak"] = max(int(S["peak"] * 0.9), S["level"])
        elif ev == "heartbeat":
            S["state"] = d.get("state", S["state"])
        elif ev == "record_start":
            S["recording_id"] = d.get("id")
        elif ev == "audio_start":
            S["clips"][d["id"]] = {"chunks": {}}
        elif ev == "audio_chunk":
            cid = d.get("id")
            if cid in S["clips"]:
                S["clips"][cid]["chunks"][d["seq"]] = base64.b64decode(d["b64"])
    if d.get("ev") == "audio_end":
        finish(d.get("id"))   # STT outside the lock (slow-ish)

def meter(level, width=40):
    filled = min(width, int(width * level / LEVEL_FULL))
    bar = "█" * filled + "·" * (width - filled)
    color = "\033[32m" if level < LEVEL_FULL * 0.5 else ("\033[33m" if level < LEVEL_FULL else "\033[31m")
    return f"{color}{bar}\033[0m"

def render():
    while True:
        with lock:
            conn = S["connected"]
            st = S["state"]
            lvl = S["level"]
            pk = S["peak"]
            fresh = (time.time() - S["last_msg"]) < 3
            trans = list(S["transcripts"])
        out = []
        out.append("\033[2J\033[H")  # clear + home
        out.append("\033[1m  ATECH RECORDING DASHBOARD\033[0m")
        out.append(f"  broker.hivemq.com   topic: {TOPIC}")
        link = "\033[32m● online\033[0m" if (conn and fresh) else "\033[31m○ waiting for board...\033[0m"
        out.append(f"  cloud: {link}")
        out.append("")
        out.append(f"  STATE: {STATE_COLOR.get(st,'')}{STATE_NAMES.get(st,'?'):<10}\033[0m")
        out.append("")
        out.append(f"  MIC   {meter(lvl)}  {lvl:>5}")
        out.append(f"  peak  {meter(pk)}  {pk:>5}")
        out.append("")
        out.append("  \033[1mTRANSCRIPTS\033[0m  (click to start, speak, click again to stop)")
        out.append("  " + "-" * 60)
        if not trans:
            out.append("  (none yet)")
        for cid, secs, text in trans:
            out.append(f"  #{cid} [{secs:4.1f}s]  \033[1m{text}\033[0m")
        out.append("")
        out.append("  Ctrl-C to quit   ·   clips saved to ~/Desktop/RemoraDevice/clips/")
        sys.stdout.write("\n".join(out) + "\n")
        sys.stdout.flush()
        time.sleep(0.12)

cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
cl.on_connect = on_connect
cl.on_disconnect = on_disconnect
cl.on_message = on_message
cl.connect("broker.hivemq.com", 1883, 60)
cl.loop_start()

try:
    render()
except KeyboardInterrupt:
    sys.stdout.write("\033[0m\n[dashboard] bye\n")
    cl.loop_stop()
