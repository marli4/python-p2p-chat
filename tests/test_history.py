"""T10 tests: encrypted history store (unit) + engine integration."""

from __future__ import annotations

import json
import struct

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from safechat.chat.history import (
    NONCE_LEN,
    HistoryStore,
    derive_history_key,
    history_path,
)
from safechat.config import Config
from safechat.identity import load_or_create_identity, set_nickname


def _store(tmp_path, name: str = "alice") -> tuple[HistoryStore, Config, object]:
    cfg = Config(data_dir=tmp_path / name)
    ident = set_nickname(cfg, load_or_create_identity(cfg), name)
    return HistoryStore(ident, cfg), cfg, ident


def test_roundtrip_preserves_order_and_fields(tmp_path):
    store, _, _ = _store(tmp_path)
    store.append(
        "dm", "peer-a", "out", "first", peer_id="peer-a", nickname="alice"
    )
    store.append(
        "dm", "peer-a", "in", "second", peer_id="peer-a",
        nickname="alice", timestamp=1234.5
    )
    entries = store.read("dm", "peer-a")
    assert [e.text for e in entries] == ["first", "second"]
    assert [e.direction for e in entries] == ["out", "in"]
    assert entries[1].timestamp == 1234.5
    assert all(e.kind == "dm" and e.conversation == "peer-a" for e in entries)
    assert all(e.peer_id == "peer-a" for e in entries)
    assert all(e.nickname == "alice" for e in entries)


def test_limit_returns_newest_slice(tmp_path):
    store, _, _ = _store(tmp_path)
    for i in range(10):
        store.append("dm", "peer-a", "out", f"m{i}", peer_id="peer-a")
    assert [e.text for e in store.read("dm", "peer-a", limit=3)] == [
        "m7",
        "m8",
        "m9",
    ]
    assert len(store.read("dm", "peer-a", limit=0)) == 10


def test_files_are_encrypted_at_rest(tmp_path):
    store, cfg, _ = _store(tmp_path)
    plaintext = "very secret message"
    store.append("dm", "peer-a", "out", plaintext, peer_id="peer-a")
    path = history_path(cfg, "dm", "peer-a")
    raw = path.read_bytes()
    assert plaintext.encode() not in raw
    # And the key is derived from the identity, not stored in the file.
    assert len(raw) > 4 + NONCE_LEN + 16
    (length,) = struct.unpack(">I", raw[:4])
    assert length == len(raw) - 4


def test_dm_files_are_per_conversation(tmp_path):
    store, cfg, _ = _store(tmp_path)
    store.append("dm", "peer-a", "out", "to a", peer_id="peer-a")
    store.append("dm", "peer-b", "out", "to b", peer_id="peer-b")
    assert history_path(cfg, "dm", "peer-a") != history_path(cfg, "dm", "peer-b")
    assert [e.text for e in store.read("dm", "peer-a")] == ["to a"]
    assert [e.text for e in store.read("dm", "peer-b")] == ["to b"]


def test_dm_peers_lists_offline_history_conversations(tmp_path):
    store, _, _ = _store(tmp_path)
    store.append("dm", "peer-b", "out", "to b", peer_id="peer-b")
    store.append("dm", "peer-a", "in", "from a", peer_id="peer-a")

    assert store.dm_peers() == ["peer-a", "peer-b"]


def test_peer_nicknames_persist_encrypted_for_offline_history(tmp_path):
    store, cfg, ident = _store(tmp_path)
    store.remember_peer("peer-a", "alice")
    path = cfg.history_dir / "peer-nicknames.bin"

    assert b"alice" not in path.read_bytes()
    reloaded = HistoryStore(ident, cfg)
    assert reloaded.peer_nicknames() == {"peer-a": "alice"}


