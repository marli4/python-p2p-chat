"""UI-agnostic chat engine (SPEC F9 / PLAN T7).

``ChatEngine`` owns a trio event loop on a background worker thread. Front
ends (the prompt_toolkit CLI, a Tkinter GUI, tests) never touch trio: they
submit commands and consume events, both through thread-safe channels::

    engine = ChatEngine(Config(data_dir=...)).start()
    sub = engine.subscribe()
    engine.connect("/ip4/127.0.0.1/tcp/4001/p2p/16Uiu2HA...").result(15)
    engine.send_dm(engine.peer_id, "hello")
    event = sub.get(timeout=5)          # -> MessageEvent(...)
    engine.stop()

Threading contract
------------------
* Commands may be called from **any** thread. Each command method returns a
  ``concurrent.futures.Future`` resolved on the engine thread (value or the
  exception raised while executing it). Call ``.result()`` to wait; ignore the
  future to fire and forget.
* Events are published to every subscriber's private ``queue.Queue``; consume
  them from any thread with ``Subscription.get()`` / ``poll()``.
* ``start()`` / ``stop()`` block until the worker thread is up / joined unless
  ``wait=False`` is given.
* Only ``start()``, ``stop()``, command methods, ``subscribe()`` and the
  read-only properties are public API.

No UI toolkit is imported in this module (enforced by ``test_engine.py``).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from typing import Any, Literal

import libp2p
import trio
from libp2p.peer.peerinfo import info_from_p2p_addr
from multiaddr import Multiaddr

from safechat.chat.dm import DMService
from safechat.chat.group import MAX_NICKNAME_LEN, GroupMessage, GroupService
from safechat.chat.history import HistoryEntry, HistoryStore
from safechat.chat.nick import NickService
from safechat.config import Config
from safechat.discovery import DiscoveredPeer, DiscoveryService
from safechat.identity import (
    Identity,
    load_or_create_identity,
    set_nickname as persist_nickname,
)
from safechat.node import create_host, peer_multiaddr, run_host

log = logging.getLogger(__name__)

MessageDirection = Literal["in", "out"]


# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class MessageEvent:
    """One chat message, incoming or outgoing."""

    #: Remote peer id for DMs (topic name for group messages in T8).
    peer_id: str
    #: Sender's nickname (the remote peer for "in", ourselves for "out").
    nickname: str
    text: str
    direction: MessageDirection
    #: Group topic when the message came from/went to a group room.
    topic: str | None = None
    #: True when a group message could not be decrypted (wrong topic password);
    #: ``text`` is empty and the UI should render a placeholder.
    undecryptable: bool = False
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class PeerUpEvent:
    """A peer became reachable (connected, or a DM channel was established)."""

    peer_id: str
    nickname: str | None = None
    multiaddr: str | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class PeerDownEvent:
    """A peer is no longer connected / its DM channel was closed."""

    peer_id: str
    reason: str | None = None
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class TopicEvent:
    """A group topic was joined or left (used from T8 on)."""

    topic: str
    joined: bool
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class PeerDiscoveredEvent:
    """Discovery (mDNS/DHT/bootstrap) found a peer that may be reachable."""

    peer_id: str
    multiaddrs: tuple[str, ...] = ()
    #: "mdns", "bootstrap", or "dht".
    source: str = "dht"
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class DiscoveryStatusEvent:
    """Discovery subsystem status (ready / degraded / offline) for the UI."""

    kind: str
    message: str
    timestamp: float = field(default_factory=time.time)


@dataclass(frozen=True, kw_only=True)
class ErrorEvent:
    """A non-fatal error reported by the chat layer."""

    error: BaseException
    peer_id: str | None = None
    topic: str | None = None
    timestamp: float = field(default_factory=time.time)


EngineEvent = (
    MessageEvent
    | PeerUpEvent
    | PeerDownEvent
    | TopicEvent
    | PeerDiscoveredEvent
    | DiscoveryStatusEvent
    | ErrorEvent
)


@dataclass(frozen=True, kw_only=True)
class PeerInfo:
    """Snapshot row for the peer list (``/peers``)."""

    peer_id: str
    nickname: str | None = None
    multiaddr: str | None = None
    dm_open: bool = False
    #: True for public DHT bootstrap nodes (infrastructure connections the
    #: DHT opens automatically). These are not chat peers; the UI hides or
    #: collapses them so real peers are not buried.
    is_bootstrap: bool = False


def _peer_id(value: libp2p.ID | str) -> libp2p.ID:
    """Accept a peer id object or its base58 string."""
    if isinstance(value, libp2p.ID):
        return value
    return libp2p.ID.from_base58(str(value))


# --------------------------------------------------------------------------
# Event subscriptions
# --------------------------------------------------------------------------


class Subscription:
    """Per-subscriber event queue (thread-safe).

    Create with :meth:`ChatEngine.subscribe`. ``get()`` blocks until an event
    arrives (``queue.Empty`` on timeout); ``poll()`` never blocks.
    """

    def __init__(self, engine: "ChatEngine") -> None:
        self._engine = engine
        self._queue: queue.Queue[EngineEvent] = queue.Queue()
        self._closed = False

    # -- consumer side (any thread) ---------------------------------------

    def get(self, timeout: float | None = None) -> EngineEvent:
        """Return the next event, waiting up to ``timeout`` seconds."""
        if self._closed and self._queue.empty():
            raise RuntimeError("subscription is closed")
        return self._queue.get(timeout=timeout)

    def poll(self) -> EngineEvent | None:
        """Return the next event without blocking, or None."""
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return None

    def __iter__(self):
        while True:
            try:
                yield self.get()
            except RuntimeError:  # closed and drained
                return

    # -- lifecycle ---------------------------------------------------------

    def close(self) -> None:
        """Stop receiving events and detach from the engine."""
        if not self._closed:
            self._closed = True
            self._engine._unsubscribe(self)

    @property
    def closed(self) -> bool:
        return self._closed

    def __enter__(self) -> "Subscription":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- producer side (engine thread only) --------------------------------

    def _offer(self, event: EngineEvent) -> None:
        if not self._closed:
            self._queue.put(event)


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------


class ChatEngine:
    """Thread-safe facade over the safechat core.

    One instance = one node: identity, libp2p host, and DM service, all owned
    by the engine's worker thread.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        # Public, read-only state (written on the engine thread at startup).
        self._peer_id: str | None = None
        self._nickname: str | None = None
        self._multiaddrs: list[str] = []
        self._dial_multiaddr: str | None = None
        # Threading glue.
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._token: trio.lowlevel.TrioToken | None = None
        self._wake: trio.Event | None = None
        self._commands: deque[tuple[str, tuple[Any, ...], dict[str, Any], Future]] = (
            deque()
        )
        self._cmd_lock = threading.Lock()
        self._subscribers: set[Subscription] = set()
        self._sub_lock = threading.Lock()
        # Core objects (engine thread only).
        self._identity: Identity | None = None
        self._host: libp2p.IHost | None = None
        self._dm: DMService | None = None
        self._nick: NickService | None = None
        self._group: GroupService | None = None
        self._discovery: DiscoveryService | None = None
        self._history: HistoryStore | None = None
        self._peers: dict[str, PeerInfo] = {}
        self._explicit_peers: set[str] = set()

    # -- public properties ---------------------------------------------------

    @property
    def config(self) -> Config:
        return self._config

    @property
    def peer_id(self) -> str | None:
        """Base58 peer id of this node (None before start)."""
        return self._peer_id

    @property
    def nickname(self) -> str | None:
        return self._nickname

    @property
    def multiaddrs(self) -> list[str]:
        """Listen multiaddrs (without the /p2p suffix)."""
        return list(self._multiaddrs)

    @property
    def dial_multiaddr(self) -> str | None:
        """Dialable multiaddr for this node, including /p2p/<id>."""
        return self._dial_multiaddr

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def short_id(self) -> str:
        """Short display form of the peer id ('' before start)."""
        s = self._peer_id or ""
        return s if len(s) <= 16 else f"{s[:8]}…{s[-4:]}"

    # -- lifecycle -----------------------------------------------------------

    def start(self, *, wait: bool = True, timeout: float = 20.0) -> "ChatEngine":
        """Start the worker thread and bring the node up.

        Blocks until the host is listening unless ``wait=False``; raises the
        startup error (e.g. port in use) when it happens inside ``timeout``.
        """
        if self.is_running:
            raise RuntimeError("ChatEngine is already running")
        self._ready.clear()
        self._startup_error = None
        self._token = None
        self._wake = None
        self._peers.clear()
        self._explicit_peers.clear()
        self._thread = threading.Thread(
            target=self._thread_main, name="safechat-engine", daemon=True
        )
        self._thread.start()
        if wait:
            if not self._ready.wait(timeout):
                raise TimeoutError(f"engine did not start within {timeout}s")
            if self._startup_error is not None:
                exc = self._startup_error
                self._startup_error = None
                raise exc
        return self

    def stop(self, *, wait: bool = True, timeout: float = 15.0) -> None:
        """Shut the node down (QUIT all DMs, close the host) and join."""
        thread = self._thread
        if thread is None or not thread.is_alive():
            self._thread = None
            return
        try:
            self._enqueue("_stop")
        except RuntimeError:
            pass  # loop already finishing: just join below
        if wait:
            thread.join(timeout)
            if thread.is_alive():
                raise TimeoutError(f"engine did not stop within {timeout}s")
        self._thread = None

    def __enter__(self) -> "ChatEngine":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    # -- event subscriptions ---------------------------------------------------

    def subscribe(self) -> Subscription:
        """Create a new event subscription (safe from any thread)."""
        sub = Subscription(self)
        with self._sub_lock:
            self._subscribers.add(sub)
        return sub

    def _unsubscribe(self, sub: Subscription) -> None:
        with self._sub_lock:
            self._subscribers.discard(sub)

    def _publish(self, event: EngineEvent) -> None:
        with self._sub_lock:
            subscribers = list(self._subscribers)
        for sub in subscribers:
            sub._offer(event)

    # -- commands (public, thread-safe) ---------------------------------------

    def connect(self, multiaddr: str) -> Future:
        """Dial a peer by multiaddr (``/ip4/.../tcp/.../p2p/<id>``)."""
        return self._enqueue("connect", multiaddr)

    def disconnect(self, peer_id: libp2p.ID | str) -> Future:
        """Close the DM channel (if any) and drop the connection to a peer."""
        return self._enqueue("disconnect", peer_id)

    def open_dm(self, peer_id: libp2p.ID | str) -> Future:
        """Ensure an encrypted DM channel exists; resolves to the nickname."""
        return self._enqueue("open_dm", peer_id)

    def send_dm(self, peer_id: libp2p.ID | str, text: str) -> Future:
        """Encrypt and send one DM (opens the channel if needed)."""
        return self._enqueue("send_dm", peer_id, text)

    def join(self, topic: str, password: str) -> Future:
        """Join a group topic; resolves when the gossipsub subscription is live."""
        return self._enqueue("join", topic, password)

    def leave(self, topic: str) -> Future:
        """Leave a group topic; resolves to True if we were joined."""
        return self._enqueue("leave", topic)

    def send_group(self, topic: str, text: str) -> Future:
        """Encrypt `text` with the topic key and publish it to the group."""
        return self._enqueue("send_group", topic, text)

    def list_topics(self) -> Future:
        """Resolve to the sorted list of joined group topics."""
        return self._enqueue("list_topics")

    def discover(self, timeout: float = 10.0) -> Future:
        """Run a discovery lookup; resolves to ``list[DiscoveredPeer]``."""
        return self._enqueue("discover", timeout)

    def history(
        self, conversation: str, kind: str = "dm", limit: int = 50
    ) -> Future:
        """Read the last ``limit`` stored messages of one conversation.

        ``kind`` is "dm" (``conversation`` = peer id) or "group"
        (``conversation`` = topic); resolves to ``list[HistoryEntry]``.
        """
        return self._enqueue("history", conversation, kind, limit)

    def history_peers(self) -> Future:
        """Return peer IDs with stored DM history, whether online or offline."""
        return self._enqueue("history_peers")

    def history_peer_nicknames(self) -> Future:
        """Return saved peer nicknames learned from earlier connections."""
        return self._enqueue("history_peer_nicknames")

    def list_peers(self) -> Future:
        """Resolve to a snapshot ``list[PeerInfo]`` for the peer list."""
        return self._enqueue("list_peers")

    def set_nickname(self, nickname: str) -> Future:
        """Change the persisted nickname (affects new handshakes)."""
        return self._enqueue("set_nickname", nickname)

    # -- command plumbing ------------------------------------------------------

    def _enqueue(self, op: str, *args: Any) -> Future:
        fut: Future = Future()
        token = self._token
        if token is None or not self.is_running:
            raise RuntimeError("ChatEngine is not running (call start() first)")
        with self._cmd_lock:
            self._commands.append((op, args, {}, fut))
        try:
            token.run_sync_soon(self._wake_loop)
        except trio.RunFinishedError:
            if not fut.done():
                fut.set_exception(RuntimeError("ChatEngine stopped"))
        return fut

    def _wake_loop(self) -> None:
        """Wake the engine's command loop (runs inside the trio loop)."""
        wake = self._wake
        if wake is not None:
            wake.set()

    def _next_command(
        self,
    ) -> tuple[str, tuple[Any, ...], dict[str, Any], Future] | None:
        with self._cmd_lock:
            if not self._commands:
                return None
            return self._commands.popleft()

    # -- worker thread -----------------------------------------------------------

    def _thread_main(self) -> None:
        try:
            trio.run(self._main)
        except BaseException as exc:  # noqa: BLE001 - reported, never swallowed
            if not self._ready.is_set():
                self._startup_error = exc
            else:
                log.exception("safechat engine loop crashed")
                self._publish(ErrorEvent(error=exc))
        finally:
            self._ready.set()
            self._token = None
            self._wake = None
            self._dm = None
            self._nick = None
            self._host = None

    async def _main(self) -> None:
        self._token = trio.lowlevel.current_trio_token()
        self._wake = None
        config = self._config
        identity = load_or_create_identity(config)
        host = create_host(identity, config)
        self._identity = identity
        self._nickname = identity.nickname
        self._peer_id = identity.peer_id_str

        async with AsyncExitStack() as stack:
            await stack.enter_async_context(run_host(host, config))
            dm = DMService(
                host,
                identity,
                on_message=self._on_dm_message,
                on_error=self._on_dm_error,
            )
            await stack.enter_async_context(dm)
            nick = NickService(host, identity, on_nick=self._on_nick)
            await stack.enter_async_context(nick)
            group = GroupService(
                host,
                identity,
                on_message=self._on_group_message,
                on_error=self._on_group_error,
            )
            await stack.enter_async_context(group)
            self._host = host
            self._dm = dm
            self._nick = nick
            self._group = group
            if config.enable_discovery:
                discovery = DiscoveryService(
                    host,
                    config,
                    on_peer=self._on_peer_discovered,
                    on_status=self._on_discovery_status,
                )
                await stack.enter_async_context(discovery)
                self._discovery = discovery
            self._history = HistoryStore(identity, config)
            # get_addrs() may already carry a /p2p/<id> suffix; the public
            # `multiaddrs` property documents bare listen addrs, so strip it.
            self._multiaddrs = [
                str(addr).split("/p2p/")[0] for addr in host.get_addrs()
            ]
            self._dial_multiaddr = str(peer_multiaddr(host))
            self._ready.set()
            try:
                await self._command_loop()
            finally:
                self._dm = None
                self._nick = None
                self._group = None
                self._discovery = None
                self._history = None
                self._host = None

    async def _command_loop(self) -> None:
        while True:
            # Create the wake event *before* looking for work so a command
            # enqueued from another thread in between is never lost.
            wake = self._wake = trio.Event()
            item = self._next_command()
            if item is None:
                await wake.wait()
                continue
            op, args, kwargs, fut = item
            if op == "_stop":
                if not fut.done():
                    fut.set_result(None)
                return
            try:
                result = await self._dispatch(op, *args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - delivered via the future
                log.debug("command %s failed", op, exc_info=True)
                self._publish(ErrorEvent(error=exc))
                if not fut.done():
                    fut.set_exception(exc)
            else:
                if not fut.done():
                    fut.set_result(result)

    async def _dispatch(self, op: str, *args: Any, **kwargs: Any) -> Any:
        if op == "connect":
            return await self._cmd_connect(args[0])
        if op == "disconnect":
            return await self._cmd_disconnect(args[0])
        if op == "open_dm":
            return await self._cmd_open_dm(args[0])
        if op == "send_dm":
            return await self._cmd_send_dm(args[0], args[1])
        if op == "join":
            return await self._cmd_join(args[0], args[1])
        if op == "leave":
            return await self._cmd_leave(args[0])
        if op == "send_group":
            return await self._cmd_send_group(args[0], args[1])
        if op == "list_topics":
            return await self._cmd_list_topics()
        if op == "discover":
            return await self._cmd_discover(args[0])
        if op == "history":
            return await self._cmd_history(args[0], args[1], args[2])
        if op == "history_peers":
            return await self._cmd_history_peers()
        if op == "history_peer_nicknames":
            return await self._cmd_history_peer_nicknames()
        if op == "list_peers":
            return await self._cmd_list_peers()
        if op == "set_nickname":
            return await self._cmd_set_nickname(args[0])
        raise ValueError(f"unknown command: {op!r}")

    # -- command implementations (engine thread) --------------------------------

    async def _cmd_connect(self, multiaddr: str) -> None:
        host = self._require_host()
        peer_info = info_from_p2p_addr(Multiaddr(multiaddr))
        await host.connect(peer_info)
        pid = peer_info.peer_id.to_string()
        self._explicit_peers.add(pid)
        self._remember_peer(pid, multiaddr=str(multiaddr))
        await self._require_nick().announce(peer_info.peer_id)

    async def _cmd_disconnect(self, peer_id: libp2p.ID | str) -> None:
        host = self._require_host()
        dm = self._require_dm()
        pid = _peer_id(peer_id)
        await dm.close_dm(pid)
        try:
            await host.disconnect(pid)
        except Exception:  # already gone, or never a direct connection
            log.debug("host.disconnect(%s) failed", pid, exc_info=True)
        self._peers.pop(pid.to_string(), None)
        self._explicit_peers.discard(pid.to_string())
        self._publish(PeerDownEvent(peer_id=pid.to_string(), reason="disconnect"))

    async def _cmd_open_dm(self, peer_id: libp2p.ID | str) -> str:
        dm = self._require_dm()
        pid = _peer_id(peer_id)
        channel = await dm.open_dm(pid)
        self._explicit_peers.add(pid.to_string())
        self._remember_peer(pid.to_string(), nickname=channel.peer_nickname or None)
        return channel.peer_nickname

    async def _cmd_send_dm(self, peer_id: libp2p.ID | str, text: str) -> None:
        dm = self._require_dm()
        pid = _peer_id(peer_id)
        channel = await dm.open_dm(pid)
        await channel.send_text(text)
        pid_str = pid.to_string()
        self._explicit_peers.add(pid_str)
        self._remember_peer(pid_str, nickname=channel.peer_nickname or None)
        self._publish(
            MessageEvent(
                peer_id=pid_str,
                nickname=self._nickname or "",
                text=text,
                direction="out",
            )
        )
        await self._append_history(
            "dm",
            pid_str,
            "out",
            text,
            peer_id=pid_str,
            nickname=channel.peer_nickname or None,
        )

    async def _cmd_join(self, topic: str, password: str) -> str:
        group = self._require_group()
        await group.join(topic, password)
        self._publish(TopicEvent(topic=topic, joined=True))
        return topic

    async def _cmd_leave(self, topic: str) -> bool:
        group = self._require_group()
        left = await group.leave(topic)
        if left:
            self._publish(TopicEvent(topic=topic, joined=False))
        return left

    async def _cmd_send_group(self, topic: str, text: str) -> None:
        group = self._require_group()
        if not group.joined(topic):
            raise ValueError(f"not joined to topic {topic!r}")
        await group.publish(topic, text)
        self._publish(
            MessageEvent(
                peer_id=topic,
                nickname=self._nickname or "",
                text=text,
                direction="out",
                topic=topic,
            )
        )
        await self._append_history(
            "group",
            topic,
            "out",
            text,
            peer_id=self._peer_id,
            topic=topic,
            nickname=self._nickname,
        )

    async def _cmd_list_topics(self) -> list[str]:
        return self._require_group().topics

    async def _cmd_discover(self, timeout: float) -> list[DiscoveredPeer]:
        if self._discovery is None:
            raise RuntimeError(
                "discovery is disabled (start the engine with "
                "Config(enable_discovery=True))"
            )
        peers = await self._discovery.discover(timeout)
        return [peer for peer in peers if peer.peer_id != self._peer_id]

    async def _cmd_history(
        self, conversation: str, kind: str, limit: int
    ) -> list[HistoryEntry]:
        if kind not in ("dm", "group"):
            raise ValueError(f"invalid conversation kind: {kind!r}")
        store = self._require_history()
        return await trio.to_thread.run_sync(store.read, kind, conversation, limit)

    async def _cmd_history_peers(self) -> list[str]:
        store = self._require_history()
        return await trio.to_thread.run_sync(store.dm_peers)

    async def _cmd_history_peer_nicknames(self) -> dict[str, str]:
        store = self._require_history()
        return await trio.to_thread.run_sync(store.peer_nicknames)

    async def _cmd_list_peers(self) -> list[PeerInfo]:
        host = self._require_host()
        dm = self._require_dm()
        local_peer_id = self._peer_id
        connected = {
            peer.to_string()
            for peer in host.get_connected_peers()
            if peer.to_string() != local_peer_id
        }
        channels = {
            pid.to_string(): channel
            for pid, channel in dm.channels.items()
            if pid.to_string() != local_peer_id
        }
        # Peer ids of the configured DHT bootstrap nodes: the DHT dials them
        # automatically, so they show up as "connected" but are infrastructure,
        # not chat peers.
        bootstrap_ids = {
            addr.rsplit("/p2p/", 1)[1]
            for addr in self._config.bootstrap_nodes
            if "/p2p/" in addr
        }
        rows: list[PeerInfo] = []
        for pid in sorted(connected | channels.keys()):
            channel = channels.get(pid)
            known = self._peers.get(pid)
            nickname = None
            if channel is not None and channel.peer_nickname:
                nickname = channel.peer_nickname
            elif known is not None:
                nickname = known.nickname
            # Nicknames alone do not make an anonymous inbound/DHT peer a
            # chat peer. Only an explicit /connect or opened DM does; this
            # keeps infrastructure filtering stable after nickname exchange.
            is_infra = pid in bootstrap_ids or (
                pid not in self._explicit_peers and channel is None
            )
            rows.append(
                PeerInfo(
                    peer_id=pid,
                    nickname=nickname,
                    multiaddr=known.multiaddr if known is not None else None,
                    dm_open=channel is not None,
                    is_bootstrap=is_infra,
                )
            )
        # Chat peers first, infrastructure last.
        rows.sort(key=lambda r: (r.is_bootstrap, r.peer_id))
        return rows

    async def _cmd_set_nickname(self, nickname: str) -> None:
        name = nickname.strip()
        if not name:
            raise ValueError("nickname must not be empty")
        if len(name.encode("utf-8")) > MAX_NICKNAME_LEN:
            raise ValueError(
                f"nickname must be at most {MAX_NICKNAME_LEN} UTF-8 bytes"
            )
        identity = self._identity
        if identity is None:
            raise RuntimeError("engine has no identity")
        updated = persist_nickname(self._config, identity, name)
        self._identity = updated
        self._nickname = name
        self._require_dm().set_identity(updated)
        nick = self._require_nick()
        nick.set_identity(updated)
        self._require_group().set_identity(updated)
        await nick.broadcast()

    def _require_host(self) -> libp2p.IHost:
        if self._host is None:
            raise RuntimeError("engine host is not running")
        return self._host

    def _require_dm(self) -> DMService:
        if self._dm is None:
            raise RuntimeError("engine DM service is not running")
        return self._dm

    def _require_group(self) -> GroupService:
        if self._group is None:
            raise RuntimeError("engine group service is not running")
        return self._group

    def _require_nick(self) -> NickService:
        if self._nick is None:
            raise RuntimeError("engine nickname service is not running")
        return self._nick

    def _require_history(self) -> HistoryStore:
        if self._history is None:
            raise RuntimeError("engine history store is not running")
        return self._history

    async def _append_history(
        self,
        kind: str,
        conversation: str,
        direction: str,
        text: str,
        *,
        peer_id: str | None = None,
        topic: str | None = None,
        nickname: str | None = None,
        timestamp: float | None = None,
    ) -> None:
        """Best-effort encrypted persistence; never breaks message delivery."""
        store = self._history
        if store is None:
            return
        try:
            await trio.to_thread.run_sync(
                lambda: store.append(
                    kind,  # type: ignore[arg-type]
                    conversation,
                    direction,  # type: ignore[arg-type]
                    text,
                    peer_id=peer_id,
                    topic=topic,
                    nickname=nickname,
                    timestamp=timestamp,
                )
            )
        except Exception:  # noqa: BLE001 - history must not break chat
            log.warning("could not persist history for %s:%s", kind, conversation,
                        exc_info=True)

    # -- peer registry + DM callbacks (engine thread) -----------------------------

    def _remember_peer(
        self,
        peer_id: str,
        nickname: str | None = None,
        multiaddr: str | None = None,
    ) -> None:
        if nickname and self._history is not None:
            self._history.remember_peer(peer_id, nickname)
        known = self._peers.get(peer_id)
        if known is None:
            self._peers[peer_id] = PeerInfo(
                peer_id=peer_id, nickname=nickname, multiaddr=multiaddr
            )
            self._publish(
                PeerUpEvent(peer_id=peer_id, nickname=nickname, multiaddr=multiaddr)
            )
            return
        if (nickname and nickname != known.nickname) or (
            multiaddr and multiaddr != known.multiaddr
        ):
            updated = replace(
                known,
                nickname=nickname or known.nickname,
                multiaddr=multiaddr or known.multiaddr,
            )
            self._peers[peer_id] = updated
            self._publish(
                PeerUpEvent(
                    peer_id=peer_id,
                    nickname=updated.nickname,
                    multiaddr=updated.multiaddr,
                )
            )

    def _on_nick(self, peer_id: libp2p.ID, nickname: str) -> None:
        """Record a remote nickname learned from the best-effort nick protocol."""
        self._remember_peer(peer_id.to_string(), nickname=nickname)

    async def _on_dm_message(self, channel, text: str) -> None:
        peer_id = channel.peer_id.to_string()
        nickname = channel.peer_nickname or None
        self._remember_peer(peer_id, nickname=nickname)
        self._publish(
            MessageEvent(
                peer_id=peer_id,
                nickname=nickname or "",
                text=text,
                direction="in",
            )
        )
        await self._append_history(
            "dm",
            peer_id,
            "in",
            text,
            peer_id=peer_id,
            nickname=nickname,
        )

    async def _on_dm_error(self, peer_id: libp2p.ID, error: Exception) -> None:
        self._publish(ErrorEvent(error=error, peer_id=peer_id.to_string()))

    async def _on_group_message(self, message: GroupMessage) -> None:
        if message.undecryptable:
            self._publish(
                MessageEvent(
                    peer_id=message.sender_id,
                    nickname="",
                    text="",
                    direction="in",
                    topic=message.topic,
                    undecryptable=True,
                    timestamp=message.timestamp,
                )
            )
            return
        self._publish(
            MessageEvent(
                peer_id=message.sender_id,
                nickname=message.sender_nickname or "",
                text=message.text or "",
                direction="in",
                topic=message.topic,
                timestamp=message.timestamp,
            )
        )
        await self._append_history(
            "group",
            message.topic,
            "in",
            message.text or "",
            peer_id=message.sender_id,
            topic=message.topic,
            nickname=message.sender_nickname,
            timestamp=message.timestamp,
        )

    async def _on_group_error(self, topic: str, error: Exception) -> None:
        self._publish(ErrorEvent(error=error, topic=topic))

    # -- discovery callbacks (any thread) ---------------------------------------

    def _on_peer_discovered(self, peer: DiscoveredPeer) -> None:
        self._publish(
            PeerDiscoveredEvent(
                peer_id=peer.peer_id,
                multiaddrs=peer.multiaddrs,
                source=peer.source,
            )
        )

    def _on_discovery_status(self, kind: str, message: str) -> None:
        level = logging.INFO if kind.endswith("ready") else logging.WARNING
        log.log(level, "discovery %s: %s", kind, message)
        self._publish(DiscoveryStatusEvent(kind=kind, message=message))
