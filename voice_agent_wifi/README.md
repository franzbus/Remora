# voice_agent_wifi

The `voice_agent` push-to-talk voice assistant over **WiFi**, without a USB cable to a Mac. The
board connects by WebSocket to the Remora backend ([`../backend`](../backend)), which relays the
audio to the ElevenLabs agent.

```
[board] ──WiFi / WebSocket──► [backend] ──► [ElevenLabs agent: STT + LLM + TTS]
```

## Configure
Network settings live in `config.h`, not in `project.yaml`. `config.h` is gitignored, so each
person or board keeps their own:

```bash
cd voice_agent_wifi
cp config.example.h config.h     # then edit config.h
```

| Setting | Value |
|---------|-------|
| `WIFI_SSID`, `WIFI_PASS` | your 2.4 GHz network |
| `BACKEND_HOST`, `BACKEND_PORT` | where the backend runs: your computer's LAN IP and `8000` for local testing, or your deployment's host and `443` |
| `BACKEND_TLS` | `true` for a `wss://` deployment. The certificate is **not** verified (encrypted, but not authenticated) |
| `REMORA_NETWORK_TOKEN` | the backend's `REMORA_NETWORK_TOKEN` (shared by all boards) |

The board id is not configured: it is `remora-<chip MAC>`, read from the chip. `atech monitor` prints it at boot as `board_id`.

If `config.h` is missing, `atech build` stops with a message telling you to create it.

## Run
```bash
# 1. backend (see ../backend/README.md), reachable from the board's network
cd backend && uvicorn app:app --host 0.0.0.0 --port 8000
# 2. flash
atech validate voice_agent_wifi && atech upload voice_agent_wifi
atech monitor        # WiFi/WebSocket diagnostics and the conversation transcript
```

## Use
| LED | Meaning |
|-----|---------|
| dim red | not connected to WiFi or the backend |
| green | ready: click the button and ask |
| red | listening: click again when done |
| amber | thinking |
| blue | speaking. Click to interrupt and ask something else |
| bright red flash | not connected, or the backend couldn't reach the agent |

## How it works
- Mic audio goes from the capture task into a ring buffer and is sent as 1024-byte binary frames.
- Reply audio is received into a ~2 s ring buffer. A FreeRTOS task on core 0 drains it with
  `speaker.writeSamples()`, which blocks, so `loop()` never waits. The backend sends audio at
  playback speed (at most `AUDIO_LEAD_MS`, 0.5 s, ahead), which replaces the bridge's per-chunk ack.
- The WebSocket reconnects on its own (every 2 s) and a heartbeat detects dead links.
