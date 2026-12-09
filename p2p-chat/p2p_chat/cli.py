from __future__ import annotations

import argparse
import getpass
import logging
import shlex
import sys
from pathlib import Path

import trio

from p2p_chat.auth import (
    MIN_PASSWORD_LEN,
    ProfileLock,
    authorize_profile,
    set_profile_password,
    verify_profile_password,
)
from p2p_chat.node import ChatNode

HELP_TEXT = """
Commands:
  /help                         Show this help message
  /me                           Show your nickname, Peer ID, and listen multiaddrs
  /passwd                       Change the password for your local profile
  /nick <name>                  Change your human-readable nickname
  /discover                     Query Kademlia DHT for chat peers & nicknames
  /lookup <nick>                Look up a nickname in Kademlia DHT
  /connect <multiaddr>          Connect directly to a peer multiaddr
  /peers                        List known peers (online/offline & queued count)
  /msg <nick|peer_id> <text>    Send a 1-on-1 private message (queues if offline)
  /chat [nick|peer_id]          Set (or clear) active 1-on-1 chat partner
  /history <nick|peer_id> [n]   Show last n persisted messages with a peer
  /queue                        Show pending offline queued messages
  /retry                        Retry delivering all queued offline messages now
  /quit                         Exit
""".strip()


def _enable_ansi_support() -> bool:
    """Enable ANSI VT escape sequences on Windows consoles; return True if supported."""
    if sys.platform != "win32":
        return sys.stdout.isatty()
    if not sys.stdout.isatty():
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        std_output_handle = -11
        enable_vt_processing = 0x0004
        handle = kernel32.GetStdHandle(std_output_handle)
        if handle in (0, -1):
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & enable_vt_processing:
            return True
        return bool(
            kernel32.SetConsoleMode(handle, mode.value | enable_vt_processing)
        )
    except Exception:
        return False


def _configure_logging(data_dir: Path, debug: bool) -> None:
    """Keep interactive CLI clean by routing libp2p logs to node.log unless --debug."""
    data_dir.mkdir(parents=True, exist_ok=True)
    if debug:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        return

    # Silence root console output and redirect libp2p internal logs to disk
    logging.basicConfig(level=logging.CRITICAL + 1, handlers=[logging.NullHandler()])

    file_handler = logging.FileHandler(data_dir / "node.log", encoding="utf-8")
    file_handler.setLevel(logging.WARNING)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )

    prefixes = ("libp2p", "multiaddr", "noise", "trio_websocket", "aioquic")
    for name in prefixes:
        log = logging.getLogger(name)
        log.handlers.clear()
        log.addHandler(file_handler)
        log.setLevel(logging.WARNING)
        log.propagate = False

    # Clear any handlers py-libp2p submodules may have attached on import
    for name, obj in list(logging.root.manager.loggerDict.items()):
        if isinstance(obj, logging.Logger) and name.startswith(prefixes):
            obj.handlers.clear()
            obj.propagate = True


class TerminalUI:
    """Keeps async incoming messages and the interactive prompt cleanly separated."""

    def __init__(self, ansi_enabled: bool) -> None:
        self._prompt = "> "
        self._lock = trio.Lock()
        self._ansi = ansi_enabled

    def set_prompt(self, prompt: str) -> None:
        self._prompt = prompt

    async def print_line(self, text: str, show_prompt: bool = True) -> None:
        async with self._lock:
            prefix = "\r\x1b[K" if self._ansi else "\n"
            sys.stdout.write(f"{prefix}{text}\n")
            if show_prompt:
                sys.stdout.write(self._prompt)
            sys.stdout.flush()

    async def show_prompt(self) -> None:
        async with self._lock:
            prefix = "\r\x1b[K" if self._ansi else ""
            sys.stdout.write(f"{prefix}{self._prompt}")
            sys.stdout.flush()
    async def prompt_secret(self, label: str) -> str:
        async with self._lock:
            prefix = "\r\x1b[K" if self._ansi else "\n"
            sys.stdout.write(prefix)
            sys.stdout.flush()
            return await trio.to_thread.run_sync(
                getpass.getpass, label, abandon_on_cancel=True
            )


