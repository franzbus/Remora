#!/usr/bin/env python3
"""Mock board: hold a multi-turn conversation with the backend from WAV files, then hang up.

    python3 mock_board.py [--url ws://localhost:8000/ws] [--board remora-MOCK00000001] turn1.wav turn2.wav ...

Each WAV (16 kHz mono 16-bit PCM) is one button press: it is streamed in real time, then the mock
waits for the agent's reply to finish before the next turn. After the last reply it disconnects,
which ends the ElevenLabs session (and, with memory enabled, triggers the summary). Events and
transcripts are printed; reply audio is discarded.

Make test turns on macOS with:
    say -o turn.wav --file-format=WAVE --data-format=LEI16@16000 "Hello there"

Environment: REMORA_NETWORK_TOKEN (if the backend needs it), REMORA_INSECURE_TLS=1 for a
self-signed wss:// backend.
"""
import argparse
import asyncio
import json
import os
import ssl
import time
import wave

from websockets.asyncio.client import connect

CHUNK = 1024          # bytes per frame, the same as the firmware (512 samples, 32 ms)
REPLY_TIMEOUT = 25    # seconds to wait for a reply to start
REPLY_GAP = 2.5       # seconds without audio that count as the end of a reply


def read_pcm(path: str) -> bytes:
    with wave.open(path, "rb") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2), \
            f"{path}: need 16 kHz mono 16-bit WAV"
        return w.readframes(w.getnframes())


async def main(args):
    headers = {"X-Remora-Board-Id": args.board}
    if os.getenv("REMORA_NETWORK_TOKEN"):
        headers["X-Remora-Network-Token"] = os.environ["REMORA_NETWORK_TOKEN"]
    kwargs = {}
    if args.url.startswith("wss://") and os.getenv("REMORA_INSECURE_TLS") == "1":
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        kwargs["ssl"] = ctx
    t0 = time.monotonic()

    def show(text: str):
        print(f"{time.monotonic() - t0:6.1f}s  {text}")

    async with connect(args.url, additional_headers=headers, **kwargs) as ws:
        for path in args.turns:
            pcm = read_pcm(path)
            await ws.send(json.dumps({"type": "start"}))
            for i in range(0, len(pcm), CHUNK):           # real time, like the mic
                await ws.send(pcm[i:i + CHUNK])
                await asyncio.sleep(CHUNK / 2 / 16000)
            await ws.send(json.dumps({"type": "end"}))
            show(f"[sent {path}]")
            timeout, audio = REPLY_TIMEOUT, 0
            while True:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout)
                except asyncio.TimeoutError:
                    break
                if isinstance(msg, bytes):
                    audio += len(msg)
                    timeout = REPLY_GAP
                    continue
                ev = json.loads(msg)
                detail = ev.get("text") or ev.get("detail") or ""
                if ev["type"] == "tool_call":
                    detail = f'{ev["name"]} {ev["parameters"]}'
                show(f'{ev["type"]}: {detail}')
                if ev["type"] == "session_ended":
                    break
            show(f"[reply audio: {audio / 32000:.1f} s]")
    show("[disconnected]")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="ws://localhost:8000/ws")
    ap.add_argument("--board", default="remora-MOCK00000001")
    ap.add_argument("turns", nargs="+", help="WAV files, one per button press")
    asyncio.run(main(ap.parse_args()))
