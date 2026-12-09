from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import multiaddr
import trio
from libp2p import new_host
from libp2p.abc import IHost, INetConn, INetworkService, INotifee
from libp2p.crypto.keystore import FileSystemKeyStore
from libp2p.network.stream.net_stream import INetStream
from libp2p.peer.id import ID
from libp2p.peer.peerinfo import PeerInfo, info_from_p2p_addr
from libp2p.tools.anyio_service import background_trio_service
from libp2p.utils.address_validation import (
    find_free_port,
    get_available_interfaces,
    get_optimal_binding_address,
)
from multiaddr import Multiaddr

from p2p_chat.discovery import DHTDiscovery
from p2p_chat.protocol import (
    DM_PROTOCOL_ID,
    PROFILE_PROTOCOL_ID,
    read_frame,
    write_frame,
)
from p2p_chat.storage import ChatMessage, ChatStorage, PeerRecord, utc_now_iso

logger = logging.getLogger(__name__)


class ChatNotifee(INotifee):
    """Notifies the node whenever a libp2p connection is established or closed."""

    def __init__(self, on_peer_connected: Callable[[str], None]) -> None:
        self._on_peer_connected = on_peer_connected

    async def connected(self, network: INetworkService, conn: INetConn) -> None:
        try:
            peer_id_str = conn.muxed_conn.peer_id.to_string()
            self._on_peer_connected(peer_id_str)
        except Exception as exc:
            logger.debug("Notifee connected callback error: %s", exc)

    async def disconnected(self, network: INetworkService, conn: INetConn) -> None:
        return None

    async def opened_stream(self, network: INetworkService, stream: INetStream) -> None:
        return None

    async def closed_stream(self, network: INetworkService, stream: INetStream) -> None:
        return None

    async def listen(self, network: INetworkService, maddr: Multiaddr) -> None:
        return None

    async def listen_close(self, network: INetworkService, maddr: Multiaddr) -> None:
        return None


