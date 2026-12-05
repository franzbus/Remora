#!/usr/bin/env python3
"""Tiny SQLite store of memories, keyed by photo/location.

First time a photo is shown: the user narrates it and we capture their words.
Later: those words are fed back to the agent so it can help them recall.
"""
import sqlite3, json, time
from pathlib import Path

DB = Path(__file__).with_name("memories.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
  photo_id     TEXT PRIMARY KEY,
  location     TEXT,
  date_taken   TEXT,
  people       TEXT    DEFAULT '[]',   -- JSON list
  description  TEXT    DEFAULT '',
  sentiment    TEXT    DEFAULT 'neutral',
  times_shown  INTEGER DEFAULT 0,
  first_told   INTEGER DEFAULT 0,
  memory_notes TEXT    DEFAULT '',     -- the person's own recollections, accumulated
  transcripts  TEXT    DEFAULT '[]',   -- JSON list of sessions
  last_seen    TEXT
);
"""

def _conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c

def seed(path):
    """Insert any photos from the seed file that aren't in the DB yet (non-destructive)."""
    for p in json.loads(Path(path).read_text()):
        with _conn() as c:
            c.execute(
                """INSERT OR IGNORE INTO memory
                   (photo_id, location, date_taken, people, description, sentiment)
                   VALUES (?,?,?,?,?,?)""",
                (p["photo_id"], p.get("location", ""), p.get("date_taken", ""),
                 json.dumps(p.get("people", [])), p.get("description", ""),
                 p.get("sentiment", "neutral")))
            c.commit()

def get(photo_id):
    with _conn() as c:
        r = c.execute("SELECT * FROM memory WHERE photo_id=?", (photo_id,)).fetchone()
        return dict(r) if r else None

def list_photos():
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT photo_id, location, first_told, times_shown FROM memory").fetchall()]

def mark_shown(photo_id):
    with _conn() as c:
        c.execute("UPDATE memory SET times_shown=times_shown+1, last_seen=? WHERE photo_id=?",
                  (time.strftime("%Y-%m-%d %H:%M"), photo_id))
        c.commit()

def record_turn(photo_id, user_text):
    """Append one spoken recollection immediately (robust to interruption)."""
    user_text = (user_text or "").strip()
    if not user_text:
        return
    with _conn() as c:
        r = c.execute("SELECT memory_notes FROM memory WHERE photo_id=?", (photo_id,)).fetchone()
        if not r:
            return
        notes = (r["memory_notes"] + "\n" + user_text).strip() if r["memory_notes"] else user_text
        c.execute("UPDATE memory SET memory_notes=?, first_told=1, last_seen=? WHERE photo_id=?",
                  (notes, time.strftime("%Y-%m-%d %H:%M"), photo_id))
        c.commit()

if __name__ == "__main__":
    seed(Path(__file__).with_name("photos_seed.json"))
    for p in list_photos():
        print(p)
