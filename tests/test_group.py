"""T8 tests: encrypted group chat over gossipsub topics.

Two layers are covered:
  * the envelope codec (pure functions: key derivation, tamper, truncation);
  * a live 3-host + 1 wrong-password host integration test on loopback.
"""

from __future__ import annotations

import pytest
import trio

from safechat.chat.group import (
    GroupCryptoError,
    GroupMessage,
    GroupService,
    decode_group_payload,
    encode_group_payload,
    parse_sender_id,
)
from safechat.config import Config
from safechat.crypto.topic import derive_topic_key
from safechat.identity import load_or_create_identity, set_nickname
from safechat.node import create_host, peer_multiaddr, run_host

TOPIC = "lobby"
PASSWORD = "correct horse battery staple"


def _identity_with_nick(tmp_path, name: str):
    cfg = Config(data_dir=tmp_path / name)
    ident = load_or_create_identity(cfg)
    ident = set_nickname(cfg, ident, name)
    return cfg, ident


# --------------------------------------------------------------------------
# Codec (no networking)
# --------------------------------------------------------------------------


def test_encode_decode_roundtrip(tmp_path):
    _, ident = _identity_with_nick(tmp_path, "alice")
    key = derive_topic_key(TOPIC, PASSWORD)
    payload = encode_group_payload(ident, key, "hello group 👋")

    sender, nickname, text = decode_group_payload(key, payload)
    assert sender == ident.peer_id_str
    assert nickname == "alice"
    assert text == "hello group 👋"
    # The sender id is the only plaintext metadata.
    assert parse_sender_id(payload) == ident.peer_id_str
    assert b"hello group" not in payload


def test_wrong_password_cannot_decrypt(tmp_path):
    _, ident = _identity_with_nick(tmp_path, "alice")
    payload = encode_group_payload(
        ident, derive_topic_key(TOPIC, PASSWORD), "secret"
    )
    wrong_key = derive_topic_key(TOPIC, "not the password")
    with pytest.raises(GroupCryptoError):
        decode_group_payload(wrong_key, payload)
    # ...but the attribution header still parses (used for placeholders).
    assert parse_sender_id(payload) == ident.peer_id_str


def test_tampering_is_rejected(tmp_path):
    _, ident = _identity_with_nick(tmp_path, "alice")
    key = derive_topic_key(TOPIC, PASSWORD)
    payload = bytearray(encode_group_payload(ident, key, "tamper me"))
    payload[-1] ^= 0xFF
    with pytest.raises(GroupCryptoError):
        decode_group_payload(key, bytes(payload))


def test_swapped_sender_id_is_rejected(tmp_path):
    """Routing attribution is authenticated (AAD), not just displayed."""
    _, alice = _identity_with_nick(tmp_path, "alice")
    _, mallory = _identity_with_nick(tmp_path, "mallory")
    key = derive_topic_key(TOPIC, PASSWORD)
    payload = bytearray(encode_group_payload(alice, key, "hi"))
    fake = encode_group_payload(mallory, key, "hi")
    fake_header_len = 2 + len(mallory.peer_id_str.encode())
    payload[:fake_header_len] = fake[:fake_header_len]
    with pytest.raises(GroupCryptoError):
        decode_group_payload(key, bytes(payload))


def test_malformed_payloads_raise():
    key = derive_topic_key(TOPIC, PASSWORD)
    for bad in (b"", b"\x00\x00", b"\x00\x05abc", b"\x00\x01a" + b"x" * 10):
        with pytest.raises(GroupCryptoError):
            decode_group_payload(key, bad)
    # No usable sender header at all:
    for headerless in (b"", b"\x00\x00", b"\x00\x05abc"):
        assert parse_sender_id(headerless) is None
    # A valid header with a truncated body still yields attribution.
    assert parse_sender_id(b"\x00\x01a" + b"x" * 10) == "a"


def test_topic_key_requires_name_and_password():
    with pytest.raises(ValueError):
        derive_topic_key("", PASSWORD)
    with pytest.raises(ValueError):
        derive_topic_key(TOPIC, "")