async def run_cli(node: ChatNode, nursery: trio.Nursery, ui: TerminalUI) -> None:
    active_target: str | None = None

    def refresh_prompt() -> None:
        if active_target:
            ui.set_prompt(f"[{node.nickname} -> {active_target}]> ")
        else:
            ui.set_prompt(f"[{node.nickname}]> ")

    refresh_prompt()
    await ui.print_line(f"Started as '{node.nickname}' ({node.peer_id_str})", show_prompt=False)
    await ui.print_line(f"Bootstrap/connect address: {node.get_primary_multiaddr()}", show_prompt=False)
    queued_count = len(node.storage.get_all_outbox())
    if queued_count:
        await ui.print_line(
            f"Loaded {queued_count} pending offline message(s) from disk.",
            show_prompt=False,
        )
    await ui.print_line("Type /help for commands.\n", show_prompt=False)
    await ui.show_prompt()

    while True:
        line = await trio.to_thread.run_sync(sys.stdin.readline, abandon_on_cancel=True)
        if not line:  # EOF
            break
        raw = line.strip()
        if not raw:
            await ui.show_prompt()
            continue

        if not raw.startswith("/"):
            if active_target is None:
                await ui.print_line("No active /chat partner. Use /msg <peer> <text> or /chat <peer>.")
                continue
            await _handle_send(node, ui, active_target, raw)
            continue

        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        try:
            if cmd in ("/quit", "/exit"):
                await ui.print_line("Shutting down...", show_prompt=False)
                break

            elif cmd == "/help":
                await ui.print_line(HELP_TEXT)

            elif cmd == "/me":
                addrs = "\n  ".join(node.get_shareable_addrs())
                await ui.print_line(
                    f"Nickname : {node.nickname}\n"
                    f"Peer ID  : {node.peer_id_str}\n"
                    f"Addresses:\n  {addrs}"
                )

            elif cmd == "/nick":
                if not rest:
                    await ui.print_line("Usage: /nick <new_nickname>")
                else:
                    await node.set_nickname(rest)
                    refresh_prompt()
                    await ui.print_line(f"Nickname updated to '{node.nickname}' and published to DHT.")

            elif cmd == "/discover":
                await ui.print_line("Querying Kademlia DHT for peers...", show_prompt=False)
                peers = await node.discover_peers()
                await ui.print_line(f"Discovery complete. Known peers: {len(peers)}")

            elif cmd == "/lookup":
                if not rest:
                    await ui.print_line("Usage: /lookup <nickname>")
                else:
                    rec = await node.lookup_by_nickname(rest)
                    if rec is None:
                        await ui.print_line(f"No DHT record found for nickname '{rest}'.")
                    else:
                        await ui.print_line(
                            f"Found '{rec.nickname}' -> {rec.peer_id} (addr: {rec.last_multiaddr or 'unknown'})"
                        )

            elif cmd == "/connect":
                if not rest:
                    await ui.print_line("Usage: /connect <multiaddr>")
                else:
                    rec = await node.connect_multiaddr(rest)
                    label = rec.nickname or rec.peer_id
                    await ui.print_line(f"Connected to {label} ({rec.peer_id}).")

            elif cmd == "/peers":
                peers = node.storage.list_peers()
                connected = {p.to_string() for p in node.host.get_connected_peers()}
                outbox_counts = node.storage.get_outbox_counts()
                if not peers:
                    await ui.print_line("No peers known yet. Try /discover or /connect <multiaddr>.")
                else:
                    lines = ["Known peers:"]
                    for p in peers:
                        status = "online" if p.peer_id in connected else "offline"
                        nick = p.nickname or "<unknown>"
                        q = outbox_counts.get(p.peer_id, 0)
                        q_str = f" | queued: {q}" if q else ""
                        lines.append(f"  - {nick:16s} | {status:7s} | {p.peer_id}{q_str}")
                    await ui.print_line("\n".join(lines))

            elif cmd == "/chat":
                if not rest:
                    active_target = None
                    refresh_prompt()
                    await ui.print_line("Cleared active chat target.")
                else:
                    rec = await node.resolve_target(rest)
                    active_target = rec.nickname or rec.peer_id
                    refresh_prompt()
                    await ui.print_line(f"Active 1-on-1 chat set to {active_target} ({rec.peer_id}).")

            elif cmd == "/msg":
                msg_parts = rest.split(maxsplit=1)
                if len(msg_parts) < 2:
                    await ui.print_line("Usage: /msg <nick|peer_id> <message>")
                else:
                    await _handle_send(node, ui, msg_parts[0], msg_parts[1])

            elif cmd == "/history":
                args = shlex.split(rest) if rest else []
                if not args:
                    await ui.print_line("Usage: /history <nick|peer_id> [limit]")
                else:
                    limit = int(args[1]) if len(args) > 1 else 50
                    rec = await node.resolve_target(args[0])
                    msgs = node.storage.get_history(rec.peer_id, limit=limit)
                    if not msgs:
                        await ui.print_line(f"No message history with {rec.nickname or rec.peer_id}.")
                    else:
                        out = [f"History with {rec.nickname or rec.peer_id} ({len(msgs)} msgs):"]
                        for m in msgs:
                            who = "you" if m.direction == "out" else m.sender_nick
                            tag = f" [{m.status}]" if m.direction == "out" else ""
                            out.append(f"  [{m.created_at}] {who}: {m.body}{tag}")
                        await ui.print_line("\n".join(out))

            elif cmd == "/queue":
                items = node.storage.get_all_outbox()
                if not items:
                    await ui.print_line("Offline message queue is empty.")
                else:
                    out = [f"Queued offline messages ({len(items)}):"]
                    for item in items:
                        rec = node.storage.get_peer(item.recipient_id)
                        label = rec.nickname if rec and rec.nickname else item.recipient_id[:14]
                        err = f" ({item.last_error})" if item.last_error else ""
                        out.append(
                            f"  - to {label}: \"{item.body}\" | attempts={item.attempts}{err}"
                        )
                    await ui.print_line("\n".join(out))

            elif cmd == "/retry":
                await ui.print_line("Retrying queued messages...", show_prompt=False)
                delivered = await node.flush_all_outbox(force=True)
                await ui.print_line(f"Retry pass finished. Delivered {delivered} message(s).")

            elif cmd == "/passwd":
                current_pw = await ui.prompt_secret("Current password: ")
                if not verify_profile_password(node.data_dir, current_pw):
                    await ui.print_line("Incorrect current password.")
                    continue
                new_pw = await ui.prompt_secret(
                    f"New password (min {MIN_PASSWORD_LEN} chars): "
                )
                if len(new_pw) < MIN_PASSWORD_LEN:
                    await ui.print_line(
                        f"Password must be at least {MIN_PASSWORD_LEN} characters."
                    )
                    continue
                confirm_pw = await ui.prompt_secret("Confirm new password: ")
                if new_pw != confirm_pw:
                    await ui.print_line("Passwords do not match.")
                    continue
                set_profile_password(node.data_dir, new_pw)
                await ui.print_line("Profile password updated.")

            else:
                await ui.print_line(f"Unknown command '{cmd}'. Type /help for commands.")
        except Exception as exc:
            await ui.print_line(f"Error: {exc}")


