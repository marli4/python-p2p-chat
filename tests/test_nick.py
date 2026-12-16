"""Nickname exchange protocol tests over live two-host libp2p streams."""

from __future__ import annotations

import pytest
from libp2p.peer.peerinfo import info_from_p2p_addr

from safechat.chat.nick import NickService
from safechat.config import Config
from safechat.identity import load_or_create_identity, set_nickname
from safechat.node import create_host, peer_multiaddr, run_host, wait_for_identify


def _identity_with_nick(tmp_path, name: str):
    config = Config(data_dir=tmp_path / name)
    identity = load_or_create_identity(config)
    return config, set_nickname(config, identity, name)


def _connect_info(host):
    return info_from_p2p_addr(peer_multiaddr(host))


@pytest.mark.trio
async def test_connected_peers_exchange_nicknames_without_opening_a_dm(tmp_path):
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)
    seen_a: list[tuple[str, str]] = []
    seen_b: list[tuple[str, str]] = []

    def on_a(peer_id, nickname):
        seen_a.append((peer_id.to_string(), nickname))

    def on_b(peer_id, nickname):
        seen_b.append((peer_id.to_string(), nickname))

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        async with NickService(host_a, ident_a, on_a) as service_a, NickService(
            host_b, ident_b, on_b
        ):
            await service_a.announce(ident_b.peer_id)

        assert seen_a == [(ident_b.peer_id_str, "bob")]
        assert seen_b == [(ident_a.peer_id_str, "alice")]


@pytest.mark.trio
async def test_announce_sends_updated_nickname(tmp_path):
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)
    received: list[str] = []

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        await host_a.connect(_connect_info(host_b))
        await wait_for_identify(host_a, ident_b.peer_id)

        async with NickService(
            host_a, ident_a, lambda _peer_id, name: received.append(name)
        ), NickService(host_b, ident_b) as service_b:
            updated = set_nickname(cfg_b, ident_b, "bob-new")
            service_b.set_identity(updated)
            await service_b.announce(ident_a.peer_id)

    assert received == ["bob-new"]
