# backend: cloud voice-agent relay

The server-side version of [`../voice_agent_bridge.py`](../voice_agent_bridge.py). The board
connects over WiFi instead of USB to a Mac, and the backend relays its audio to the same
**ElevenLabs Conversational AI agent**. ElevenLabs does speech-to-text, the LLM and text-to-speech.

```
[board: mic + speaker] ──WebSocket /ws──► [backend: relay] ──WebSocket──► [ElevenLabs agent]
                       ◄── 16 kHz PCM ───                  ◄──────────────  STT + LLM + TTS
```

## Why it scales
- **No per-board computer.** One backend instance handles many boards at once (asyncio, a few KB
  of state per connection). The service is stateless, so you can run more instances behind a load
  balancer that supports WebSockets.
- **ElevenLabs sessions open only when needed.** A board's WebSocket stays open, but its
  ElevenLabs conversation opens on a button press and closes after `IDLE_TIMEOUT` seconds of
  silence. Idle boards don't use conversation minutes or the plan's concurrent-conversation limit.
  The agent remembers earlier questions while a session is open.
- **Quiet users get a contextual check-in, then a goodbye.** Between button presses the backend
  streams real-time silence (an "open mic"), because the agent's turn and silence timers only run
  while audio arrives. After ~15 s of silence (the agent's `turn_timeout`) the agent asks one short
  question about what you were discussing; after another ~15 s it says a brief goodbye and the
  backend closes the session (`SILENT_TURNS_TO_CLOSE`).
- **The API key stays on the server.** The backend gets short-lived signed URLs from ElevenLabs.
  Boards only need `REMORA_NETWORK_TOKEN`.

## Device protocol (`/ws`)
Each board identifies itself with two headers on the WebSocket request. They are headers, not
URL parameters, so the token doesn't appear in access logs:

| Header | Meaning |
|--------|---------|
| `X-Remora-Board-Id` | **required.** Unique board id, `[A-Za-z0-9_-]{1,64}`. The firmware sends `remora-<chip MAC>`. Used in logs and passed to ElevenLabs as the conversation's `user_id`, so every conversation is tagged with its board |
| `X-Remora-Network-Token` | must equal `REMORA_NETWORK_TOKEN` when that is set. One shared secret for all boards |

A connection with a missing or invalid board id, or a wrong token, is rejected (HTTP 403) before
any ElevenLabs session opens. Linking boards to users isn't built yet. The board id is the key
it would use.

| Direction | Frame | Meaning |
|-----------|-------|---------|
| board → backend | binary | mic audio, 16 kHz mono s16le PCM (e.g. 1024-byte chunks) |
| board → backend | `{"type":"start"}` | button pressed, the user is speaking |
| board → backend | `{"type":"end"}` | button pressed again; the backend streams real-time silence until the next `start`, so the agent can close the turn and time out silence |
| backend → board | binary | reply audio, 16 kHz mono s16le PCM, at most `SPEAKER_CHUNK` bytes per frame, sent at playback speed and at most `AUDIO_LEAD_MS` (0.5 s) ahead, so the board only needs a small buffer |
| backend → board | `{"type":"interrupt"}` | the user barged in: stop the speaker and drop buffered audio |
| backend → board | `{"type":"user_transcript"\|"agent_response","text":...}` | transcripts (optional for the board) |
| backend → board | `{"type":"session_started"\|"session_ended"}` | ElevenLabs session lifecycle (e.g. for LED state) |
| backend → board | `{"type":"tool_call","name":...,"parameters":{...}}` | the agent called a client tool (e.g. `switch_photo`); the backend has already answered the agent, so this is for the board to act on (future display) |
| backend → board | `{"type":"error","detail":...}` | the agent couldn't be reached |

The board should reconnect automatically if the WebSocket drops.

## Configuration
Set environment variables; see [`.env.example`](.env.example). `ELEVENLABS_API_KEY` and
`ELEVENLABS_AGENT_ID` are required. Use the agent from [`../create_agent.py`](../create_agent.py).
It already outputs `pcm_16000`, which the board plays directly. Set `REMORA_NETWORK_TOKEN` in any
deployment that's reachable from the internet. Without it, anyone could use your ElevenLabs credits.

## Run locally
```bash
cd backend
pip install -r requirements.txt
export ELEVENLABS_API_KEY=... ELEVENLABS_AGENT_ID=...
uvicorn app:app --port 8000

# without a board: send a 16 kHz mono WAV question and save the spoken reply
python3 test_client.py question.wav ws://localhost:8000/ws reply.wav
```

## Docker
```bash
docker build -t remora-backend backend/
docker run -p 8000:8000 -e ELEVENLABS_API_KEY -e ELEVENLABS_AGENT_ID -e REMORA_NETWORK_TOKEN remora-backend
```

## Firmware
[`../voice_agent_wifi`](../voice_agent_wifi) is the board side of this protocol: the
`voice_agent` push-to-talk flow over WiFi + WebSocket.
