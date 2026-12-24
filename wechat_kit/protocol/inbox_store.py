"""Shared SQLite WAL inbox_events store compatible with group-message-listener.js and wx daemon."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from ..core.platform_compat import safe_chmod

INBOX_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS inbox_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedupe_key TEXT UNIQUE,
  observed_at TEXT NOT NULL,
  event_time TEXT NOT NULL,
  local_time TEXT NOT NULL,
  message_id TEXT NOT NULL,
  message_type TEXT NOT NULL,
  msg_type INTEGER NOT NULL DEFAULT 0,
  chat_id TEXT NOT NULL,
  chat_name TEXT NOT NULL DEFAULT '',
  from_wxid TEXT NOT NULL DEFAULT '',
  to_wxid TEXT NOT NULL DEFAULT '',
  user_id TEXT NOT NULL DEFAULT '',
  sender_nickname TEXT NOT NULL DEFAULT '',
  is_self INTEGER NOT NULL DEFAULT 0,
  mentions_json TEXT NOT NULL DEFAULT '[]',
  content TEXT NOT NULL DEFAULT '',
  message_types_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_inbox_events_chat_id ON inbox_events(chat_id, id);
CREATE INDEX IF NOT EXISTS idx_inbox_events_observed_at ON inbox_events(observed_at);
"""


class InboxStore:
    """Thread-safe SQLite WAL store producing rows identical to the Node listener."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=5.0)
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA synchronous=NORMAL;")
        return con

    def _init_db(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.executescript(INBOX_SCHEMA_SQL)
                con.commit()
            finally:
                con.close()
        safe_chmod(self.db_path, 0o600)

    def insert_event(self, record: Dict[str, Any]) -> Optional[int]:
        """Insert a normalized inbound event; returns row id or None if deduplicated."""
        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        now_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        msg_id = str(record.get("message_id") or "").strip()
        chat_id = str(record.get("chat_id") or "").strip()
        event_time = str(record.get("event_time") or now_utc).strip()
        local_time = str(record.get("local_time") or now_local).strip()
        observed_at = str(record.get("observed_at") or now_utc).strip()
        dedupe_key = f"{msg_id}|{chat_id}|{event_time}" if msg_id else None

        mentions = record.get("mentions")
        if isinstance(mentions, list):
            mentions_json = json.dumps(mentions, ensure_ascii=False)
        else:
            mentions_json = str(record.get("mentions_json") or "[]")

        mtypes = record.get("message_types")
        if isinstance(mtypes, list):
            mtypes_json = json.dumps(mtypes, ensure_ascii=False)
        else:
            mtypes_json = str(record.get("message_types_json") or '["text"]')

        params = (
            dedupe_key,
            observed_at,
            event_time,
            local_time,
            msg_id,
            str(record.get("message_type") or "private"),
            int(record.get("msg_type") or 1),
            chat_id,
            str(record.get("chat_name") or chat_id),
            str(record.get("from_wxid") or ""),
            str(record.get("to_wxid") or ""),
            str(record.get("user_id") or ""),
            str(record.get("sender_nickname") or ""),
            1 if bool(record.get("is_self")) else 0,
            mentions_json,
            str(record.get("content") or ""),
            mtypes_json,
        )

        with self._lock:
            con = self._connect()
            try:
                cur = con.execute(
                    """
                    INSERT OR IGNORE INTO inbox_events (
                        dedupe_key, observed_at, event_time, local_time,
                        message_id, message_type, msg_type, chat_id, chat_name,
                        from_wxid, to_wxid, user_id, sender_nickname,
                        is_self, mentions_json, content, message_types_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    params,
                )
                con.commit()
                if cur.rowcount == 0:
                    return None
                return int(cur.lastrowid) if cur.lastrowid else None
            finally:
                con.close()

    def count_events(self) -> int:
        with self._lock:
            con = self._connect()
            try:
                row = con.execute("SELECT COUNT(*) FROM inbox_events").fetchone()
                return int(row[0]) if row else 0
            finally:
                con.close()
