#!/usr/bin/env python3
"""Create an ElevenLabs Conversational AI agent tuned for the Atech device,
and save its agent_id into .env."""
import os
from pathlib import Path

ENV = Path(__file__).with_name(".env")
for line in ENV.read_text().splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, v = line.split("=", 1); os.environ[k.strip()] = v.strip()

from elevenlabs.client import ElevenLabs
c = ElevenLabs(api_key=os.environ["ELEVENLABS_API_KEY"])

VOICE_ID = "CwhRBWXzGAHq8TQ4Fs17"  # Roger - laid-back, casual
SYSTEM = (
    "You are a friendly, concise voice assistant built into a small hardware device. "
    "Answer the user's question helpfully in one or two short, natural spoken sentences. "
    "Avoid lists, markdown, or long explanations — keep it brief and conversational."
)

conversation_config = {
    "agent": {
        "first_message": "Hi! Ask me a question.",
        "language": "en",
        "prompt": {"prompt": SYSTEM, "llm": "gpt-4o-mini"},
    },
    "tts": {"voice_id": VOICE_ID, "agent_output_audio_format": "pcm_16000"},
    "asr": {"user_input_audio_format": "pcm_16000"},
}

resp = c.conversational_ai.agents.create(
    name="Remora Voice Agent", conversation_config=conversation_config
)
agent_id = resp.agent_id
print("created agent_id:", agent_id)

lines = [l for l in ENV.read_text().splitlines() if not l.startswith("ELEVENLABS_AGENT_ID=")]
lines.append(f"ELEVENLABS_AGENT_ID={agent_id}")
ENV.write_text("\n".join(lines) + "\n")
print("saved ELEVENLABS_AGENT_ID to .env")
