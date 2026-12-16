"""Graphical Tkinter frontend for safechat.

Run with ``python -m safechat.ui.tkinter_demo``. DMs, topics, and known peers
are navigated from the left sidebar; the right pane shows the active chat.
"""

from __future__ import annotations

import logging
import queue
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from safechat.config import parse_cli_args
from safechat.discovery import DiscoveredPeer
from safechat.engine import (
    ChatEngine,
    DiscoveryStatusEvent,
    ErrorEvent,
    HistoryEntry,
    MessageEvent,
    PeerDiscoveredEvent,
    PeerDownEvent,
    PeerInfo,
    PeerUpEvent,
    Subscription,
    TopicEvent,
)

log = logging.getLogger(__name__)

NAV_TABS = ("DMs", "Topics", "Peers")
MIN_PEER_PREFIX_LEN = 10
AUTO_DISCOVERY_INTERVAL_MS = 60_000


@dataclass
class KnownPeer:
    peer_id: str
    nickname: str | None = None
    multiaddrs: tuple[str, ...] = ()
    source: str = "unknown"
    connected: bool = False
    dm_open: bool = False


def _short_peer_id(peer_id: str) -> str:
    if len(peer_id) <= 18:
        return peer_id
    return f"{peer_id[:10]}...{peer_id[-4:]}"


def _event_text(event: object) -> str | None:
    """Format events for the chat transcript; ignore undecryptable payloads."""
    if isinstance(event, MessageEvent):
        if event.undecryptable:
            return None
        stamp = f"[{event.timestamp:.0f}]"
        if event.topic:
            arrow = "->" if event.direction == "out" else "<-"
            sender = "you" if event.direction == "out" else (
                event.nickname or _short_peer_id(event.peer_id)
            )
            return f"{stamp} #{event.topic} {arrow} {sender}: {event.text}"
        arrow = "->" if event.direction == "out" else "<-"
        sender = "you" if event.direction == "out" else (
            event.nickname or _short_peer_id(event.peer_id)
        )
        return f"{stamp} {arrow} {sender}: {event.text}"
    if isinstance(event, PeerUpEvent):
        name = f" ({event.nickname})" if event.nickname else ""
        return f"Peer connected: {_short_peer_id(event.peer_id)}{name}"
    if isinstance(event, PeerDownEvent):
        return f"Peer disconnected: {_short_peer_id(event.peer_id)}"
    if isinstance(event, TopicEvent):
        action = "joined" if event.joined else "left"
        return f"Topic {event.topic!r}: {action}"
    if isinstance(event, DiscoveryStatusEvent):
        return f"Discovery: {event.message}"
    if isinstance(event, ErrorEvent):
        return f"Error: {event.error}"
    return None


