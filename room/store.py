"""Append-only event store on SQLite. Raw discussion record lives here and
nowhere else; summaries and approved decisions are separate files in the
workspace."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions(
                    id TEXT PRIMARY KEY, title TEXT, project TEXT, members TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, sender TEXT,
                    sender_kind TEXT, event_type TEXT, content TEXT, mentions TEXT,
                    reply_to TEXT, ts REAL, meta TEXT);
                CREATE INDEX IF NOT EXISTS events_session ON events(session_id, seq);
                """
            )

    # sessions -------------------------------------------------------------
    def add_session(self, title: str, project: str, members: list[str]) -> dict:
        sid = "s_" + uuid.uuid4().hex[:8]
        with self.lock, self.db:
            self.db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)",
                            (sid, title, project, json.dumps(members), time.time()))
        return self.session(sid)

    def session(self, sid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        return r and {**dict(r), "members": json.loads(r["members"])}

    def sessions(self) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM sessions ORDER BY created DESC").fetchall()
        return [{**dict(r), "members": json.loads(r["members"])} for r in rows]

    def set_members(self, sid: str, members: list[str]) -> None:
        with self.lock, self.db:
            self.db.execute("UPDATE sessions SET members=? WHERE id=?", (json.dumps(members), sid))

    # events ---------------------------------------------------------------
    @staticmethod
    def _event(r: sqlite3.Row) -> dict:
        return {
            "event_id": f"evt_{r['seq']}",
            "session_id": r["session_id"],
            "sender": r["sender"],
            "sender_kind": r["sender_kind"],  # human | model | system
            "event_type": r["event_type"],
            "content": r["content"],
            "mentions": json.loads(r["mentions"]),
            "reply_to": r["reply_to"],
            "timestamp": r["ts"],
            "metadata": json.loads(r["meta"]),
        }

    def add_event(self, session_id: str, sender: str, sender_kind: str, event_type: str,
                  content: str, mentions: list[str] | None = None, reply_to: str | None = None,
                  meta: dict | None = None) -> dict:
        with self.lock, self.db:
            cur = self.db.execute(
                "INSERT INTO events(session_id,sender,sender_kind,event_type,content,mentions,reply_to,ts,meta)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, sender, sender_kind, event_type, content,
                 json.dumps(mentions or []), reply_to, time.time(),
                 json.dumps(meta or {}, ensure_ascii=False)))
            r = self.db.execute("SELECT * FROM events WHERE seq=?", (cur.lastrowid,)).fetchone()
        return self._event(r)

    def events(self, session_id: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM events WHERE session_id=? ORDER BY seq",
                                   (session_id,)).fetchall()
        return [self._event(r) for r in rows]

    def event(self, event_id: str) -> dict | None:
        try:
            seq = int(event_id.removeprefix("evt_"))
        except ValueError:
            return None
        with self.lock:
            r = self.db.execute("SELECT * FROM events WHERE seq=?", (seq,)).fetchone()
        return r and self._event(r)

    def patch_meta(self, event_id: str, **patch) -> dict:
        """Only metadata may change after the fact (e.g. a proposal's status)."""
        ev = self.event(event_id)
        meta = {**ev["metadata"], **patch}
        with self.lock, self.db:
            self.db.execute("UPDATE events SET meta=? WHERE seq=?",
                            (json.dumps(meta, ensure_ascii=False), int(event_id.removeprefix("evt_"))))
        return self.event(event_id)
