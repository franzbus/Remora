"""Remora backend: cloud relay between Atech boards and an ElevenLabs Conversational AI agent.

This is the server-side version of the repo's `voice_agent_bridge.py`. Speech-to-text, the LLM
and text-to-speech all run inside the ElevenLabs agent. This service only relays audio, so one
instance can serve many boards and you can run as many instances as you need.

Device protocol (WebSocket at /ws, optionally ?token=<DEVICE_TOKEN>):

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
DEVICE_TOKEN = os.getenv("DEVICE_TOKEN", "")              # if set, boards must send ?token=
IDLE_TIMEOUT = float(os.getenv("IDLE_TIMEOUT", "60"))     # seconds before closing an idle EL session
SKIP_GREETING = os.getenv("SKIP_GREETING", "true").lower() == "true"
SPEAKER_CHUNK = int(os.getenv("SPEAKER_CHUNK", "1024"))   # bytes per frame to the board (~32 ms)
# Reply audio is sent at playback speed, at most this far ahead of what the board has played.
# The board buffers ~2 s, so keep this well below that. It replaces the bridge's per-chunk ack.
AUDIO_LEAD = float(os.getenv("AUDIO_LEAD_MS", "500")) / 1000
PCM_BYTES_PER_SEC = 16000 * 2

# Same end-of-turn trick as voice_agent_bridge.py: 1 s of silence lets the agent's VAD close the turn.
END_OF_TURN_SILENCE = b"\x00\x00" * 16000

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

    def __init__(self, ws: WebSocket, device_id: str):
        self.ws = ws
        self.device_id = device_id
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
            await self.upstream.send(json.dumps({"type": "conversation_initiation_client_data"}))
            self.last_interrupt_id = 0
            self.user_spoke = False
            self.upstream_reader = asyncio.create_task(self._read_upstream(self.upstream))
            log.info("[%s] ElevenLabs session opened", self.device_id)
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
        log.info("[%s] ElevenLabs session closed (%s)", self.device_id, reason)
        try:
            await self.send_json({"type": "session_ended"})
        except Exception:
            pass

    async def open_upstream_or_report(self) -> ClientConnection | None:
        """Open the ElevenLabs session. On failure, tell the board instead of dropping its connection."""
        try:
            return await self.ensure_upstream()
        except Exception as e:
            log.error("[%s] could not open ElevenLabs session: %s", self.device_id, e)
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
            log.warning("[%s] upstream error: %s", self.device_id, e)
        if self.upstream is up:   # ElevenLabs ended the session itself (timeout, max duration, error)
            await self.close_upstream("ended by ElevenLabs")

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
            log.info("[%s] You:   %s", self.device_id, text)
            await self.send_json({"type": "user_transcript", "text": text})
        elif t == "agent_response":
            text = msg["agent_response_event"]["agent_response"]
            if SKIP_GREETING and not self.user_spoke:
                return
            log.info("[%s] Agent: %s", self.device_id, text)
            await self.send_json({"type": "agent_response", "text": text})
        elif t == "conversation_initiation_metadata":
            cid = msg["conversation_initiation_metadata_event"]["conversation_id"]
            await self.send_json({"type": "session_started", "conversation_id": cid})
        # other event types (tool calls, corrections, VAD scores, ...) are ignored, as in the bridge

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
                        self.drop_queued_audio()   # the user is talking over the reply; the board already stopped it
                        self.last_activity = time.monotonic()
                        await self.open_upstream_or_report()   # open the session while the user talks
                    elif ctrl == "end" and self.upstream is not None:
                        await self.send_upstream_audio(END_OF_TURN_SILENCE)
        except WebSocketDisconnect:
            pass
        finally:
            watchdog.cancel()
            pacer.cancel()
            await self.close_upstream("device disconnected")


@app.websocket("/ws")
async def device_ws(ws: WebSocket):
    token = ws.query_params.get("token", "")
    if DEVICE_TOKEN and not hmac.compare_digest(token, DEVICE_TOKEN):
        await ws.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await ws.accept()
    device_id = ws.query_params.get("device", f"{ws.client.host}:{ws.client.port}")
    log.info("[%s] device connected", device_id)
    session = DeviceSession(ws, device_id)
    try:
        await session.run()
    except Exception:
        log.exception("[%s] session crashed", device_id)
    log.info("[%s] device disconnected", device_id)


@app.get("/health")
async def health():
    return {"status": "ok"}
