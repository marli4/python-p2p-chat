"""libp2p host factory (SPEC F2 / PLAN T4).

Builds a host with:
  - TCP transport
  - Noise connection encryption (security transport)
  - yamux stream multiplexer (py-libp2p's default muxer)
  - Identify protocol (started automatically by the host on connect)

yamux is used instead of mplex deliberately: in py-libp2p 0.8.3, ``MplexStream.read``
holds the muxer's read/write lock while blocked waiting for data, so any pending read
on a stream starves writes on that same stream -- which deadlocks long-lived
bidirectional chat streams. Yamux's read path takes no such lock.

The Noise static X25519 key is derived (HKDF-SHA256) from the persisted E2EE
private key so it is stable across restarts without extra key files, and is
never the raw E2EE key itself (no cross-layer key reuse).
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

import libp2p
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from libp2p import NOISE_PROTOCOL_ID, NoiseTransport
from libp2p.crypto.x25519 import X25519PrivateKey
from multiaddr import Multiaddr

from safechat.config import Config
from safechat.identity import Identity

_NOISE_KDF_SALT = b"safechat-noise-v1"
_NOISE_KDF_INFO = b"noise-static-x25519"


def derive_noise_key(e2ee_private_key: X25519PrivateKey) -> X25519PrivateKey:
    """Deterministically derive the Noise static key from the E2EE key."""
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_NOISE_KDF_SALT,
        info=_NOISE_KDF_INFO,
    ).derive(e2ee_private_key.to_bytes())
    return X25519PrivateKey.from_bytes(derived)


def build_listen_addrs(port: int) -> list[Multiaddr]:
    """TCP listen addresses for the given port.

    port 0 → pick one free port and bind loopback only (matches libp2p's
    secure default of 127.0.0.1 and keeps in-process tests deterministic).
    A nonzero port binds all local interfaces via get_available_interfaces.
    """
    if port == 0:
        from libp2p.utils.address_validation import find_free_port

        port = find_free_port(ip_version=4)
        return [Multiaddr(f"/ip4/127.0.0.1/tcp/{port}")]
    from libp2p.utils.address_validation import get_available_interfaces

    return get_available_interfaces(port)


def create_host(identity: Identity, config: Config) -> libp2p.IHost:
    """Create a libp2p host bound to the given identity (not yet running)."""
    noise_key = derive_noise_key(identity.e2ee_private_key)
    noise_transport = NoiseTransport(
        libp2p_keypair=identity.libp2p_key_pair,
        noise_privkey=noise_key,
        early_data=None,
    )
    sec_opt = {NOISE_PROTOCOL_ID: noise_transport}
    host = libp2p.new_host(
        key_pair=identity.libp2p_key_pair,
        sec_opt=sec_opt,
        muxer_preference="YAMUX",
    )
    return host


def run_host(host: libp2p.IHost, config: Config):
    """Context manager that starts `host` on addresses for `config.port`."""
    return host.run(listen_addrs=build_listen_addrs(config.port))


def peer_multiaddr(host: libp2p.IHost) -> Multiaddr:
    """Return a dialable multiaddr for `host` (listen addr + /p2p/<id>).

    Prefers loopback addresses so in-process/LAN tests dial deterministically.
    """
    addrs: Sequence[Multiaddr] = host.get_addrs()
    if not addrs:
        raise RuntimeError("host has no listen addresses (is it running?)")
    chosen = addrs[0]
    for addr in addrs:
        s = str(addr)
        if "/ip4/127.0.0.1/" in s or "/ip6/::1/" in s:
            chosen = addr
            break
    # get_addrs() already appends /p2p/<id> in this py-libp2p version; strip
    # any existing /p2p/... segment first so we never return a doubled suffix.
    base = str(chosen).split("/p2p/")[0]
    return Multiaddr(f"{base}/p2p/{host.get_id().to_string()}")


async def wait_for_identify(
    host: libp2p.IHost, peer_id: libp2p.ID, timeout: float = 15.0
) -> None:
    """Block until Identify has populated the peerstore entry for `peer_id`."""
    import time

    import trio

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if host.get_peerstore().pubkey(peer_id) is not None:
            return
        await trio.sleep(0.2)
    raise TimeoutError(f"identify did not complete for {peer_id} in {timeout}s")