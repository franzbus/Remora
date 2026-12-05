#!/usr/bin/env python3
"""Memory-frame orchestrator (branch: memory-frame).

A photo "appears" (here: passed as a photo_id) and starts a conversation:
  - FIRST time for that photo  -> the agent gently invites the user to share;
    their words are saved as the memory for that location.
  - RETURN visit               -> the agent proactively helps them recall the
    memory they told last time.

Self-contained (own board I/O) so it does not touch voice_agent_bridge.py.
Run:  python3 -u memory_frame.py mexico       (Ctrl-C to end & save)
"""
import os, sys, json, glob, base64, threading, queue, time
from pathlib import Path

ENV = Path(__file__).with_name(".env")
for line in ENV.read_text().splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, v = line.split("=", 1); os.environ[k.strip()] = v.strip()
API_KEY  = os.environ["ELEVENLABS_API_KEY"]
AGENT_ID = os.environ["ELEVENLABS_MEMORY_AGENT_ID"]   # the separate memory agent

import serial
from elevenlabs.client import ElevenLabs
from elevenlabs.conversational_ai.conversation import (
    Conversation, AudioInterface, ConversationInitiationData)
import memory_db as db

RATE = 16000
SPK_CHUNK = 1024


# ---------- board I/O (same protocol as the voice-agent bridge) ----------
class SerialBoard:
    def __init__(self, port):
        self.ser = serial.Serial(port, 115200, timeout=0.2)
        self.wlock = threading.Lock()
        self.ack_q = queue.Queue()
        self.on_mic = None
        self.on_q = None
        self._stop = False
        threading.Thread(target=self._read_loop, daemon=True).start()

    def _read_loop(self):
        while not self._stop:
            try:
                line = self.ser.readline()
            except Exception:
                break
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8", "ignore"))
            except Exception:
                continue
            t = msg.get("type")
            if t == "ack":
                self.ack_q.put(msg.get("payload", {})); continue
            if t != "event":
                continue
            p = msg.get("payload", {})
            k, v = p.get("key"), p.get("value")
            if k == "mic" and self.on_mic:
                try: self.on_mic(base64.b64decode(v))
                except Exception: pass
            elif k == "q" and self.on_q:
                self.on_q(v)

    def send(self, action, value="", wait=True, timeout=5.0):
        line = json.dumps({"action": action, "value": str(value)}) + "\n"
        with self.wlock:
            try:
                while True: self.ack_q.get_nowait()
            except queue.Empty:
                pass
            self.ser.write(line.encode())
            if not wait:
                return None
            try:
                return self.ack_q.get(timeout=timeout)
            except queue.Empty:
                return None

    def close(self):
        self._stop = True
        time.sleep(0.3)
        try: self.ser.close()
        except Exception: pass


class BoardAudioInterface(AudioInterface):
    def __init__(self, board):
        self.board = board
        self.input_callback = None
        self.outq = queue.Queue()
        self.speaking = threading.Event()   # set while the agent is talking (echo gate)
        self._stop = False

    def start(self, input_callback):
        self.input_callback = input_callback
        threading.Thread(target=self._play_loop, daemon=True).start()

    def _play_loop(self):
        GUARD = 0.5                 # keep the echo gate closed this long after audio stops
        last_audio = 0.0
        active = False
        while not self._stop:
            try:
                audio = self.outq.get(timeout=0.1)
                if audio is None:
                    break
                if not active:
                    active = True
                    self.speaking.set()
                    self.board.send("neopixel_fill", json.dumps({"r": 0, "g": 0, "b": 40}))  # blue
                for i in range(0, len(audio), SPK_CHUNK):     # ack-paced = clean audio
                    self.board.send("speaker_play_pcm", base64.b64encode(audio[i:i + SPK_CHUNK]).decode())
                last_audio = time.time()
            except queue.Empty:
                if active and (time.time() - last_audio) > GUARD:
                    active = False
                    self.speaking.clear()
                    self.board.send("neopixel_fill", json.dumps({"r": 0, "g": 10, "b": 0}))  # green

    def output(self, audio):
        self.outq.put(audio)

    def interrupt(self):
        try:
            while True: self.outq.get_nowait()
        except queue.Empty:
            pass
        self.board.send("speaker_stop")

    def stop(self):
        self._stop = True
        self.outq.put(None)


