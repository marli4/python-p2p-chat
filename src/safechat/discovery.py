"""Peer discovery: mDNS on the LAN + Kademlia DHT on the WAN (SPEC F5 / T9).

* **mDNS** (``libp2p.discovery.mdns``) announces this node on the local
  network and inserts discovered peers into the peerstore. Discovered peers
  are reported to the app; nothing is dialed automatically except the DHT
  bootstrap nodes.
* **WAN** uses the public Kademlia DHT bootstrap nodes from ``config``. We
  announce ourselves as a provider of :data:`DISCOVERY_KEY` (a sha2-256
  multihash of a fixed safechat namespace) and look that key up on
  ``/discover``. This is the same provider-record pattern py-libp2p's
  ``dht_chat`` example uses.
* **Graceful degradation** is a hard requirement (SPEC F5): DNS/dial failures,
  a missing network, or an unreachable bootstrap fleet only produce a status
  callback (and a log warning) -- the engine keeps working, manual
  ``/connect`` is unaffected, and WAN discovery can come up later.

Threading: mDNS callbacks arrive on zeroconf threads, so the peer table is
guarded by a lock. ``on_peer``/``on_status`` must therefore be thread-safe
(the engine's publisher is).
"""

from __future__ import annotations

import logging
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Callable

import libp2p
import trio
from libp2p.bitswap.cid import compute_cid_v1
from libp2p.discovery.bootstrap.bootstrap import BootstrapDiscovery
from libp2p.discovery.events.peerDiscovery import peerDiscovery
from libp2p.discovery.mdns.mdns import create_mdns_discovery
from libp2p.kad_dht.kad_dht import DHTMode, KadDHT
from libp2p.peer.peerinfo import PeerInfo
from libp2p.tools.anyio_service import background_trio_service
from multiaddr import Multiaddr

from safechat.config import Config

log = logging.getLogger(__name__)

#: Fixed safechat discovery namespace. The DHT provider key is a sha2-256
#: multihash, passed as hex (``KadDHT`` accepts CID/multihash strings).
DISCOVERY_NAMESPACE = b"/safechat/1.0.0/peers"
DISCOVERY_KEY = compute_cid_v1(DISCOVERY_NAMESPACE).hex()

# Status kinds passed to ``on_status``:
STATUS_MDNS_READY = "mdns_ready"
STATUS_MDNS_UNAVAILABLE = "mdns_unavailable"
STATUS_DHT_READY = "dht_ready"
STATUS_DHT_OFFLINE = "dht_offline"
STATUS_DHT_EMPTY = "dht_empty"


@dataclass(frozen=True, kw_only=True)
class DiscoveredPeer:
    """One peer found through discovery (already dialable)."""

    peer_id: str
    multiaddrs: tuple[str, ...] = ()
    #: "mdns", "bootstrap", or "dht".
    source: str = "dht"


#: Callback delivering one discovered peer. Called from arbitrary threads.
PeerCallback = Callable[[DiscoveredPeer], None]
#: Callback reporting discovery status: (kind, human-readable message).
StatusCallback = Callable[[str, str], None]


def dialable_addrs(peer_id: str, addrs: list[Multiaddr]) -> tuple[str, ...]:
    """Turn dossier addresses into dialable ``.../p2p/<peer_id>`` strings."""
    out: list[str] = []
    for addr in addrs:
        text = str(addr)
        suffix = f"/p2p/{peer_id}"
        if not text.endswith(suffix):
            text += suffix
        if text not in out:
            out.append(text)
    return tuple(out)


def _bootstrap_peer_ids(addrs: tuple[str, ...]) -> set[str]:
    """Extract the peer ids named by the configured bootstrap multiaddrs."""
    ids: set[str] = set()
    for addr in addrs:
        try:
            pid = Multiaddr(addr).get_peer_id()
        except Exception:
            continue
        if pid:
            ids.add(pid)
    return ids


def _first_tcp_port(addrs: list[str]) -> int | None:
    for addr in addrs:
        try:
            value = Multiaddr(addr).value_for_protocol("tcp")
        except Exception:
            continue
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


