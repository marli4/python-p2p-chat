"""T9 tests: discovery wiring, offline degradation, and a local bootstrap node.

Internet access is not required: the "WAN" path is exercised against a second
in-process host standing in for a bootstrap node. mDNS is disabled in these
tests (multicast is environment-dependent and covered by the manual check).
"""

from __future__ import annotations

import pytest
import trio
from libp2p.peer.peerinfo import info_from_p2p_addr
from multiaddr import Multiaddr

from safechat.config import Config
from safechat.discovery import (
    STATUS_DHT_OFFLINE,
    DiscoveredPeer,
    DiscoveryService,
    _bootstrap_peer_ids,
    _first_tcp_port,
    dialable_addrs,
)
from safechat.identity import load_or_create_identity, set_nickname
from safechat.node import create_host, peer_multiaddr, run_host


def test_dialable_addrs_appends_peer_suffix():
    pid = "16Uiu2HAmBr3Ut5FHFuQqNMYeu5sxHXHnUAukwcCSm74B9ZVmjzeK"
    addrs = [
        Multiaddr("/ip4/127.0.0.1/tcp/4001"),
        Multiaddr(f"/ip4/127.0.0.1/tcp/4001/p2p/{pid}"),
        Multiaddr("/ip6/::1/tcp/4001"),
    ]
    got = dialable_addrs(pid, addrs)
    assert got == (
        f"/ip4/127.0.0.1/tcp/4001/p2p/{pid}",
        f"/ip6/::1/tcp/4001/p2p/{pid}",
    )


def test_bootstrap_id_and_port_helpers():
    pid = "16Uiu2HAmBr3Ut5FHFuQqNMYeu5sxHXHnUAukwcCSm74B9ZVmjzeK"
    assert _bootstrap_peer_ids((f"/dnsaddr/bootstrap.example.com/p2p/{pid}",)) == {
        pid
    }
    assert _bootstrap_peer_ids(("not-a-multiaddr",)) == set()
    assert _first_tcp_port([f"/ip4/1.2.3.4/tcp/4321/p2p/{pid}"]) == 4321
    assert _first_tcp_port(["/ip4/1.2.3.4/udp/1234/quic-v1"]) is None


def _identity_with_nick(tmp_path, name: str):
    cfg = Config(data_dir=tmp_path / name)
    ident = load_or_create_identity(cfg)
    ident = set_nickname(cfg, ident, name)
    return cfg, ident


async def _wait_for_status(statuses, kind: str, timeout: float = 15.0) -> bool:
    with trio.move_on_after(timeout):
        while not any(k == kind for k, _ in statuses):
            await trio.sleep(0.05)
        return True
    return any(k == kind for k, _ in statuses)


@pytest.mark.trio
async def test_unreachable_bootstrap_degrades_gracefully(tmp_path):
    cfg, ident = _identity_with_nick(tmp_path, "solo")
    other = "16Uiu2HAmBr3Ut5FHFuQqNMYeu5sxHXHnUAukwcCSm74B9ZVmjzeK"
    cfg = Config(
        data_dir=cfg.data_dir,
        # Closed loopback port: the dial fails immediately.
        bootstrap_nodes=(f"/ip4/127.0.0.1/tcp/1/p2p/{other}",),
    )
    host = create_host(ident, cfg)
    statuses: list[tuple[str, str]] = []

    async with run_host(host, cfg):
        async with DiscoveryService(
            host,
            cfg,
            enable_mdns=False,
            bootstrap_timeout=2.0,
            on_status=lambda kind, message: statuses.append((kind, message)),
        ) as discovery:
            assert await _wait_for_status(statuses, STATUS_DHT_OFFLINE)
            # The configured node is remembered as a candidate even though it
            # never answered; no *reachable* peers were found.
            assert {p.peer_id for p in discovery.known_peers()} <= {other}

            # A failed lookup must return (not raise) and must not break the
            # node for later manual connects.
            peers = await discovery.discover(timeout=1.0)
            assert all(p.peer_id == other for p in peers)
            assert host.get_addrs()


@pytest.mark.trio
async def test_discovery_never_reports_local_peer(tmp_path):
    cfg, identity = _identity_with_nick(tmp_path, "self")
    host = create_host(identity, cfg)
    callbacks: list[DiscoveredPeer] = []

    async with run_host(host, cfg):
        async with DiscoveryService(
            host,
            cfg,
            enable_mdns=False,
            enable_dht=False,
            on_peer=callbacks.append,
        ) as discovery:
            # Simulate the provider lookup returning this node's own record.
            discovery._remember(info_from_p2p_addr(peer_multiaddr(host)), "dht")

            assert discovery.known_peers() == []
            assert callbacks == []


@pytest.mark.trio
async def test_local_bootstrap_peer_is_discovered(tmp_path):
    cfg_a, ident_a = _identity_with_nick(tmp_path, "alice")
    cfg_b, ident_b = _identity_with_nick(tmp_path, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    statuses: list[tuple[str, str]] = []
    discovered: list[DiscoveredPeer] = []

    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        cfg_a = Config(
            data_dir=cfg_a.data_dir,
            bootstrap_nodes=(str(peer_multiaddr(host_b)),),
        )
        async with DiscoveryService(
            host_a,
            cfg_a,
            enable_mdns=False,
            bootstrap_timeout=15.0,
            on_peer=discovered.append,
            on_status=lambda kind, message: statuses.append((kind, message)),
        ) as discovery:
            with trio.move_on_after(20):
                while not discovery.known_peers():
                    await trio.sleep(0.05)

            peers = discovery.known_peers()
            assert [p.peer_id for p in peers] == [ident_b.peer_id_str]
            assert peers[0].source == "bootstrap"
            assert peers[0].multiaddrs
            assert all(
                addr.endswith(f"/p2p/{ident_b.peer_id_str}")
                for addr in peers[0].multiaddrs
            )
            assert [p.peer_id for p in discovered] == [ident_b.peer_id_str]

            # /discover returns the same peer even if the DHT lookup itself
            # cannot complete against a non-DHT bootstrap node.
            peers = await discovery.discover(timeout=2.0)
            assert ident_b.peer_id_str in [p.peer_id for p in peers]
