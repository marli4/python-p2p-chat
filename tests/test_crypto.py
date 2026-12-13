"""Unit tests for T5: E2EE crypto primitives (SPEC F3 + F4 core).

Covers: handshake payload round-trip & malformed input, ECDH/HKDF session
establishment, envelope round-trip, tamper rejection, replay rejection,
replay window semantics, topic key derivation, and sessions built on top
of persisted identity keys (T3 integration).
"""

import pytest
from libp2p.crypto.secp256k1 import create_new_key_pair as create_secp_pair
from libp2p.crypto.x25519 import create_new_key_pair as create_x25519_pair

from safechat.config import Config
from safechat.crypto import (
    MIN_ENVELOPE_LEN,
    MSG_CHAT,
    DMSession,
    HandshakeError,
    HandshakePayload,
    ReplayError,
    ReplayWindow,
    TamperError,
    decode_handshake_payload,
    derive_topic_key,
    encode_handshake_payload,
    shared_secret,
)
from safechat.identity import load_or_create_identity


def _x25519_pair():
    kp = create_x25519_pair()
    return kp.private_key, kp.public_key


# ---------------------------------------------------------------- handshake


def test_handshake_roundtrip():
    _, pub = _x25519_pair()
    libp2p_pub = create_secp_pair().public_key.to_bytes()
    payload = HandshakePayload(
        x25519_public=pub.to_bytes(),
        libp2p_public=libp2p_pub,
        nickname="alice",
    )
    decoded = decode_handshake_payload(encode_handshake_payload(payload))
    assert decoded == payload


def test_handshake_unicode_nickname_roundtrip():
    _, pub = _x25519_pair()
    payload = HandshakePayload(
        x25519_public=pub.to_bytes(),
        libp2p_public=b"\x02abc",
        nickname="äliçe ✓ 日本",
    )
    decoded = decode_handshake_payload(encode_handshake_payload(payload))
    assert decoded.nickname == payload.nickname


def test_handshake_rejects_bad_input():
    _, pub = _x25519_pair()
    # wrong x25519 length
    with pytest.raises(HandshakeError, match="32 bytes"):
        encode_handshake_payload(HandshakePayload(b"\x00" * 16, b"\x02x", "a"))
    good = encode_handshake_payload(
        HandshakePayload(pub.to_bytes(), b"\x02xyz", "alice")
    )
    # truncated payload (too short for the fixed header, then mid-field)
    with pytest.raises(HandshakeError, match="too short"):
        decode_handshake_payload(good[:33])
    with pytest.raises(HandshakeError, match="truncated"):
        decode_handshake_payload(good[:-8])
    # trailing garbage
    with pytest.raises(HandshakeError, match="trailing"):
        decode_handshake_payload(good + b"\x00")


# ------------------------------------------------------------------ session


def _session_pair():
    """Two fresh E2EE identities -> (alice_initiator, bob_responder)."""
    a_priv, a_pub = _x25519_pair()
    b_priv, b_pub = _x25519_pair()
    alice = DMSession.establish(a_priv, b_pub, initiator=True)
    bob = DMSession.establish(b_priv, a_pub, initiator=False)
    return alice, bob


def test_ecdh_is_symmetric():
    a_priv, a_pub = _x25519_pair()
    b_priv, b_pub = _x25519_pair()
    assert shared_secret(a_priv, b_pub) == shared_secret(b_priv, a_pub)


def test_session_roundtrip_many_messages():
    alice, bob = _session_pair()
    for i in range(5):
        text = f"hello #{i}".encode()
        env = alice.encrypt(text)
        assert len(env) >= MIN_ENVELOPE_LEN
        msg_type, plain = bob.decrypt(env)
        assert msg_type == MSG_CHAT
        assert plain == text
    # reverse direction works too
    env = bob.encrypt(b"hi back")
    msg_type, plain = alice.decrypt(env)
    assert (msg_type, plain) == (MSG_CHAT, b"hi back")


def test_session_keys_are_direction_separated():
    alice, bob = _session_pair()
    env = alice.encrypt(b"secret")
    # a stranger who did the ECDH with different keys cannot decrypt
    c_priv, _ = _x25519_pair()
    _, a_pub = _x25519_pair()  # unrelated keypair
    carol = DMSession.establish(c_priv, a_pub, initiator=False)
    with pytest.raises(TamperError):
        carol.decrypt(env)
    # bob (correct peer) can
    assert bob.decrypt(env)[1] == b"secret"