# --------------------------------------------------------------------------
# Live integration: 3 hosts on one topic + 1 wrong-password eavesdropper
# --------------------------------------------------------------------------


async def _wait_until(predicate, timeout: float = 20.0) -> bool:
    with trio.move_on_after(timeout):
        while not predicate():
            await trio.sleep(0.05)
        return True
    return predicate()


def _connect_info(host):
    from libp2p.peer.peerinfo import info_from_p2p_addr

    return info_from_p2p_addr(peer_multiaddr(host))


@pytest.mark.trio
async def test_three_hosts_exchange_messages(tmp_path):
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    cfg_c, ident_c = _identity_with_nick(tmp_path, "carol")
    cfg_d, ident_d = _identity_with_nick(tmp_path, "dave")  # wrong password

    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)
    host_c = create_host(ident_c, cfg_c)
    host_d = create_host(ident_d, cfg_d)

    messages_a: list[GroupMessage] = []
    messages_b: list[GroupMessage] = []
    messages_c: list[GroupMessage] = []
    messages_d: list[GroupMessage] = []

    async with (
        run_host(host_a, cfg_a),
        run_host(host_b, cfg_b),
        run_host(host_c, cfg_c),
        run_host(host_d, cfg_d),
    ):
        # The pubsub notifee only sees connections made after the service is
        # constructed, so the group services come up before we dial.
        async with (
            GroupService(host_a, ident_a, messages_a.append) as group_a,
            GroupService(host_b, ident_b, messages_b.append) as group_b,
            GroupService(host_c, ident_c, messages_c.append) as group_c,
            GroupService(host_d, ident_d, messages_d.append) as group_d,
        ):
            await group_a.join(TOPIC, PASSWORD)
            await group_b.join(TOPIC, PASSWORD)
            await group_c.join(TOPIC, PASSWORD)
            await group_d.join(TOPIC, "wrong password")
            assert group_a.topics == [TOPIC]
            assert group_a.joined(TOPIC)

            # Star topology: A-B, B-C, B-D (pubsub relays A <-> C through B).
            await host_a.connect(_connect_info(host_b))
            await host_b.connect(_connect_info(host_c))
            await host_b.connect(_connect_info(host_d))

            # Wait until every host has grafted its direct peer for the topic.
            await group_a.wait_for_topic_peers(TOPIC, [ident_b.peer_id])
            await group_b.wait_for_topic_peers(
                TOPIC, [ident_a.peer_id, ident_c.peer_id, ident_d.peer_id]
            )
            await group_c.wait_for_topic_peers(TOPIC, [ident_b.peer_id])
            await group_d.wait_for_topic_peers(TOPIC, [ident_b.peer_id])

            await group_a.publish(TOPIC, "hello from alice 👋")
            assert await _wait_until(lambda: len(messages_b) >= 1)
            assert await _wait_until(lambda: len(messages_c) >= 1)
            assert await _wait_until(lambda: len(messages_d) >= 1)

            got_b = messages_b[0]
            assert got_b.text == "hello from alice 👋"
            assert got_b.sender_id == ident_a.peer_id_str
            assert got_b.sender_nickname == "alice"
            assert got_b.undecryptable is False

            got_c = messages_c[0]
            assert got_c.text == "hello from alice 👋"
            assert got_c.sender_nickname == "alice"

            # The wrong-password host sees a placeholder, not the plaintext.
            got_d = messages_d[0]
            assert got_d.undecryptable is True
            assert got_d.text is None
            assert got_d.sender_id == ident_a.peer_id_str

            # Leave actually detaches: C gets nothing after its leave.
            assert await group_c.leave(TOPIC) is True
            assert group_c.topics == []
            await trio.sleep(0.5)
            await group_a.publish(TOPIC, "after carol left")
            assert await _wait_until(lambda: len(messages_b) >= 2)
            await trio.sleep(1.0)
            assert [m.text for m in messages_c] == ["hello from alice 👋"]

            # Already-left leave is a no-op.
            assert await group_c.leave(TOPIC) is False
            assert await group_a.leave(TOPIC) is True
            assert group_a.topics == []
