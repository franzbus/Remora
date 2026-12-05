# RemoraDevice — Atech voice experiments

Firmware + host-side tooling for an [Atech](https://atech.dev) ESP32-S3 board, built up from
simple light/sound demos to a **real-time voice agent** powered by
[ElevenLabs Conversational AI](https://elevenlabs.io).

The board is the voice interface (microphone + speaker + button + LED grid); a small Python
bridge on the computer relays audio to/from ElevenLabs' cloud, which does STT → LLM → TTS.

```
[board: mic + speaker]  ──USB──►  [Mac: bridge (relay)]  ──WebSocket──►  [ElevenLabs cloud]
                                                                          STT + LLM + TTS
```

## Hardware
- Atech 14-port board (ESP32-S3)
- Modules: Microphone (ports 1–2), LED Grid (4), Button (5), Speaker (9–10)
- A USB-C **data** cable

## Setup
```bash
pip install -r requirements.txt          # Python 3.10+
cp .env.example .env                      # then add your ElevenLabs key
python3 create_agent.py                   # creates an agent, writes ELEVENLABS_AGENT_ID to .env
```
Flash the firmware you want and talk to the board:
```bash
atech upload voice_agent                  # the voice-agent firmware
python3 -u voice_agent_bridge.py          # start the bridge; click button, speak, click again
```

## Firmware projects (`atech` SDK, each is a `project.yaml`)
| Dir | What it does |
|-----|--------------|
| `voice_light` | Clap or button toggles the LED grid; speaks "turn on"/"turn off" (embedded PCM). |
| `audio_cloud` | Streams mic audio over WiFi to an MQTT broker (unlimited length). Needs your WiFi creds. |
| `audio_play`  | Plays a WAV out the speaker (`speaker_play_pcm`), driven by `play_clip.py`. |
| `echo`        | Records a clip on-device, waits 2 s, plays it back. |
| `voice_agent` | Streams mic to USB and plays replies — the ElevenLabs voice-agent firmware. |
| `voice_agent_wifi` | The same voice agent over WiFi + WebSocket via `backend/`, no computer needed. Settings go in `voice_agent_wifi/config.h` (copy `config.example.h`). |

## Host tools
| Script | Purpose |
|--------|---------|
| `voice_agent_bridge.py` | Board ⇄ ElevenLabs Conversational AI over USB. Auto-reconnects. |
| `create_agent.py`       | Creates the ElevenLabs agent (voice, prompt, PCM 16 kHz). |
| `transcript_server.py`  | Web viewer: reassembles cloud audio + transcribes (Vosk). |
| `dashboard.py`          | Terminal live level meter + transcripts. |
| `play_clip.py`          | Plays a saved WAV out the device speaker. |

## Backend (`backend/`)
A cloud version of `voice_agent_bridge.py`. Boards connect over WiFi/WebSocket and the backend
relays their audio to the same ElevenLabs agent, so you don't need a computer for each board.
See [`backend/README.md`](backend/README.md).

## Notes
- **Audio format everywhere is 16 kHz mono 16-bit PCM** (matches the mic/speaker).
- On-device recording maxes at ~3 s (mic buffer); unlimited length requires streaming.
- The board has 2 I2S buses: mic + one speaker (a second speaker needs the mic removed).

## Secrets
`.env` holds your ElevenLabs API key and agent id and is **gitignored** — never commit it.
`audio_cloud/project.yaml` ships with WiFi placeholders; put your 2.4 GHz creds in before flashing.
`voice_agent_wifi` reads WiFi, backend address and token from `voice_agent_wifi/config.h`, which is **gitignored**.
