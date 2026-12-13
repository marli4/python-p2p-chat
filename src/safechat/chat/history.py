"""Encrypted local conversation history (SPEC F6 / PLAN T10).

Every 1:1 and group conversation is appended to a per-conversation file under
``<data>/history/``. Files are **encrypted at rest** with AES-256-GCM:

    history_key = HKDF-SHA256(identity E2EE private key,
                              info = HISTORY_KDF_INFO)

File layout (append-only, binary)::

    [4-byte BE frame length][12-byte nonce][ciphertext + 16-byte tag] ...

The plaintext is the JSON record described by :class:`HistoryEntry`; the AEAD
associated data binds a record to its conversation (``kind:conversation``),
so records cannot be replayed into another conversation file.

The reader is deliberately forgiving (SPEC F6: corrupt/truncated files must
not crash the app): a truncated tail stops the scan, and any undecryptable or
malformed frame is skipped. Records are returned in append order, so
``read(..., limit=n)`` is "the last n entries".

Threading: appends and reads are serialized by an internal lock; the engine
calls this from its trio worker thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import struct
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from safechat.config import HISTORY_KDF_INFO, Config
from safechat.identity import Identity

log = logging.getLogger(__name__)

HISTORY_KEY_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
#: Frame sanity bound (plaintext records are tiny, this only stops garbage).
MAX_FRAME_LEN = 1024 * 1024

ConversationKind = Literal["dm", "group"]
Direction = Literal["in", "out"]


@dataclass(frozen=True, kw_only=True)
class HistoryEntry:
    """One stored message."""

    timestamp: float
    kind: ConversationKind
    conversation: str
    direction: Direction
    text: str
    peer_id: str | None = None
    topic: str | None = None


def derive_history_key(identity: Identity) -> bytes:
    """Derive the 32-byte at-rest key from the persisted E2EE identity."""
    return HKDF(
        algorithm=hashes.SHA256(),
        length=HISTORY_KEY_LEN,
        salt=None,
        info=HISTORY_KDF_INFO,
    ).derive(identity.e2ee_private_key.to_bytes())


def history_path(config: Config, kind: ConversationKind, conversation: str) -> Path:
    """Deterministic file name for a conversation (paths never user-controlled)."""
    if kind == "dm":
        # Peer ids are base58; still sanitize defensively.
        safe = "".join(
            c if c.isalnum() or c in "._-" else "_" for c in conversation
        )[:100]
        return config.history_dir / f"dm-{safe}.bin"
    digest = hashlib.sha256(conversation.encode("utf-8")).hexdigest()[:20]
    return config.history_dir / f"group-{digest}.bin"


class HistoryStore:
    """Append-only encrypted logs, one file per conversation."""

    def __init__(self, identity: Identity, config: Config) -> None:
        self._config = config
        self._key = derive_history_key(identity)
        self._lock = threading.Lock()

    # -- write ---------------------------------------------------------------

    def append(
        self,
        kind: ConversationKind,
        conversation: str,
        direction: Direction,
        text: str,
        *,
        peer_id: str | None = None,
        topic: str | None = None,
        timestamp: float | None = None,
    ) -> None:
        """Append one encrypted record; never raises on I/O failure."""
        if kind not in ("dm", "group"):
            raise ValueError(f"invalid conversation kind: {kind!r}")
        if direction not in ("in", "out"):
            raise ValueError(f"invalid direction: {direction!r}")
        record = {
            "timestamp": time.time() if timestamp is None else timestamp,
            "kind": kind,
            "conversation": conversation,
            "direction": direction,
            "text": text,
            "peer_id": peer_id,
            "topic": topic,
        }
        plaintext = json.dumps(record, ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(NONCE_LEN)
        aad = f"{kind}:{conversation}".encode("utf-8")
        blob = nonce + AESGCM(self._key).encrypt(nonce, plaintext, aad)
        frame = struct.pack(">I", len(blob)) + blob
        path = self._path(kind, conversation)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock, path.open("ab") as handle:
                handle.write(frame)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            # History is best-effort: a full/read-only disk must not break chat.
            log.warning("could not append history to %s: %s", path, exc)

    # -- read ----------------------------------------------------------------

    def read(
        self,
        kind: ConversationKind,
        conversation: str,
        limit: int = 50,
    ) -> list[HistoryEntry]:
        """Return the last ``limit`` entries (all when ``limit <= 0``)."""
        path = self._path(kind, conversation)
        with self._lock:
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                return []
            except OSError as exc:
                log.warning("could not read history %s: %s", path, exc)
                return []
            entries = self._decode(kind, conversation, data)
        if limit > 0:
            return entries[-limit:]
        return entries

    def _decode(
        self, kind: ConversationKind, conversation: str, data: bytes
    ) -> list[HistoryEntry]:
        aad = f"{kind}:{conversation}".encode("utf-8")
        cipher = AESGCM(self._key)
        entries: list[HistoryEntry] = []
        offset = 0
        total = len(data)
        while offset + 4 <= total:
            (length,) = struct.unpack(">I", data[offset : offset + 4])
            offset += 4
            if length < NONCE_LEN + TAG_LEN or length > MAX_FRAME_LEN:
                # Garbage length: a truncated/corrupt file -- stop cleanly.
                break
            end = offset + length
            if end > total:
                break  # truncated tail (crash during write)
            blob = data[offset:end]
            offset = end
            nonce, ciphertext = blob[:NONCE_LEN], blob[NONCE_LEN:]
            try:
                plaintext = cipher.decrypt(nonce, ciphertext, aad)
                entry = self._entry_from_json(plaintext)
            except Exception as exc:  # noqa: BLE001 - skip corrupt records
                log.debug("skipping corrupt history record in %s: %s", kind, exc)
                continue
            if entry is not None:
                entries.append(entry)
        return entries

    @staticmethod
    def _entry_from_json(plaintext: bytes) -> HistoryEntry | None:
        try:
            record = json.loads(plaintext.decode("utf-8"))
            return HistoryEntry(
                timestamp=float(record["timestamp"]),
                kind=record["kind"],
                conversation=str(record["conversation"]),
                direction=record["direction"],
                text=str(record["text"]),
                peer_id=record.get("peer_id"),
                topic=record.get("topic"),
            )
        except (KeyError, TypeError, ValueError, UnicodeDecodeError):
            return None

    def _path(self, kind: ConversationKind, conversation: str) -> Path:
        return history_path(self._config, kind, conversation)
