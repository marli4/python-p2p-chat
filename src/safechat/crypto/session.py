"""End-to-end encryption primitives for 1:1 chat (SPEC F3 / PLAN T5).

Design
------
Handshake payload (exchanged once per stream, see
:func:`encode_handshake_payload` / :func:`decode_handshake_payload`)::

    [x25519_public (32 B)]
    [libp2p_public_len (2 B, big-endian)][libp2p_public bytes]
    [nickname_len (2 B, big-endian)][nickname UTF-8 bytes]

Key schedule::

    shared     = X25519(my_private, peer_public)
    send/recv  = HKDF-SHA256(shared, salt=b"safechat-dm-v1",
                             info=<direction-specific>)  -> 32 B each

Wire envelope (per SPEC F3)::

    [type byte][12-byte random nonce][ciphertext + 16-byte GCM tag]

The per-direction monotonically increasing counter is bound into the GCM
additional authenticated data (AAD), so a replayed or out-of-order frame
fails authentication. :class:`ReplayWindow` additionally rejects known-old
counters explicitly (defensive; the stream itself is ordered).
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey as _CryptoX25519Private,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PublicKey as _CryptoX25519Public,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from libp2p.crypto.x25519 import X25519PrivateKey, X25519PublicKey

X25519_PUBLIC_LEN = 32
NONCE_LEN = 12
TAG_LEN = 16
MIN_ENVELOPE_LEN = 1 + NONCE_LEN + TAG_LEN

#: Message type byte for a chat payload (more types may be added in T6+).
MSG_CHAT = 0x01

SESSION_KDF_SALT = b"safechat-dm-v1"
INFO_INIT_TO_RESP = b"safechat-dm-v1:init->resp"
INFO_RESP_TO_INIT = b"safechat-dm-v1:resp->init"


class CryptoError(Exception):
    """Base class for all safechat E2EE errors."""


class TamperError(CryptoError):
    """AEAD authentication failed: tampered, truncated or replayed frame."""


class ReplayError(CryptoError):
    """Message counter was outside the replay window or already seen."""


class HandshakeError(CryptoError):
    """Handshake payload was malformed."""


@dataclass(frozen=True)
class HandshakePayload:
    """Parsed DM handshake: E2EE pubkey, libp2p pubkey, nickname."""

    x25519_public: bytes
    libp2p_public: bytes
    nickname: str


def encode_handshake_payload(payload: HandshakePayload) -> bytes:
    """Serialize a handshake payload; raises HandshakeError on bad input."""
    if len(payload.x25519_public) != X25519_PUBLIC_LEN:
        raise HandshakeError("x25519 public key must be 32 bytes")
    libp2p_pub = payload.libp2p_public
    nick = payload.nickname.encode("utf-8")
    if len(libp2p_pub) > 0xFFFF or len(nick) > 0xFFFF:
        raise HandshakeError("handshake field too long")
    return (
        payload.x25519_public
        + struct.pack(">H", len(libp2p_pub))
        + libp2p_pub
        + struct.pack(">H", len(nick))
        + nick
    )


def decode_handshake_payload(data: bytes) -> HandshakePayload:
    """Parse a handshake payload; raises HandshakeError if malformed."""
    if len(data) < X25519_PUBLIC_LEN + 2:
        raise HandshakeError("handshake payload too short")
    x25519_public = data[:X25519_PUBLIC_LEN]
    (libp2p_len,) = struct.unpack(">H", data[X25519_PUBLIC_LEN : X25519_PUBLIC_LEN + 2])
    offset = X25519_PUBLIC_LEN + 2
    if len(data) < offset + libp2p_len + 2:
        raise HandshakeError("handshake payload truncated")
    libp2p_public = data[offset : offset + libp2p_len]
    offset += libp2p_len
    (nick_len,) = struct.unpack(">H", data[offset : offset + 2])
    offset += 2
    if len(data) != offset + nick_len:
        raise HandshakeError("handshake payload has trailing/garbage bytes")
    try:
        nickname = data[offset:].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HandshakeError("nickname is not valid UTF-8") from exc
    return HandshakePayload(
        x25519_public=x25519_public,
        libp2p_public=libp2p_public,
        nickname=nickname,
    )


def shared_secret(
    my_private: X25519PrivateKey, peer_public: X25519PublicKey
) -> bytes:
    """X25519 ECDH between a libp2p X25519 key and a peer's public key."""
    priv = _CryptoX25519Private.from_private_bytes(my_private.to_bytes())
    pub = _CryptoX25519Public.from_public_bytes(peer_public.to_bytes())
    return priv.exchange(pub)


