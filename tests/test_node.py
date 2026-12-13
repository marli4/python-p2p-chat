"""Integration tests for T4: host factory (SPEC F2).

Two hosts in one process must connect over Noise-encrypted TCP with mplex,
complete Identify, and shut down cleanly.
"""

import pytest
from libp2p.peer.peerinfo import info_from_p2p_addr

from safechat.config import Config
from safechat.identity import load_or_create_identity
from safechat.node import (
    create_host,
    derive_noise_key,
    peer_multiaddr,
    run_host,
    wait_for_identify,
)


@pytest.mark.trio
async def test_two_hosts_connect_and_identify(tmp_path):
    cfg_a = Config(data_dir=tmp_path / "a")
    cfg_b = Config(data_dir=tmp_path / "b")
    id_a = load_or_create_identity(cfg_a)
    id_b = load_or_create_identity(cfg_b)

    host_a = create_host(id_a, cfg_a)
    host_b = create_host(id_b, cfg_b)

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        # host exposes its bound addresses and peer id
        assert host_a.get_addrs()
        addr_b = peer_multiaddr(host_b)

        await host_a.connect(info_from_p2p_addr(addr_b))
        await wait_for_identify(host_a, id_b.peer_id)

        assert id_b.peer_id in host_a.get_connected_peers()
        assert id_a.peer_id in host_b.get_connected_peers()
        # identify populated the peerstore on both sides
        assert host_b.get_peerstore().pubkey(id_a.peer_id) is not None

    # leaving the context shut both hosts down without hanging


def test_noise_key_is_deterministic_and_derived(tmp_path):
    cfg = Config(data_dir=tmp_path / "c")
    ident = load_or_create_identity(cfg)
    k1 = derive_noise_key(ident.e2ee_private_key)
    k2 = derive_noise_key(ident.e2ee_private_key)
    assert k1.to_bytes() == k2.to_bytes()
    # Noise static key must not be the raw E2EE key (no cross-layer reuse)
    assert k1.to_bytes() != ident.e2ee_private_key.to_bytes()