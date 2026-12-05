# backend — cloud voice pipeline

A small FastAPI service that does one full voice turn per request, so the board doesn't need a
computer running a bridge:

```
[board] ──POST /converse (audio)──► [backend] ──► ElevenLabs STT
                                              ──► Nebius Token Factory LLM
                                              ──► ElevenLabs TTS
[board] ◄──── audio/mpeg reply ──────────────┘
```

## Endpoints
| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/converse` | Body = raw audio (`Content-Type` e.g. `audio/wav`). Returns `audio/mpeg`. Response headers `X-Transcript` and `X-Reply-Text` are URL-encoded UTF-8. |
| `GET`  | `/health`   | `{"status": "ok"}` |

## Configuration
Configuration comes from environment variables; see [`.env.example`](.env.example).
`ELEVENLABS_API_KEY` and `NEBIUS_API_KEY` are required.

## Run locally
```bash
cd backend
pip install -r requirements.txt
export ELEVENLABS_API_KEY=... NEBIUS_API_KEY=...
uvicorn app:app --reload --port 8000

curl -sS -D - -X POST --data-binary @some.wav -H 'Content-Type: audio/wav' \
  http://localhost:8000/converse -o reply.mp3
```

## Docker
```bash
docker build -t remora-backend backend/
docker run -p 8000:8000 -e ELEVENLABS_API_KEY -e NEBIUS_API_KEY remora-backend
```
