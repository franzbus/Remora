"""Remora backend: cloud relay between Atech boards and an ElevenLabs Conversational AI agent.

This is the server-side version of the repo's `voice_agent_bridge.py`. Speech-to-text, the LLM
and text-to-speech all run inside the ElevenLabs agent. This service only relays audio, so one
instance can serve many boards and you can run as many instances as you need.

Device protocol (WebSocket at /ws). The board identifies itself with two request headers:
    X-Remora-Board-Id: <board id>             required; unique per board (e.g. remora-<chip MAC>)
    X-Remora-Network-Token: <token>           required when REMORA_NETWORK_TOKEN is set
They are headers rather than URL query parameters so the token doesn't end up in access logs.

  board -> backend
    binary frame                  raw mic audio, 16 kHz mono 16-bit little-endian PCM
    text {"type": "start"}        button pressed: the user started speaking
    text {"type": "end"}          button pressed again: the user finished speaking

  backend -> board
    binary frame                  reply audio, 16 kHz mono 16-bit PCM, at most SPEAKER_CHUNK bytes,
                                  sent at playback speed, at most AUDIO_LEAD_MS ahead
    text {"type": "interrupt"}    user barged in: stop the speaker and drop queued audio
    text {"type": "user_transcript", "text": ...}
    text {"type": "agent_response",  "text": ...}
    text {"type": "session_started", "conversation_id": ...}
    text {"type": "session_ended"}
    text {"type": "error", "detail": ...}   the ElevenLabs session could not be opened

The board's WebSocket stays open. The ElevenLabs session behind it opens on demand (button press
or first audio) and closes after IDLE_TIMEOUT seconds without activity, or when ElevenLabs ends
it. The next button press opens a new one. Idle boards therefore don't use ElevenLabs
conversation minutes or concurrency slots.
"""
import asyncio
import base64
import hmac
import json
import logging
import os
import re
import time

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("remora")

# --- Configuration (environment variables) ---
ELEVENLABS_API_KEY = os.environ["ELEVENLABS_API_KEY"]
ELEVENLABS_AGENT_ID = os.environ["ELEVENLABS_AGENT_ID"]   # created by ../create_agent.py
ELEVENLABS_API_BASE = os.getenv("ELEVENLABS_API_BASE", "https://api.elevenlabs.io")
REMORA_NETWORK_TOKEN = os.getenv("REMORA_NETWORK_TOKEN", "")   # if set, boards must send it
IDLE_TIMEOUT = float(os.getenv("IDLE_TIMEOUT", "60"))     # seconds before closing an idle EL session
SKIP_GREETING = os.getenv("SKIP_GREETING", "true").lower() == "true"
# Values for the agent's {{dynamic variables}} (JSON object), sent when each conversation starts.
# An agent whose first message or prompt uses variables won't start without them. Later these can
# come from the middleware per board/user; for now they're the same for every board.
DYNAMIC_VARIABLES = json.loads(os.getenv("ELEVENLABS_DYNAMIC_VARIABLES", "{}"))
if not isinstance(DYNAMIC_VARIABLES, dict):
    raise SystemExit("ELEVENLABS_DYNAMIC_VARIABLES must be a JSON object")
SPEAKER_CHUNK = int(os.getenv("SPEAKER_CHUNK", "1024"))   # bytes per frame to the board (~32 ms)
# Reply audio is sent at playback speed, at most this far ahead of what the board has played.
# The board buffers ~2 s, so keep this well below that. It replaces the bridge's per-chunk ack.
AUDIO_LEAD = float(os.getenv("AUDIO_LEAD_MS", "500")) / 1000
PCM_BYTES_PER_SEC = 16000 * 2

# After the board's "end", stream silence in real time until the agent has transcribed the turn
# (or END_SILENCE_SEC passes). Real-time turn detection (e.g. turn_v3 / scribe live) only closes a
# turn while audio keeps arriving; a burst of silence followed by nothing never ends the turn.
END_SILENCE_SEC = float(os.getenv("END_SILENCE_SEC", "4"))
SILENCE_FRAME = b"\x00\x00" * 512          # 32 ms

BOARD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

app = FastAPI()


async def get_signed_url() -> str:
    """Get a short-lived signed WebSocket URL for the private agent (the API key stays server-side)."""
    async with httpx.AsyncClient(base_url=ELEVENLABS_API_BASE, timeout=10.0) as client:
        r = await client.get(
            "/v1/convai/conversation/get-signed-url",
            params={"agent_id": ELEVENLABS_AGENT_ID},
            headers={"xi-api-key": ELEVENLABS_API_KEY},
        )
        r.raise_for_status()
        return r.json()["signed_url"]


