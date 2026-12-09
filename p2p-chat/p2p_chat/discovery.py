from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

import multiaddr
import trio
from libp2p.abc import IHost
from libp2p.kad_dht.kad_dht import DHTMode, KadDHT
from libp2p.peer.id import ID
from libp2p.peer.peerinfo import PeerInfo, info_from_p2p_addr
from libp2p.records.validator import Validator

from p2p_chat.protocol import CHAT_DISCOVERY_KEY

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DHTProfile:
    nick: str
    peer_id: str
    ts: int


class ChatProfileValidator(Validator):
    """Validator for /p2pchat/... DHT records (nickname -> PeerID and PeerID -> nickname)."""

    def validate(self, key: str, value: bytes) -> None:
        if not key.startswith("/p2pchat/"):
            raise ValueError(f"Unsupported key namespace: {key}")
        try:
            data = json.loads(value.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid UTF-8 JSON profile record") from exc

        if not isinstance(data, dict):
            raise ValueError("Profile record must be a JSON object")

        nick = data.get("nick")
        peer_id_str = data.get("peer_id")
        ts = data.get("ts")

        if not isinstance(nick, str) or not (1 <= len(nick.strip()) <= 64):
            raise ValueError("Invalid nickname in profile record")
        if not isinstance(peer_id_str, str) or not peer_id_str:
            raise ValueError("Missing peer_id in profile record")
        try:
            ID.from_string(peer_id_str)
        except Exception as exc:
            raise ValueError(f"Invalid peer_id in profile record: {peer_id_str}") from exc
        if not isinstance(ts, int) or ts <= 0:
            raise ValueError("Invalid timestamp in profile record")

        parts = key.strip("/").split("/")
        if len(parts) != 3:
            raise ValueError(f"Invalid /p2pchat/ key format: {key}")
        kind, target = parts[1], parts[2]
        if kind == "peer" and target != peer_id_str:
            raise ValueError("Peer key suffix does not match peer_id")
        if kind == "nick" and target != nick.strip().lower():
            raise ValueError("Nick key suffix does not match normalized nickname")

    def select(self, key: str, values: list[bytes]) -> int:
        best_idx = 0
        best_ts = -1
        for idx, raw in enumerate(values):
            try:
                data = json.loads(raw.decode("utf-8"))
                ts = int(data.get("ts", -1))
            except Exception:
                ts = -1
            if ts > best_ts:
                best_ts = ts
                best_idx = idx
        return best_idx


class DHTDiscovery:
    """Manages Kademlia DHT bootstrapping, peer discovery, and nickname lookup."""

    def __init__(self, host: IHost, persist_dir: str | None = None) -> None:
        self.host = host
        self.dht = KadDHT(
            host=host,
            mode=DHTMode.SERVER,
            enable_random_walk=True,
            persist_dir=persist_dir,
        )
        self.dht.register_validator("p2pchat", ChatProfileValidator())
        self._last_ts = 0

    def _next_ts(self) -> int:
        now_ms = int(time.time() * 1000)
        self._last_ts = max(now_ms, self._last_ts + 1)
        return self._last_ts

    async def bootstrap(self, bootstrap_addrs: list[str]) -> list[ID]:
        connected: list[ID] = []
        for raw_addr in bootstrap_addrs:
            try:
                maddr = multiaddr.Multiaddr(raw_addr)
                info = info_from_p2p_addr(maddr)
                if info.peer_id == self.host.get_id():
                    continue
                with trio.move_on_after(10) as scope:
                    await self.host.connect(info)
                if scope.cancelled_caught or info.peer_id not in self.host.get_connected_peers():
                    logger.warning("Bootstrap connection to %s timed out", raw_addr)
                    continue
                await self.dht.add_peer(info.peer_id, skip_server_mode_check=True)
                connected.append(info.peer_id)
            except Exception as exc:
                logger.warning("Bootstrap connection to %s failed: %s", raw_addr, exc)

        if connected:
            with trio.move_on_after(15):
                await self.dht.refresh_routing_table()
        return connected

    async def publish_profile(self, nickname: str) -> None:
        """Advertise this peer as a chat network provider and store nick/peer records in DHT."""
        peer_id_str = self.host.get_id().to_string()
        payload = json.dumps(
            {
                "nick": nickname,
                "peer_id": peer_id_str,
                "ts": self._next_ts(),
            },
            separators=(",", ":"),
        ).encode("utf-8")

        async def _provide() -> None:
            try:
                with trio.move_on_after(10):
                    await self.dht.provide(CHAT_DISCOVERY_KEY)
            except Exception as exc:
                logger.debug("DHT provide failed: %s", exc)

        async def _put(key: str) -> None:
            try:
                with trio.move_on_after(10):
                    await self.dht.put_value(key, payload)
            except Exception as exc:
                logger.debug("DHT put_value(%s) failed: %s", key, exc)

        async with trio.open_nursery() as nursery:
            nursery.start_soon(_provide)
            nursery.start_soon(_put, f"/p2pchat/peer/{peer_id_str}")
            nursery.start_soon(_put, f"/p2pchat/nick/{nickname.strip().lower()}")

    async def lookup_nickname(self, nickname: str) -> DHTProfile | None:
        key = f"/p2pchat/nick/{nickname.strip().lower()}"
        return await self._get_profile(key)

    async def lookup_peer_profile(self, peer_id: str) -> DHTProfile | None:
        key = f"/p2pchat/peer/{peer_id}"
        return await self._get_profile(key)

    async def _get_profile(self, key: str) -> DHTProfile | None:
        try:
            with trio.move_on_after(10):
                raw = await self.dht.get_value(key)
                if not raw:
                    return None
                data = json.loads(raw.decode("utf-8"))
                return DHTProfile(
                    nick=str(data["nick"]),
                    peer_id=str(data["peer_id"]),
                    ts=int(data["ts"]),
                )
        except Exception as exc:
            logger.debug("DHT get_value(%s) failed: %s", key, exc)
        return None

    async def find_peer(self, peer_id: ID) -> PeerInfo | None:
        try:
            with trio.move_on_after(12):
                return await self.dht.find_peer(peer_id)
        except Exception as exc:
            logger.debug("DHT find_peer(%s) failed: %s", peer_id, exc)
            return None

    async def discover_peer_infos(self) -> list[PeerInfo]:
        """Discover peers and their addresses via DHT providers, routing table, and connections."""
        found: dict[str, PeerInfo] = {}
        local_id = self.host.get_id()

        def _merge(pid: ID, addrs: list[multiaddr.Multiaddr]) -> None:
            if pid == local_id:
                return
            key = pid.to_string()
            if not addrs:
                try:
                    addrs = list(self.host.get_peerstore().addrs(pid))
                except Exception:
                    addrs = []
            existing = found.get(key)
            if existing is None:
                found[key] = PeerInfo(pid, list(addrs))
            elif addrs:
                merged = list(dict.fromkeys([*existing.addrs, *addrs]))
                found[key] = PeerInfo(pid, merged)

        async def _refresh() -> None:
            if self.dht.routing_table.get_peer_ids() or self.host.get_connected_peers():
                try:
                    with trio.move_on_after(6):
                        await self.dht.refresh_routing_table()
                except Exception as exc:
                    logger.debug("DHT refresh_routing_table failed: %s", exc)

        async def _find_providers() -> None:
            try:
                with trio.move_on_after(12):
                    providers = await self.dht.find_providers(CHAT_DISCOVERY_KEY, count=20)
                    for pinfo in providers:
                        _merge(pinfo.peer_id, list(pinfo.addrs))
            except Exception as exc:
                logger.debug("DHT find_providers failed: %s", exc)

        async with trio.open_nursery() as nursery:
            nursery.start_soon(_refresh)
            nursery.start_soon(_find_providers)

        for pid in self.dht.routing_table.get_peer_ids():
            _merge(pid, [])

        for pid in self.host.get_connected_peers():
            _merge(pid, [])

        return list(found.values())

    async def discover_peer_ids(self) -> list[ID]:
        return [pinfo.peer_id for pinfo in await self.discover_peer_infos()]