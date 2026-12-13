"""Rich-based CLI TUI (SPEC F7+F8 / PLAN T11).

A rich-powered terminal UI for safechat. Provides the same command set as the
prompt_toolkit version but uses `rich.console.Console` + `input()` which is
more robust across environments.

Commands: /help /quit /connect /peers /disconnect /dm /join /leave /topics
  /discover /nick /history /nicklist
"""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from safechat.config import Config
from safechat.discovery import DiscoveredPeer
from safechat.engine import ChatEngine, MessageEvent, Subscription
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
    nickname: str | None = None
    output_history: list[str] = field(default_factory=list)
    peers: dict[str, str] = field(default_factory=dict)  # peer_id -> nickname
    discover_peers: list[DiscoveredPeer] = field(default_factory=list)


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
    "  /connect <addr>   Connect to a peer multiaddr\n"
    "  /peers        Show connected peers\n"
    "  /disconnect <pid>  Disconnect from a peer\n"
    "  /dm <pid>     Open 1:1 DM with peer\n"
    "  /join <topic> [pw]  Join a group topic\n"
    "  /leave <topic>  Leave a group topic\n"
    "  /topics       List joined group topics\n"
    "  /discover     Trigger DHT/mDNS provider lookup\n"
    "  /nick <name>  Set your nickname\n"
    "  /history [n]  Show last n messages of current conversation\n"
    "  /nicklist     Show known peers with nicknames"
)

console = Console(stderr=False, file=sys.stdout)


def _format_peer(pid: str, nickname: str | None = None, dm_open: bool | None = None) -> str:
    nick = nickname or ""
    dm = "dm_open" if dm_open else ""
    return f"  {pid[:8]}... nick={nick} {dm}".strip()


