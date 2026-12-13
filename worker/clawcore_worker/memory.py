"""Worker-owned SQLite memory: recent turns, rolling summaries, notes.

shortcut: sqlite3 calls run on the event loop thread; each is a small indexed
query on a single-user DB. Move to a DB thread if p95 shows it.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

MIGRATIONS = [
    """
    CREATE TABLE messages(id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, role TEXT NOT NULL,
                          text TEXT NOT NULL, at REAL NOT NULL);
    CREATE INDEX messages_chat ON messages(chat_id, id);
    CREATE TABLE summaries(chat_id TEXT PRIMARY KEY, text TEXT NOT NULL, upto_id INTEGER NOT NULL,
                           at REAL NOT NULL);
    CREATE TABLE notes(id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL);
    CREATE INDEX notes_chat ON notes(chat_id, id);
    """,
]


class Memory:
    def __init__(self, path: Path, retention_days: int = 90):
        self.db = sqlite3.connect(path, isolation_level=None)  # explicit transactions below
        if self.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError(f"memory db {path} failed integrity check; restore from backup")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError(f"memory db schema v{version} is newer than this worker")
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            with self._tx():
                for stmt in filter(str.strip, sql.split(";")):
                    self.db.execute(stmt)
                self.db.execute(f"PRAGMA user_version={i}")
        cutoff = time.time() - retention_days * 86400
        with self._tx():
            self.db.execute("DELETE FROM messages WHERE at < ?", (cutoff,))
            self.db.execute("DELETE FROM notes WHERE at < ?", (cutoff,))

    def _tx(self):
        db = self.db

        class Tx:
            def __enter__(self):
                db.execute("BEGIN IMMEDIATE")

            def __exit__(self, exc, *_):
                db.execute("ROLLBACK" if exc else "COMMIT")

        return Tx()

    def close(self) -> None:
        self.db.close()

    def add_turn(self, chat: str, user_text: str, reply: str) -> None:
        now = time.time()
        with self._tx():
            self.db.execute(
                "INSERT INTO messages(chat_id, role, text, at) VALUES (?,?,?,?)",
                (chat, "user", user_text, now),
            )
            self.db.execute(
                "INSERT INTO messages(chat_id, role, text, at) VALUES (?,?,?,?)",
                (chat, "assistant", reply, now),
            )

    def recent(self, chat: str, turns: int, max_chars: int) -> list[dict]:
        """Last `turns` user/assistant pairs, newest kept first when trimming to max_chars."""
        rows = self.db.execute(
            "SELECT role, text FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?", (chat, turns * 2)
        ).fetchall()
        out, used = [], 0
        for role, text in rows:
            if used + len(text) > max_chars:
                break
            used += len(text)
            out.append({"role": role, "content": text})
        out.reverse()
        while out and out[0]["role"] != "user":
            out.pop(0)
        return out

    def summary(self, chat: str) -> tuple[str, int]:
        row = self.db.execute("SELECT text, upto_id FROM summaries WHERE chat_id=?", (chat,)).fetchone()
        return (row[0], row[1]) if row else ("", 0)

    def messages_after(self, chat: str, upto_id: int) -> list[tuple[int, str, str]]:
        return self.db.execute(
            "SELECT id, role, text FROM messages WHERE chat_id=? AND id>? ORDER BY id", (chat, upto_id)
        ).fetchall()

    def set_summary(self, chat: str, text: str, upto_id: int) -> None:
        with self._tx():
            self.db.execute(
                "INSERT INTO summaries VALUES (?,?,?,?) ON CONFLICT(chat_id) DO UPDATE "
                "SET text=excluded.text, upto_id=excluded.upto_id, at=excluded.at "
                "WHERE excluded.upto_id > upto_id",
                (chat, text, upto_id, time.time()),
            )

    def add_note(self, chat: str, text: str) -> None:
        with self._tx():
            self.db.execute("INSERT INTO notes(chat_id, text, at) VALUES (?,?,?)", (chat, text, time.time()))

    def search(self, chat: str, query: str, limit: int = 5) -> list[str]:
        """Scoped to one chat. LIKE wildcards in the query are escaped."""
        q = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self.db.execute(
            "SELECT 'note: ' || text FROM notes WHERE chat_id=? AND text LIKE ? ESCAPE '\\' "
            "UNION ALL SELECT role || ': ' || text FROM messages WHERE chat_id=? AND text LIKE ? ESCAPE '\\' "
            "LIMIT ?",
            (chat, q, chat, q, limit),
        ).fetchall()
        return [r[0][:300] for r in rows]
