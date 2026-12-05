#!/usr/bin/env python3
"""Voice-agent bridge: Atech board  <->  ElevenLabs Conversational AI.

- The board streams your spoken question (mic) to this script over USB.
- This script runs an ElevenLabs Conversation (STT -> LLM -> TTS).
- The agent's spoken reply is played back out the board speaker.

Flow on the device: click button -> speak -> click again -> (agent thinks) -> it talks back.
Run:  python3 voice_agent_bridge.py      (Ctrl-C to quit)
"""
import os, sys, json, base64, glob, threading, queue, time
from pathlib import Path

# ---- config / secrets ----
ENV = Path(__file__).with_name(".env")
for line in ENV.read_text().splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, v = line.split("=", 1); os.environ[k.strip()] = v.strip()
API_KEY  = os.environ["ELEVENLABS_API_KEY"]
AGENT_ID = os.environ["ELEVENLABS_AGENT_ID"]

import serial
from elevenlabs.client import ElevenLabs
from elevenlabs.conversational_ai.conversation import Conversation, AudioInterface

PORT = next(iter(sorted(glob.glob("/dev/cu.usbmodem*"))), None)
if not PORT:
    sys.exit("no board on USB (no /dev/cu.usbmodem*). Plug it in.")
RATE = 16000
SPK_CHUNK = 1024   # bytes sent per speaker_play_pcm action (512 samples, ~32 ms)


def fill(r, g, b):
    return json.dumps({"r": r, "g": g, "b": b})


class SerialBoard:
    """One reader thread; writes guarded by a lock. Speaks the atech JSON protocol."""
    def __init__(self, port):
        self.ser = serial.Serial(port, 115200, timeout=0.2)
        self.wlock = threading.Lock()
        self.ack_q = queue.Queue()
        self.on_mic = None   # callback(pcm_bytes)
        self.on_q = None     # callback("start"|"end")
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
            if t == "ack":                      # flow-control signal for sends
                self.ack_q.put(msg.get("payload", {}))
                continue
            if t != "event":
                continue
            p = msg.get("payload", {})
            k, v = p.get("key"), p.get("value")
            if k == "mic" and self.on_mic:
                try:
                    self.on_mic(base64.b64decode(v))
                except Exception:
                    pass
            elif k == "q" and self.on_q:
                self.on_q(v)

    def send(self, action, value="", wait=True, timeout=5.0):
        """Send an action. If wait, block until the board acks it — this is the
        flow control that keeps speaker playback clean (send next chunk only
        after the board finished playing the last)."""
        line = json.dumps({"action": action, "value": str(value)}) + "\n"
        with self.wlock:
            try:                                 # drop any stale ack
                while True:
                    self.ack_q.get_nowait()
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
        try:
            self.ser.close()
        except Exception:
            pass


class BoardAudioInterface(AudioInterface):
    """Bridges ElevenLabs audio to the board: mic in, speaker out."""
    def __init__(self, board):
        self.board = board
        self.input_callback = None
        self.outq = queue.Queue()
        self._stop = False

    def start(self, input_callback):
        self.input_callback = input_callback
        threading.Thread(target=self._play_loop, daemon=True).start()

    def _play_loop(self):
        speaking = False
        while not self._stop:
            try:
                audio = self.outq.get(timeout=0.3)
            except queue.Empty:
                if speaking:                      # reply finished playing
                    speaking = False
                    self.board.send("neopixel_fill", fill(0, 10, 0))   # idle green
                continue
            if audio is None:
                break
            if not speaking:
                speaking = True
                self.board.send("neopixel_fill", fill(0, 0, 40))        # blue = speaking
            # ack-paced: board acks each chunk only after it has played it, so we
            # never outrun its serial buffer (this is what keeps the audio clean)
            for i in range(0, len(audio), SPK_CHUNK):
                b = audio[i:i + SPK_CHUNK]
                self.board.send("speaker_play_pcm", base64.b64encode(b).decode())

    def output(self, audio):            # agent reply PCM (16k mono) -> play on board
        self.outq.put(audio)

    def interrupt(self):                # user barged in: drop queued audio
        try:
            while True:
                self.outq.get_nowait()
        except queue.Empty:
            pass
        self.board.send("speaker_stop")

    def stop(self):
        self._stop = True
        self.outq.put(None)


def main():
    print(f"[bridge] board on {PORT}")
    board = SerialBoard(PORT)
    time.sleep(1.5)                                   # let the board settle
    board.send("speaker_set_volume", "0.75")          # avoid clipping distortion
    client = ElevenLabs(api_key=API_KEY)

    print("[bridge] On the device: click the button, ask a question, click again. (Ctrl-C to quit)\n")
    stop = False
    first = True
    while not stop:
        ai = BoardAudioInterface(board)

        def on_mic(pcm, ai=ai):
            if ai.input_callback:
                ai.input_callback(pcm)         # feed the question straight to the agent

        def on_q(v, ai=ai):
            if v == "start":
                print("\n[you're speaking... press the button again when done]")
            elif v == "end":
                print("[thinking...]")
                if ai.input_callback:          # trailing silence closes the turn (VAD)
                    silence = b"\x00\x00" * 4000
                    for _ in range(4):
                        ai.input_callback(silence)

        board.on_mic = on_mic
        board.on_q = on_q

        conv = Conversation(
            client, AGENT_ID, requires_auth=True,
            audio_interface=ai,
            callback_user_transcript=lambda t: print(f"  You:   {t}"),
            callback_agent_response=lambda t: print(f"  Agent: {t}"),
        )
        backoff = 1.0
        try:
            conv.start_session()
            print("[bridge] session live" + (" (listening...)" if first else " (reconnected)"))
            first = False
            conv.wait_for_session_end()        # returns when the server ends the session
            print("[bridge] session ended by server — reconnecting...")
        except KeyboardInterrupt:
            stop = True
            print("\n[bridge] quitting...")
        except Exception as e:                 # network/DNS/WS hiccup: don't die, retry
            backoff = 3.0
            print(f"[bridge] session error ({type(e).__name__}: {e}); retrying in {backoff:.0f}s...")
        finally:
            try:
                conv.end_session()
            except Exception:
                pass
            ai.stop()
        if not stop:
            time.sleep(backoff)                # brief pause, then a fresh session

    board.close()
    print("[bridge] bye")


if __name__ == "__main__":
    main()