def test_tampered_ciphertext_rejected():
    alice, bob = _session_pair()
    env = bytearray(alice.encrypt(b"do not touch"))
    env[-1] ^= 0x01  # flip a ciphertext/tag byte
    with pytest.raises(TamperError):
        bob.decrypt(bytes(env))


def test_tampered_nonce_rejected():
    alice, bob = _session_pair()
    env = bytearray(alice.encrypt(b"payload"))
    env[5] ^= 0x80  # inside the nonce
    with pytest.raises(TamperError):
        bob.decrypt(bytes(env))


def test_truncated_envelope_rejected():
    alice, bob = _session_pair()
    env = alice.encrypt(b"short")
    with pytest.raises(TamperError, match="too short"):
        bob.decrypt(env[: MIN_ENVELOPE_LEN - 1])


def test_replayed_frame_rejected():
    alice, bob = _session_pair()
    env = alice.encrypt(b"once only")
    assert bob.decrypt(env)[1] == b"once only"
    # same frame again -> counter/AAD mismatch -> authentication failure
    with pytest.raises(TamperError):
        bob.decrypt(env)


def test_out_of_order_frame_rejected():
    # Frame encrypted with counter 1 arrives while the receiver still
    # expects counter 0 (first frame lost): AAD mismatch -> rejection.
    alice, bob = _session_pair()
    alice.encrypt(b"lost")  # burns counter 0
    env = alice.encrypt(b"counter-1 frame")
    with pytest.raises(TamperError):
        bob.decrypt(env)


# ----------------------------------------------------------- replay window


def test_replay_window_basic():
    w = ReplayWindow(window=4)
    assert w.accept(0)
    assert w.accept(1)
    assert not w.accept(1)  # replay
    assert w.accept(5)  # jumps ahead within window
    assert not w.accept(1)  # 1 <= highest(5) - window(4) -> too old
    assert w.accept(2)  # inside window, not seen


def test_replay_window_rejects_negative():
    w = ReplayWindow()
    with pytest.raises(ValueError):
        w.accept(-1)


def test_replay_window_invalid_size():
    with pytest.raises(ValueError):
        ReplayWindow(window=0)


def test_replay_window_bounds_memory():
    w = ReplayWindow(window=8)
    for c in range(10_000):
        assert w.accept(c)
    assert len(w._seen) <= 2 * w.window + 1


# ------------------------------------------------------------------- topic


def test_topic_key_deterministic_and_32_bytes():
    k1 = derive_topic_key("general", "s3cret")
    k2 = derive_topic_key("general", "s3cret")
    assert k1 == k2
    assert len(k1) == 32


def test_topic_key_depends_on_topic_and_password():
    base = derive_topic_key("general", "pw")
    assert derive_topic_key("random", "pw") != base
    assert derive_topic_key("general", "pw2") != base


def test_topic_key_rejects_empty():
    with pytest.raises(ValueError):
        derive_topic_key("", "pw")
    with pytest.raises(ValueError):
        derive_topic_key("topic", "")


# ------------------------------------------- session on persisted identities


def test_session_between_persisted_identities(tmp_path):
    ident_a = load_or_create_identity(Config(data_dir=tmp_path / "a"))
    ident_b = load_or_create_identity(Config(data_dir=tmp_path / "b"))
    alice = DMSession.establish(
        ident_a.e2ee_private_key, ident_b.e2ee_public_key, initiator=True
    )
    bob = DMSession.establish(
        ident_b.e2ee_private_key, ident_a.e2ee_public_key, initiator=False
    )
    env = alice.encrypt(b"from alice")
    assert bob.decrypt(env)[1] == b"from alice"
    # handshake payloads built from real identities parse cleanly
    payload = HandshakePayload(
        x25519_public=ident_a.e2ee_public_key.to_bytes(),
        libp2p_public=ident_a.libp2p_key_pair.public_key.to_bytes(),
        nickname=ident_a.nickname or "",
    )
    assert decode_handshake_payload(encode_handshake_payload(payload)) == payload


def test_replay_error_path_is_reachable():
    # Force the window to reject: rewind the recv counter behind the window.
    alice, bob = _session_pair()
    env = alice.encrypt(b"x")
    bob.recv_window.highest = 5000  # simulate a long-lived session
    bob.recv_counter = 0  # desynchronized state
    with pytest.raises(ReplayError):
        bob.decrypt(env)