# ---------- context building ----------
def build_dynamic_vars(rec):
    first = not rec["first_told"]
    people = ", ".join(json.loads(rec["people"] or "[]")) or "not specified"
    loc = rec["location"] or "a special place"
    if first:
        mode = ("This is the FIRST time they are seeing this photo with you. Do NOT lead or "
                "assume anything. Warmly invite them to share what they remember, then listen "
                "and gently follow their lead with simple questions.")
        opening = "Oh, what a lovely photo. Would you like to tell me about it?"
        notes = "(nothing yet — this is the first time they share this memory)"
    else:
        mode = ("They have shared memories about this photo before (below). Proactively and gently "
                "help them recall, bringing up one specific detail from the notes at a time to "
                "prompt them. Never correct them; follow their lead.")
        opening = f"This is your photo of {loc}. We've talked about it before — shall we remember it together?"
        notes = rec["memory_notes"] or "(none)"
    return {
        "location": loc,
        "people": people,
        "mode_instructions": mode,
        "opening_line": opening,
        "memory_notes": notes,
    }, first


def main():
    db.seed(Path(__file__).with_name("photos_seed.json"))
    if len(sys.argv) < 2:
        ids = [p["photo_id"] for p in db.list_photos()]
        print("usage: python3 -u memory_frame.py <photo_id>")
        print("seeded photos:", ids)
        return
    photo_id = sys.argv[1]
    rec = db.get(photo_id)
    if not rec:
        print(f"unknown photo '{photo_id}'. seeded:", [p["photo_id"] for p in db.list_photos()])
        return

    dynvars, first = build_dynamic_vars(rec)
    print(f"\n=== PHOTO '{photo_id}' — {'FIRST TIME (they lead, we capture)' if first else 'RETURN VISIT (agent helps recall)'} ===")
    print(f"location: {dynvars['location']}   people: {dynvars['people']}")
    if not first:
        print("stored memory:", (dynvars['memory_notes'] or '')[:300])
    print()

    port = next(iter(sorted(glob.glob("/dev/cu.usbmodem*"))), None)
    if not port:
        sys.exit("no board on USB.")
    board = SerialBoard(port)
    time.sleep(1.5)
    board.send("speaker_set_volume", "0.75")
    ai = BoardAudioInterface(board)
    db.mark_shown(photo_id)

    agent_turns = []

    def on_mic(pcm):
        if ai.input_callback:
            # echo gate: feed silence (not the mic) while the agent is speaking, so
            # the device never hears its own voice. ElevenLabs' VAD handles turns.
            ai.input_callback(b"\x00" * len(pcm) if ai.speaking.is_set() else pcm)

    def on_q(v):
        if v == "start":
            print("[listening...]")
        elif v == "end":
            print("[thinking...]")
            if ai.input_callback:
                for _ in range(4):
                    ai.input_callback(b"\x00\x00" * 4000)

    def on_user(t):
        print(f"  They:  {t}")
        db.record_turn(photo_id, t)          # persist each recollection immediately

    def on_agent(t):
        agent_turns.append(t)
        print(f"  Agent: {t}")

    board.on_mic = on_mic
    board.on_q = on_q

    client = ElevenLabs(api_key=API_KEY)
    conv = Conversation(
        client, AGENT_ID, requires_auth=True,
        audio_interface=ai,
        config=ConversationInitiationData(dynamic_variables=dynvars),
        callback_user_transcript=on_user,
        callback_agent_response=on_agent,
    )
    try:
        conv.start_session()
        print("[frame] live & hands-free. Just talk — it detects when you start and stop. (Ctrl-C to end & save)\n")
        conv.wait_for_session_end()
        print("[frame] session ended by server.")
    except KeyboardInterrupt:
        print("\n[frame] ending...")
    finally:
        try: conv.end_session()
        except Exception: pass
        ai.stop()
        board.close()
        r = db.get(photo_id)
        print(f"\n[frame] memory for '{photo_id}' now:\n  {r['memory_notes'] or '(empty)'}")


if __name__ == "__main__":
    main()