class DiscoveryService:
    """Runs mDNS + DHT discovery for one host.

    Usage::

        async with DiscoveryService(host, config, on_peer=cb, on_status=st):
            peers = await service.discover()        # WAN provider lookup
            known = service.known_peers()           # everything seen so far

    ``config.enable_discovery`` is not checked here; the caller decides whether
    to construct the service (the engine does so only when enabled).
    """

    def __init__(
        self,
        host: libp2p.IHost,
        config: Config,
        on_peer: PeerCallback | None = None,
        on_status: StatusCallback | None = None,
        *,
        enable_mdns: bool = True,
        enable_dht: bool = True,
        bootstrap_timeout: float = 30.0,
    ) -> None:
        self._host = host
        self._config = config
        self._on_peer = on_peer
        self._on_status = on_status
        self._enable_mdns = enable_mdns
        self._enable_dht = enable_dht
        self._bootstrap_timeout = bootstrap_timeout

        self._peers: dict[str, DiscoveredPeer] = {}
        self._peers_lock = threading.Lock()
        self._bootstrap_ids = _bootstrap_peer_ids(config.bootstrap_nodes)

        self._stack: AsyncExitStack | None = None
        self._nursery: trio.Nursery | None = None
        self._mdns = None
        self._dht: KadDHT | None = None
        self._bootstrap_discovery: BootstrapDiscovery | None = None
        self._handler = self._handle_discovered_peer
        self._registered = False
        self._started = False

    # -- lifecycle -----------------------------------------------------------

    async def __aenter__(self) -> "DiscoveryService":
        self._stack = AsyncExitStack()
        peerDiscovery.register_peer_discovered_handler(self._handler)
        self._registered = True
        try:
            if self._enable_mdns:
                self._start_mdns()
            if self._enable_dht:
                await self._start_dht()
            self._started = True
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, exc_type, exc, tb) -> None:
        # Cancel reconnects first so shutdown does not fight new dials.
        if self._bootstrap_discovery is not None:
            try:
                self._bootstrap_discovery.stop()
            except Exception:  # noqa: BLE001 - shutdown must not fail
                log.debug("bootstrap discovery stop failed", exc_info=True)
            self._bootstrap_discovery = None
        if self._mdns is not None:
            try:
                self._mdns.stop()
            except Exception:  # noqa: BLE001 - shutdown must not fail
                log.debug("mDNS stop failed", exc_info=True)
            self._mdns = None
        if self._registered:
            peerDiscovery.unregister_peer_discovered_handler(self._handler)
            self._registered = False
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None
        self._nursery = None
        self._dht = None
        self._started = False

    # -- startup pieces ------------------------------------------------------

    def _start_mdns(self) -> None:
        addrs = [str(addr) for addr in self._host.get_addrs()]
        port = _first_tcp_port(addrs) or self._config.port
        try:
            self._mdns = create_mdns_discovery(
                self._host.get_network(),
                port=port,
                listen_addrs=addrs,
                host=self._host,
            )
            self._mdns.start()
        except Exception as exc:  # noqa: BLE001 - LAN optional
            self._mdns = None
            log.warning("mDNS discovery unavailable: %s", exc)
            self._status(STATUS_MDNS_UNAVAILABLE, f"LAN discovery disabled: {exc}")
        else:
            log.info("mDNS discovery listening on port %s", port)
            self._status(STATUS_MDNS_READY, f"LAN discovery active on port {port}")

    async def _start_dht(self) -> None:
        try:
            self._dht = KadDHT(self._host, DHTMode.CLIENT)
            assert self._stack is not None
            await self._stack.enter_async_context(
                background_trio_service(self._dht)
            )
            self._nursery = await self._stack.enter_async_context(
                trio.open_nursery()
            )
        except Exception as exc:  # noqa: BLE001 - WAN optional
            self._dht = None
            log.warning("DHT discovery unavailable: %s", exc)
            self._status(STATUS_DHT_OFFLINE, f"WAN discovery disabled: {exc}")
            return
        self._nursery.start_soon(self._bootstrap)

    async def _bootstrap(self) -> None:
        """Dial bootstrap nodes, feed the DHT, and announce our provider key."""
        dht = self._dht
        if dht is None:
            return
        try:
            discovery = BootstrapDiscovery(
                self._host.get_network(), list(self._config.bootstrap_nodes)
            )
            self._bootstrap_discovery = discovery
            with trio.fail_after(self._bootstrap_timeout):
                await discovery.start()
            peer_ids = sorted(discovery.discovered_peers)
            for pid in peer_ids:
                try:
                    await dht.add_peer(
                        libp2p.ID.from_string(pid), skip_server_mode_check=True
                    )
                except Exception:  # noqa: BLE001 - one bad node is not fatal
                    log.debug("could not add bootstrap peer %s to DHT", pid)
            if not peer_ids:
                log.warning(
                    "DHT bootstrap found no reachable nodes; WAN discovery idle"
                )
                self._status(
                    STATUS_DHT_OFFLINE,
                    "no bootstrap nodes reachable; WAN discovery idle "
                    "(manual /connect still works)",
                )
                return
            provided = False
            try:
                provided = await dht.provide(DISCOVERY_KEY)
            except Exception as exc:  # noqa: BLE001 - degrade, do not fail
                log.warning("DHT provider announcement failed: %s", exc)
                self._status(
                    STATUS_DHT_OFFLINE,
                    f"bootstrap peers reachable but DHT announce failed: {exc}",
                )
            if provided:
                log.info(
                    "DHT ready (%d bootstrap peers, provider announced)",
                    len(peer_ids),
                )
                self._status(
                    STATUS_DHT_READY,
                    f"WAN discovery active via {len(peer_ids)} bootstrap peer(s)",
                )
            elif peer_ids:
                self._status(
                    STATUS_DHT_OFFLINE,
                    "bootstrap peers reachable but provider announcement was not "
                    "accepted; WAN discovery degraded",
                )
        except trio.Cancelled:
            raise
        except trio.TooSlowError:
            log.warning(
                "DHT bootstrap timed out after %.0fs; WAN discovery idle",
                self._bootstrap_timeout,
            )
            self._status(
                STATUS_DHT_OFFLINE,
                f"DHT bootstrap timed out after {self._bootstrap_timeout:.0f}s; "
                "continuing without WAN discovery",
            )
        except Exception as exc:  # noqa: BLE001 - never kill the engine
            log.warning("DHT bootstrap failed: %s", exc)
            self._status(STATUS_DHT_OFFLINE, f"WAN discovery unavailable: {exc}")

    # -- queries -------------------------------------------------------------

    def known_peers(self) -> list[DiscoveredPeer]:
        """Everything discovery has seen except this node itself."""
        self_id = self._host.get_id().to_string()
        with self._peers_lock:
            self._peers.pop(self_id, None)
            return sorted(self._peers.values(), key=lambda p: p.peer_id)

    async def discover(self, timeout: float = 10.0) -> list[DiscoveredPeer]:
        """Refresh WAN discovery and return all known peers.

        Performs a provider lookup on the DHT (the ``/discover`` command).
        Failures are reported through ``on_status`` and never raised.
        """
        dht = self._dht
        if dht is not None:
            try:
                with trio.fail_after(timeout):
                    infos = await dht.find_providers(DISCOVERY_KEY, count=50)
            except trio.TooSlowError:
                log.warning("DHT provider lookup timed out after %.1fs", timeout)
                self._status(
                    STATUS_DHT_OFFLINE,
                    f"DHT lookup timed out after {timeout:.0f}s",
                )
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                log.warning("DHT provider lookup failed: %s", exc)
                self._status(STATUS_DHT_OFFLINE, f"DHT lookup failed: {exc}")
            else:
                for info in infos:
                    self._remember(info, "dht")
                if not infos:
                    self._status(
                        STATUS_DHT_EMPTY,
                        "no safechat peers announced on the DHT",
                    )
        return self.known_peers()

    # -- peer table ----------------------------------------------------------

    def _handle_discovered_peer(self, info: PeerInfo) -> None:
        source = "bootstrap" if str(info.peer_id) in self._bootstrap_ids else "mdns"
        self._remember(info, source)

    def _remember(self, info: PeerInfo, source: str) -> None:
        pid = info.peer_id.to_string()
        if pid == self._host.get_id().to_string():
            return
        addrs = dialable_addrs(pid, list(info.addrs))
        with self._peers_lock:
            known = self._peers.get(pid)
            if known is None:
                peer = DiscoveredPeer(
                    peer_id=pid, multiaddrs=addrs, source=source
                )
                self._peers[pid] = peer
                is_new = True
            else:
                merged = tuple(dict.fromkeys(known.multiaddrs + addrs))
                is_new = not known.multiaddrs and bool(merged)
                peer = DiscoveredPeer(
                    peer_id=pid,
                    multiaddrs=merged,
                    source=known.source if known.source != "dht" else source,
                )
                self._peers[pid] = peer
        if is_new and self._on_peer is not None:
            self._on_peer(peer)

    def _status(self, kind: str, message: str) -> None:
        if self._on_status is not None:
            self._on_status(kind, message)