class ChatNode:
    """Core P2P node handling host lifecycle, DHT discovery, 1-on-1 DMs, and offline queuing."""

    def __init__(
        self,
        profile_name: str,
        nickname: str | None,
        port: int,
        bootstrap_addrs: list[str],
        data_dir: Path,
        on_event: Callable[[str], Awaitable[None]],
    ) -> None:
        self.profile_name = profile_name
        self.port = port if port > 0 else find_free_port()
        self.bootstrap_addrs = bootstrap_addrs
        self.data_dir = data_dir
        self.on_event = on_event

        self.storage = ChatStorage(self.data_dir / "chat.db")
        saved_nick = self.storage.get_meta("nickname")
        self.nickname = (nickname or saved_nick or profile_name).strip()
        self.storage.set_meta("nickname", self.nickname)

        keystore = FileSystemKeyStore(self.data_dir / "keystore")
        self.host: IHost = new_host(keystore=keystore, identity_name=profile_name)
        self.peer_id_str = self.host.get_id().to_string()
        self.storage.set_meta("peer_id", self.peer_id_str)

        self.discovery = DHTDiscovery(
            self.host, persist_dir=str(self.data_dir / "dht")
        )
        self._flush_send, self._flush_recv = trio.open_memory_channel[str](64)
        self._flush_locks: dict[str, trio.Lock] = {}

    def _get_peer_lock(self, peer_id_str: str) -> trio.Lock:
        lock = self._flush_locks.get(peer_id_str)
        if lock is None:
            lock = trio.Lock()
            self._flush_locks[peer_id_str] = lock
        return lock

    def _schedule_peer_sync(self, peer_id_str: str) -> None:
        try:
            self._flush_send.send_nowait(peer_id_str)
        except trio.WouldBlock:
            pass

    def get_shareable_addrs(self) -> list[str]:
        addrs: list[str] = []
        for addr in self.host.get_addrs():
            s = str(addr)
            if "/p2p/" not in s:
                s = f"{s}/p2p/{self.peer_id_str}"
            addrs.append(s)
        if not addrs:
            opt = get_optimal_binding_address(self.port)
            addrs.append(f"{opt}/p2p/{self.peer_id_str}")
        return addrs

    def get_primary_multiaddr(self) -> str:
        opt = get_optimal_binding_address(self.port)
        return f"{opt}/p2p/{self.peer_id_str}"

    async def set_nickname(self, new_nick: str) -> None:
        cleaned = new_nick.strip()
        if not cleaned or len(cleaned) > 64 or " " in cleaned:
            raise ValueError("Nickname must be 1-64 chars with no spaces")
        self.nickname = cleaned
        self.storage.set_meta("nickname", cleaned)
        await self.discovery.publish_profile(cleaned)
        for pid in self.host.get_connected_peers():
            await self._exchange_profile(pid)

    # --- Stream Handlers ---

    async def _handle_dm_stream(self, stream: INetStream) -> None:
        remote_peer_id = stream.muxed_conn.peer_id.to_string()
        try:
            frame = await read_frame(stream)
            if frame.get("type") != "dm":
                return

            msg_id = str(frame.get("msg_id") or "")
            sender_nick = str(frame.get("sender_nick") or remote_peer_id[:12]).strip()
            body = str(frame.get("body") or "")
            created_at = str(frame.get("created_at") or utc_now_iso())

            # Authenticate sender against the transport-verified libp2p Peer ID
            if not msg_id or not body:
                return

            maddr_str = self._best_peerstore_multiaddr(stream.muxed_conn.peer_id)
            self.storage.upsert_peer(
                remote_peer_id,
                nickname=sender_nick,
                last_multiaddr=maddr_str,
                seen=True,
            )

            is_new = self.storage.save_incoming_message(
                msg_id=msg_id,
                sender_id=remote_peer_id,
                sender_nick=sender_nick,
                body=body,
                created_at=created_at,
            )

            await write_frame(
                stream,
                {"type": "ack", "msg_id": msg_id, "nick": self.nickname},
            )

            if is_new:
                await self.on_event(
                    f"[{created_at}] {sender_nick} ({remote_peer_id[:10]}...): {body}"
                )

            self._schedule_peer_sync(remote_peer_id)
        except Exception as exc:
            logger.debug("Error handling DM from %s: %s", remote_peer_id, exc)
        finally:
            try:
                await stream.close()
            except Exception:
                pass

    async def _handle_profile_stream(self, stream: INetStream) -> None:
        remote_peer_id = stream.muxed_conn.peer_id.to_string()
        try:
            frame = await read_frame(stream)
            if frame.get("type") != "profile":
                return
            remote_nick = str(frame.get("nick") or "").strip() or None
            maddr_str = self._best_peerstore_multiaddr(stream.muxed_conn.peer_id)
            self.storage.upsert_peer(
                remote_peer_id,
                nickname=remote_nick,
                last_multiaddr=maddr_str,
                seen=True,
            )
            await write_frame(
                stream,
                {
                    "type": "profile_ack",
                    "peer_id": self.peer_id_str,
                    "nick": self.nickname,
                },
            )
            self._schedule_peer_sync(remote_peer_id)
        except Exception as exc:
            logger.debug("Error handling profile from %s: %s", remote_peer_id, exc)
        finally:
            try:
                await stream.close()
            except Exception:
                pass

    async def _exchange_profile(self, peer_id: ID) -> str | None:
        peer_id_str = peer_id.to_string()
        if peer_id_str == self.peer_id_str:
            return self.nickname
        stream: INetStream | None = None
        try:
            with trio.move_on_after(6):
                stream = await self.host.new_stream(peer_id, [PROFILE_PROTOCOL_ID])
                await write_frame(
                    stream,
                    {
                        "type": "profile",
                        "peer_id": self.peer_id_str,
                        "nick": self.nickname,
                    },
                )
                resp = await read_frame(stream)
                remote_nick = str(resp.get("nick") or "").strip() or None
                maddr_str = self._best_peerstore_multiaddr(peer_id)
                self.storage.upsert_peer(
                    peer_id_str,
                    nickname=remote_nick,
                    last_multiaddr=maddr_str,
                    seen=True,
                )
                return remote_nick
        except Exception as exc:
            logger.debug("Profile exchange with %s failed: %s", peer_id_str, exc)
        finally:
            if stream is not None:
                try:
                    await stream.close()
                except Exception:
                    pass
        return None

    def _best_peerstore_multiaddr(self, peer_id: ID) -> str | None:
        try:
            addrs = self.host.get_peerstore().addrs(peer_id)
            if addrs:
                s = str(addrs[0])
                if "/p2p/" not in s:
                    s = f"{s}/p2p/{peer_id.to_string()}"
                return s
        except Exception:
            pass
        return None

    # --- Peer Resolution & Connection ---

    async def connect_multiaddr(self, raw_maddr: str) -> PeerRecord:
        maddr = multiaddr.Multiaddr(raw_maddr)
        info = info_from_p2p_addr(maddr)
        if info.peer_id.to_string() == self.peer_id_str:
            raise ValueError("Cannot connect to self")

        with trio.move_on_after(10) as scope:
            await self.host.connect(info)
        if scope.cancelled_caught or info.peer_id not in self.host.get_connected_peers():
            raise ConnectionError(f"Timed out connecting to {raw_maddr}")

        await self.discovery.dht.add_peer(info.peer_id, skip_server_mode_check=True)
        await self.discovery.publish_profile(self.nickname)

        nick = await self._exchange_profile(info.peer_id)
        if nick is None:
            prof = await self.discovery.lookup_peer_profile(info.peer_id.to_string())
            nick = prof.nick if prof else None

        self.storage.upsert_peer(
            info.peer_id.to_string(),
            nickname=nick,
            last_multiaddr=raw_maddr,
            seen=True,
        )
        await self.flush_outbox_for_peer(info.peer_id.to_string(), force=True)
        record = self.storage.get_peer(info.peer_id.to_string())
        assert record is not None
        return record

    async def lookup_by_nickname(self, nickname: str) -> PeerRecord | None:
        prof = await self.discovery.lookup_nickname(nickname)
        if prof is None:
            return None
        peer_id = ID.from_string(prof.peer_id)
        is_connected = peer_id in self.host.get_connected_peers()
        maddr_str = self._best_peerstore_multiaddr(peer_id)
        if maddr_str is None:
            pinfo = await self.discovery.find_peer(peer_id)
            if pinfo and pinfo.addrs:
                addr0 = str(pinfo.addrs[0])
                maddr_str = addr0 if "/p2p/" in addr0 else f"{addr0}/p2p/{prof.peer_id}"
        self.storage.upsert_peer(
            prof.peer_id,
            nickname=prof.nick,
            last_multiaddr=maddr_str,
            seen=is_connected,
        )
        return self.storage.get_peer(prof.peer_id)

    async def resolve_target(self, target: str) -> PeerRecord:
        """Resolve a nickname, Peer ID, or Peer ID prefix to a PeerRecord."""
        target = target.strip()
        if not target:
            raise ValueError("Target peer cannot be empty")

        # 1. Exact Peer ID (only real multihash Peer IDs, not short base58 nicknames)
        pid = _parse_peer_id(target)
        if pid is not None:
            pid_str = pid.to_string()
            existing = self.storage.get_peer(pid_str)
            if existing:
                return existing
            prof = await self.discovery.lookup_peer_profile(pid_str)
            self.storage.upsert_peer(pid_str, nickname=prof.nick if prof else None)
            rec = self.storage.get_peer(pid_str)
            assert rec is not None
            return rec

        # 2. Local nickname directory
        matches = self.storage.find_peers_by_nickname(target)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ids = ", ".join(m.peer_id for m in matches)
            raise ValueError(
                f"Multiple peers use nickname '{target}'. Specify Peer ID instead: {ids}"
            )

        # 3. Kademlia DHT nickname lookup
        dht_match = await self.lookup_by_nickname(target)
        if dht_match is not None:
            return dht_match

        # 4. Unique Peer ID prefix (convenience for CLI)
        if len(target) >= 6:
            prefix_matches = self.storage.find_peers_by_prefix(target)
            if len(prefix_matches) == 1:
                return prefix_matches[0]
            if len(prefix_matches) > 1:
                raise ValueError(f"Ambiguous peer prefix '{target}'")

        raise ValueError(
            f"Unknown peer '{target}'. Run /discover, /lookup {target}, or /connect <multiaddr>."
        )
    async def _ensure_connected(self, peer_id_str: str) -> ID:
        peer_id = ID.from_string(peer_id_str)
        if peer_id in self.host.get_connected_peers():
            return peer_id

        # Try peerstore first, then Kademlia DHT FIND_PEER, then cached SQLite multiaddr
        pinfo: PeerInfo | None = None
        try:
            addrs = self.host.get_peerstore().addrs(peer_id)
            if addrs:
                pinfo = PeerInfo(peer_id, addrs)
        except Exception:
            pass

        if pinfo is None:
            pinfo = await self.discovery.find_peer(peer_id)

        if pinfo is None:
            rec = self.storage.get_peer(peer_id_str)
            if rec and rec.last_multiaddr:
                try:
                    pinfo = info_from_p2p_addr(multiaddr.Multiaddr(rec.last_multiaddr))
                except Exception:
                    pinfo = None

        if pinfo is None or not pinfo.addrs:
            raise ConnectionError(f"Peer {peer_id_str} is offline or unreachable in DHT")

        with trio.move_on_after(8) as scope:
            await self.host.connect(pinfo)
        if scope.cancelled_caught or peer_id not in self.host.get_connected_peers():
            raise ConnectionError(f"Timed out dialing peer {peer_id_str}")

        await self.discovery.dht.add_peer(peer_id, skip_server_mode_check=True)
        return peer_id

    # --- Private Messaging & Offline Queue Delivery ---

    async def send_private_message(self, target: str, body: str) -> ChatMessage:
        """Persist a 1-on-1 message, attempt immediate delivery, or keep queued offline."""
        rec = await self.resolve_target(target)
        if rec.peer_id == self.peer_id_str:
            raise ValueError("Cannot send a message to yourself")

        msg = self.storage.queue_outgoing_message(
            recipient_id=rec.peer_id,
            sender_id=self.peer_id_str,
            sender_nick=self.nickname,
            body=body,
        )
        delivered = await self._deliver_single(rec.peer_id, msg.msg_id, msg.body, msg.created_at)
        if delivered:
            msg.status = "delivered"
        return msg

    async def _deliver_single(
        self, recipient_id: str, msg_id: str, body: str, created_at: str
    ) -> bool:
        async with self._get_peer_lock(recipient_id):
            stream: INetStream | None = None
            try:
                peer_id = await self._ensure_connected(recipient_id)
                with trio.move_on_after(10) as scope:
                    stream = await self.host.new_stream(peer_id, [DM_PROTOCOL_ID])
                    await write_frame(
                        stream,
                        {
                            "type": "dm",
                            "msg_id": msg_id,
                            "sender_id": self.peer_id_str,
                            "sender_nick": self.nickname,
                            "body": body,
                            "created_at": created_at,
                        },
                    )
                    ack = await read_frame(stream)
                    if ack.get("type") != "ack" or ack.get("msg_id") != msg_id:
                        raise RuntimeError(f"Unexpected ACK frame: {ack}")

                    ack_nick = str(ack.get("nick") or "").strip() or None
                    maddr_str = self._best_peerstore_multiaddr(peer_id)
                    self.storage.upsert_peer(
                        recipient_id,
                        nickname=ack_nick,
                        last_multiaddr=maddr_str,
                        seen=True,
                    )
                    self.storage.mark_delivered(msg_id)
                    return True
                if scope.cancelled_caught:
                    raise TimeoutError("DM delivery timed out")
            except Exception as exc:
                self.storage.record_retry_failure(msg_id, str(exc))
                return False
            finally:
                if stream is not None:
                    try:
                        await stream.close()
                    except Exception:
                        pass
        return False

    async def flush_outbox_for_peer(self, peer_id: str, force: bool = False) -> int:
        due = self.storage.get_due_outbox(peer_id=peer_id, force=force)
        delivered_count = 0
        for item in due:
            ok = await self._deliver_single(
                item.recipient_id, item.msg_id, item.body, item.created_at
            )
            if ok:
                delivered_count += 1
            else:
                break
        if delivered_count > 0:
            rec = self.storage.get_peer(peer_id)
            label = rec.nickname if rec and rec.nickname else peer_id[:12]
            await self.on_event(
                f"* Delivered {delivered_count} queued offline message(s) to {label}."
            )
        return delivered_count

    async def flush_all_outbox(self, force: bool = False) -> int:
        due = self.storage.get_due_outbox(force=force)
        peers_in_order = list(dict.fromkeys(item.recipient_id for item in due))
        total = 0
        for pid in peers_in_order:
            total += await self.flush_outbox_for_peer(pid, force=force)
        return total

    # --- Discovery ---
    async def discover_peers(self) -> list[PeerRecord]:
        await self.discovery.publish_profile(self.nickname)
        peer_infos = await self.discovery.discover_peer_infos()
        connected = set(self.host.get_connected_peers())
        sem = trio.Semaphore(8)

        async def _sync_discovered_peer(pinfo: PeerInfo) -> None:
            async with sem:
                pid = pinfo.peer_id
                pid_str = pid.to_string()
                existing = self.storage.get_peer(pid_str)
                nick: str | None = existing.nickname if existing else None

                if pid in connected:
                    nick = await self._exchange_profile(pid) or nick
                else:
                    prof = await self.discovery.lookup_peer_profile(pid_str)
                    if prof is not None:
                        nick = prof.nick

                    if not pinfo.addrs:
                        found_pinfo = await self.discovery.find_peer(pid)
                        if found_pinfo and found_pinfo.addrs:
                            pinfo = found_pinfo

                    if pinfo.addrs:
                        try:
                            with trio.move_on_after(4):
                                await self.host.connect(pinfo)
                            if pid in self.host.get_connected_peers():
                                connected.add(pid)
                                await self.discovery.dht.add_peer(
                                    pid, skip_server_mode_check=True
                                )
                                nick = await self._exchange_profile(pid) or nick
                                await self.flush_outbox_for_peer(pid_str, force=True)
                        except Exception as exc:
                            logger.debug("Failed dialing discovered peer %s: %s", pid_str, exc)

                maddr_str = self._best_peerstore_multiaddr(pid)
                if maddr_str is None and pinfo.addrs:
                    addr0 = str(pinfo.addrs[0])
                    maddr_str = addr0 if "/p2p/" in addr0 else f"{addr0}/p2p/{pid_str}"

                self.storage.upsert_peer(
                    pid_str,
                    nickname=nick,
                    last_multiaddr=maddr_str,
                    seen=(pid in connected),
                )

        async with trio.open_nursery() as nursery:
            for pinfo in peer_infos:
                nursery.start_soon(_sync_discovered_peer, pinfo)

        return self.storage.list_peers()
    # --- Background Tasks ---

    async def _sync_worker(self) -> None:
        async for peer_id_str in self._flush_recv:
            try:
                pid = ID.from_string(peer_id_str)
                await self.discovery.dht.add_peer(pid, skip_server_mode_check=True)
                await self._exchange_profile(pid)
                await self.flush_outbox_for_peer(peer_id_str, force=True)
            except Exception as exc:
                logger.debug("Sync worker failed for %s: %s", peer_id_str, exc)

    async def _outbox_retry_loop(self) -> None:
        while True:
            await trio.sleep(5.0)
            try:
                await self.flush_all_outbox(force=False)
            except Exception as exc:
                logger.debug("Outbox retry loop error: %s", exc)

    async def _discovery_loop(self) -> None:
        await self.discovery.publish_profile(self.nickname)
        while True:
            await trio.sleep(30.0)
            try:
                await self.discover_peers()
            except Exception as exc:
                logger.debug("Periodic discovery loop error: %s", exc)

    async def run(self, cli_task: Callable[[ChatNode, trio.Nursery], Awaitable[None]]) -> None:
        listen_addrs = get_available_interfaces(self.port)

        self.host.set_stream_handler(DM_PROTOCOL_ID, self._handle_dm_stream)
        self.host.set_stream_handler(PROFILE_PROTOCOL_ID, self._handle_profile_stream)
        self.host.get_network().register_notifee(
            ChatNotifee(self._schedule_peer_sync)
        )

        async with (
            self.host.run(listen_addrs=listen_addrs),
            background_trio_service(self.discovery.dht),
            trio.open_nursery() as nursery,
        ):
            nursery.start_soon(self.host.get_peerstore().start_cleanup_task, 60)

            if self.bootstrap_addrs:
                await self.discovery.bootstrap(self.bootstrap_addrs)
                await self.discover_peers()
            else:
                await self.discovery.publish_profile(self.nickname)

            nursery.start_soon(self._sync_worker)
            nursery.start_soon(self._outbox_retry_loop)
            nursery.start_soon(self._discovery_loop)

            await cli_task(self, nursery)
            nursery.cancel_scope.cancel()

        self.storage.close()

def _parse_peer_id(target: str) -> ID | None:
    """Parse `target` as a libp2p Peer ID only if it has valid multihash length."""
    if len(target) < 44:
        return None
    try:
        pid = ID.from_string(target)
        if pid.to_string() != target:
            return None
        if hasattr(pid, "to_bytes") and len(pid.to_bytes()) < 32:
            return None
        return pid
    except Exception:
        return None