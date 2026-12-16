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
PEER_NICKNAMES_FILE = "peer-nicknames.bin"
PEER_NICKNAMES_AAD = b"safechat-history-peer-nicknames-v1"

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
    #: Nickname associated with the remote author/recipient, if known.
    nickname: str | None = None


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
        nickname: str | None = None,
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
            "nickname": nickname,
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

    def dm_peers(self) -> list[str]:
        """Return peer IDs with stored DM logs, including offline peers."""
        try:
            with self._lock:
                paths = list(self._config.history_dir.glob("dm-*.bin"))
        except OSError as exc:
            log.warning("could not enumerate DM history in %s: %s", self._config.history_dir, exc)
            return []
        prefix = "dm-"
        return sorted(
            path.stem[len(prefix):]
            for path in paths
            if path.stem.startswith(prefix) and len(path.stem) > len(prefix)
        )

    def remember_peer(self, peer_id: str, nickname: str) -> None:
        """Persist a peer nickname encrypted with the local history key."""
        if not peer_id or not nickname:
            return
        path = self._config.history_dir / PEER_NICKNAMES_FILE
        with self._lock:
            contacts = self._read_peer_nicknames_unlocked()
            if contacts.get(peer_id) == nickname:
                return
            contacts[peer_id] = nickname
            nonce = os.urandom(NONCE_LEN)
            plaintext = json.dumps(contacts, ensure_ascii=False).encode("utf-8")
            encrypted = nonce + AESGCM(self._key).encrypt(
                nonce, plaintext, PEER_NICKNAMES_AAD
            )
            temporary = path.with_suffix(path.suffix + ".tmp")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary.write_bytes(encrypted)
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
                os.replace(temporary, path)
            except OSError as exc:
                log.warning("could not save peer nicknames to %s: %s", path, exc)

    def peer_nicknames(self) -> dict[str, str]:
        """Return persisted contact nicknames, or an empty mapping if unavailable."""
        with self._lock:
            return self._read_peer_nicknames_unlocked()

    def _read_peer_nicknames_unlocked(self) -> dict[str, str]:
        path = self._config.history_dir / PEER_NICKNAMES_FILE
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            log.warning("could not read peer nicknames from %s: %s", path, exc)
            return {}
        if len(data) < NONCE_LEN + TAG_LEN:
            return {}
        try:
            plaintext = AESGCM(self._key).decrypt(
                data[:NONCE_LEN],
                data[NONCE_LEN:],
                PEER_NICKNAMES_AAD,
            )
            raw = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - corrupted metadata is optional
            log.debug("could not decrypt peer nickname metadata: %s", exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            peer_id: nickname
            for peer_id, nickname in raw.items()
            if isinstance(peer_id, str) and isinstance(nickname, str)
        }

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
                nickname=record.get("nickname"),
            )
        except (KeyError, TypeError, ValueError, UnicodeDecodeError):
            return None

    def _path(self, kind: ConversationKind, conversation: str) -> Path:
        return history_path(self._config, kind, conversation)
