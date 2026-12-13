"""End-to-end encryption primitives (SPEC F3/F4, PLAN T5).

Public API re-exported here so callers never import submodules directly:

- :mod:`safechat.crypto.session` — DM handshake payloads, ECDH/HKDF key
  schedule, AES-256-GCM envelopes with counters, replay window.
- :mod:`safechat.crypto.topic` — group topic key derivation.
"""

from safechat.crypto.session import (
    INFO_INIT_TO_RESP,
    INFO_RESP_TO_INIT,
    MIN_ENVELOPE_LEN,
    MSG_CHAT,
    NONCE_LEN,
    SESSION_KDF_SALT,
    TAG_LEN,
    X25519_PUBLIC_LEN,
    CryptoError,
    DMSession,
    HandshakeError,
    HandshakePayload,
    ReplayError,
    ReplayWindow,
    TamperError,
    decode_handshake_payload,
    encode_handshake_payload,
    shared_secret,
)
from safechat.crypto.topic import TOPIC_KEY_LEN, derive_topic_key

__all__ = [
    "CryptoError",
    "DMSession",
    "HandshakeError",
    "HandshakePayload",
    "INFO_INIT_TO_RESP",
    "INFO_RESP_TO_INIT",
    "MIN_ENVELOPE_LEN",
    "MSG_CHAT",
    "NONCE_LEN",
    "ReplayError",
    "ReplayWindow",
    "SESSION_KDF_SALT",
    "TAG_LEN",
    "TamperError",
    "TOPIC_KEY_LEN",
    "X25519_PUBLIC_LEN",
    "decode_handshake_payload",
    "derive_topic_key",
    "encode_handshake_payload",
    "shared_secret",
]
