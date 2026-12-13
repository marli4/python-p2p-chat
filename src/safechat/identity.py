"""Identity & key persistence (SPEC F1 / PLAN T3).

Persists, under <data>/identity/:
  - libp2p.key   : 32-byte secp256k1 secret -> libp2p peer identity (stable peer ID)
  - e2ee.key     : 32-byte X25519 private key -> application-level E2EE identity
  - nickname.json: user-visible nickname

Private key files are written with owner-only permissions where the OS
supports it (POSIX chmod 0600; best effort on Windows).
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

import libp2p
from libp2p.crypto.keys import KeyPair
from libp2p.crypto.secp256k1 import create_new_key_pair as create_secp256k1_key_pair
from libp2p.crypto.x25519 import X25519PrivateKey, X25519PublicKey
from libp2p.crypto.x25519 import create_new_key_pair as create_x25519_key_pair

from safechat.config import Config, load_nickname, save_nickname

_E2EE_KEY_LEN = 32


@dataclass(frozen=True)
class Identity:
    """Loaded (or freshly created) identity for one safechat node."""

    libp2p_key_pair: KeyPair
    e2ee_private_key: X25519PrivateKey
    e2ee_public_key: X25519PublicKey
    peer_id: libp2p.ID
    nickname: str | None

    @property
    def peer_id_str(self) -> str:
        return self.peer_id.to_string()

    @property
    def short_id(self) -> str:
        """Short display form of the peer ID, e.g. '16Uiu2HAm…kAGG'."""
        s = self.peer_id_str
        return s if len(s) <= 16 else f"{s[:8]}…{s[-4:]}"


def _write_private_file(path: Path, data: bytes) -> None:
    """Write a private key file atomically with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    try:
        os.chmod(tmp, 0o600)  # best effort; no-op semantics differ on Windows
    except OSError:
        pass
    os.replace(tmp, path)


def load_or_create_identity(config: Config) -> Identity:
    """Load the persisted identity or create and persist a new one."""
    config.ensure_dirs()

    # --- libp2p secp256k1 identity ---
    libp2p_key_file = config.libp2p_key_file
    if libp2p_key_file.exists():
        secret = libp2p_key_file.read_bytes()
        if len(secret) != 32:
            raise ValueError(f"corrupt libp2p key file: {libp2p_key_file}")
    else:
        secret = secrets.token_bytes(32)
        _write_private_file(libp2p_key_file, secret)
    libp2p_key_pair = create_secp256k1_key_pair(secret)

    # --- E2EE X25519 identity ---
    e2ee_key_file = config.e2ee_key_file
    if e2ee_key_file.exists():
        e2ee_priv_bytes = e2ee_key_file.read_bytes()
        if len(e2ee_priv_bytes) != _E2EE_KEY_LEN:
            raise ValueError(f"corrupt E2EE key file: {e2ee_key_file}")
    else:
        fresh = create_x25519_key_pair()
        e2ee_priv_bytes = fresh.private_key.to_bytes()
        _write_private_file(e2ee_key_file, e2ee_priv_bytes)
    e2ee_private_key = X25519PrivateKey.from_bytes(e2ee_priv_bytes)
    e2ee_public_key = e2ee_private_key.get_public_key()

    peer_id = libp2p.generate_peer_id_from(libp2p_key_pair)
    nickname = load_nickname(config)

    return Identity(
        libp2p_key_pair=libp2p_key_pair,
        e2ee_private_key=e2ee_private_key,
        e2ee_public_key=e2ee_public_key,
        peer_id=peer_id,
        nickname=nickname,
    )


def set_nickname(config: Config, identity: Identity, nickname: str) -> Identity:
    """Persist a nickname and return the updated Identity."""
    save_nickname(config, nickname)
    return Identity(
        libp2p_key_pair=identity.libp2p_key_pair,
        e2ee_private_key=identity.e2ee_private_key,
        e2ee_public_key=identity.e2ee_public_key,
        peer_id=identity.peer_id,
        nickname=nickname,
    )