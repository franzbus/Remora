"""Conversation memory: photos, per-photo notes and conversation history in PostgreSQL.

The agent is a reminiscence companion for a photo frame. Its prompt describes the photo on screen
({{location}}, {{people}}), what the person has shared about it before ({{memory_notes}}) and the
other photos it can switch to ({{catalog}}). This module:

  - loads that context for a board when an ElevenLabs session opens (board_context/variables),
  - tracks the photo on screen when the agent calls switch_photo (set_current_photo),
  - after each conversation, has a Token Factory LLM summarize the transcript and merge what the
    person said into each discussed photo's notes, and stores both (save_conversation).

Until boards have a display and upload their own photos, MOCK_CATALOG=true gives every board
without photos the sample catalog in mock_catalog.json.

Environment:
  DATABASE_URL           postgresql://user:pass@host:5432/db?sslmode=require (memory off if unset)
  TOKENFACTORY_API_KEY   Nebius Token Factory key (without it, transcripts are stored unsummarized)
  TOKENFACTORY_BASE_URL  default https://api.tokenfactory.nebius.com/v1
  SUMMARY_MODEL          default Qwen/Qwen3-30B-A3B-Instruct-2507
  MOCK_CATALOG           "true" to seed boards without photos from mock_catalog.json
"""
import asyncio
import datetime
import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import asyncpg
import httpx

log = logging.getLogger("remora.memory")

TOKENFACTORY_BASE_URL = os.getenv("TOKENFACTORY_BASE_URL", "https://api.tokenfactory.nebius.com/v1")
SUMMARY_MODEL = os.getenv("SUMMARY_MODEL", "Qwen/Qwen3-30B-A3B-Instruct-2507")
MAX_NOTES_CHARS = 1500
MOCK_CATALOG_FILE = Path(__file__).with_name("mock_catalog.json")

SCHEMA = """
CREATE TABLE IF NOT EXISTS boards (
    board_id         text PRIMARY KEY,
    user_id          text,                    -- set once boards are linked to users
    current_photo_id text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_at     timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS photos (
    board_id   text NOT NULL REFERENCES boards ON DELETE CASCADE,
    photo_id   text NOT NULL,
    location   text NOT NULL DEFAULT '',      -- what the photo shows
    people     text NOT NULL DEFAULT '',
    notes      text NOT NULL DEFAULT '',      -- what the person has shared about it (merged by the LLM)
    position   int  NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (board_id, photo_id)
);
CREATE TABLE IF NOT EXISTS conversations (
    id              bigserial PRIMARY KEY,
    board_id        text NOT NULL REFERENCES boards ON DELETE CASCADE,
    conversation_id text,                     -- ElevenLabs conversation id
    started_at      timestamptz NOT NULL,
    ended_at        timestamptz NOT NULL DEFAULT now(),
    transcript      jsonb NOT NULL,           -- [{"role", "text", "photo"}]
    summary         text,
    summary_error   text
);
CREATE INDEX IF NOT EXISTS conversations_board_idx ON conversations (board_id, ended_at DESC);
"""

SUMMARY_PROMPT = """You keep memory notes for a warm reminiscence companion that talks with an older \
person (who may have memory difficulties such as dementia) about photos on their photo frame.

You get, as JSON: the photos that were on screen during the latest conversation, each with the \
notes saved so far, and the transcript. Each transcript line has the speaker ("user" is the person, \
"agent" is the companion) and the id of the photo on screen at that moment.

Reply with JSON only:
{"summary": "<two or three sentences on what the person talked about>",
 "facts": [{"photo_id": "<id>", "fact": "<short phrase>", "quote": "<the person's exact words>"}]}

Rules:
- Facts come ONLY from "user" lines. Never use the companion's lines, guesses or suggestions.
- Every fact needs "quote": words copied exactly, character for character, from one "user" line, \
that state the fact. If you can't quote it, leave the fact out. Never invent or embellish details.
- Only facts that are NEW, i.e. not already in that photo's notes. An empty list is fine.
- A fact is a short phrase close to the person's own words: a name, relationship, place, date, \
story or a feeling they expressed. Also note topics that upset them, so the companion can be gentle.
- photo_id is the photo the fact is about, normally the one on screen when they said it.
- The summary also reports only what the person actually said.
"""


