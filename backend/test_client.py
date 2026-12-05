#!/usr/bin/env python3
"""Pretend to be a board: send a WAV question to the backend and save the spoken reply.

    python3 test_client.py question.wav [ws://localhost:8000/ws] [reply.wav]

Set REMORA_NETWORK_TOKEN in the environment if the backend requires it. REMORA_BOARD_ID
(default "test-client") is the board id it reports. REMORA_INSECURE_TLS=1 accepts a self-signed
certificate (TLS_SELF_SIGNED backends), like the board does.

The input must be 16 kHz mono 16-bit PCM, the format the board's microphone produces.
For example: ffmpeg -i in.m4a -ar 16000 -ac 1 -sample_fmt s16 question.wav
"""
import asyncio
import json
import os
import ssl
import sys
import wave

from websockets.asyncio.client import connect

CHUNK = 1024          # bytes per frame, the same as the firmware (512 samples, 32 ms)
REPLY_TIMEOUT = 20    # seconds to wait for the reply to start
REPLY_GAP = 2.0       # seconds without audio that count as the end of the reply


async def main(wav_path: str, url: str, out_path: str):
    with wave.open(wav_path, "rb") as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2), \
            "need 16 kHz mono 16-bit WAV"
        pcm = w.readframes(w.getnframes())

    reply = bytearray()
    headers = {"X-Remora-Board-Id": os.getenv("REMORA_BOARD_ID", "test-client")}
    if os.getenv("REMORA_NETWORK_TOKEN"):
        headers["X-Remora-Network-Token"] = os.environ["REMORA_NETWORK_TOKEN"]
    kwargs = {}
    if url.startswith("wss://") and os.getenv("REMORA_INSECURE_TLS") == "1":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        kwargs["ssl"] = ctx
    async with connect(url, additional_headers=headers, **kwargs) as ws:
        await ws.send(json.dumps({"type": "start"}))
        for i in range(0, len(pcm), CHUNK):           # stream in real time, like the mic
            await ws.send(pcm[i:i + CHUNK])
            await asyncio.sleep(CHUNK / 2 / 16000)
        await ws.send(json.dumps({"type": "end"}))
        print("[sent question, waiting for reply]")

        timeout = REPLY_TIMEOUT
        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout)
            except asyncio.TimeoutError:
                break
            if isinstance(msg, bytes):
                reply += msg
                timeout = REPLY_GAP
            else:
                print("  ", json.loads(msg))

    with wave.open(out_path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(reply))
    print(f"[saved {len(reply) / 32000:.1f} s of reply audio to {out_path}]")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(
        sys.argv[1],
        sys.argv[2] if len(sys.argv) > 2 else "ws://localhost:8000/ws",
        sys.argv[3] if len(sys.argv) > 3 else "reply.wav",
    ))
