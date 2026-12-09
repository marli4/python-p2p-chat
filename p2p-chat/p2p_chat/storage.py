from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


@dataclass(slots=True)
class PeerRecord:
    peer_id: str
    nickname: str | None
    last_multiaddr: str | None
    last_seen_ts: int | None
    updated_at: str


@dataclass(slots=True)
class ChatMessage:
    msg_id: str
    peer_id: str
    direction: str  # "in" | "out"
    sender_id: str
    sender_nick: str
    body: str
    status: str  # "queued" | "delivered" | "received"
    created_at: str
    delivered_at: str | None


@dataclass(slots=True)
class QueuedMessage:
    msg_id: str
    recipient_id: str
    body: str
    created_at: str
    attempts: int
    next_retry_ts: float
    last_error: str | None


class ChatStorage:
    """SQLite persistence for local profile, peer directory, history, and offline queue."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _table_has_column(self, table: str, column: str) -> bool:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r["name"] == column for r in rows)

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

            # Recover cleanly if a previous failed init created tables without `id`
            for tbl in ("messages", "outbox"):
                exists = self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (tbl,),
                ).fetchone()
                if exists and not self._table_has_column(tbl, "id"):
                    count = self._conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    if count == 0:
                        self._conn.execute(f"DROP TABLE {tbl}")

            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS peers (
                    peer_id TEXT PRIMARY KEY,
                    nickname TEXT,
                    last_multiaddr TEXT,
                    last_seen_ts INTEGER,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_peers_nickname
                    ON peers (lower(nickname));

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    msg_id TEXT NOT NULL UNIQUE,
                    peer_id TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
                    sender_id TEXT NOT NULL,
                    sender_nick TEXT NOT NULL,
                    body TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('queued', 'delivered', 'received')),
                    created_at TEXT NOT NULL,
                    delivered_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_messages_peer_id
                    ON messages (peer_id, id);

                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    msg_id TEXT NOT NULL UNIQUE,
                    recipient_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_ts REAL NOT NULL,
                    last_error TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_outbox_due
                    ON outbox (next_retry_ts);
                """
            )
            self._conn.execute("DELETE FROM outbox WHERE length(recipient_id) < 44")
            self._conn.execute("DELETE FROM messages WHERE length(peer_id) < 44")
            self._conn.execute("DELETE FROM peers WHERE length(peer_id) < 44")

    def close(self) -> None:
        self._conn.close()

    # --- Local Metadata ---

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    # --- Peer Directory ---

    def upsert_peer(
        self,
        peer_id: str,
        nickname: str | None = None,
        last_multiaddr: str | None = None,
        seen: bool = False,
    ) -> None:
        now_iso = utc_now_iso()
        seen_ts = int(time.time()) if seen else None
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO peers (peer_id, nickname, last_multiaddr, last_seen_ts, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(peer_id) DO UPDATE SET
                    nickname = COALESCE(excluded.nickname, peers.nickname),
                    last_multiaddr = COALESCE(excluded.last_multiaddr, peers.last_multiaddr),
                    last_seen_ts = COALESCE(excluded.last_seen_ts, peers.last_seen_ts),
                    updated_at = excluded.updated_at
                """,
                (peer_id, nickname, last_multiaddr, seen_ts, now_iso),
            )

    def get_peer(self, peer_id: str) -> PeerRecord | None:
        row = self._conn.execute(
            "SELECT * FROM peers WHERE peer_id = ?", (peer_id,)
        ).fetchone()
        return self._row_to_peer(row) if row else None

    def list_peers(self) -> list[PeerRecord]:
        rows = self._conn.execute(
            "SELECT * FROM peers ORDER BY COALESCE(last_seen_ts, 0) DESC, lower(COALESCE(nickname, peer_id))"
        ).fetchall()
        return [self._row_to_peer(r) for r in rows]

    def find_peers_by_nickname(self, nickname: str) -> list[PeerRecord]:
        rows = self._conn.execute(
            "SELECT * FROM peers WHERE lower(nickname) = lower(?)",
            (nickname.strip(),),
        ).fetchall()
        return [self._row_to_peer(r) for r in rows]

    def find_peers_by_prefix(self, prefix: str) -> list[PeerRecord]:
        rows = self._conn.execute(
            "SELECT * FROM peers WHERE peer_id LIKE ?",
            (f"{prefix}%",),
        ).fetchall()
        return [self._row_to_peer(r) for r in rows]

    @staticmethod
    def _row_to_peer(row: sqlite3.Row) -> PeerRecord:
        return PeerRecord(
            peer_id=row["peer_id"],
            nickname=row["nickname"],
            last_multiaddr=row["last_multiaddr"],
            last_seen_ts=row["last_seen_ts"],
            updated_at=row["updated_at"],
        )

    # --- Chat History & Offline Outbox Queue ---

    def queue_outgoing_message(
        self,
        recipient_id: str,
        sender_id: str,
        sender_nick: str,
        body: str,
    ) -> ChatMessage:
        msg_id = str(uuid.uuid4())
        now_iso = utc_now_iso()
        now_ts = time.time()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO messages (
                    msg_id, peer_id, direction, sender_id, sender_nick,
                    body, status, created_at, delivered_at
                )
                VALUES (?, ?, 'out', ?, ?, ?, 'queued', ?, NULL)
                """,
                (msg_id, recipient_id, sender_id, sender_nick, body, now_iso),
            )
            self._conn.execute(
                """
                INSERT INTO outbox (
                    msg_id, recipient_id, body, created_at, attempts, next_retry_ts, last_error
                )
                VALUES (?, ?, ?, ?, 0, ?, NULL)
                """,
                (msg_id, recipient_id, body, now_iso, now_ts),
            )
        return ChatMessage(
            msg_id=msg_id,
            peer_id=recipient_id,
            direction="out",
            sender_id=sender_id,
            sender_nick=sender_nick,
            body=body,
            status="queued",
            created_at=now_iso,
            delivered_at=None,
        )

    def save_incoming_message(
        self,
        msg_id: str,
        sender_id: str,
        sender_nick: str,
        body: str,
        created_at: str,
    ) -> bool:
        """Persist an incoming DM. Returns True if newly inserted, False if duplicate."""
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    msg_id, peer_id, direction, sender_id, sender_nick,
                    body, status, created_at, delivered_at
                )
                VALUES (?, ?, 'in', ?, ?, ?, 'received', ?, ?)
                """,
                (msg_id, sender_id, sender_id, sender_nick, body, created_at, utc_now_iso()),
            )
            return cursor.rowcount > 0

    def mark_delivered(self, msg_id: str) -> None:
        now_iso = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                UPDATE messages
                SET status = 'delivered', delivered_at = ?
                WHERE msg_id = ?
                """,
                (now_iso, msg_id),
            )
            self._conn.execute("DELETE FROM outbox WHERE msg_id = ?", (msg_id,))

    def record_retry_failure(self, msg_id: str, error: str) -> None:
        row = self._conn.execute(
            "SELECT attempts FROM outbox WHERE msg_id = ?", (msg_id,)
        ).fetchone()
        if not row:
            return
        attempts = int(row["attempts"]) + 1
        backoff = min(60.0, 5.0 * (2 ** min(attempts - 1, 4)))
        next_retry = time.time() + backoff
        with self._conn:
            self._conn.execute(
                """
                UPDATE outbox
                SET attempts = ?, next_retry_ts = ?, last_error = ?
                WHERE msg_id = ?
                """,
                (attempts, next_retry, error[:200], msg_id),
            )

    def get_due_outbox(self, peer_id: str | None = None, force: bool = False) -> list[QueuedMessage]:
        now_ts = time.time()
        query = "SELECT * FROM outbox WHERE 1=1"
        params: list[object] = []
        if peer_id is not None:
            query += " AND recipient_id = ?"
            params.append(peer_id)
        if not force:
            query += " AND next_retry_ts <= ?"
            params.append(now_ts)
        query += " ORDER BY id ASC"
        rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_queued(r) for r in rows]

    def get_all_outbox(self) -> list[QueuedMessage]:
        rows = self._conn.execute("SELECT * FROM outbox ORDER BY id ASC").fetchall()
        return [self._row_to_queued(r) for r in rows]

    def get_outbox_counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT recipient_id, COUNT(*) AS cnt FROM outbox GROUP BY recipient_id"
        ).fetchall()
        return {str(r["recipient_id"]): int(r["cnt"]) for r in rows}

    def get_history(self, peer_id: str, limit: int = 50) -> list[ChatMessage]:
        rows = self._conn.execute(
            """
            SELECT * FROM (
                SELECT * FROM messages
                WHERE peer_id = ?
                ORDER BY id DESC
                LIMIT ?
            )
            ORDER BY id ASC
            """,
            (peer_id, limit),
        ).fetchall()
        return [
            ChatMessage(
                msg_id=r["msg_id"],
                peer_id=r["peer_id"],
                direction=r["direction"],
                sender_id=r["sender_id"],
                sender_nick=r["sender_nick"],
                body=r["body"],
                status=r["status"],
                created_at=r["created_at"],
                delivered_at=r["delivered_at"],
            )
            for r in rows
        ]

    @staticmethod
    def _row_to_queued(row: sqlite3.Row) -> QueuedMessage:
        return QueuedMessage(
            msg_id=row["msg_id"],
            recipient_id=row["recipient_id"],
            body=row["body"],
            created_at=row["created_at"],
            attempts=int(row["attempts"]),
            next_retry_ts=float(row["next_retry_ts"]),
            last_error=row["last_error"],
        )