class TkinterDemo:
    """A GUI frontend over the thread-safe :class:`ChatEngine` API."""

    def __init__(self, root: Any, engine: ChatEngine) -> None:
        import tkinter as tk
        from tkinter import messagebox, scrolledtext, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.root = root
        self.engine = engine
        self.subscription: Subscription = engine.subscribe()
        self._closed = False
        self._nickname = engine.nickname or ""
        self._known_peers: dict[str, KnownPeer] = {}
        self._dm_ids: list[str] = []
        self._topics: list[str] = []
        self._chat_logs: dict[str, list[str]] = {}
        self._active_peer: str | None = None
        self._active_topic: str | None = None
        self._selected_peer_id_value: str | None = None
        self._discovery_inflight = False
        self._bootstrap_ids = {
            addr.rsplit("/p2p/", 1)[1]
            for addr in engine.config.bootstrap_nodes
            if "/p2p/" in addr
        }
        self._background_results: queue.Queue[
            tuple[str, Any, Callable[[Any], None] | None, Exception | None]
        ] = queue.Queue()

        root.title("safechat")
        root.geometry("1120x720")
        root.minsize(850, 560)
        root.protocol("WM_DELETE_WINDOW", self.close)

        self._build_widgets(scrolledtext)
        self._show_tab("Peers")
        self._append(
            "Automatic discovery is running. Select a peer to start a DM, "
            "or join a topic from the Topics tab."
        )
        self._run_background(
            "Load chats",
            self._load_initial_state,
            self._accept_initial_state,
        )
        self.root.after(100, self._poll)
        self.root.after(500, self._automatic_discover)

    # -- layout ------------------------------------------------------------

    def _build_widgets(self, scrolledtext: Any) -> None:
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill=tk.BOTH, expand=True)

        identity_bar = ttk.Frame(outer)
        identity_bar.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(identity_bar, text="Nickname").pack(side=tk.LEFT)
        self.nickname_entry = ttk.Entry(identity_bar, width=20)
        self.nickname_entry.insert(0, self._nickname)
        self.nickname_entry.pack(side=tk.LEFT, padx=(5, 6))
        ttk.Button(identity_bar, text="Set", command=self.set_nickname).pack(
            side=tk.LEFT
        )
        ttk.Label(identity_bar, text="Your peer ID").pack(side=tk.LEFT, padx=(16, 5))
        self.identity_id_entry = ttk.Entry(identity_bar, width=54)
        self.identity_id_entry.insert(0, self.engine.peer_id or "")
        self.identity_id_entry.configure(state="readonly")
        self.identity_id_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(identity_bar, text="Copy ID", command=self.copy_identity_id).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(identity_bar, text="Addresses", command=self.show_addresses).pack(
            side=tk.LEFT, padx=(5, 0)
        )
        ttk.Button(identity_bar, text="Help", command=self.show_help).pack(
            side=tk.LEFT, padx=(5, 0)
        )

        body = ttk.Frame(outer)
        body.pack(fill=tk.BOTH, expand=True)
        sidebar = ttk.Frame(body, width=385)
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)

        sidebar_content = ttk.Frame(sidebar)
        sidebar_content.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._tab_views: dict[str, Any] = {}
        for name in NAV_TABS:
            self._tab_views[name] = ttk.Frame(sidebar_content, padding=(7, 0, 4, 0))
        self._build_dms_tab(self._tab_views["DMs"])
        self._build_topics_tab(self._tab_views["Topics"])
        self._build_peers_tab(self._tab_views["Peers"])

        tab_bar = ttk.Frame(sidebar, padding=(0, 0, 6, 0))
        tab_bar.pack(side=tk.LEFT, fill=tk.Y, before=sidebar_content)
        self._tab_buttons: dict[str, Any] = {}
        for name in NAV_TABS:
            button = ttk.Button(
                tab_bar,
                text=name,
                command=lambda selected=name: self._show_tab(selected),
                width=9,
            )
            button.pack(fill=tk.X, pady=(0, 4))
            self._tab_buttons[name] = button

        ttk.Separator(body, orient=tk.VERTICAL).pack(
            side=tk.LEFT, fill=tk.Y, padx=(0, 8)
        )

        chat = ttk.Frame(body)
        chat.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.chat_title_var = tk.StringVar(value="Select a DM or topic")
        ttk.Label(
            chat, textvariable=self.chat_title_var, anchor=tk.W,
            font=("TkDefaultFont", 11, "bold"),
        ).pack(fill=tk.X, pady=(0, 6))
        self.transcript = scrolledtext.ScrolledText(
            chat, state=tk.DISABLED, wrap=tk.WORD, height=20
        )
        self.transcript.pack(fill=tk.BOTH, expand=True)

        chat_actions = ttk.Frame(chat)
        chat_actions.pack(fill=tk.X, pady=(6, 4))
        ttk.Button(chat_actions, text="History", command=self.show_history).pack(
            side=tk.LEFT
        )
        self.message_entry = ttk.Entry(chat_actions)
        self.message_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        self.message_entry.bind("<Return>", self.send_message)
        ttk.Button(chat_actions, text="Send", command=self.send_message).pack(
            side=tk.RIGHT
        )

    def _build_dms_tab(self, frame: Any) -> None:
        ttk = self.ttk
        ttk.Label(frame, text="Direct messages").pack(anchor="w", pady=(5, 4))
        list_frame, self.dm_listbox = self._make_listbox(frame)
        list_frame.pack(fill=self.tk.BOTH, expand=True)
        self.dm_listbox.bind("<Double-Button-1>", lambda _event: self.open_selected_dm())
        actions = ttk.Frame(frame)
        actions.pack(fill=self.tk.X, pady=(6, 0))
        ttk.Button(actions, text="Open", command=self.open_selected_dm).pack(
            side=self.tk.LEFT
        )
        ttk.Button(actions, text="History", command=self.show_history).pack(
            side=self.tk.LEFT, padx=(5, 0)
        )
        ttk.Button(actions, text="Disconnect", command=self.disconnect_selected_dm).pack(
            side=self.tk.RIGHT
        )

    def _build_topics_tab(self, frame: Any) -> None:
        ttk = self.ttk
        ttk.Label(frame, text="Group topics").pack(anchor="w", pady=(5, 4))
        list_frame, self.topic_listbox = self._make_listbox(frame)
        list_frame.pack(fill=self.tk.BOTH, expand=True)
        self.topic_listbox.bind(
            "<Double-Button-1>", lambda _event: self.open_selected_topic()
        )
        self.topic_listbox.bind(
            "<<ListboxSelect>>", self.activate_selected_topic
        )
        actions = ttk.Frame(frame)
        actions.pack(fill=self.tk.X, pady=(6, 0))
        ttk.Button(actions, text="Open", command=self.open_selected_topic).pack(
            side=self.tk.LEFT
        )
        ttk.Button(actions, text="Join…", command=self.join_topic_dialog).pack(
            side=self.tk.LEFT, padx=(5, 0)
        )
        ttk.Button(actions, text="Leave", command=self.leave_selected_topic).pack(
            side=self.tk.RIGHT
        )
        ttk.Button(actions, text="History", command=self.show_history).pack(
            side=self.tk.RIGHT, padx=(0, 5)
        )

    def _build_peers_tab(self, frame: Any) -> None:
        ttk = self.ttk
        ttk.Label(frame, text="Known peers").pack(anchor="w", pady=(5, 4))
        search_row = ttk.Frame(frame)
        search_row.pack(fill=self.tk.X)
        ttk.Label(search_row, text="Search").pack(side=self.tk.LEFT)
        self.peer_search_var = self.tk.StringVar()
        search = ttk.Entry(search_row, textvariable=self.peer_search_var)
        search.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True, padx=(5, 0))
        self.peer_search_var.trace_add("write", self._on_peer_search)

        self.discovery_status_var = self.tk.StringVar(
            value="Automatic discovery starting…" if self.engine.config.enable_discovery
            else "Discovery disabled"
        )
        ttk.Label(
            frame, textvariable=self.discovery_status_var, wraplength=320
        ).pack(anchor="w", pady=(4, 2))
        ttk.Button(
            frame, text="Discover now", command=self.discover_manually
        ).pack(anchor="w", pady=(0, 5))

        peer_list = ttk.Frame(frame)
        peer_list.pack(fill=self.tk.BOTH, expand=True)
        self.peer_rows_canvas = self.tk.Canvas(peer_list, highlightthickness=0)
        peer_scrollbar = ttk.Scrollbar(
            peer_list, orient=self.tk.VERTICAL, command=self.peer_rows_canvas.yview
        )
        self.peer_rows_canvas.configure(yscrollcommand=peer_scrollbar.set)
        self.peer_rows_frame = ttk.Frame(self.peer_rows_canvas)
        self.peer_rows_window = self.peer_rows_canvas.create_window(
            (0, 0), window=self.peer_rows_frame, anchor="nw"
        )
        self.peer_rows_frame.bind(
            "<Configure>",
            lambda _event: self.peer_rows_canvas.configure(
                scrollregion=self.peer_rows_canvas.bbox("all")
            ),
        )
        self.peer_rows_canvas.bind(
            "<Configure>",
            lambda event: self.peer_rows_canvas.itemconfigure(
                self.peer_rows_window, width=event.width
            ),
        )
        self.peer_rows_canvas.pack(side=self.tk.LEFT, fill=self.tk.BOTH, expand=True)
        peer_scrollbar.pack(side=self.tk.RIGHT, fill=self.tk.Y)

        ttk.Label(frame, text="Full peer ID").pack(anchor="w", pady=(5, 1))
        self.selected_peer_id_entry = ttk.Entry(frame, state="readonly")
        self.selected_peer_id_entry.pack(fill=self.tk.X)
        self.selected_peer_addr_var = self.tk.StringVar(value="")
        ttk.Label(
            frame, textvariable=self.selected_peer_addr_var, wraplength=320
        ).pack(anchor="w", pady=(2, 4))
        ttk.Separator(frame, orient=self.tk.HORIZONTAL).pack(fill=self.tk.X, pady=4)
        ttk.Label(frame, text="Connect by multiaddr").pack(anchor="w", pady=(2, 2))
        connect_row = ttk.Frame(frame)
        connect_row.pack(fill=self.tk.X)
        self.multiaddr_entry = ttk.Entry(connect_row)
        self.multiaddr_entry.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True)
        ttk.Button(
            connect_row, text="Connect", command=self.connect_multiaddr
        ).pack(side=self.tk.RIGHT, padx=(5, 0))

    def _make_listbox(self, parent: Any) -> tuple[Any, Any]:
        tk, ttk = self.tk, self.ttk
        frame = ttk.Frame(parent)
        listbox = tk.Listbox(frame, exportselection=False)
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=listbox.yview)
        listbox.configure(yscrollcommand=scrollbar.set)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        return frame, listbox

    def _show_tab(self, name: str) -> None:
        for view in self._tab_views.values():
            view.pack_forget()
        self._tab_views[name].pack(fill=self.tk.BOTH, expand=True)
        self._active_tab = name

    # -- models / widget refresh -------------------------------------------

    def _upsert_peer(
        self,
        peer_id: str,
        *,
        nickname: str | None = None,
        multiaddrs: tuple[str, ...] = (),
        source: str | None = None,
        connected: bool | None = None,
        dm_open: bool | None = None,
    ) -> KnownPeer:
        peer = self._known_peers.get(peer_id)
        if peer is None:
            peer = KnownPeer(peer_id=peer_id)
            self._known_peers[peer_id] = peer
        if nickname:
            peer.nickname = nickname
        if multiaddrs:
            peer.multiaddrs = tuple(dict.fromkeys(peer.multiaddrs + multiaddrs))
        if source and (peer.source == "unknown" or source != "connected"):
            peer.source = source
        if connected is not None:
            peer.connected = connected
        if dm_open is not None:
            peer.dm_open = dm_open
        self._refresh_peer_tree()
        return peer

    def _accept_peer_rows(self, peers: list[PeerInfo]) -> None:
        for row in peers:
            if row.is_bootstrap:
                continue
            record = self._upsert_peer(
                row.peer_id,
                nickname=row.nickname,
                multiaddrs=(row.multiaddr,) if row.multiaddr else (),
                source="connected",
                connected=True,
                dm_open=row.dm_open,
            )
            if row.dm_open and row.peer_id not in self._dm_ids:
                self._dm_ids.append(row.peer_id)
            if record.dm_open and row.peer_id not in self._dm_ids:
                self._dm_ids.append(row.peer_id)
        self._refresh_dm_list()

    def _accept_discovery(self, peers: list[DiscoveredPeer]) -> None:
        for found in peers:
            if found.peer_id in self._bootstrap_ids:
                continue
            self._upsert_peer(
                found.peer_id,
                multiaddrs=found.multiaddrs,
                source=found.source,
            )
        self.discovery_status_var.set(
            f"Discovery found {sum(p.peer_id not in self._bootstrap_ids for p in peers)} peer(s)."
        )

    def _load_initial_state(
        self,
    ) -> tuple[list[PeerInfo], list[str], list[tuple[str, str | None]]]:
        peers = self.engine.list_peers().result(timeout=10)
        topics = self.engine.list_topics().result(timeout=10)
        offline_dms: list[tuple[str, str | None]] = []
        saved_nicknames = self.engine.history_peer_nicknames().result(timeout=10)
        for peer_id in self.engine.history_peers().result(timeout=10):
            entries = self.engine.history(peer_id, "dm", limit=100).result(timeout=10)
            nickname = next(
                (entry.nickname for entry in reversed(entries) if entry.nickname),
                saved_nicknames.get(peer_id),
            )
            offline_dms.append((peer_id, nickname))
        return peers, topics, offline_dms

    def _accept_initial_state(
        self,
        result: tuple[list[PeerInfo], list[str], list[tuple[str, str | None]]],
    ) -> None:
        peers, topics, offline_dms = result
        self._accept_peer_rows(peers)
        self._topics = list(topics)
        for peer_id, nickname in offline_dms:
            peer = self._known_peers.get(peer_id)
            if peer is None:
                self._upsert_peer(
                    peer_id, nickname=nickname, source="history", connected=False
                )
            elif nickname and not peer.nickname:
                peer.nickname = nickname
            if peer_id not in self._dm_ids:
                self._dm_ids.append(peer_id)
        self._refresh_topic_list()
        self._refresh_dm_list()

    def _refresh_peer_tree(self) -> None:
        if not hasattr(self, "peer_rows_frame"):
            return
        query = self.peer_search_var.get().strip().casefold()
        for row in self.peer_rows_frame.winfo_children():
            row.destroy()
        visible_ids: set[str] = set()
        for peer_id, peer in sorted(
            self._known_peers.items(),
            key=lambda item: ((item[1].nickname or "").casefold(), item[0]),
        ):
            if peer_id in self._bootstrap_ids:
                continue
            searchable = f"{peer.nickname or ''} {peer_id}".casefold()
            if query and query not in searchable:
                continue
            visible_ids.add(peer_id)
            row = self.ttk.Frame(self.peer_rows_frame, padding=(2, 4))
            label = self.ttk.Label(
                row,
                text=(
                    f"{peer.nickname or '(no nick yet)'}\n"
                    f"{_short_peer_id(peer_id)} · {peer.source}"
                ),
                anchor=self.tk.W,
            )
            label.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True)
            label.bind(
                "<Button-1>",
                lambda _event, selected=peer_id: self._show_selected_peer(selected),
            )
            button_text = (
                "Open chat"
                if peer_id in self._dm_ids and not peer.connected and not peer.multiaddrs
                else "Start DM"
            )
            self.ttk.Button(
                row,
                text=button_text,
                command=lambda selected=peer_id: self._start_dm(selected),
            ).pack(side=self.tk.RIGHT, padx=(4, 0))
            row.pack(fill=self.tk.X, anchor=self.tk.W)
        if self._selected_peer_id_value not in visible_ids:
            self._selected_peer_id_value = None
            self._set_entry(self.selected_peer_id_entry, "")
            self.selected_peer_addr_var.set("")

    def _refresh_dm_list(self) -> None:
        if not hasattr(self, "dm_listbox"):
            return
        self.dm_listbox.delete(0, self.tk.END)
        self._dm_ids = [
            peer_id for peer_id in self._dm_ids
            if peer_id in self._known_peers
        ]
        for peer_id in self._dm_ids:
            peer = self._known_peers[peer_id]
            nickname = peer.nickname or "(no nick yet)"
            state = "connected" if peer.connected else "offline"
            self.dm_listbox.insert(
                self.tk.END, f"{nickname} — {_short_peer_id(peer_id)} ({state})"
            )

    def _refresh_topic_list(self) -> None:
        if not hasattr(self, "topic_listbox"):
            return
        self.topic_listbox.delete(0, self.tk.END)
        for topic in self._topics:
            self.topic_listbox.insert(self.tk.END, topic)

    def _on_peer_search(self, *_args: Any) -> None:
        self._refresh_peer_tree()

    def _show_selected_peer(self, peer_id: str) -> None:
        self._selected_peer_id_value = peer_id
        self._set_entry(self.selected_peer_id_entry, peer_id)
        peer = self._known_peers.get(peer_id)
        self.selected_peer_addr_var.set(
            peer.multiaddrs[0] if peer and peer.multiaddrs else ""
        )

    def _set_entry(self, entry: Any, value: str) -> None:
        entry.configure(state="normal")
        entry.delete(0, self.tk.END)
        entry.insert(0, value)
        entry.configure(state="readonly")

    def _append(self, text: str) -> None:
        self.transcript.configure(state="normal")
        self.transcript.insert(self.tk.END, text.rstrip() + "\n")
        self.transcript.see(self.tk.END)
        self.transcript.configure(state="disabled")

    # -- peer and conversation actions -------------------------------------

    def _selected_peer_id(self) -> str | None:
        return self._selected_peer_id_value

    def start_selected_dm(self) -> None:
        peer_id = self._selected_peer_id()
        if peer_id:
            self._start_dm(peer_id)

    def _selected_dm_id(self) -> str | None:
        selection = self.dm_listbox.curselection()
        if not selection:
            return None
        index = selection[0]
        return self._dm_ids[index] if index < len(self._dm_ids) else None

    def open_selected_dm(self) -> None:
        peer_id = self._selected_dm_id()
        if peer_id:
            self._start_dm(peer_id)

    def _start_dm(self, peer_id: str) -> None:
        peer = self._known_peers.get(peer_id)

        def operation() -> tuple[str | None, bool, str | None]:
            nickname = peer.nickname if peer else None
            if peer and peer.connected:
                try:
                    nickname = self.engine.open_dm(peer_id).result(timeout=30) or nickname
                    return nickname, True, None
                except Exception as exc:
                    return nickname, False, str(exc)
            if peer and peer.multiaddrs:
                try:
                    self.engine.connect(peer.multiaddrs[0]).result(timeout=15)
                    nickname = self.engine.open_dm(peer_id).result(timeout=15) or nickname
                    return nickname, True, None
                except Exception as exc:
                    return nickname, False, str(exc)
            # Saved DM with no current route: enter its local conversation so
            # history remains accessible while the remote peer is offline.
            return nickname, False, None

        def opened(result: tuple[str | None, bool, str | None]) -> None:
            nickname, online, connection_error = result
            self._upsert_peer(
                peer_id,
                nickname=nickname,
                connected=online,
                dm_open=online,
            )
            if peer_id not in self._dm_ids:
                self._dm_ids.append(peer_id)
            self._active_peer = peer_id
            self._active_topic = None
            self._show_tab("DMs")
            self._refresh_dm_list()
            self._refresh_active_chat()
            if online:
                self._append(f"DM opened with {nickname or _short_peer_id(peer_id)}")
            else:
                self._append(
                    f"Opened saved chat with {nickname or _short_peer_id(peer_id)} "
                    "(peer offline; history is available)."
                )
                if connection_error:
                    log.debug("could not connect to saved peer %s: %s", peer_id, connection_error)
            self.show_history()

        self._run_background("Open DM", operation, opened)

    def connect_multiaddr(self) -> None:
        multiaddr = self.multiaddr_entry.get().strip()
        if not multiaddr or "/p2p/" not in multiaddr:
            self._append("Enter a full multiaddr ending in /p2p/<peer-id>.")
            return
        peer_id = multiaddr.rsplit("/p2p/", 1)[1]

        def connected(_result: Any) -> None:
            self._upsert_peer(
                peer_id,
                multiaddrs=(multiaddr,),
                source="manual",
                connected=True,
            )
            self._append(f"Connected to {_short_peer_id(peer_id)}")

        self._run_background(
            "Connect",
            lambda: self.engine.connect(multiaddr).result(timeout=30),
            connected,
        )

    def disconnect_selected_dm(self) -> None:
        peer_id = self._selected_dm_id()
        if not peer_id:
            return

        def disconnected(_result: Any) -> None:
            self._upsert_peer(peer_id, connected=False, dm_open=False)
            if self._active_peer == peer_id:
                self._active_peer = None
                self._refresh_active_chat()
            self._refresh_dm_list()
            self._append(f"Disconnected from {_short_peer_id(peer_id)}")

        self._run_background(
            "Disconnect",
            lambda: self.engine.disconnect(peer_id).result(timeout=15),
            disconnected,
        )

    def _set_active_topic(self, topic: str) -> None:
        self._active_topic = topic
        self._active_peer = None
        self._show_tab("Topics")
        self._refresh_active_chat()

    def open_selected_topic(self) -> None:
        selection = self.topic_listbox.curselection()
        if selection:
            self._set_active_topic(self._topics[selection[0]])

    def activate_selected_topic(self, _event: object = None) -> None:
        selection = self.topic_listbox.curselection()
        if selection and selection[0] < len(self._topics):
            self._set_active_topic(self._topics[selection[0]])

    def join_topic_dialog(self) -> None:
        topic = self.simpledialog.askstring("Join topic", "Topic name:", parent=self.root)
        if not topic:
            return
        password = self.simpledialog.askstring(
            "Join topic", "Topic password:", show="*", parent=self.root
        )
        if not password:
            self._append("A non-empty topic password is required.")
            return

        def joined(joined_topic: str) -> None:
            if joined_topic not in self._topics:
                self._topics.append(joined_topic)
                self._topics.sort()
            self._refresh_topic_list()
            self._set_active_topic(joined_topic)
            self._append(
                f"Joined {joined_topic!r} — all members must use the same password."
            )

        self._run_background(
            "Join topic",
            lambda: self.engine.join(topic, password).result(timeout=30),
            joined,
        )

    def leave_selected_topic(self) -> None:
        selection = self.topic_listbox.curselection()
        if not selection:
            return
        topic = self._topics[selection[0]]

        def left(was_joined: bool) -> None:
            if was_joined and topic in self._topics:
                self._topics.remove(topic)
                self._refresh_topic_list()
            if was_joined and self._active_topic == topic:
                self._active_topic = None
                self._refresh_active_chat()
            self._append(f"{'Left' if was_joined else 'Not joined:'} {topic!r}")

        self._run_background(
            "Leave topic",
            lambda: self.engine.leave(topic).result(timeout=15),
            left,
        )

    def _refresh_active_chat(self) -> None:
        if self._active_peer:
            peer = self._known_peers.get(self._active_peer)
            name = peer.nickname if peer and peer.nickname else _short_peer_id(self._active_peer)
            self.chat_title_var.set(f"Direct message — {name}")
            key = f"dm:{self._active_peer}"
        elif self._active_topic:
            self.chat_title_var.set(f"Group topic — {self._active_topic}")
            key = f"topic:{self._active_topic}"
        else:
            self.chat_title_var.set("Select a DM or topic")
            key = ""
        self._clear_transcript()
        for line in self._chat_logs.get(key, []):
            self._append(line)
        self._refresh_dm_list()
        self._refresh_topic_list()

    # -- profile, discovery, messages --------------------------------------

    def set_nickname(self) -> None:
        nickname = self.nickname_entry.get().strip()
        if not nickname:
            self._append("Nickname must not be empty.")
            return

        def saved(_result: Any) -> None:
            self._nickname = nickname
            self._refresh_status()
            self._append(f"Nickname set to {nickname}")

        self._run_background(
            "Set nickname",
            lambda: self.engine.set_nickname(nickname).result(timeout=10),
            saved,
        )

    def copy_identity_id(self) -> None:
        peer_id = self.engine.peer_id or ""
        if peer_id:
            self.root.clipboard_clear()
            self.root.clipboard_append(peer_id)
            self.discovery_status_var.set("Your full peer ID was copied.")

    def show_addresses(self) -> None:
        lines = list(self.engine.multiaddrs)
        if self.engine.dial_multiaddr:
            lines.append(self.engine.dial_multiaddr)
        self._append("Local addresses:\n" + "\n".join(lines or ["(none available)"]))

    def show_help(self) -> None:
        self.messagebox.showinfo(
            "safechat help",
            "Use the left sidebar to switch between DMs, Topics, and Peers.\n\n"
            "Peers: search by nickname or full peer ID, click Start DM on a peer, "
            "or enter a full multiaddr to connect directly. Discovery runs "
            "automatically; Discover now starts a manual lookup.\n\n"
            "Topics: join a topic with its shared password, select it to chat, "
            "and leave it when finished. All members must use the same password.\n\n"
            "The message field sends to the currently selected DM or topic. "
            "History shows the active conversation's saved messages.",
        )

    def _automatic_discover(self) -> None:
        if self._closed:
            return
        if self.engine.config.enable_discovery and not self._discovery_inflight:
            self._begin_discovery("Automatic discovery")
        self.root.after(AUTO_DISCOVERY_INTERVAL_MS, self._automatic_discover)

    def discover_manually(self) -> None:
        if not self.engine.config.enable_discovery:
            self.discovery_status_var.set("Discovery is disabled in this configuration.")
            return
        if self._discovery_inflight:
            self.discovery_status_var.set("Discovery is already running.")
            return
        self._begin_discovery("Manual discovery")

    def _begin_discovery(self, action: str) -> None:
        self._discovery_inflight = True
        self.discovery_status_var.set(f"{action} in progress…")
        self._run_background(
            action,
            lambda: self.engine.discover(timeout=10).result(timeout=30),
            self._accept_discovery,
        )

    def _accept_discovery(self, peers: list[DiscoveredPeer]) -> None:
        self._discovery_inflight = False
        for discovered in peers:
            if discovered.peer_id in self._bootstrap_ids:
                continue
            self._upsert_peer(
                discovered.peer_id,
                multiaddrs=discovered.multiaddrs,
                source=discovered.source,
            )
        count = sum(peer.peer_id not in self._bootstrap_ids for peer in peers)
        self.discovery_status_var.set(f"Known discovered peers: {count}")

    def show_history(self) -> None:
        if self._active_peer:
            conversation, kind = self._active_peer, "dm"
        elif self._active_topic:
            conversation, kind = self._active_topic, "group"
        else:
            self._append("Select a DM or topic to view its history.")
            return

        def render(entries: list[HistoryEntry]) -> None:
            if not entries:
                self._append("No history.")
                return
            key = (
                f"dm:{conversation}"
                if kind == "dm"
                else f"topic:{conversation}"
            )
            lines: list[str] = []
            for entry in entries:
                arrow = "->" if entry.direction == "out" else "<-"
                remote = self._known_peers.get(entry.peer_id or "")
                sender = "you" if entry.direction == "out" else (
                    entry.nickname
                    or (remote.nickname if remote else None)
                    or _short_peer_id(entry.peer_id or "")
                )
                if kind == "group":
                    lines.append(
                        f"[{entry.timestamp:.0f}] #{conversation} {arrow} "
                        f"{sender}: {entry.text}"
                    )
                else:
                    lines.append(
                        f"[{entry.timestamp:.0f}] {arrow} {sender}: {entry.text}"
                    )
            # Keep any live messages that arrived while the history read ran.
            for live_line in self._chat_logs.get(key, []):
                if live_line not in lines:
                    lines.append(live_line)
            self._chat_logs[key] = lines
            if self._conversation_key() == key:
                self._refresh_active_chat()

        self._run_background(
            "Read history",
            lambda: self.engine.history(conversation, kind, 20).result(timeout=10),
            render,
        )

    def send_message(self, _event: object = None) -> None:
        text = self.message_entry.get().strip()
        if not text:
            return
        peer_id, topic = self._active_peer, self._active_topic
        if peer_id is None and topic is None:
            self._append("Select a DM or topic before sending a message.")
            return
        self.message_entry.delete(0, self.tk.END)
        if peer_id:
            operation = lambda: self.engine.send_dm(peer_id, text).result(timeout=20)
            action = "Send DM"
        else:
            operation = lambda: self.engine.send_group(topic, text).result(timeout=20)
            action = "Send group message"
        self._run_background(action, operation, lambda _result: None)

    def _conversation_key(self) -> str:
        if self._active_peer:
            return f"dm:{self._active_peer}"
        if self._active_topic:
            return f"topic:{self._active_topic}"
        return ""

    def _clear_transcript(self) -> None:
        self.transcript.configure(state="normal")
        self.transcript.delete("1.0", self.tk.END)
        self.transcript.configure(state="disabled")

    # -- events / worker queue / lifecycle ---------------------------------

    def _handle_event(self, event: object) -> None:
        if isinstance(event, PeerDiscoveredEvent):
            if event.peer_id not in self._bootstrap_ids:
                self._upsert_peer(
                    event.peer_id,
                    multiaddrs=event.multiaddrs,
                    source=event.source,
                )
        elif isinstance(event, PeerUpEvent):
            if event.peer_id in self._bootstrap_ids:
                return
            self._upsert_peer(
                event.peer_id,
                nickname=event.nickname,
                multiaddrs=(event.multiaddr,) if event.multiaddr else (),
                source="connected",
                connected=True,
            )
        elif isinstance(event, PeerDownEvent):
            if event.peer_id in self._bootstrap_ids:
                return
            self._upsert_peer(event.peer_id, connected=False, dm_open=False)
        elif isinstance(event, TopicEvent):
            if event.joined and event.topic not in self._topics:
                self._topics.append(event.topic)
                self._topics.sort()
                self._refresh_topic_list()
            elif not event.joined and event.topic in self._topics:
                self._topics.remove(event.topic)
                self._refresh_topic_list()
        elif isinstance(event, MessageEvent):
            if event.undecryptable:
                return
            line = _event_text(event)
            if line is None:
                return
            if event.topic:
                conversation_key = f"topic:{event.topic}"
                if event.topic not in self._topics:
                    self._topics.append(event.topic)
                    self._topics.sort()
                    self._refresh_topic_list()
            else:
                conversation_key = f"dm:{event.peer_id}"
                self._upsert_peer(
                    event.peer_id,
                    nickname=event.nickname,
                    connected=True,
                    dm_open=True,
                )
                if event.peer_id not in self._dm_ids:
                    self._dm_ids.append(event.peer_id)
                    self._refresh_dm_list()
            messages = self._chat_logs.setdefault(conversation_key, [])
            messages.append(line)
            if self._conversation_key() == conversation_key:
                self._append(line)
            return
        line = _event_text(event)
        if line:
            self._append(line)

    def _poll(self) -> None:
        if self._closed:
            return
        while True:
            event = self.subscription.poll()
            if event is None:
                break
            self._handle_event(event)

        while True:
            try:
                action, result, on_success, error = self._background_results.get_nowait()
            except queue.Empty:
                break
            if error is not None:
                if action in ("Automatic discovery", "Manual discovery"):
                    self._discovery_inflight = False
                self._append(f"{action} failed: {error}")
                if action in ("Automatic discovery", "Manual discovery"):
                    self.discovery_status_var.set(f"Discovery failed: {error}")
            elif on_success is not None:
                try:
                    on_success(result)
                except Exception:
                    log.exception("Tkinter callback %s failed", action)
                    self._append(f"{action} result could not be displayed.")
            else:
                self._append(f"{action} complete")
        self.root.after(100, self._poll)

    def _run_background(
        self,
        action: str,
        operation: Callable[[], Any],
        on_success: Callable[[Any], None] | None = None,
    ) -> None:
        def run() -> None:
            try:
                result = operation()
            except Exception as exc:
                log.debug("Tkinter %s failed", action, exc_info=True)
                self._background_results.put((action, None, None, exc))
            else:
                self._background_results.put((action, result, on_success, None))

        threading.Thread(target=run, name=f"safechat-tk-{action}", daemon=True).start()

    def _refresh_status(self) -> None:
        if self._active_peer:
            conversation = f"DM with {_short_peer_id(self._active_peer)}"
        elif self._active_topic:
            conversation = f"Topic {self._active_topic}"
        else:
            conversation = "No active conversation"
        self.chat_title_var.set(conversation)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.subscription.close()
        self.engine.stop(wait=False)
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    """Start the standalone graphical frontend using shared CLI startup flags."""
    import tkinter as tk

    config = parse_cli_args(argv)
    engine = ChatEngine(config).start()
    try:
        root = tk.Tk()
        TkinterDemo(root, engine)
        root.mainloop()
    finally:
        if engine.is_running:
            engine.stop(wait=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
