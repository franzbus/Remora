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
    text {"type": "tool_call", "name": ..., "parameters": {...}}
                                  the agent called a client tool, e.g. switch_photo {"photo_id": ...}:
                                  the backend has already answered the agent; the board acts on it
                                  (shows that photo once it has a display)

The board's WebSocket stays open. The ElevenLabs session behind it opens on demand (button press
or first audio) and closes after IDLE_TIMEOUT seconds without activity, or when ElevenLabs ends
it. The next button press opens a new one. Idle boards therefore don't use ElevenLabs
conversation minutes or concurrency slots.

With DATABASE_URL set, conversations are remembered (see memory.py): the photo on screen, its notes
and the photo catalog are sent to the agent as dynamic variables, switch_photo is tracked, and each
finished conversation is summarized into per-photo notes for the next one.
"""
import asyncio
import base64
import datetime
import hmac
import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

import memory as memory_mod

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

# Open-mic emulation: while a session is open and the board isn't streaming the mic, send real-time
# silence. The agent's turn detection, turn_timeout check-ins and silence_end_call_timeout only run
# while audio keeps arriving, like from an always-on microphone; push-to-talk would otherwise starve
# them (turns never close, check-ins never happen).
SILENCE_FRAME = b"\x00\x00" * 512          # 32 ms
# ElevenLabs reports a timed-out silent turn as a user transcript of "...". After this many silent
# turns in a row, the backend closes the session once the agent's reply (its goodbye) has played.
SILENT_TURNS_TO_CLOSE = int(os.getenv("SILENT_TURNS_TO_CLOSE", "2"))
# Answer for client tools the board can't run yet (e.g. switch_photo before it has a display).
# The call is still forwarded to the board as {"type": "tool_call", ...}.
CLIENT_TOOL_RESULT = os.getenv(
    "CLIENT_TOOL_RESULT",
    "This device can't do that yet (it has no display). Continue the conversation without mentioning it.",
)
# Sent to the agent (unspoken) after its check-in, so the next silent turn gets a goodbye.
GOODBYE_HINT = os.getenv(
    "GOODBYE_HINT",
    "The user has not answered your check-in. If the next user message is just \"...\" again, do not "
    "ask anything: say a brief, warm goodbye that refers back to what you talked about, then end the call.",
)

BOARD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

MEMORY = memory_mod.from_env()     # None: no DATABASE_URL, conversations aren't remembered
memory_status = "disabled" if MEMORY is None else "starting"


@asynccontextmanager
async def lifespan(app: FastAPI):
    global MEMORY, memory_status
    if MEMORY is not None:
        try:
            await MEMORY.start()
            memory_status = "ok"
        except Exception as e:   # keep serving conversations, just without memory
            log.error("memory: database unavailable, continuing without memory: %s", e)
            MEMORY, memory_status = None, "unavailable"
    yield
    if MEMORY is not None:
        await MEMORY.stop()


app = FastAPI(lifespan=lifespan)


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
        self.recording = False    # board is streaming the mic (between its "start" and "end")
        self.silence_task: asyncio.Task | None = None    # open-mic silence while not recording
        self.silent_turns = 0     # consecutive "..." (timed-out silent) user turns
        self.close_task: asyncio.Task | None = None      # closes the session after the goodbye
        self.last_agent_audio = 0.0
        self.ctx: memory_mod.BoardContext | None = None   # photos + current photo (memory enabled)
        self.transcript: list[dict] = []
        self.conversation_id: str | None = None
        self.started_at = datetime.datetime.now(datetime.timezone.utc)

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
            variables = dict(DYNAMIC_VARIABLES)
            self.ctx = await self.load_context()
            if self.ctx is not None:
                variables.update(self.ctx.variables())
            url = await get_signed_url()
            self.upstream = await connect(url, max_size=2 ** 22, open_timeout=10)
            # user_id tags the conversation in ElevenLabs with this board, so conversations can
            # later be traced back to a board (and, once boards are linked to users, to a user).
            init = {"type": "conversation_initiation_client_data", "user_id": self.board_id}
            if variables:
                init["dynamic_variables"] = variables
            await self.upstream.send(json.dumps(init))
            self.transcript, self.conversation_id = [], None
            self.started_at = datetime.datetime.now(datetime.timezone.utc)
            self.last_interrupt_id = 0
            self.user_spoke = False
            self.silent_turns = 0
            self.upstream_reader = asyncio.create_task(self._read_upstream(self.upstream))
            self.silence_task = asyncio.create_task(self._open_mic_silence(self.upstream))
            log.info("[%s] ElevenLabs session opened", self.board_id)
            return self.upstream

    async def load_context(self) -> memory_mod.BoardContext | None:
        if MEMORY is None:
            return None
        try:   # a slow or broken database must not block the conversation
            ctx = await asyncio.wait_for(MEMORY.board_context(self.board_id), 3)
            log.info("[%s] memory: %d photos, showing %s", self.board_id, len(ctx.photos), ctx.current)
            return ctx
        except Exception as e:
            log.warning("[%s] memory: could not load context: %r", self.board_id, e)
            return None

    async def close_upstream(self, reason: str):
        async with self.upstream_lock:
            up, reader = self.upstream, self.upstream_reader
            self.upstream, self.upstream_reader = None, None
            transcript, self.transcript = self.transcript, []
        if up is None:
            return
        if MEMORY is not None and self.ctx is not None and any(t["role"] == "user" for t in transcript):
            MEMORY.save_conversation_later(self.ctx, self.conversation_id, self.started_at, transcript)
        for task in (self.silence_task, self.close_task):
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self.silence_task = self.close_task = None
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
            self.last_activity = self.last_agent_audio = time.monotonic()
            self.audio_q.put_nowait(base64.b64decode(ev["audio_base_64"]))
        elif t == "interruption":
            self.last_interrupt_id = int(msg["interruption_event"]["event_id"])
            self.drop_queued_audio()
            await self.send_json({"type": "interrupt"})
        elif t == "user_transcript":
            text = msg["user_transcription_event"]["user_transcript"]
            self.user_spoke = True
            self.silent_turns = self.silent_turns + 1 if text.strip() in ("", "...") else 0
            if not self.silent_turns:
                self.remember("user", text)
            log.info("[%s] You:   %s", self.board_id, text)
            await self.send_json({"type": "user_transcript", "text": text})
        elif t == "agent_response":
            text = msg["agent_response_event"]["agent_response"]
            if SKIP_GREETING and not self.user_spoke:
                return
            log.info("[%s] Agent: %s", self.board_id, text)
            self.remember("agent", text)
            await self.send_json({"type": "agent_response", "text": text})
            if self.silent_turns >= SILENT_TURNS_TO_CLOSE and self.close_task is None:
                self.close_task = asyncio.create_task(self._close_after_reply())
            elif 0 < self.silent_turns == SILENT_TURNS_TO_CLOSE - 1:
                # The prompt alone doesn't reliably stop the agent asking yet another question;
                # a contextual update (not spoken, not a user turn) steers the next silent turn.
                await up.send(json.dumps({"type": "contextual_update", "text": GOODBYE_HINT}))
        elif t == "conversation_initiation_metadata":
            cid = self.conversation_id = msg["conversation_initiation_metadata_event"]["conversation_id"]
            await self.send_json({"type": "session_started", "conversation_id": cid})
        elif t == "client_tool_call":
            call = msg["client_tool_call"]
            log.info("[%s] Tool:  %s %s", self.board_id, call.get("tool_name"), call.get("parameters"))
            params = call.get("parameters") or {}
            result, ok = CLIENT_TOOL_RESULT, True
            if call.get("tool_name") == "switch_photo" and self.ctx is not None:
                result, ok = await self.switch_photo(str(params.get("photo_id", "")))
            # answer at once so the agent doesn't stall for response_timeout_secs, and let the board
            # know (it shows the photo once it has a display)
            await up.send(json.dumps({"type": "client_tool_result", "tool_call_id": call["tool_call_id"],
                                      "result": result, "is_error": not ok}))
            if ok:
                await self.send_json({"type": "tool_call", "name": call.get("tool_name"), "parameters": params})
        # other event types (corrections, VAD scores, ...) are ignored, as in the bridge

    # ---- memory ----
    def remember(self, role: str, text: str):
        if self.ctx is not None and text.strip():
            self.transcript.append({"role": role, "text": text, "photo": self.ctx.current})

    async def switch_photo(self, photo_id: str) -> tuple[str, bool]:
        if photo_id not in self.ctx.photos:
            return (f"There is no photo with id {photo_id!r}. Available ids: "
                    f"{', '.join(self.ctx.photos)}.", False)
        self.ctx.current = photo_id
        try:
            await MEMORY.set_current_photo(self.board_id, photo_id)
        except Exception as e:
            log.warning("[%s] memory: could not store the current photo: %r", self.board_id, e)
        return self.ctx.describe(photo_id), True

    # ---- silence handling ----
    async def _open_mic_silence(self, up: ClientConnection):
        """Send real-time silence whenever the board isn't streaming the mic (see SILENCE_FRAME)."""
        frame = json.dumps({"user_audio_chunk": base64.b64encode(SILENCE_FRAME).decode()})
        interval = len(SILENCE_FRAME) / PCM_BYTES_PER_SEC
        next_t = time.monotonic()
        try:
            while self.upstream is up:
                if not self.recording:
                    await up.send(frame)      # deliberately doesn't count as activity
                next_t += interval
                await asyncio.sleep(max(0.0, next_t - time.monotonic()))
        except ConnectionClosed:
            pass

    async def _close_after_reply(self):
        """After repeated silent turns: let the agent's goodbye finish playing, then close."""
        while True:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if self.audio_q.empty() and now > self.play_until + 1.0 and now - self.last_agent_audio > 2.0:
                break
        self.close_task = None
        await self.close_upstream(f"{self.silent_turns} silent turns: closed after the goodbye")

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
                        self.recording = True
                        self.silent_turns = 0
                        if self.close_task is not None:   # the user answered after all
                            self.close_task.cancel()
                            self.close_task = None
                        self.drop_queued_audio()   # the user is talking over the reply; the board already stopped it
                        self.last_activity = time.monotonic()
                        await self.open_upstream_or_report()   # open the session while the user talks
                    elif ctrl == "end":
                        self.recording = False    # open-mic silence resumes, which closes the turn
        except WebSocketDisconnect:
            pass
        finally:
            watchdog.cancel()
            pacer.cancel()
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
    mem = memory_status
    if MEMORY is not None and not await MEMORY.healthy():
        mem = "error"
    return {"status": "ok", "memory": mem}
