"""SQLite: какие посты уже видели и черновики на согласовании."""
import sqlite3
import time
from pathlib import Path


class Storage:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen (
                uid TEXT PRIMARY KEY,
                seen_at REAL
            );
            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_uid TEXT,
                source_url TEXT,
                source_text TEXT,
                text TEXT,
                status TEXT DEFAULT 'pending',   -- pending / published / rejected
                created_at REAL
            );
            """
        )
        self.db.commit()

    # --- уже обработанные посты (чтобы не предлагать одно и то же) ---
    def is_seen(self, uid: str) -> bool:
        return self.db.execute("SELECT 1 FROM seen WHERE uid=?", (uid,)).fetchone() is not None

    def mark_seen(self, uid: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (uid, time.time()))
        self.db.commit()

    # --- черновики ---
    def add_draft(self, source_uid: str, source_url: str, source_text: str, text: str) -> int:
        cur = self.db.execute(
            "INSERT INTO drafts (source_uid, source_url, source_text, text, created_at) VALUES (?,?,?,?,?)",
            (source_uid, source_url, source_text, text, time.time()),
        )
        self.db.commit()
        return cur.lastrowid

    def get_draft(self, draft_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()

    def update_text(self, draft_id: int, text: str) -> None:
        self.db.execute("UPDATE drafts SET text=? WHERE id=?", (text, draft_id))
        self.db.commit()

    def set_status(self, draft_id: int, status: str) -> None:
        self.db.execute("UPDATE drafts SET status=? WHERE id=?", (status, draft_id))
        self.db.commit()
