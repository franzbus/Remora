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
- **The API key stays on the server.** The backend gets short-lived signed URLs from ElevenLabs.
  Boards only need `DEVICE_TOKEN`.

## Device protocol (`/ws?token=<DEVICE_TOKEN>&device=<optional-name>`)
| Direction | Frame | Meaning |
|-----------|-------|---------|
| board → backend | binary | mic audio, 16 kHz mono s16le PCM (e.g. 1024-byte chunks) |
| board → backend | `{"type":"start"}` | button pressed, the user is speaking |
| board → backend | `{"type":"end"}` | button pressed again; the backend sends 1 s of silence to close the turn, as the bridge does |
| backend → board | binary | reply audio, 16 kHz mono s16le PCM, at most `SPEAKER_CHUNK` bytes per frame. Feed it to the speaker |
| backend → board | `{"type":"interrupt"}` | the user barged in: stop the speaker and drop buffered audio |
| backend → board | `{"type":"user_transcript"\|"agent_response","text":...}` | transcripts (optional for the board) |
| backend → board | `{"type":"session_started"\|"session_ended"}` | ElevenLabs session lifecycle (e.g. for LED state) |
| backend → board | `{"type":"error","detail":...}` | the agent couldn't be reached |

The board should reconnect automatically if the WebSocket drops.

## Configuration
Set environment variables; see [`.env.example`](.env.example). `ELEVENLABS_API_KEY` and
`ELEVENLABS_AGENT_ID` are required. Use the agent from [`../create_agent.py`](../create_agent.py).
It already outputs `pcm_16000`, which the board plays directly. Set `DEVICE_TOKEN` in any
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
docker run -p 8000:8000 -e ELEVENLABS_API_KEY -e ELEVENLABS_AGENT_ID -e DEVICE_TOKEN remora-backend
```

## Firmware
The current `voice_agent` firmware talks to the bridge over USB serial. To use the backend, the
board needs a WiFi + WebSocket build: WiFi as in `audio_cloud`, plus an Arduino WebSocket client
library such as `links2004/WebSockets`. It should send the frames above and buffer incoming PCM
into `speaker_play_pcm`.
