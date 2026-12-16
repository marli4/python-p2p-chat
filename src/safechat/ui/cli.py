"""Rich-based CLI TUI (SPEC F7+F8 / PLAN T11).

A rich-powered prompt_toolkit interface for safechat. Engine events are polled
while the prompt is waiting, so incoming messages render without requiring the
user to press Enter.

Commands: /help /quit /connect /peers /disconnect /dm /join /leave /topics
  /discover /nick /history /nicklist
"""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from rich.console import Console
from rich.panel import Panel
from rich.text import Text
from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout

from safechat.config import list_identity_profiles, select_identity_config
from safechat.discovery import DiscoveredPeer
from safechat.engine import (
    ChatEngine,
    DiscoveryStatusEvent,
    ErrorEvent,
    MessageEvent,
    PeerDiscoveredEvent,
    PeerDownEvent,
    PeerUpEvent,
    Subscription,
    TopicEvent,
)
from safechat.identity import Identity

log = logging.getLogger(__name__)


class Mode(Enum):
    IDLE = "idle"
    CHATTING = "chatting"
    DISCOVERING = "discovering"


@dataclass
class CliState:
    engine: ChatEngine | None = None
    mode: Mode = Mode.IDLE
    current_topic: str | None = None
    #: Peer id of the open DM conversation (plain lines are sent to it).
    current_peer: str | None = None
    nickname: str | None = None
    output_history: list[str] = field(default_factory=list)
    peers: dict[str, str] = field(default_factory=dict)  # peer_id -> nickname
    discover_peers: list[DiscoveredPeer] = field(default_factory=list)
    #: Peer ids of configured DHT bootstrap nodes (infrastructure — hidden
    #: from the status bar and peer listings).
    bootstrap_ids: set[str] = field(default_factory=set)
    #: Last known multiaddrs per peer id (for ``/connect <prefix>``).
    known_addrs: dict[str, str] = field(default_factory=dict)


SAFECHAT_ART = r"""
  _   _                 _          _
 | | | | ___  _   _  __| |   __ _ | |__   ___  ___  _ __  ___
 | |_| |/ _ \| | | |/ _` |  / _` || '_ \ / _ \/ _ \| '_ \/ __|
 |  _  | (_) | |_| | (_| | | (_| || | | |  __/ (_) | | | \__ \
 |_| |_|\___/ \__,_|\__,_|  \__,_||_| |_|\___|\___/|_| |_|___/
"""

HELP_TEXT = (
    "Available commands:\n"
    "  /help         Show this help\n"
    "  /quit         Exit the UI\n"
    "  /connect <addr|peer-id>   Connect to a peer (multiaddr or known id prefix)\n"
    "  /peers [--full]  Show connected peers; --full prints complete peer IDs\n"
    "  /disconnect <pid>  Disconnect from a peer\n"
    "  /dm <pid>     Open 1:1 DM with peer, then plain lines send DMs\n"
    "  /join <topic> <password>  Join a group topic (all members need same password)\n"
    "  /leave <topic>  Leave a group topic\n"
    "  /topics       List joined group topics\n"
    "  /discover     Trigger DHT/mDNS provider lookup\n"
    "  /nick <name>  Set your nickname\n"
    "  /history [n]  Show last n messages of current conversation\n"
    "  /nicklist     Show known peers with nicknames\n"
    "  /addr         Show this node's own multiaddrs (for /connect)\n"
    "  /identity [name]  List or switch identity without restarting\n"
    "\n"
    "Chatting: after /dm or /join, type plain text (no slash) to send it\n"
    "to that conversation. Peer ID prefixes must be 10+ characters and unique."
)

console = Console(stderr=False, file=sys.stdout)
MIN_PEER_PREFIX_LEN = 10