class SAFECHATUI:
    """Rich CLI TUI for safechat."""

    def __init__(self) -> None:
        self.state = CliState()

    # -- command handling ---------------------------------------------------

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
            self._cmd_peers()
        elif cmd == "/disconnect" and args:
            self._cmd_disconnect(args[0])
        elif cmd == "/dm" and args:
            self._cmd_dm(args[0])
        elif cmd == "/join" and args:
            topic = args[0]
            password = args[1] if len(args) > 1 else ""
            self._cmd_join(topic, password)
        elif cmd == "/leave" and args:
            self._cmd_leave(args[0])
        elif cmd == "/topics":
            self._cmd_topics()
        elif cmd == "/discover":
            self._cmd_discover()
        elif cmd == "/nick" and args:
            self._cmd_nick(args[0])
        elif cmd == "/history" and args:
            self._cmd_history(int(args[0]))
        elif cmd == "/history":
            self._cmd_history(20)
        elif cmd == "/nicklist":
            self._cmd_nicklist()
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

    def _cmd_connect(self, multiaddr: str) -> None:
        if not self.state.engine:
            self._output("Engine not running. Start the engine first.")
            return
        try:
            future = self.state.engine.connect(multiaddr)
            self._output(f"Connect initiated to {multiaddr} (future)")
        except Exception as exc:
            self._output(f"Connect failed: {exc}")

    def _cmd_peers(self) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            peers = self.state.engine.list_peers().result(timeout=10)
            lines = []
            for p in peers:
                lines.append(_format_peer(p.peer_id, p.nickname, p.dm_open))
            if not lines:
                lines.append("  (no known peers)")
            self._output("Connected peers:\n" + "\n".join(lines))
        except Exception as exc:
            self._output(f"Failed to list peers: {exc}")

    def _cmd_disconnect(self, peer_id: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            future = self.state.engine.disconnect(peer_id)
            self._output(f"Disconnect from {peer_id} (future)")
        except Exception as exc:
            self._output(f"Disconnect failed: {exc}")

    def _cmd_dm(self, peer_id: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            future = self.state.engine.send_dm(peer_id, "")
            self._output(f"DM session initiated with {peer_id[:8]}...")
        except Exception as exc:
            self._output(f"DM open failed: {exc}")

    def _cmd_join(self, topic: str, password: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            future = self.state.engine.join(topic, password)
            self._output(f"Join {topic} initiated (future)")
        except Exception as exc:
            self._output(f"Join failed: {exc}")

    def _cmd_leave(self, topic: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            future = self.state.engine.leave(topic)
            self._output(f"Leave {topic} initiated (future)")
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
            if peers:
                self._output(f"Found {len(peers)} peer(s):")
                for p in peers:
                    src = p.source or "?"
                    ma_str = str(p.multiaddrs[0]) if p.multiaddrs else "?"
                    self._output(
                        f"  {p.peer_id[:8]}... ({src}) addrs={ma_str[:60]}"
                    )
            else:
                self._output("No peers found.")
        except Exception as exc:
            self._output(f"Discovery failed: {exc}")

    def _cmd_nick(self, name: str) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            future = self.state.engine.set_nickname(name)
            self.state.nickname = name
            self._output(f"Nickname set to {name}")
        except Exception as exc:
            self._output(f"Nickname set failed: {exc}")

    def _cmd_history(self, n: int) -> None:
        if not self.state.engine:
            self._output("Engine not running.")
            return
        try:
            hist = self.state.engine.history(n).result(timeout=10)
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
                lines.append(_format_peer(p.peer_id, p.nickname, p.dm_open))
            if not lines:
                lines.append("  (no known peers)")
            self._output("Known peers:\n" + "\n".join(lines))
        except Exception as exc:
            self._output(f"Failed to list nicknames: {exc}")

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
        # Subscribe to engine events via the queue-based subscription
        subscription = engine.subscribe()
        self.state.subscription = subscription

        # Seed nickname map
        try:
            peers = engine.list_peers().result(timeout=10)
            self.state.peers = {p.peer_id: p.nickname or "" for p in peers}
        except Exception:
            pass

        console.print(Panel(
            Text(HELP_TEXT),
            title=" safechat TUI ",
            style="blue",
        ))

        try:
            while True:
                # Poll for pending engine events first
                try:
                    event = subscription.poll()
                    while event is not None:
                        self._process_event(event)
                        event = subscription.poll()
                except Exception:
                    pass  # queue.Empty or other — just continue

                # Show mode/status line
                mode_str = self.state.mode.value
                nick_str = self.state.nickname or ""
                peer_str = ", ".join(
                    f"{pid[:8]}..." for pid in list(self.state.peers.keys())[:5]
                ) or "(no peers)"
                status = f" mode={mode_str} nick={nick_str} peers={peer_str}"
                console.print(f"[bold green]{status}[/bold green]", end="")

                # Read input
                try:
                    line = input("safechat> ")
                except (EOFError, KeyboardInterrupt):
                    console.print("\n/quit")
                    break

                if not line.strip():
                    continue

                should_quit = self._handle_command(line.strip())
                if should_quit:
                    break
        finally:
            subscription.close()
            self.state.engine = None

    def _process_event(self, event: Any) -> None:
        """Dispatch an engine event to the UI output."""
        if isinstance(event, MessageEvent):
            line = f"[{event.timestamp:.0f}] in from {event.peer_id[:8]}...: {event.text}"
            self._output(line)
            self.state.mode = Mode.CHATTING
        else:
            # Generic fallback
            self._output(str(event))


def main(argv: list[str] | None = None) -> int:
    """Entry point for the CLI TUI.

    Usage: python -m safechat  (starts engine + CLI TUI in same process)
    Or: safechat-cli          (if entry point is configured in pyproject.toml)
    """
    import os

    # Determine config
    data_dir = Path(os.environ.get("SAFECHAT_HOME", str(Path.home() / ".safechat")))
    config = Config(data_dir=data_dir, enable_discovery=True)

    # Start the engine
    from safechat.engine import ChatEngine

    engine = ChatEngine(config)
    engine.start()

    # Run the UI
    ui = SAFECHATUI()
    ui.run(engine)

    engine.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
