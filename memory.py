"""SQLite-backed conversation memory with rolling summaries."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Iterable

import config


class Memory:
    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    def _migrate(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS chats (
                chat_id         INTEGER PRIMARY KEY,
                summary         TEXT    NOT NULL DEFAULT '',
                summary_updated INTEGER NOT NULL DEFAULT 0,
                created_at      INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id    INTEGER NOT NULL,
                role       TEXT    NOT NULL,
                content    TEXT    NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
            CREATE TABLE IF NOT EXISTS archived_messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id    INTEGER NOT NULL,
                role       TEXT    NOT NULL,
                content    TEXT    NOT NULL,
                created_at INTEGER NOT NULL,
                archived_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_archived_chat ON archived_messages(chat_id, id);
            CREATE TABLE IF NOT EXISTS stats (
                chat_id          INTEGER PRIMARY KEY,
                requests         INTEGER NOT NULL DEFAULT 0,
                prompt_tokens    INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                last_latency_ms  INTEGER NOT NULL DEFAULT 0,
                updated_at       INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS facts (
                chat_id    INTEGER NOT NULL,
                key        TEXT    NOT NULL,
                value      TEXT    NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, key)
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id    INTEGER NOT NULL,
                text       TEXT    NOT NULL,
                due_at     INTEGER NOT NULL,
                repeat_minutes INTEGER NOT NULL DEFAULT 0,
                sent       INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(sent, due_at);
            CREATE TABLE IF NOT EXISTS guest_chats (
                chat_id    INTEGER PRIMARY KEY,
                user_low   INTEGER NOT NULL,
                user_high  INTEGER NOT NULL,
                UNIQUE (user_low, user_high)
            );
            CREATE TABLE IF NOT EXISTS guest_replies (
                chat_id             INTEGER NOT NULL,
                viewer_id           INTEGER NOT NULL,
                message_id          INTEGER NOT NULL,
                reply_to_message_id INTEGER,
                role                TEXT NOT NULL,
                author              TEXT NOT NULL,
                content             TEXT NOT NULL,
                created_at          INTEGER NOT NULL,
                PRIMARY KEY (chat_id, viewer_id, message_id)
            );
            CREATE INDEX IF NOT EXISTS idx_guest_replies_parent
                ON guest_replies(chat_id, viewer_id, reply_to_message_id);
            """
        )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(reminders)")}
        if "repeat_minutes" not in columns:
            self.db.execute(
                "ALTER TABLE reminders ADD COLUMN repeat_minutes INTEGER NOT NULL DEFAULT 0"
            )
        self.db.commit()

    # ------------------------------------------------------------ guest chats
    def has_chat(self, chat_id: int) -> bool:
        """Look up an existing personal memory without creating one."""
        for table in ("chats", "messages", "archived_messages", "facts", "reminders"):
            row = self.db.execute(
                f"SELECT 1 FROM {table} WHERE chat_id = ? LIMIT 1", (chat_id,)
            ).fetchone()
            if row:
                return True
        return False

    def guest_chat(self, user_id: int, peer_id: int) -> int:
        """One persistent memory for a private pair, independent of who calls."""
        if user_id <= 0 or peer_id <= 0 or user_id == peer_id:
            raise ValueError("a guest chat needs two distinct users")
        low, high = sorted((user_id, peer_id))
        with self.db:
            row = self.db.execute(
                "SELECT chat_id FROM guest_chats WHERE user_low = ? AND user_high = ?",
                (low, high),
            ).fetchone()
            if row:
                return int(row[0])
            # This range is outside Telegram user/group/channel IDs. The ID is
            # storage-only: it must never be passed to Telegram's send methods.
            row = self.db.execute(
                "SELECT MIN(chat_id) FROM chats WHERE chat_id <= ?", (-(1 << 62),)
            ).fetchone()
            chat_id = int(row[0]) - 1 if row and row[0] is not None else -(1 << 62)
            self.db.execute(
                "INSERT INTO chats (chat_id, created_at) VALUES (?, ?)",
                (chat_id, int(time.time())),
            )
            self.db.execute(
                "INSERT INTO guest_chats (chat_id, user_low, user_high) VALUES (?, ?, ?)",
                (chat_id, low, high),
            )
        return chat_id

    def remember_guest_reply(
        self, chat_id: int, viewer_id: int, message_id: int,
        reply_to_message_id: int | None, role: str, author: str, content: str,
        created_at: int,
    ) -> None:
        """Keep reply edges after rolling history has been summarized.

        Telegram private-message IDs belong to a user's view of a conversation;
        opposite participants' IDs must not overwrite one another.
        """
        with self.db:
            self.db.execute(
                """
                INSERT INTO guest_replies
                    (chat_id, viewer_id, message_id, reply_to_message_id,
                     role, author, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, viewer_id, message_id) DO UPDATE SET
                    reply_to_message_id = COALESCE(
                        excluded.reply_to_message_id, guest_replies.reply_to_message_id
                    ),
                    role = excluded.role,
                    author = excluded.author,
                    content = excluded.content
                """,
                (chat_id, viewer_id, message_id, reply_to_message_id,
                 role, author, content, created_at),
            )

    def guest_thread(
        self, chat_id: int, viewer_id: int, reply_to_message_id: int,
    ) -> list[tuple[int, int | None, str, str, str, int]]:
        """Read ancestors and all observed replies to the same root, without a hop cap."""
        rows = self.db.execute(
            """
            WITH RECURSIVE ancestors(message_id) AS (
                VALUES (?)
                UNION
                SELECT m.reply_to_message_id FROM guest_replies m
                JOIN ancestors a ON m.message_id = a.message_id
                WHERE m.chat_id = ?
                  AND m.reply_to_message_id IS NOT NULL
            ), thread(message_id) AS (
                SELECT message_id FROM ancestors
                UNION
                SELECT m.message_id FROM guest_replies m
                JOIN thread t ON m.reply_to_message_id = t.message_id
                WHERE m.chat_id = ?
            )
            SELECT message_id, reply_to_message_id, role, author, content, created_at
            FROM guest_replies
            WHERE chat_id = ?
              AND message_id IN (SELECT message_id FROM thread)
            ORDER BY created_at, message_id
            """,
            (reply_to_message_id, chat_id, chat_id, chat_id),
        ).fetchall()
        return [
            (int(i), int(p) if p is not None else None, str(r), str(a), str(c), int(t))
            for i, p, r, a, c, t in rows
        ]

    # --------------------------------------------------------------- messages
    def add_message(self, chat_id: int, role: str, content: str) -> int:
        now = int(time.time())
        cur = self.db.execute(
            "INSERT INTO messages (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            (chat_id, role, content, now),
        )
        self.db.execute(
            "INSERT OR IGNORE INTO chats (chat_id, created_at) VALUES (?, ?)", (chat_id, now)
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def delete_message(self, message_id: int) -> None:
        self.db.execute("DELETE FROM messages WHERE id = ?", (message_id,))
        self.db.commit()

    def count(self, chat_id: int) -> int:
        row = self.db.execute(
            "SELECT COUNT(*) FROM messages WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    def get_context(self, chat_id: int, char_budget: int) -> tuple[str, list[dict[str, str]]]:
        summary_row = self.db.execute(
            "SELECT summary FROM chats WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        summary = (summary_row[0] or "") if summary_row else ""

        rows = self.db.execute(
            "SELECT role, content FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 400",
            (chat_id,),
        ).fetchall()

        budget = max(1, int(char_budget))
        used = 0
        picked: list[dict[str, str]] = []
        for role, content in rows:  # newest first, then reversed below
            content = str(content or "")
            size = len(content)
            if picked and used + size > budget:
                break
            if not picked and size > budget:
                content = content[:budget].rstrip() + "\n[… پیام برای context کوتاه شد]"
                size = len(content)
            picked.append({"role": role, "content": content})
            used += size
        picked.reverse()
        return summary, picked

    def oldest_messages(self, chat_id: int, limit: int) -> list[tuple[int, str, str]]:
        rows = self.db.execute(
            "SELECT id, role, content FROM messages WHERE chat_id = ? ORDER BY id ASC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
        return [(int(i), str(r), str(c)) for i, r, c in rows]

    def replace_with_summary(
        self, chat_id: int, message_ids: Iterable[int], summary: str
    ) -> None:
        ids = list(message_ids)
        now = int(time.time())
        with self.db:  # single transaction
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self.db.execute(
                    f"""
                    INSERT INTO archived_messages (chat_id, role, content, created_at, archived_at)
                    SELECT chat_id, role, content, created_at, ?
                    FROM messages WHERE id IN ({placeholders})
                    """,
                    [now, *ids],
                )
                self.db.execute(
                    f"DELETE FROM messages WHERE id IN ({placeholders})", ids
                )
            self.db.execute(
                """
                INSERT INTO chats (chat_id, summary, summary_updated, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    summary = excluded.summary,
                    summary_updated = excluded.summary_updated
                """,
                (chat_id, summary, now, now),
            )

    def clear(self, chat_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
            self.db.execute("DELETE FROM guest_replies WHERE chat_id = ?", (chat_id,))
            self.db.execute(
                "UPDATE chats SET summary = '', summary_updated = 0 WHERE chat_id = ?",
                (chat_id,),
            )

    def summary(self, chat_id: int) -> str:
        row = self.db.execute(
            "SELECT summary FROM chats WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return (row[0] or "") if row else ""

    def total_messages(self) -> int:
        row = self.db.execute("SELECT COUNT(*) FROM messages").fetchone()
        return int(row[0]) if row else 0

    def total_chats(self) -> int:
        row = self.db.execute("SELECT COUNT(DISTINCT chat_id) FROM messages").fetchone()
        return int(row[0]) if row else 0

    def total_archived(self) -> int:
        row = self.db.execute("SELECT COUNT(*) FROM archived_messages").fetchone()
        return int(row[0]) if row else 0

    def is_empty(self) -> bool:
        """Whether there is any user data worth preserving in this database."""
        for table in ("messages", "archived_messages", "facts", "reminders", "guest_replies"):
            row = self.db.execute(f"SELECT EXISTS(SELECT 1 FROM {table} LIMIT 1)").fetchone()
            if row and row[0]:
                return False
        row = self.db.execute(
            "SELECT EXISTS(SELECT 1 FROM chats WHERE summary != '' LIMIT 1)"
        ).fetchone()
        return not bool(row and row[0])

    def reopen(self) -> None:
        """Reconnect after the underlying database file was replaced."""
        try:
            self.db.close()
        except sqlite3.Error:
            pass
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    # ------------------------------------------------------------------ stats
    def bump_stats(
        self,
        chat_id: int,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        reasoning_tokens: int = 0,
        latency_ms: int = 0,
    ) -> None:
        now = int(time.time())
        with self.db:
            self.db.execute(
                """
                INSERT INTO stats (chat_id, requests, prompt_tokens, completion_tokens,
                                   reasoning_tokens, last_latency_ms, updated_at)
                VALUES (?, 1, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    requests = requests + 1,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens,
                    last_latency_ms = excluded.last_latency_ms,
                    updated_at = excluded.updated_at
                """,
                (chat_id, prompt_tokens, completion_tokens, reasoning_tokens, latency_ms, now),
            )

    def stats(self, chat_id: int) -> dict[str, int]:
        row = self.db.execute(
            """
            SELECT requests, prompt_tokens, completion_tokens, reasoning_tokens, last_latency_ms
            FROM stats WHERE chat_id = ?
            """,
            (chat_id,),
        ).fetchone()
        keys = (
            "requests",
            "prompt_tokens",
            "completion_tokens",
            "reasoning_tokens",
            "last_latency_ms",
        )
        if not row:
            return dict.fromkeys(keys, 0)
        return dict(zip(keys, (int(v or 0) for v in row)))

    def global_stats(self) -> dict[str, int]:
        messages = self.db.execute("SELECT COUNT(*) FROM messages").fetchone()
        rows = self.db.execute("SELECT COUNT(*) FROM chats").fetchone()
        return {
            "chats": int(rows[0]) if rows else 0,
            "messages": int(messages[0]) if messages else 0,
            "archived": self.total_archived(),
            "bytes": self.path.stat().st_size if self.path.exists() else 0,
        }

    def backup(self, target: Path) -> Path:
        """Create a consistent snapshot without using the live connection.

        Backups are built with ``to_thread``. Using ``self.db`` from that
        thread while the event loop is writing messages is unsafe even with
        ``check_same_thread=False``, so the snapshot gets its own connection.
        """
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        snapshot = sqlite3.connect(self.path, timeout=15)
        try:
            snapshot.execute("PRAGMA busy_timeout=15000")
            snapshot.execute("VACUUM INTO ?", (str(target),))
        finally:
            snapshot.close()
        return target

    def close(self) -> None:
        try:
            self.db.commit()
        finally:
            self.db.close()

    # ------------------------------------------------------------------- facts
    def set_fact(self, chat_id: int, key: str, value: str) -> None:
        now = int(time.time())
        with self.db:
            self.db.execute(
                """
                INSERT INTO facts (chat_id, key, value, updated_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (chat_id, key.strip()[:80], value.strip()[:2000], now),
            )

    def get_facts(self, chat_id: int) -> list[tuple[str, str]]:
        rows = self.db.execute(
            "SELECT key, value FROM facts WHERE chat_id = ? ORDER BY updated_at DESC",
            (chat_id,),
        ).fetchall()
        return [(str(k), str(v)) for k, v in rows]

    def delete_fact(self, chat_id: int, key: str) -> bool:
        cur = self.db.execute(
            "DELETE FROM facts WHERE chat_id = ? AND key = ?", (chat_id, key.strip()[:80])
        )
        self.db.commit()
        return cur.rowcount > 0

    # --------------------------------------------------------------- reminders
    def add_reminder(
        self, chat_id: int, text: str, due_at: int, repeat_minutes: int = 0
    ) -> int:
        if (
            isinstance(repeat_minutes, bool)
            or not isinstance(repeat_minutes, int)
            or repeat_minutes < 0
        ):
            raise ValueError("repeat_minutes must be a non-negative integer")
        now = int(time.time())
        cur = self.db.execute(
            """
            INSERT INTO reminders (chat_id, text, due_at, repeat_minutes, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (chat_id, text.strip()[:1000], due_at, repeat_minutes, now),
        )
        self.db.commit()
        return int(cur.lastrowid or 0)

    def due_reminders(self, limit: int = 20) -> list[tuple[int, int, str]]:
        now = int(time.time())
        rows = self.db.execute(
            """
            SELECT id, chat_id, text FROM reminders
            WHERE sent = 0 AND due_at <= ?
            ORDER BY due_at ASC
            LIMIT ?
            """,
            (now, limit),
        ).fetchall()
        return [(int(i), int(c), str(t)) for i, c, t in rows]

    def mark_reminder_sent(self, reminder_id: int) -> None:
        """Finish a one-shot reminder or advance a routine without time drift.

        After downtime, deliver once and skip missed slots. Keep the original
        schedule rather than measuring the next interval from delivery time.
        """
        now = int(time.time())
        with self.db:
            row = self.db.execute(
                "SELECT due_at, repeat_minutes FROM reminders WHERE id = ? AND sent = 0",
                (reminder_id,),
            ).fetchone()
            if not row:
                return
            due_at, repeat_minutes = row
            if repeat_minutes > 0:
                seconds = repeat_minutes * 60
                steps = max(1, (now - due_at) // seconds + 1)
                self.db.execute(
                    "UPDATE reminders SET due_at = ? WHERE id = ? AND sent = 0",
                    (due_at + steps * seconds, reminder_id),
                )
            else:
                self.db.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (reminder_id,))

    def list_reminders(self, chat_id: int) -> list[tuple[int, str, int, int]]:
        rows = self.db.execute(
            """
            SELECT id, text, due_at, repeat_minutes FROM reminders
            WHERE chat_id = ? AND sent = 0 ORDER BY due_at ASC
            """,
            (chat_id,),
        ).fetchall()
        return [(int(i), str(t), int(d), int(r)) for i, t, d, r in rows]

    def cancel_reminder(self, chat_id: int, reminder_id: int) -> bool:
        cur = self.db.execute(
            "UPDATE reminders SET sent = 1 WHERE id = ? AND chat_id = ? AND sent = 0",
            (reminder_id, chat_id),
        )
        self.db.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------ search
    def search_archive(
        self, chat_id: int, query: str, limit: int = 20
    ) -> list[tuple[str, str, int]]:
        """Search both active and archived messages (the whole history)."""
        query = query.strip()[:200]
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        limit = max(1, min(100, int(limit)))
        rows = self.db.execute(
            """
            SELECT role, content, created_at FROM (
                SELECT role, content, created_at FROM archived_messages
                WHERE chat_id = ? AND content LIKE ? ESCAPE '\\'
                UNION ALL
                SELECT role, content, created_at FROM messages
                WHERE chat_id = ? AND content LIKE ? ESCAPE '\\'
            )
            ORDER BY created_at DESC LIMIT ?
            """,
            (chat_id, pattern, chat_id, pattern, limit),
        ).fetchall()
        return [(str(r), str(c), int(t)) for r, c, t in rows]