def _short(pid: str) -> str:
    """Distinguishable short form of a peer id: head AND tail.

    ``pid[:8]`` alone is useless for libp2p ids: they share long common
    prefixes (``16Uiu2HA...``), so every peer rendered identically. Showing
    the last 4 characters too makes two peers tellable apart at a glance.
    """
    if len(pid) <= 18:
        return pid
    return f"{pid[:10]}...{pid[-4:]}"


def _format_peer(pid: str, nickname: str | None = None, dm_open: bool | None = None) -> str:
    nick = nickname or "(no nick yet)"
    dm = "dm_open" if dm_open else ""
    return f"  {_short(pid)} nick={nick} {dm}".strip()


def _extract_p2p_id(value: str) -> str | None:
    """Return the ``/p2p/<id>`` component of a multiaddr, if present."""
    if "/p2p/" in value:
        return value.rsplit("/p2p/", 1)[-1]
    return None


class SAFECHATUI:
    """Rich CLI TUI for safechat."""

    def __init__(self) -> None:
        self.state = CliState()

    # -- command handling ---------------------------------------------------

    def _resolve_peer(self, arg: str) -> str | None:
        """Resolve a full peer id or safe-length unique prefix to a full id.

        Looks through the live peer map, the remembered addresses from
        /discover and /connect. Returns None (after printing why) when the
        prefix is too short, unknown, or ambiguous.
        """
        if _extract_p2p_id(arg) is not None:
            return _extract_p2p_id(arg)
        if len(arg) < MIN_PEER_PREFIX_LEN:
            self._output(
                f"Peer ID prefix must be at least {MIN_PEER_PREFIX_LEN} characters."
            )
            return None
        candidates: set[str] = set()
        if arg in self.state.peers or arg in self.state.known_addrs:
            return arg  # exact match
        for pid in self.state.peers:
            if pid.startswith(arg):
                candidates.add(pid)
        for pid, _addr in self.state.known_addrs.items():
            if pid.startswith(arg):
                candidates.add(pid)
        for dp in self.state.discover_peers:
            if dp.peer_id.startswith(arg):
                candidates.add(dp.peer_id)
        if not candidates:
            self._output(
                f"Unknown peer {arg!r}. Run /discover or /peers to see full ids."
            )
            return None
        if len(candidates) > 1:
            self._output(
                f"Ambiguous peer prefix {arg!r}; matches: "
                + ", ".join(sorted(_short(c) for c in candidates))
            )
            return None
        return candidates.pop()

    def _handle_command(self, line: str) -> bool:
        """Return True if the UI should quit."""
        parts = line.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd == "/quit":
            return True
        elif cmd == "/help":
            self._show_help()
        elif cmd == "/connect" and args:
            self._cmd_connect(args[0])
        elif cmd == "/peers":
            if args and args != ["--full"]:
                self._output("Usage: /peers [--full]")
            else:
                self._cmd_peers(full=bool(args))
        elif cmd == "/disconnect" and args:
            self._cmd_disconnect(args[0])
        elif cmd == "/dm" and args:
            self._cmd_dm(args[0])
        elif cmd == "/join":
            if len(args) < 2:
                self._output(
                    "Usage: /join <topic> <password> — all room members must "
                    "use the same password."
                )
            else:
                self._cmd_join(args[0], args[1])
        elif cmd == "/leave" and args:
            self._cmd_leave(args[0])
        elif cmd == "/topics":
            self._cmd_topics()
        elif cmd == "/discover":
            self._cmd_discover()
        elif cmd == "/nick" and args:
            self._cmd_nick(args[0])
        elif cmd == "/identity":
            self._cmd_identity(args[0] if args else None)
        elif cmd == "/history" and args:
            self._cmd_history(int(args[0]))
        elif cmd == "/history":
            self._cmd_history(20)
        elif cmd == "/nicklist":
            self._cmd_nicklist()
        elif cmd == "/addr":
            self._cmd_addr()
        else:
            self._output(f"Unknown command: {cmd}. Type /help.")
        return False

    def _quit(self) -> None:
        if self.state.engine:
            # Engine stop is handled by the caller
            pass
        self.state.mode = Mode.IDLE

    def _show_help(self) -> None:
        self._output(HELP_TEXT)

    # -- command implementations --------------------------------------------

    def _cmd_connect(self, arg: str) -> None:
        if not self.state.engine:
            self._output("Engine not running. Start the engine first.")
            return
        # Accept either a full multiaddr or a known peer-id prefix.
        pid = _extract_p2p_id(arg)
        if pid is not None:
            multiaddr = arg
        else:
            resolved = self._resolve_peer(arg)
            if resolved is None:
                return
            pid = resolved
            addr = self.state.known_addrs.get(resolved)
            if not addr:
                self._output(
                    f"No address known for {_short(resolved)}. "
                    "Pass a full multiaddr instead."
                )
                return
            multiaddr = addr
        try:
            future = self.state.engine.connect(multiaddr)
            # Wait for the actual TCP/p2p handshake so the user gets clear
            # feedback (a silent "initiated" left them unsure whether it worked).
            future.result(timeout=30)
            self.state.known_addrs[pid] = multiaddr
            self._output(f"Connected to {_short(pid)}")
        except Exception as exc:
            self._output(f"Connect failed: {exc}")

    def _cmd_peers(self, *, full: bool = False) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            peers = self.state.engine.list_peers().result(timeout=10)
            chat = [p for p in peers if not p.is_bootstrap]
            n_boot = len(peers) - len(chat)
            lines = []
            for p in chat:
                if full:
                    nickname = p.nickname or "(no nick yet)"
                    dm = "dm_open" if p.dm_open else ""
                    lines.append(
                        f"  id={p.peer_id} nick={nickname} {dm}".strip()
                    )
                else:
                    lines.append(_format_peer(p.peer_id, p.nickname, p.dm_open))
            if not lines:
                lines.append("  (no chat peers)")
            if n_boot:
                lines.append(
                    f"  (+{n_boot} DHT bootstrap node(s) hidden — infrastructure)"
                )
            self._output("Connected peers:\n" + "\n".join(lines))
        except Exception as exc:
            self._output(f"Failed to list peers: {exc}")

    def _cmd_disconnect(self, arg: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        pid = self._resolve_peer(arg)
        if pid is None:
            return
        try:
            self.state.engine.disconnect(pid).result(timeout=15)
            if self.state.current_peer == pid:
                self.state.current_peer = None
                self.state.mode = Mode.IDLE
            self._output(f"Disconnected from {_short(pid)}")
        except Exception as exc:
            self._output(f"Disconnect failed: {exc}")

    def _cmd_dm(self, arg: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        pid = self._resolve_peer(arg)
        if pid is None:
            return
        try:
            # open_dm performs the Noise handshake + E2EE key exchange and
            # resolves to the remote nickname (send_dm with "" never did).
            nickname = self.state.engine.open_dm(pid).result(timeout=30)
            self.state.current_peer = pid
            self.state.current_topic = None
            self.state.mode = Mode.CHATTING
            self.state.peers.setdefault(pid, "")
            if nickname:
                self.state.peers[pid] = nickname
            nick_str = f" ({nickname})" if nickname else ""
            self._output(
                f"DM open with {_short(pid)}{nick_str} — type plain text to chat."
            )
        except Exception as exc:
            self._output(f"DM open failed: {exc}")

    def _cmd_join(self, topic: str, password: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            self.state.engine.join(topic, password).result(timeout=30)
            self.state.current_topic = topic
            self.state.current_peer = None
            self.state.mode = Mode.CHATTING
            self._output(
                f"Joined {topic!r} — all members must use the same password."
            )
        except Exception as exc:
            self._output(f"Join failed: {exc}")

    def _cmd_leave(self, topic: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            left = self.state.engine.leave(topic).result(timeout=15)
            if left and self.state.current_topic == topic:
                self.state.current_topic = None
                self.state.mode = Mode.IDLE
            self._output(f"{'Left' if left else 'Not joined:'} {topic!r}")
        except Exception as exc:
            self._output(f"Leave failed: {exc}")

    def _cmd_topics(self) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            topics = self.state.engine.list_topics().result(timeout=10)
            if topics:
                self._output("Joined topics:\n  " + "\n  ".join(topics))
            else:
                self._output("No joined topics.")
        except Exception as exc:
            self._output(f"Failed to list topics: {exc}")

    def _cmd_discover(self) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        if not self.state.engine.config.enable_discovery:
            self._output(
                "Discovery disabled (start engine with Config(enable_discovery=True))."
            )
            return
        try:
            future = self.state.engine.discover(timeout=10)
            peers = future.result(timeout=30)
            # Remember them + filter out DHT bootstrap infrastructure so the
            # interesting peers (the ones you can actually chat with) stand out.
            local_peer_id = self.state.engine.peer_id
            chat_peers = [
                peer for peer in peers
                if peer.peer_id not in self.state.bootstrap_ids
                and peer.peer_id != local_peer_id
            ]
            for p in chat_peers:
                if p.multiaddrs:
                    self.state.known_addrs[p.peer_id] = str(p.multiaddrs[0])
            if chat_peers:
                self._output(f"Found {len(chat_peers)} peer(s):")
                for p in chat_peers:
                    src = p.source or "?"
                    ma_str = str(p.multiaddrs[0]) if p.multiaddrs else "?"
                    self._output(f"  {_short(p.peer_id)} ({src})")
                    self._output(f"      id:   {p.peer_id}")
                    self._output(f"      addr: {ma_str}")
                # Also initiate connections to each discovered peer so
                # that two instances on the same LAN can discover each
                # other via /discover and connect automatically.
                for p in chat_peers:
                    if not p.multiaddrs:
                        continue
                    try:
                        self.state.engine.connect(p.multiaddrs[0]).result(timeout=15)
                        self._output(f"Connected to {_short(p.peer_id)}")
                    except Exception as exc:
                        self._output(
                            f"Connect failed for {_short(p.peer_id)}: {exc}"
                        )
            else:
                n_hidden = len(peers) - len(chat_peers)
                note = (
                    f" ({n_hidden} bootstrap node(s) hidden)" if n_hidden else ""
                )
                self._output(f"No chat peers found{note}.")
        except Exception as exc:
            self._output(f"Discovery failed: {exc}")

    def _cmd_nick(self, name: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            self.state.engine.set_nickname(name).result(timeout=10)
            self.state.nickname = name
            self._output(f"Nickname set to {name}")
        except Exception as exc:
            self._output(f"Nickname set failed: {exc}")

    def _cmd_identity(self, name: str | None) -> None:
        engine = self.state.engine
        if engine is None:
            self._output("Engine not running.")
            return
        current_name = engine.config.identity_name or "default"
        if name is None:
            lines = [
                f"  {'*' if profile == current_name else ' '} {profile}"
                for profile in list_identity_profiles(engine.config)
            ]
            self._output("Identities (* = active):\n" + "\n".join(lines))
            return

        try:
            config = select_identity_config(engine.config, name)
        except ValueError as exc:
            self._output(f"Identity switch failed: {exc}")
            return
        if config.identity_name == current_name:
            self._output(f"Identity {current_name!r} is already active.")
            return

        old_config = engine.config
        self._output(f"Switching identity to {name!r}…")
        try:
            engine.stop(wait=True, timeout=60)
        except Exception as exc:
            self._output(f"Could not stop the current identity: {exc}")
            return

        try:
            replacement = ChatEngine(config).start(timeout=30)
        except Exception as exc:
            try:
                replacement = ChatEngine(old_config).start(timeout=30)
            except Exception as restore_exc:
                old_subscription = self.state.subscription
                if old_subscription is not None:
                    old_subscription.close()
                self.state.subscription = None
                self.state.engine = None
                self._output(
                    f"Identity switch failed ({exc}); restoring the previous "
                    f"identity also failed ({restore_exc}). Restart safechat."
                )
                return
            self._activate_engine(replacement)
            self._output(f"Switch failed ({exc}); restored {current_name!r}.")
            return

        self._activate_engine(replacement)
        self._output(
            f"Switched to identity {name!r} "
            f"(peer ID {replacement.peer_id}). Existing network chats were closed."
        )

    def _activate_engine(self, engine: ChatEngine) -> None:
        old_subscription = self.state.subscription
        if old_subscription is not None:
            old_subscription.close()
        self.state.engine = engine
        self.state.subscription = engine.subscribe()
        self.state.nickname = engine.nickname
        self.state.current_peer = None
        self.state.current_topic = None
        self.state.mode = Mode.IDLE
        self.state.peers.clear()
        self.state.discover_peers.clear()
        self.state.known_addrs.clear()
        self.state.bootstrap_ids = {
            pid
            for addr in engine.config.bootstrap_nodes
            if (pid := _extract_p2p_id(addr)) is not None
        }
        try:
            peers = engine.list_peers().result(timeout=10)
            self.state.peers = {
                peer.peer_id: peer.nickname or ""
                for peer in peers
                if not peer.is_bootstrap
            }
        except Exception:
            log.debug("could not load peer list after identity switch", exc_info=True)

    def _cmd_history(self, n: int) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        if self.state.current_peer:
            conversation, kind = self.state.current_peer, "dm"
        elif self.state.current_topic:
            conversation, kind = self.state.current_topic, "group"
        else:
            self._output("No active conversation. Open a DM or join a group first.")
            return
        try:
            hist = self.state.engine.history(conversation, kind, n).result(timeout=10)
            if hist:
                lines = [f"  [{e.timestamp:.0f}] {e.direction[0]}: {e.text}" for e in hist]
                self._output("History (last " f"{len(hist)}):\n" + "\n".join(lines))
            else:
                self._output("No history.")
        except Exception as exc:
            self._output(f"History read failed: {exc}")

    def _cmd_nicklist(self) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            peers = self.state.engine.list_peers().result(timeout=10)
            lines = []
            for p in peers:
                if p.is_bootstrap:
                    continue
                lines.append(_format_peer(p.peer_id, p.nickname, p.dm_open))
            if not lines:
                lines.append("  (no known peers)")
            self._output("Known peers:\n" + "\n".join(lines))
        except Exception as exc:
            self._output(f"Failed to list nicknames: {exc}")

    def _cmd_addr(self) -> None:
        """Show this node's own listen (and dialable) multiaddrs."""
        if not self.state.engine:
            self._output("Engine not running. Start the engine first.")
            return
        try:
            engine = self.state.engine
            addrs = engine.multiaddrs
            dial = engine.dial_multiaddr
            if addrs:
                self._output("Listen multiaddrs:")
                for a in addrs:
                    self._output(f"  {a}")
            else:
                self._output("No listen multiaddrs.")
            if dial:
                self._output(f"Dialable (for /connect): {dial}")
        except Exception as exc:
            self._output(f"Failed to get addresses: {exc}")

    # -- output helpers -----------------------------------------------------

    def _output(self, text: str) -> None:
        """Output a line to the console."""
        self.state.output_history.append(text)
        self.state.output_history = self.state.output_history[-50:]
        # Print with rich panel for consistency
        console.print(Panel(Text(text), title=" output "))

    # -- run loop -----------------------------------------------------------

    def run(self, engine: ChatEngine) -> None:
        """Run the CLI event loop with the given engine.

        Args:
            engine: The ChatEngine instance (already started).
        """
        self.state.engine = engine
        self.state.nickname = engine.nickname
        # Subscribe to engine events via the queue-based subscription
        subscription = engine.subscribe()
        self.state.subscription = subscription

        # Remember which peer ids are DHT bootstrap infrastructure so the
        # status bar / listings can hide them (they are not chat peers).
        for addr in engine.config.bootstrap_nodes:
            pid = _extract_p2p_id(addr)
            if pid:
                self.state.bootstrap_ids.add(pid)

        # Seed nickname map
        try:
            peers = engine.list_peers().result(timeout=10)
            self.state.peers = {
                p.peer_id: p.nickname or ""
                for p in peers
                if not p.is_bootstrap
            }
        except Exception:
            pass

        try:
            if sys.stdin.isatty() and sys.stdout.isatty():
                asyncio.run(self._run_prompt_loop(subscription))
            else:
                # prompt_toolkit cannot attach to a real Windows console
                # buffer when stdin/stdout are redirected (piped tests, logs).
                self._run_redirected_input_loop(subscription)
        finally:
            active_subscription = self.state.subscription
            if active_subscription is not None:
                active_subscription.close()
            active_engine = self.state.engine
            if active_engine is not None and active_engine is not engine:
                active_engine.stop(wait=False)
            self.state.subscription = None
            self.state.engine = None

    def _status_line(self) -> str:
        mode_str = self.state.mode.value
        nick_str = self.state.nickname or ""
        if self.state.current_peer:
            conv = f"dm:{_short(self.state.current_peer)}"
        elif self.state.current_topic:
            conv = f"topic:{self.state.current_topic}"
        else:
            conv = "(none)"
        return f"mode={mode_str} nick={nick_str} conv={conv}"

    def _run_redirected_input_loop(self, subscription: Subscription) -> None:
        """Simple fallback for non-TTY stdin/stdout, where no live prompt exists."""
        console.print(Panel(
            Text(HELP_TEXT),
            title=" safechat TUI ",
            style="blue",
        ))
        while True:
            subscription = self.state.subscription or subscription
            self._drain_events(subscription)
            console.print(f"[bold green]{self._status_line()}[/bold green]")
            try:
                line = input("safechat> ")
            except (EOFError, KeyboardInterrupt):
                console.print("/quit")
                return
            line = line.strip()
            if not line:
                continue
            if not line.startswith("/"):
                self._send_plain(line)
            elif self._handle_command(line):
                return

    async def _run_prompt_loop(self, subscription: Subscription) -> None:
        """Read prompt_toolkit input while continuing to drain engine events."""
        global console
        session = PromptSession()
        try:
            with patch_stdout():
                # Bind Rich to patch_stdout's proxy so asynchronous event
                # output is printed above the active prompt, not over it.
                console = Console(stderr=False, file=sys.stdout)
                console.print(Panel(
                    Text(HELP_TEXT),
                    title=" safechat TUI ",
                    style="blue",
                ))
                while True:
                    subscription = self.state.subscription or subscription
                    console.print(f"[bold green]{self._status_line()}[/bold green]")

                    try:
                        line = await self._prompt_while_polling(
                            session, subscription
                        )
                    except (EOFError, KeyboardInterrupt):
                        console.print("/quit")
                        return

                    line = line.strip()
                    if not line:
                        continue
                    if not line.startswith("/"):
                        self._send_plain(line)
                        continue
                    if self._handle_command(line):
                        return
        finally:
            console = Console(stderr=False, file=sys.stdout)

    async def _prompt_while_polling(
        self, session: PromptSession, subscription: Subscription
    ) -> str:
        """Return the next input line, dispatching engine events while waiting."""
        input_task = asyncio.create_task(session.prompt_async("safechat> "))
        try:
            while not input_task.done():
                self._drain_events(subscription)
                await asyncio.wait({input_task}, timeout=0.05)
            self._drain_events(subscription)
            return await input_task
        finally:
            if not input_task.done():
                input_task.cancel()
                try:
                    await input_task
                except asyncio.CancelledError:
                    pass

    def _drain_events(self, subscription: Subscription) -> None:
        while True:
            try:
                event = subscription.poll()
            except Exception:
                return
            if event is None:
                return
            self._process_event(event)

    def _send_plain(self, text: str) -> None:
        """Send a plain (non-command) line to the current conversation."""
        engine = self.state.engine
        if not engine:
            self._output("Engine not running.")
            return
        try:
            if self.state.current_peer:
                engine.send_dm(self.state.current_peer, text).result(timeout=15)
            elif self.state.current_topic:
                engine.send_group(self.state.current_topic, text).result(timeout=15)
            else:
                self._output(
                    "No conversation selected. /dm <peer> or /join <topic> first."
                )
        except Exception as exc:
            self._output(f"Send failed: {exc}")

    def _process_event(self, event: Any) -> None:
        """Dispatch an engine event to the UI output and state."""
        if isinstance(event, MessageEvent):
            if event.undecryptable:
                return
            if event.topic:
                direction = "->" if event.direction == "out" else "<-"
                sender = event.nickname or (
                    "you" if event.direction == "out" else _short(event.peer_id)
                )
                line = (
                    f"[{event.timestamp:.0f}] #{event.topic} "
                    f"{direction} {sender}: {event.text}"
                )
            else:
                line = (
                    f"[{event.timestamp:.0f}] "
                    f"{'-> ' if event.direction == 'out' else '<- '}"
                    f"{event.nickname or _short(event.peer_id)}: {event.text}"
                )
            self._output(line)
            if event.direction == "in" and not event.topic:
                # Reply mode: plain lines go back to whoever just wrote us.
                self.state.current_peer = event.peer_id
                self.state.current_topic = None
                self.state.mode = Mode.CHATTING
        elif isinstance(event, PeerUpEvent):
            if event.peer_id in self.state.bootstrap_ids:
                return  # infrastructure, not a chat peer
            self.state.peers[event.peer_id] = event.nickname or ""
            if event.multiaddr:
                self.state.known_addrs[event.peer_id] = event.multiaddr
            self._output(
                f"Peer up: {_short(event.peer_id)}"
                + (f" ({event.nickname})" if event.nickname else "")
            )
        elif isinstance(event, PeerDownEvent):
            self.state.peers.pop(event.peer_id, None)
            if event.peer_id not in self.state.bootstrap_ids:
                self._output(f"Peer down: {_short(event.peer_id)}")
        elif isinstance(event, TopicEvent):
            verb = "joined" if event.joined else "left"
            self._output(f"Topic {event.topic!r}: {verb}")
        elif isinstance(event, PeerDiscoveredEvent):
            if event.peer_id in self.state.bootstrap_ids:
                return
            self._output(
                f"Discovered {_short(event.peer_id)} via {event.source}"
            )
        elif isinstance(event, DiscoveryStatusEvent):
            if event.kind != "ready":
                self._output(f"Discovery: {event.message}")
        elif isinstance(event, ErrorEvent):
            self._output(f"Error: {event.error}")
        else:
            # Generic fallback
            self._output(str(event))


def main(argv: list[str] | None = None) -> int:
    """Entry point for the CLI TUI (``safechat-cli`` console script).

    Usage: python -m safechat  (starts engine + CLI TUI in same process)
    Or: safechat-cli [--new | --identity NAME | --data-dir DIR | --port N]

    Argument handling is shared with ``python -m safechat`` via
    :func:`safechat.config.parse_cli_args` so both entry points accept the
    same flags (and fail loudly on unknown ones instead of silently
    reusing the default identity).
    """
    from safechat.config import parse_cli_args
    from safechat.engine import ChatEngine

    config = parse_cli_args(argv)

    # Start the engine
    engine = ChatEngine(config)
    engine.start()

    print(f"[safechat] identity: {config.identity_name}")
    print(f"[safechat] data dir: {config.data_dir}")
    print(f"[safechat] peer id:  {engine.peer_id}")

    # Run the UI
    ui = SAFECHATUI()
    ui.run(engine)

    engine.stop(wait=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
