"""Small Tkinter frontend demonstrating the UI-independent ChatEngine API.

Run with ``python -m safechat.ui.tkinter_demo``. Enter a peer id or a dialable
multiaddr, connect, then use the message box to send DMs. Incoming DMs are
rendered in the window and become the active reply target.
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Any

from safechat.config import parse_cli_args
from safechat.engine import (
    ChatEngine,
    DiscoveryStatusEvent,
    ErrorEvent,
    MessageEvent,
    PeerDownEvent,
    PeerUpEvent,
    Subscription,
    TopicEvent,
)

log = logging.getLogger(__name__)


def _event_text(event: object) -> str | None:
    """Convert an engine event to one line of display text."""
    if isinstance(event, MessageEvent):
        who = "you" if event.direction == "out" else (event.nickname or event.peer_id)
        stamp = f"{event.timestamp:.0f}"
        return f"[{stamp}] {who}: {event.text}"
    if isinstance(event, PeerUpEvent):
        label = f" ({event.nickname})" if event.nickname else ""
        return f"Peer connected: {event.peer_id}{label}"
    if isinstance(event, PeerDownEvent):
        return f"Peer disconnected: {event.peer_id}"
    if isinstance(event, TopicEvent):
        action = "joined" if event.joined else "left"
        return f"Topic {event.topic}: {action}"
    if isinstance(event, DiscoveryStatusEvent):
        return f"Discovery: {event.message}"
    if isinstance(event, ErrorEvent):
        return f"Error: {event.error}"
    return None


class TkinterDemo:
    """A minimal event-driven Tk UI over a running :class:`ChatEngine`."""

    def __init__(self, root: Any, engine: ChatEngine) -> None:
        import tkinter as tk
        from tkinter import scrolledtext, ttk

        self.root = root
        self.engine = engine
        self.subscription: Subscription = engine.subscribe()
        self._active_peer: str | None = None
        self._background_results: queue.Queue[tuple[str, str | None]] = queue.Queue()
        self._closed = False

        root.title("safechat — Tkinter demo")
        root.geometry("760x520")
        root.protocol("WM_DELETE_WINDOW", self.close)

        container = ttk.Frame(root, padding=8)
        container.pack(fill=tk.BOTH, expand=True)
        self.transcript = scrolledtext.ScrolledText(
            container, state=tk.DISABLED, wrap=tk.WORD, height=20
        )
        self.transcript.pack(fill=tk.BOTH, expand=True)

        connect_row = ttk.Frame(container)
        connect_row.pack(fill=tk.X, pady=(8, 4))
        ttk.Label(connect_row, text="Peer ID / multiaddr:").pack(side=tk.LEFT)
        self.peer_entry = ttk.Entry(connect_row)
        self.peer_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.connect_button = ttk.Button(
            connect_row, text="Connect / Open DM", command=self.connect
        )
        self.connect_button.pack(side=tk.RIGHT)

        send_row = ttk.Frame(container)
        send_row.pack(fill=tk.X)
        self.message_entry = ttk.Entry(send_row)
        self.message_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.message_entry.bind("<Return>", self.send)
        ttk.Button(send_row, text="Send", command=self.send).pack(
            side=tk.RIGHT, padx=(6, 0)
        )

        self._append(
            f"Local peer: {engine.peer_id or '(starting)'}\n"
            "Enter a peer id or /ip4/.../tcp/.../p2p/<peer-id> to start a DM."
        )
        self.root.after(100, self._poll)

    def _append(self, text: str) -> None:
        self.transcript.configure(state="normal")
        self.transcript.insert("end", text.rstrip() + "\n")
        self.transcript.see("end")
        self.transcript.configure(state="disabled")

    def _run_background(self, action: str, operation) -> None:
        def run() -> None:
            try:
                result = operation()
            except Exception as exc:
                log.debug("Tkinter %s failed", action, exc_info=True)
                self._background_results.put((f"{action} failed: {exc}", None))
            else:
                self._background_results.put((f"{action} complete", result))

        threading.Thread(target=run, name=f"safechat-tk-{action}", daemon=True).start()

    def connect(self) -> None:
        target = self.peer_entry.get().strip()
        if not target:
            self._append("Enter a peer id or multiaddr first.")
            return

        def operation() -> str:
            if "/p2p/" in target:
                peer_id = target.rsplit("/p2p/", 1)[1]
                self.engine.connect(target).result(timeout=20)
            else:
                peer_id = target
            self.engine.open_dm(peer_id).result(timeout=20)
            return peer_id

        self._run_background("Connect / open DM", operation)

    def send(self, _event: object = None) -> None:
        text = self.message_entry.get().strip()
        if not text:
            return
        if self._active_peer is None:
            self._append("Open a DM first by entering a peer id or multiaddr.")
            return
        peer_id = self._active_peer
        self.message_entry.delete(0, "end")
        self._run_background(
            "Send",
            lambda: (
                self.engine.send_dm(peer_id, text).result(timeout=20),
                peer_id,
            )[1],
        )

    def _poll(self) -> None:
        if self._closed:
            return
        while True:
            event = self.subscription.poll()
            if event is None:
                break
            if isinstance(event, MessageEvent) and event.direction == "in" and not event.topic:
                self._active_peer = event.peer_id
                self.peer_entry.delete(0, "end")
                self.peer_entry.insert(0, event.peer_id)
            line = _event_text(event)
            if line:
                self._append(line)

        while True:
            try:
                message, peer_id = self._background_results.get_nowait()
            except queue.Empty:
                break
            if peer_id is not None:
                self._active_peer = peer_id
                self.peer_entry.delete(0, "end")
                self.peer_entry.insert(0, peer_id)
            self._append(message)
        self.root.after(100, self._poll)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.subscription.close()
        self.engine.stop(wait=False)
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    """Start the standalone Tkinter demo using the shared CLI flags."""
    import tkinter as tk

    config = parse_cli_args(argv)
    engine = ChatEngine(config).start()
    root = tk.Tk()
    TkinterDemo(root, engine)
    try:
        root.mainloop()
    finally:
        if engine.is_running:
            engine.stop(wait=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
