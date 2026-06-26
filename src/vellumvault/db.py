"""SQLite database operations for task queue and metadata storage."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import Task, TaskStatus


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT NOT NULL,
    platform        TEXT DEFAULT '',
    status          TEXT DEFAULT 'pending',
    error_message   TEXT,
    source          TEXT DEFAULT 'cli',
    feishu_message_id TEXT,
    feishu_chat_id  TEXT,
    options         TEXT DEFAULT '{}',
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    started_at      TEXT,
    completed_at    TEXT,
    UNIQUE(url)
);

CREATE TABLE IF NOT EXISTS videos (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL REFERENCES tasks(id),
    title           TEXT DEFAULT '',
    description     TEXT DEFAULT '',
    author          TEXT DEFAULT '',
    channel_url     TEXT DEFAULT '',
    duration        INTEGER DEFAULT 0,
    upload_date     TEXT DEFAULT '',
    thumbnail_url   TEXT DEFAULT '',
    tags            TEXT DEFAULT '[]',
    video_path      TEXT,
    audio_path      TEXT,
    thumbnail_path  TEXT,
    archive_dir     TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS transcripts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id        INTEGER NOT NULL REFERENCES videos(id),
    source          TEXT DEFAULT '',
    language        TEXT DEFAULT '',
    content         TEXT DEFAULT '',
    srt_path        TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS summaries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id        INTEGER NOT NULL REFERENCES videos(id),
    model           TEXT DEFAULT '',
    content         TEXT DEFAULT '',
    tags            TEXT DEFAULT '[]',
    summary_path    TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS keyframe_sets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id        INTEGER NOT NULL REFERENCES videos(id),
    mode            TEXT DEFAULT '',
    frame_count     INTEGER DEFAULT 0,
    illustrated_path TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);
"""


