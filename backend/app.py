import os
import logging
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import Response
from openai import AsyncOpenAI

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# --- Configuration from environment variables (injected via SecretStash) ---
ELEVENLABS_API_KEY = os.environ["ELEVENLABS_API_KEY"]
NEBIUS_API_KEY = os.environ["NEBIUS_API_KEY"]

ELEVENLABS_BASE_URL = "https://api.elevenlabs.io/v1"
ELEVENLABS_STT_MODEL = os.getenv("ELEVENLABS_STT_MODEL", "scribe_v1")
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "21m00Tcm4TlvDq8ikWAM")  # Rachel
ELEVENLABS_TTS_MODEL = os.getenv("ELEVENLABS_TTS_MODEL", "eleven_flash_v2_5")

TOKEN_FACTORY_MODEL = os.getenv("TOKEN_FACTORY_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash-1017-fast")

SYSTEM_PROMPT = os.getenv(
    "SYSTEM_PROMPT",
    "You are a helpful voice assistant. Keep responses concise — under 3 sentences."
)

# --- Clients ---
token_factory = AsyncOpenAI(
    base_url="https://api.tokenfactory.nebius.com/v1/",
    api_key=NEBIUS_API_KEY,
)

http_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(60.0))
    yield
    await http_client.aclose()


app = FastAPI(lifespan=lifespan)


# --- ElevenLabs STT ---
async def speech_to_text(audio_bytes: bytes, content_type: str) -> str:
    """Send audio to ElevenLabs Speech-to-Text and return the transcript."""
    ext_map = {
        "audio/wav": "audio.wav",
        "audio/x-wav": "audio.wav",
        "audio/mpeg": "audio.mp3",
        "audio/mp3": "audio.mp3",
        "audio/webm": "audio.webm",
        "audio/ogg": "audio.ogg",
        "audio/flac": "audio.flac",
        "application/octet-stream": "audio.wav",
    }
    filename = ext_map.get(content_type, "audio.wav")

    response = await http_client.post(
        f"{ELEVENLABS_BASE_URL}/speech-to-text",
        headers={"xi-api-key": ELEVENLABS_API_KEY},
        files={"file": (filename, audio_bytes, content_type)},
        data={"model_id": ELEVENLABS_STT_MODEL},
    )

    if response.status_code != 200:
        logger.error(f"ElevenLabs STT error {response.status_code}: {response.text}")
        raise HTTPException(status_code=502, detail="Speech-to-text failed")

    result = response.json()
    transcript = result.get("text", "").strip()
    logger.info(f"STT transcript: {transcript}")
    return transcript


# --- Token Factory LLM ---
async def generate_response(transcript: str) -> str:
    """Send transcript to Token Factory LLM and return the response text."""
    completion = await token_factory.chat.completions.create(
        model=TOKEN_FACTORY_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": transcript},
        ],
        max_tokens=150,
        temperature=0.7,
    )

    reply = completion.choices[0].message.content.strip()
    logger.info(f"LLM response: {reply}")
    return reply


# --- ElevenLabs TTS ---
async def text_to_speech(text: str) -> bytes:
    """Send text to ElevenLabs TTS and return audio bytes."""
    response = await http_client.post(
        f"{ELEVENLABS_BASE_URL}/text-to-speech/{ELEVENLABS_VOICE_ID}",
        headers={
            "xi-api-key": ELEVENLABS_API_KEY,
            "Content-Type": "application/json",
        },
        json={
            "text": text,
            "model_id": ELEVENLABS_TTS_MODEL,
        },
        params={"output_format": "mp3_44100_128"},
    )

    if response.status_code != 200:
        logger.error(f"ElevenLabs TTS error {response.status_code}: {response.text}")
        raise HTTPException(status_code=502, detail="Text-to-speech failed")

    return response.content


# --- Main endpoint ---
@app.post("/converse")
async def converse(request: Request):
    """
    Full pipeline: audio in → STT → LLM → TTS → audio out.

    Device sends: POST /converse with audio bytes in the body.
    Device receives: audio/mpeg response body.
    """
    audio_bytes = await request.body()
    content_type = request.headers.get("content-type", "application/octet-stream")

    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio body")

    logger.info(f"Received {len(audio_bytes)} bytes of audio ({content_type})")

    # Step 1: Speech to text
    transcript = await speech_to_text(audio_bytes, content_type)
    if not transcript:
        raise HTTPException(status_code=422, detail="Could not transcribe audio")

    # Step 2: LLM reasoning
    reply_text = await generate_response(transcript)

    # Step 3: Text to speech
    audio_response = await text_to_speech(reply_text)

    logger.info(f"Returning {len(audio_response)} bytes of audio")

    return Response(
        content=audio_response,
        media_type="audio/mpeg",
        # Headers can only carry Latin-1 text, so URL-encode them as UTF-8.
        # The device must URL-decode these values.
        headers={
            "X-Transcript": quote(transcript),
            "X-Reply-Text": quote(reply_text),
        },
    )


# --- Health check ---
@app.get("/health")
async def health():
    return {"status": "ok"}