def _derive_key(shared: bytes, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=SESSION_KDF_SALT,
        info=info,
    ).derive(shared)


class ReplayWindow:
    """Sliding-window replay protection for per-direction message counters.

    Accepts a counter when it is within ``window`` of the highest accepted
    counter and has not been seen before. Counters slightly out of order
    (inside the window) are still accepted; anything older or repeated is
    rejected.
    """

    def __init__(self, window: int = 1024) -> None:
        if window < 1:
            raise ValueError("window must be >= 1")
        self.window = window
        self.highest: int = -1
        self._seen: set[int] = set()

    def accept(self, counter: int) -> bool:
        if counter < 0:
            raise ValueError("counter must be >= 0")
        if counter <= self.highest - self.window:
            return False  # too old: fell out of the window
        if counter in self._seen:
            return False  # replay
        self._seen.add(counter)
        if counter > self.highest:
            self.highest = counter
        if len(self._seen) > 2 * self.window:
            cutoff = self.highest - self.window
            self._seen = {c for c in self._seen if c > cutoff}
        return True


@dataclass
class DMSession:
    """One encrypted 1:1 conversation direction-pair.

    Created on both sides from the same ECDH shared secret; ``initiator``
    tells the two sides which HKDF direction key to use for sending.
    """

    send_aead: AESGCM
    recv_aead: AESGCM
    send_counter: int = 0
    recv_counter: int = 0
    recv_window: ReplayWindow = field(default_factory=ReplayWindow)

    @classmethod
    def establish(
        cls,
        my_private: X25519PrivateKey,
        peer_public: X25519PublicKey,
        *,
        initiator: bool,
    ) -> DMSession:
        """Derive send/recv AES-256-GCM keys from an ECDH shared secret."""
        shared = shared_secret(my_private, peer_public)
        send_info = INFO_INIT_TO_RESP if initiator else INFO_RESP_TO_INIT
        recv_info = INFO_RESP_TO_INIT if initiator else INFO_INIT_TO_RESP
        return cls(
            send_aead=AESGCM(_derive_key(shared, send_info)),
            recv_aead=AESGCM(_derive_key(shared, recv_info)),
        )

    def encrypt(self, plaintext: bytes, msg_type: int = MSG_CHAT) -> bytes:
        """Encrypt one message into a wire envelope; bumps the send counter."""
        if not 0 <= msg_type <= 0xFF:
            raise ValueError("msg_type must fit in one byte")
        counter = self.send_counter
        self.send_counter += 1
        aad = struct.pack(">Q", counter) + bytes([msg_type])
        nonce = os.urandom(NONCE_LEN)
        ciphertext = self.send_aead.encrypt(nonce, plaintext, aad)
        return bytes([msg_type]) + nonce + ciphertext

    def decrypt(self, envelope: bytes) -> tuple[int, bytes]:
        """Decrypt a wire envelope; returns (msg_type, plaintext).

        Raises TamperError on any authentication failure (tampered,
        truncated, or replayed frame) and ReplayError if the expected
        counter fell outside the replay window. The session must be torn
        down after an error: a failed frame desynchronizes the counters.
        """
        if len(envelope) < MIN_ENVELOPE_LEN:
            raise TamperError("envelope too short")
        msg_type = envelope[0]
        nonce = envelope[1 : 1 + NONCE_LEN]
        ciphertext = envelope[1 + NONCE_LEN :]
        counter = self.recv_counter
        if not self.recv_window.accept(counter):
            raise ReplayError(f"counter {counter} outside replay window")
        try:
            plaintext = self.recv_aead.decrypt(
                nonce, ciphertext, struct.pack(">Q", counter) + bytes([msg_type])
            )
        except InvalidTag as exc:
            raise TamperError(
                "E2EE authentication failed (tampered or replayed frame)"
            ) from exc
        self.recv_counter += 1
        return msg_type, plaintext