class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self):
        self.conn.executescript(SCHEMA)
        # Migrate: add options column if missing
        try:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN options TEXT DEFAULT '{}'")
        except sqlite3.OperationalError:
            pass  # Column already exists
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ── Task operations ──

    def add_task(
        self,
        url: str,
        platform: str = "",
        source: str = "cli",
        feishu_message_id: Optional[str] = None,
        feishu_chat_id: Optional[str] = None,
        options: Optional[str] = None,
    ) -> Optional[Task]:
        """Add a new task. Returns None if URL is already pending/in-progress.

        If a previous task with this URL exists but has reached a terminal
        state (completed/failed/awaiting_manual), it's deleted first so the
        URL can be resubmitted and reprocessed from scratch.
        """
        existing = self.conn.execute(
            "SELECT id, status FROM tasks WHERE url = ?", (url,)
        ).fetchone()
        if existing is not None:
            if existing["status"] in (
                TaskStatus.DONE.value,
                TaskStatus.FAILED.value,
                TaskStatus.AWAITING_MANUAL.value,
            ):
                self.conn.execute("DELETE FROM tasks WHERE id = ?", (existing["id"],))
                self.conn.commit()
            else:
                return None  # still pending/in-progress

        try:
            cursor = self.conn.execute(
                """INSERT INTO tasks (url, platform, source, feishu_message_id, feishu_chat_id, options)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (url, platform, source, feishu_message_id, feishu_chat_id, options or "{}"),
            )
            self.conn.commit()
            return self.get_task(cursor.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def get_task(self, task_id: int) -> Optional[Task]:
        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not row:
            return None
        return self._row_to_task(row)

    def get_pending_tasks(self) -> list[Task]:
        rows = self.conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY created_at ASC"
        ).fetchall()
        return [self._row_to_task(row) for row in rows]

    def update_task_status(
        self,
        task_id: int,
        status: TaskStatus,
        error_message: Optional[str] = None,
    ):
        now = datetime.now().isoformat()
        updates = {"status": status.value}

        if status == TaskStatus.DOWNLOADING:
            updates["started_at"] = now
        elif status in (TaskStatus.DONE, TaskStatus.FAILED):
            updates["completed_at"] = now

        if error_message is not None:
            updates["error_message"] = error_message

        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [task_id]
        self.conn.execute(
            f"UPDATE tasks SET {set_clause} WHERE id = ?", values
        )
        self.conn.commit()

    def update_task_platform(self, task_id: int, platform: str) -> None:
        """Reclassify a task's platform (e.g. twitter → article for X Articles)."""
        self.conn.execute(
            "UPDATE tasks SET platform = ? WHERE id = ?", (platform, task_id)
        )
        self.conn.commit()

    # ── Video operations ──

    def add_video(self, task_id: int, **kwargs) -> int:
        if "tags" in kwargs and isinstance(kwargs["tags"], list):
            kwargs["tags"] = json.dumps(kwargs["tags"], ensure_ascii=False)

        columns = ["task_id"] + list(kwargs.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_str = ", ".join(columns)
        values = [task_id] + list(kwargs.values())

        cursor = self.conn.execute(
            f"INSERT INTO videos ({col_str}) VALUES ({placeholders})", values
        )
        self.conn.commit()
        return cursor.lastrowid

    def update_video(self, video_id: int, **kwargs):
        if "tags" in kwargs and isinstance(kwargs["tags"], list):
            kwargs["tags"] = json.dumps(kwargs["tags"], ensure_ascii=False)

        set_clause = ", ".join(f"{k} = ?" for k in kwargs)
        values = list(kwargs.values()) + [video_id]
        self.conn.execute(
            f"UPDATE videos SET {set_clause} WHERE id = ?", values
        )
        self.conn.commit()

    def get_video_by_task(self, task_id: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM videos WHERE task_id = ?", (task_id,)
        ).fetchone()
        return dict(row) if row else None

    # ── Transcript operations ──

    def add_transcript(self, video_id: int, **kwargs) -> int:
        columns = ["video_id"] + list(kwargs.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_str = ", ".join(columns)
        values = [video_id] + list(kwargs.values())

        cursor = self.conn.execute(
            f"INSERT INTO transcripts ({col_str}) VALUES ({placeholders})", values
        )
        self.conn.commit()
        return cursor.lastrowid

    # ── Summary operations ──

    def add_summary(self, video_id: int, **kwargs) -> int:
        if "tags" in kwargs and isinstance(kwargs["tags"], list):
            kwargs["tags"] = json.dumps(kwargs["tags"], ensure_ascii=False)

        columns = ["video_id"] + list(kwargs.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_str = ", ".join(columns)
        values = [video_id] + list(kwargs.values())

        cursor = self.conn.execute(
            f"INSERT INTO summaries ({col_str}) VALUES ({placeholders})", values
        )
        self.conn.commit()
        return cursor.lastrowid

    # ── Keyframe-set operations (图文对照) ──

    def add_keyframe_set(self, video_id: int, **kwargs) -> int:
        columns = ["video_id"] + list(kwargs.keys())
        placeholders = ", ".join(["?"] * len(columns))
        col_str = ", ".join(columns)
        values = [video_id] + list(kwargs.values())

        cursor = self.conn.execute(
            f"INSERT INTO keyframe_sets ({col_str}) VALUES ({placeholders})", values
        )
        self.conn.commit()
        return cursor.lastrowid

    def get_keyframe_set(self, video_id: int) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT * FROM keyframe_sets WHERE video_id = ? ORDER BY id DESC LIMIT 1",
            (video_id,),
        ).fetchone()
        return dict(row) if row else None

    # ── Stats ──

    def get_stats(self) -> dict:
        stats = {}
        for status in TaskStatus:
            row = self.conn.execute(
                "SELECT COUNT(*) as cnt FROM tasks WHERE status = ?",
                (status.value,),
            ).fetchone()
            stats[status.value] = row["cnt"]
        return stats

    # ── Helpers ──

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"],
            url=row["url"],
            platform=row["platform"],
            status=TaskStatus(row["status"]),
            error_message=row["error_message"],
            source=row["source"],
            feishu_message_id=row["feishu_message_id"],
            feishu_chat_id=row["feishu_chat_id"],
            options=row["options"] if "options" in row.keys() else "{}",
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
        )