async def _handle_send(node: ChatNode, ui: TerminalUI, target: str, text: str) -> None:
    msg = await node.send_private_message(target, text)
    rec = node.storage.get_peer(msg.peer_id)
    label = rec.nickname if rec and rec.nickname else msg.peer_id[:12]
    if msg.status == "delivered":
        await ui.print_line(f"[{msg.created_at}] you -> {label}: {msg.body} [delivered]")
    else:
        await ui.print_line(
            f"[{msg.created_at}] you -> {label}: {msg.body} [queued offline]"
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="1-on-1 CLI P2P chat using py-libp2p and Kademlia DHT (Python 3.13+)"
    )
    parser.add_argument(
        "-p", "--port", type=int, default=0, help="TCP listen port (0 = random free port)"
    )
    parser.add_argument(
        "--profile",
        type=str,
        default="default",
        help="Local identity profile name (persists Peer ID, history, and offline queue)",
    )
    parser.add_argument(
        "-n", "--nick",
        type=str,
        default=None,
        help="Human-readable nickname (defaults to saved nickname or profile name)",
    )
    parser.add_argument(
        "-b", "--bootstrap",
        action="append",
        default=[],
        help="Bootstrap peer multiaddr (can be passed multiple times)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Custom storage directory (default: ~/.local/share/p2pchat/<profile>)",
    )
    parser.add_argument("--debug", action="store_true", help="Enable verbose libp2p console logging")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    data_dir = args.data_dir or (Path.home() / ".local" / "share" / "p2pchat" / args.profile)

    try:
        authorize_profile(data_dir, args.profile)
    except (PermissionError, KeyboardInterrupt, EOFError) as exc:
        if isinstance(exc, PermissionError):
            print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    try:
        with ProfileLock(data_dir / "profile.lock", args.profile):
            _configure_logging(data_dir, args.debug)
            ansi_enabled = _enable_ansi_support()
            ui = TerminalUI(ansi_enabled=ansi_enabled)

            node = ChatNode(
                profile_name=args.profile,
                nickname=args.nick,
                port=args.port,
                bootstrap_addrs=args.bootstrap,
                data_dir=data_dir,
                on_event=ui.print_line,
            )

            try:
                trio.run(node.run, lambda n, nursery: run_cli(n, nursery, ui))
            except KeyboardInterrupt:
                pass
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()