class DeviceSession:
    """One connected board, plus the ElevenLabs conversation currently open for it (if any)."""

    def __init__(self, ws: WebSocket, board_id: str):
        self.ws = ws
        self.board_id = board_id
        self.send_lock = asyncio.Lock()
        self.upstream: ClientConnection | None = None
        self.upstream_reader: asyncio.Task | None = None
        self.upstream_lock = asyncio.Lock()
        self.last_activity = time.monotonic()
        self.last_interrupt_id = 0
        self.user_spoke = False   # becomes True after the first user transcript in a session
        self.audio_q: asyncio.Queue[bytes] = asyncio.Queue()   # reply audio waiting to be paced out
        self.play_until = 0.0     # monotonic time at which the board finishes what we've sent
        self.audio_gen = 0        # bumped on every interruption
        self.silence_task: asyncio.Task | None = None
        self.turn_transcribed = asyncio.Event()   # set when the agent transcribes the user's turn

    # ---- sending to the board ----
    async def send_json(self, obj: dict):
        async with self.send_lock:
            await self.ws.send_text(json.dumps(obj))

    def drop_queued_audio(self):
        """Barge-in: forget reply audio that hasn't been sent to the board yet."""
        while not self.audio_q.empty():
            self.audio_q.get_nowait()
        self.audio_gen += 1       # makes the pacer abandon the buffer it is sending
        self.play_until = 0.0

    async def audio_pacer(self):
        """Send queued reply audio at playback speed (like the bridge's _play_loop + acks)."""
        while True:
            pcm = await self.audio_q.get()
            gen = self.audio_gen
            for i in range(0, len(pcm), SPEAKER_CHUNK):
                now = time.monotonic()
                ahead = self.play_until - now
                if ahead > AUDIO_LEAD:
                    await asyncio.sleep(ahead - AUDIO_LEAD)
                if gen != self.audio_gen:
                    break         # interrupted
                chunk = pcm[i:i + SPEAKER_CHUNK]
                async with self.send_lock:
                    await self.ws.send_bytes(chunk)
                self.play_until = max(self.play_until, time.monotonic()) + len(chunk) / PCM_BYTES_PER_SEC
                self.last_activity = time.monotonic()

    # ---- ElevenLabs session lifecycle ----
    async def ensure_upstream(self) -> ClientConnection:
        async with self.upstream_lock:
            if self.upstream is not None:
                return self.upstream
            url = await get_signed_url()
            self.upstream = await connect(url, max_size=2 ** 22, open_timeout=10)
            # user_id tags the conversation in ElevenLabs with this board, so conversations can
            # later be traced back to a board (and, once boards are linked to users, to a user).
            init = {"type": "conversation_initiation_client_data", "user_id": self.board_id}
            if DYNAMIC_VARIABLES:
                init["dynamic_variables"] = DYNAMIC_VARIABLES
            await self.upstream.send(json.dumps(init))
            self.last_interrupt_id = 0
            self.user_spoke = False
            self.upstream_reader = asyncio.create_task(self._read_upstream(self.upstream))
            log.info("[%s] ElevenLabs session opened", self.board_id)
            return self.upstream

    async def close_upstream(self, reason: str):
        async with self.upstream_lock:
            up, reader = self.upstream, self.upstream_reader
            self.upstream, self.upstream_reader = None, None
        if up is None:
            return
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
        try:
            await up.close()
        except Exception:
            pass
        log.info("[%s] ElevenLabs session closed (%s)", self.board_id, reason)
        try:
            await self.send_json({"type": "session_ended"})
        except Exception:
            pass

    async def open_upstream_or_report(self) -> ClientConnection | None:
        """Open the ElevenLabs session. On failure, tell the board instead of dropping its connection."""
        try:
            return await self.ensure_upstream()
        except Exception as e:
            log.error("[%s] could not open ElevenLabs session: %s", self.board_id, e)
            await self.send_json({"type": "error", "detail": "voice agent unavailable"})
            return None

    async def send_upstream_audio(self, pcm: bytes):
        up = await self.open_upstream_or_report()
        if up is None:
            return
        self.last_activity = time.monotonic()
        try:
            await up.send(json.dumps({"user_audio_chunk": base64.b64encode(pcm).decode()}))
        except ConnectionClosed:
            await self.close_upstream("closed while sending")

    # ---- ElevenLabs -> board ----
    async def _read_upstream(self, up: ClientConnection):
        try:
            async for raw in up:
                await self._handle_upstream(up, json.loads(raw))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("[%s] upstream error: %s", self.board_id, e)
        if self.upstream is up:   # ElevenLabs ended the session itself (timeout, max duration, error)
            await self.close_upstream(f"ended by ElevenLabs: code={up.close_code} reason={up.close_reason!r}")

    async def _handle_upstream(self, up: ClientConnection, msg: dict):
        t = msg.get("type")
        if t == "ping":
            ev = msg["ping_event"]
            await up.send(json.dumps({"type": "pong", "event_id": ev["event_id"]}))
        elif t == "audio":
            ev = msg["audio_event"]
            if int(ev["event_id"]) <= self.last_interrupt_id:
                return   # belongs to a reply the user already interrupted
            if SKIP_GREETING and not self.user_spoke:
                return   # the agent's first_message would talk over the user's question
            self.last_activity = time.monotonic()
            self.audio_q.put_nowait(base64.b64decode(ev["audio_base_64"]))
        elif t == "interruption":
            self.last_interrupt_id = int(msg["interruption_event"]["event_id"])
            self.drop_queued_audio()
            await self.send_json({"type": "interrupt"})
        elif t == "user_transcript":
            text = msg["user_transcription_event"]["user_transcript"]
            self.user_spoke = True
            self.turn_transcribed.set()
            log.info("[%s] You:   %s", self.board_id, text)
            await self.send_json({"type": "user_transcript", "text": text})
        elif t == "agent_response":
            text = msg["agent_response_event"]["agent_response"]
            if SKIP_GREETING and not self.user_spoke:
                return
            log.info("[%s] Agent: %s", self.board_id, text)
            await self.send_json({"type": "agent_response", "text": text})
        elif t == "conversation_initiation_metadata":
            cid = msg["conversation_initiation_metadata_event"]["conversation_id"]
            await self.send_json({"type": "session_started", "conversation_id": cid})
        # other event types (tool calls, corrections, VAD scores, ...) are ignored, as in the bridge

    # ---- end of turn ----
    def stop_silence(self):
        if self.silence_task is not None:
            self.silence_task.cancel()
            self.silence_task = None

    async def stream_end_silence(self):
        """Feed real-time silence so the agent's turn detection can close the user's turn."""
        deadline = time.monotonic() + END_SILENCE_SEC
        while time.monotonic() < deadline and not self.turn_transcribed.is_set() and self.upstream is not None:
            await self.send_upstream_audio(SILENCE_FRAME)
            await asyncio.sleep(len(SILENCE_FRAME) / PCM_BYTES_PER_SEC)

    # ---- idle watchdog ----
    async def idle_watchdog(self):
        while True:
            await asyncio.sleep(5)
            if self.upstream is not None and time.monotonic() - self.last_activity > IDLE_TIMEOUT:
                await self.close_upstream("idle")

    # ---- board -> ElevenLabs ----
    async def run(self):
        watchdog = asyncio.create_task(self.idle_watchdog())
        pacer = asyncio.create_task(self.audio_pacer())
        try:
            while True:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    await self.send_upstream_audio(msg["bytes"])
                elif msg.get("text"):
                    try:
                        ctrl = json.loads(msg["text"]).get("type")
                    except (ValueError, AttributeError):
                        continue
                    if ctrl == "start":
                        self.stop_silence()
                        self.turn_transcribed.clear()
                        self.drop_queued_audio()   # the user is talking over the reply; the board already stopped it
                        self.last_activity = time.monotonic()
                        await self.open_upstream_or_report()   # open the session while the user talks
                    elif ctrl == "end" and self.upstream is not None:
                        self.stop_silence()
                        self.silence_task = asyncio.create_task(self.stream_end_silence())
        except WebSocketDisconnect:
            pass
        finally:
            watchdog.cancel()
            pacer.cancel()
            self.stop_silence()
            await self.close_upstream("device disconnected")


@app.websocket("/ws")
async def device_ws(ws: WebSocket):
    token = ws.headers.get("x-remora-network-token", "")
    if REMORA_NETWORK_TOKEN and not hmac.compare_digest(token, REMORA_NETWORK_TOKEN):
        log.warning("rejected connection from %s: bad network token", ws.client.host)
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    board_id = ws.headers.get("x-remora-board-id", "")
    if not BOARD_ID_RE.match(board_id):
        log.warning("rejected connection from %s: missing or invalid board id", ws.client.host)
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await ws.accept()
    log.info("[%s] board connected", board_id)
    session = DeviceSession(ws, board_id)
    try:
        await session.run()
    except Exception:
        log.exception("[%s] session crashed", board_id)
    log.info("[%s] board disconnected", board_id)


@app.get("/health")
async def health():
    return {"status": "ok"}
