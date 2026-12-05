#!/usr/bin/env python3
"""Play a reconstructed WAV out of the device speaker (ports 9-10).

Streams the WAV's 16 kHz mono PCM to the board's `speaker_play_pcm` action in
small base64 chunks. The board blocks until each chunk has played, which paces us.

Usage: python3 play_clip.py ~/Desktop/RemoraDevice/clips/clip_9.wav
"""
import sys, os, wave, base64, time
from atech import Board, ActionRejected

CLIPS = os.path.expanduser("~/Desktop/RemoraDevice/clips")
CHUNK_BYTES = 1024      # 512 samples -> ~1368 base64 chars (< 3000 cap)

def resolve(arg):
    """Accept a full path, '~', a filename, or just a number like '10'."""
    if arg is None:
        return os.path.join(CLIPS, "clip_9.wav")
    arg = os.path.expanduser(arg)
    if os.path.isfile(arg):
        return arg
    if arg.isdigit():
        return os.path.join(CLIPS, f"clip_{arg}.wav")
    name = arg if arg.endswith(".wav") else arg + ".wav"
    return os.path.join(CLIPS, os.path.basename(name))

path = resolve(sys.argv[1] if len(sys.argv) > 1 else None)
if not os.path.isfile(path):
    sys.exit(f"not found: {path}\n(clips are in {CLIPS})")

# optional 2nd arg = volume 0.0..1.0 (1.0 is loudest; may clip on loud peaks)
VOL = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0

w = wave.open(path, "rb")
assert w.getnchannels() == 1 and w.getframerate() == 16000 and w.getsampwidth() == 2, \
    "need 16 kHz mono 16-bit"
pcm = w.readframes(w.getnframes())
secs = len(pcm) / 2 / 16000
nchunks = (len(pcm) + CHUNK_BYTES - 1) // CHUNK_BYTES
print(f"playing {path}: {secs:.2f}s, {len(pcm)} bytes, {nchunks} chunks", flush=True)

t0 = time.time()
with Board.connect() as board:
    board.call("speaker_set_volume", str(VOL), timeout=3.0)   # turn it up first
    print(f"volume set to {VOL}", flush=True)
    sent = 0
    for i in range(0, len(pcm), CHUNK_BYTES):
        b64 = base64.b64encode(pcm[i:i+CHUNK_BYTES]).decode()
        try:
            board.call("speaker_play_pcm", b64, timeout=5.0)
        except ActionRejected as e:
            print(f"  chunk {sent} rejected: {e}", flush=True)
        sent += 1
        if sent % 25 == 0:
            print(f"  {sent}/{nchunks} chunks sent", flush=True)
print(f"done in {time.time()-t0:.1f}s (audio was {secs:.1f}s)", flush=True)
