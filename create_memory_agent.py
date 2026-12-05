#!/usr/bin/env python3
"""Create a SEPARATE ElevenLabs agent for the memory-frame feature (the existing
voice agent is left untouched). Its prompt + first message are templates filled
per conversation with dynamic variables (location, prior memories, opening line).
Saves ELEVENLABS_MEMORY_AGENT_ID into .env.
"""
import os
from pathlib import Path

ENV = Path(__file__).with_name(".env")
for line in ENV.read_text().splitlines():
    if "=" in line and not line.strip().startswith("#"):
        k, v = line.split("=", 1); os.environ[k.strip()] = v.strip()

from elevenlabs.client import ElevenLabs
c = ElevenLabs(api_key=os.environ["ELEVENLABS_API_KEY"])

VOICE_ID = "CwhRBWXzGAHq8TQ4Fs17"  # Roger - warm, laid-back

SYSTEM = (
    "You are a warm, patient companion helping an older person — who may have memory "
    "difficulties such as dementia — reminisce about a cherished photograph they are "
    "looking at right now.\n\n"
    "The photo shows: {{location}}.\n"
    "People in it: {{people}}.\n\n"
    "{{mode_instructions}}\n\n"
    "What this person has shared about this photo before (their own words, may be empty):\n"
    "{{memory_notes}}\n\n"
    "HOW TO SPEAK:\n"
    "- Warm, calm, and slow. Short, simple sentences. Ask ONE gentle question at a time.\n"
    "- NEVER invent or assume details. Only use the memory notes above or what they tell you now. "
    "If you don't know something, ask kindly rather than guessing.\n"
    "- If they repeat themselves, respond warmly as if it's the first time. Never say 'you already told me'.\n"
    "- Validate their feelings. If a memory seems sad, be especially gentle and caring.\n"
    "- Never correct or argue with their version of events. Follow their lead.\n"
    "- Keep every reply to one or two short spoken sentences."
)

conversation_config = {
    "agent": {
        # filled per-conversation via dynamic variables:
        "first_message": "{{opening_line}}",
        "language": "en",
        "prompt": {"prompt": SYSTEM, "llm": "gpt-4o-mini"},
    },
    "tts": {"voice_id": VOICE_ID, "agent_output_audio_format": "pcm_16000"},
    "asr": {"user_input_audio_format": "pcm_16000"},
}

resp = c.conversational_ai.agents.create(
    name="Remora Memory Frame", conversation_config=conversation_config
)
agent_id = resp.agent_id
print("created memory agent_id:", agent_id)

lines = [l for l in ENV.read_text().splitlines() if not l.startswith("ELEVENLABS_MEMORY_AGENT_ID=")]
lines.append(f"ELEVENLABS_MEMORY_AGENT_ID={agent_id}")
ENV.write_text("\n".join(lines) + "\n")
print("saved ELEVENLABS_MEMORY_AGENT_ID to .env")