def test_group_history_uses_topic_and_hashed_filename(tmp_path):
    store, cfg, _ = _store(tmp_path)
    store.append(
        "group", "lobby", "in", "hi all", peer_id="peer-x", topic="lobby"
    )
    entries = store.read("group", "lobby")
    assert entries[0].topic == "lobby"
    assert entries[0].peer_id == "peer-x"
    # Topic name is not leaked into the filename.
    assert "lobby" not in history_path(cfg, "group", "lobby").name


def test_wrong_key_cannot_decrypt(tmp_path):
    store, cfg, ident = _store(tmp_path)
    store.append("dm", "peer-a", "out", "secret", peer_id="peer-a")

    cfg_b = Config(data_dir=tmp_path / "bob")
    other = set_nickname(cfg_b, load_or_create_identity(cfg_b), "bob")
    # Swap only the key: same file, different identity -> nothing readable.
    foreign = HistoryStore(other, cfg)
    assert foreign.read("dm", "peer-a") == []


def test_truncated_tail_and_corrupt_frames_are_skipped(tmp_path):
    store, cfg, _ = _store(tmp_path)
    store.append("dm", "peer-a", "out", "one", peer_id="peer-a")
    store.append("dm", "peer-a", "out", "two", peer_id="peer-a")
    path = history_path(cfg, "dm", "peer-a")

    raw = path.read_bytes()
    # Append a truncated frame header + partial body, like a crash mid-write.
    path.write_bytes(raw + raw[:7])
    assert [e.text for e in store.read("dm", "peer-a")] == ["one", "two"]

    # Flip ciphertext bytes of the second frame: it must be skipped, not fatal.
    tampered = bytearray(path.read_bytes())
    tampered[-20] ^= 0xFF
    path.write_bytes(bytes(tampered))
    assert [e.text for e in store.read("dm", "peer-a")] == ["one"]


def test_invalid_arguments_raise(tmp_path):
    store, _, _ = _store(tmp_path)
    with pytest.raises(ValueError):
        store.append("bogus", "x", "out", "text")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.append("dm", "x", "sideways", "text")  # type: ignore[arg-type]


def test_history_key_is_derived_from_identity(tmp_path):
    cfg = Config(data_dir=tmp_path / "k")
    ident = load_or_create_identity(cfg)
    key1 = derive_history_key(ident)
    key2 = derive_history_key(load_or_create_identity(cfg))
    assert key1 == key2
    assert len(key1) == 32


def test_unknown_file_returns_empty(tmp_path):
    store, _, _ = _store(tmp_path)
    assert store.read("dm", "never-seen") == []


def test_append_survives_write_error(tmp_path, monkeypatch):
    store, cfg, _ = _store(tmp_path)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(type(history_path(cfg, "dm", "peer-a")), "open", boom)
    # Must not raise: history is best-effort.
    store.append("dm", "peer-a", "out", "x", peer_id="peer-a")


def test_garbage_file_does_not_crash(tmp_path):
    store, cfg, _ = _store(tmp_path)
    path = history_path(cfg, "dm", "peer-a")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\x00\x00\x05abc")
    assert store.read("dm", "peer-a") == []


def test_aead_aad_binds_conversation(tmp_path):
    """A record moved to another conversation file must not decrypt."""
    store, cfg, ident = _store(tmp_path)
    store.append("dm", "peer-a", "out", "bound", peer_id="peer-a")
    data = history_path(cfg, "dm", "peer-a").read_bytes()
    # Copy the frame verbatim into peer-b's file.
    history_path(cfg, "dm", "peer-b").write_bytes(data)
    assert store.read("dm", "peer-b") == []

    # Sanity: hand-decrypting with peer-a's AAD works, proving the frame is
    # otherwise valid and the AAD is what rejected it.
    (length,) = struct.unpack(">I", data[:4])
    blob = data[4 : 4 + length]
    plain = AESGCM(derive_history_key(ident)).decrypt(
        blob[:NONCE_LEN], blob[NONCE_LEN:], b"dm:peer-a"
    )
    assert json.loads(plain)["text"] == "bound"