@dataclass
class Photo:
    photo_id: str
    location: str
    people: str
    notes: str


@dataclass
class BoardContext:
    board_id: str
    photos: dict[str, Photo] = field(default_factory=dict)   # in catalog order
    current: str | None = None

    def variables(self) -> dict[str, str]:
        """Values for the agent's dynamic variables."""
        photo = self.photos.get(self.current) if self.current else None
        others = [p for p in self.photos.values() if p.photo_id != self.current]
        return {
            "location": photo.location if photo else "",
            "people": photo.people if photo else "",
            "memory_notes": photo.notes if photo else "",
            "catalog": "\n".join(f"- {p.photo_id}: {p.location} (people: {p.people})" for p in others)
                       or "(no other photos)",
        }

    def describe(self, photo_id: str) -> str:
        """Tool result after switching: what the agent needs to know about the new photo."""
        p = self.photos[photo_id]
        return (f"The frame now shows photo {p.photo_id}: {p.location}. People in it: {p.people}. "
                f"What this person has shared about this photo before: {p.notes or 'nothing yet'}.")


class Memory:
    def __init__(self, dsn: str, tokenfactory_key: str = "", mock_catalog: bool = False):
        self.dsn = dsn
        self.tokenfactory_key = tokenfactory_key
        self.mock_catalog = json.loads(MOCK_CATALOG_FILE.read_text()) if mock_catalog else []
        self.pool: asyncpg.Pool | None = None
        self.pending: set[asyncio.Task] = set()   # conversation saves still running

    async def start(self):
        self.pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=5, command_timeout=10)
        async with self.pool.acquire() as con, con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock(727274)")   # one instance migrates at a time
            await con.execute(SCHEMA)
        log.info("memory: database ready (mock catalog: %s)", bool(self.mock_catalog))

    async def stop(self):
        if self.pending:   # let summaries of just-finished conversations land
            await asyncio.wait(self.pending, timeout=30)
        if self.pool:
            await self.pool.close()

    async def healthy(self) -> bool:
        try:
            async with self.pool.acquire() as con:
                return await asyncio.wait_for(con.fetchval("SELECT 1"), 3) == 1
        except Exception:
            return False

    # ---- session start / photo switching ----
    async def board_context(self, board_id: str) -> BoardContext:
        async with self.pool.acquire() as con, con.transaction():
            current = await con.fetchval(
                """INSERT INTO boards (board_id) VALUES ($1)
                   ON CONFLICT (board_id) DO UPDATE SET last_seen_at = now()
                   RETURNING current_photo_id""", board_id)
            rows = await con.fetch(
                "SELECT photo_id, location, people, notes FROM photos WHERE board_id = $1 "
                "ORDER BY position, photo_id", board_id)
            if not rows and self.mock_catalog:
                await con.executemany(
                    "INSERT INTO photos (board_id, photo_id, location, people, position) "
                    "VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",
                    [(board_id, p["photo_id"], p["location"], p["people"], i)
                     for i, p in enumerate(self.mock_catalog)])
                rows = [{**p, "notes": ""} for p in self.mock_catalog]
                log.info("[%s] memory: seeded the mock catalog (%d photos)", board_id, len(rows))
        ctx = BoardContext(board_id, {r["photo_id"]: Photo(r["photo_id"], r["location"], r["people"], r["notes"])
                                      for r in rows})
        ctx.current = current if current in ctx.photos else next(iter(ctx.photos), None)
        return ctx

    async def set_current_photo(self, board_id: str, photo_id: str):
        async with self.pool.acquire() as con:
            await con.execute("UPDATE boards SET current_photo_id = $2 WHERE board_id = $1", board_id, photo_id)

    # ---- after the conversation ----
    def save_conversation_later(self, ctx: BoardContext, conversation_id: str | None,
                                started_at: datetime.datetime, transcript: list[dict]):
        task = asyncio.create_task(self.save_conversation(ctx, conversation_id, started_at, transcript))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def save_conversation(self, ctx: BoardContext, conversation_id: str | None,
                                started_at: datetime.datetime, transcript: list[dict]):
        summary, notes, error = None, {}, None
        try:
            summary, notes = await self.summarize(ctx, transcript)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:500]
            log.warning("[%s] memory: summary failed: %s", ctx.board_id, error)
        try:
            async with self.pool.acquire() as con, con.transaction():
                await con.execute(
                    """INSERT INTO conversations (board_id, conversation_id, started_at, transcript, summary, summary_error)
                       VALUES ($1, $2, $3, $4::jsonb, $5, $6)""",
                    ctx.board_id, conversation_id, started_at, json.dumps(transcript), summary, error)
                for photo_id, text in notes.items():
                    await con.execute(
                        "UPDATE photos SET notes = $3, updated_at = now() WHERE board_id = $1 AND photo_id = $2",
                        ctx.board_id, photo_id, text)
            log.info("[%s] memory: saved conversation (%d turns, notes updated for %s)",
                     ctx.board_id, len(transcript), sorted(notes) or "no photos")
        except Exception:
            log.exception("[%s] memory: could not save the conversation", ctx.board_id)

    async def summarize(self, ctx: BoardContext, transcript: list[dict]) -> tuple[str, dict[str, str]]:
        if not self.tokenfactory_key:
            raise RuntimeError("TOKENFACTORY_API_KEY is not set")
        shown = list(dict.fromkeys(t["photo"] for t in transcript if t.get("photo") in ctx.photos))
        payload = {
            "photos": [{"photo_id": i, "shows": ctx.photos[i].location, "people": ctx.photos[i].people,
                        "notes_so_far": ctx.photos[i].notes} for i in shown],
            "transcript": transcript,
        }
        async with httpx.AsyncClient(base_url=TOKENFACTORY_BASE_URL, timeout=60) as client:
            r = await client.post("/chat/completions", headers={"Authorization": f"Bearer {self.tokenfactory_key}"},
                                  json={"model": SUMMARY_MODEL, "temperature": 0,
                                        "response_format": {"type": "json_object"},
                                        "messages": [{"role": "system", "content": SUMMARY_PROMPT},
                                                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]})
            r.raise_for_status()
        out = json.loads(r.json()["choices"][0]["message"]["content"])
        summary = str(out.get("summary", "")).strip()
        # Keep only facts whose quote really is the person's words; the LLM never rewrites notes,
        # verified facts are appended, so it can't drop or distort what is already remembered.
        said = _norm(" ".join(t["text"] for t in transcript if t["role"] == "user"))
        notes, dropped = {}, 0
        for f in out.get("facts") or []:
            if not isinstance(f, dict):
                continue
            pid, fact, quote = f.get("photo_id"), str(f.get("fact", "")).strip(), _norm(str(f.get("quote", "")))
            if pid not in shown or not fact or len(quote) < 3 or quote not in said:
                dropped += 1
                continue
            current = notes.get(pid, ctx.photos[pid].notes)
            if _norm(fact) in _norm(current):
                continue
            merged = f"{current}; {fact}" if current else fact
            if len(merged) <= MAX_NOTES_CHARS:
                notes[pid] = merged
        if dropped:
            log.info("[%s] memory: dropped %d unverified facts", ctx.board_id, dropped)
        return summary, notes


def _norm(text: str) -> str:
    """Lowercase, letters/digits only, single spaces: for matching quotes against the transcript."""
    return " ".join(re.sub(r"[^\w]+", " ", text.lower()).split())


def from_env() -> Memory | None:
    dsn = os.getenv("DATABASE_URL", "")
    if not dsn:
        return None
    return Memory(dsn, os.getenv("TOKENFACTORY_API_KEY", ""),
                  os.getenv("MOCK_CATALOG", "false").lower() == "true")
