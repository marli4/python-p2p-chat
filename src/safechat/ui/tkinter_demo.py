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

from safechat.config import (
    list_identity_profiles,
    parse_cli_args,
    select_identity_config,
)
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

NAV_TABS = ("DMs", "Topics", "Peers", "Identity")
MIN_PEER_PREFIX_LEN = 10
AUTO_DISCOVERY_INTERVAL_MS = 60_000
PALETTE = {
    "background": "#1b1b1b",
    "sidebar": "#242424",
    "panel": "#303030",
    "panel_hover": "#414141",
    "input": "#292929",
    "border": "#555555",
    "text": "#f4f4f4",
    "muted": "#c2c2c2",
    "accent": "#f2f2f2",
    "accent_hover": "#d9d9d9",
    "accent_text": "#191919",
}
FONT = "Segoe UI"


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


class PillButton:
    """Canvas-drawn rounded button so the shape is consistent on every OS."""

    def __init__(
        self,
        tk: Any,
        parent: Any,
        text: str,
        command: Callable[[], None],
        *,
        variant: str = "secondary",
        canvas_bg: str,
        width: int | None = None,
        height: int = 36,
    ) -> None:
        self.tk = tk
        self.text = text
        self.command = command
        self.variant = variant
        self.canvas_bg = canvas_bg
        self.height = height
        self.width = width or max(82, len(text) * 7 + 28)
        self._active = False
        self._hover = False
        self.canvas = tk.Canvas(
            parent,
            width=self.width,
            height=height,
            background=canvas_bg,
            highlightthickness=0,
            borderwidth=0,
            cursor="hand2",
        )
        self.canvas.bind("<Configure>", self._redraw)
        self.canvas.bind("<Enter>", self._on_enter)
        self.canvas.bind("<Leave>", self._on_leave)
        self.canvas.bind("<Button-1>", self._invoke)
        self._redraw()

    def pack(self, *args: Any, **kwargs: Any) -> Any:
        return self.canvas.pack(*args, **kwargs)

    def set_active(self, active: bool) -> None:
        self._active = active
        self._redraw()

    def _colors(self) -> tuple[str, str, str]:
        if self.variant == "primary" or (self.variant == "nav" and self._active):
            fill = PALETTE["accent_hover"] if self._hover else PALETTE["accent"]
            return fill, PALETTE["accent_text"], fill
        fill = PALETTE["panel_hover"] if self._hover else PALETTE["panel"]
        return fill, PALETTE["text"], fill

    def _redraw(self, _event: object = None) -> None:
        width = max(self.width, self.canvas.winfo_width())
        height = max(self.height, self.canvas.winfo_height())
        radius = height / 2
        fill, foreground, outline = self._colors()
        points = (
            radius, 1,
            width - radius, 1,
            width - 1, 1,
            width - 1, radius,
            width - 1, height - radius,
            width - 1, height - 1,
            width - radius, height - 1,
            radius, height - 1,
            1, height - 1,
            1, height - radius,
            1, radius,
            1, 1,
        )
        self.canvas.delete("pill")
        self.canvas.create_polygon(
            points,
            smooth=True,
            splinesteps=20,
            fill=fill,
            outline=outline,
            width=1,
            tags="pill",
        )
        self.canvas.create_text(
            width / 2,
            height / 2,
            text=self.text,
            fill=foreground,
            font=(FONT, 9, "bold"),
            tags="pill",
        )

    def _on_enter(self, _event: object = None) -> None:
        self._hover = True
        self._redraw()

    def _on_leave(self, _event: object = None) -> None:
        self._hover = False
        self._redraw()

    def _invoke(self, _event: object = None) -> None:
        self.command()


class PillEntry:
    """Borderless entry inset into a canvas-drawn rounded input background."""

    def __init__(
        self,
        tk: Any,
        parent: Any,
        *,
        canvas_bg: str,
        width: int = 20,
        height: int = 38,
        textvariable: Any = None,
        state: str = "normal",
    ) -> None:
        self.tk = tk
        self.frame = tk.Frame(parent, background=canvas_bg, width=width * 8 + 24, height=height)
        self.frame.pack_propagate(False)
        self.canvas = tk.Canvas(
            self.frame,
            background=canvas_bg,
            highlightthickness=0,
            borderwidth=0,
        )
        self.canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self.entry = tk.Entry(
            self.frame,
            textvariable=textvariable,
            state=state,
            background=PALETTE["input"],
            foreground=PALETTE["text"],
            insertbackground=PALETTE["text"],
            selectbackground=PALETTE["accent"],
            selectforeground=PALETTE["accent_text"],
            readonlybackground=PALETTE["input"],
            disabledbackground=PALETTE["input"],
            disabledforeground=PALETTE["muted"],
            borderwidth=0,
            highlightthickness=0,
            font=(FONT, 10),
        )
        self.entry.place(x=12, y=5, relwidth=1, width=-24, height=height - 10)
        self.entry.bind("<FocusIn>", self._redraw, add="+")
        self.entry.bind("<FocusOut>", self._redraw, add="+")
        self.canvas.bind("<Configure>", self._redraw)
        self._redraw()

    def _redraw(self, _event: object = None) -> None:
        width = max(1, self.frame.winfo_width())
        height = max(1, self.frame.winfo_height())
        radius = height / 2
        focused = self.entry.focus_get() is self.entry
        outline = PALETTE["text"] if focused else PALETTE["border"]
        points = (
            radius, 1,
            width - radius, 1,
            width - 1, 1,
            width - 1, radius,
            width - 1, height - radius,
            width - 1, height - 1,
            width - radius, height - 1,
            radius, height - 1,
            1, height - 1,
            1, height - radius,
            1, radius,
            1, 1,
        )
        self.canvas.delete("pill")
        self.canvas.create_polygon(
            points,
            smooth=True,
            splinesteps=20,
            fill=PALETTE["input"],
            outline=outline,
            width=1,
            tags="pill",
        )

    def pack(self, *args: Any, **kwargs: Any) -> Any:
        return self.frame.pack(*args, **kwargs)

    def get(self) -> str:
        return self.entry.get()

    def delete(self, *args: Any) -> Any:
        return self.entry.delete(*args)

    def insert(self, *args: Any) -> Any:
        return self.entry.insert(*args)

    def configure(self, **kwargs: Any) -> Any:
        return self.entry.configure(**kwargs)

    def bind(self, *args: Any, **kwargs: Any) -> Any:
        return self.entry.bind(*args, **kwargs)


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
        self._switching_identity = False
        self._generation = 0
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
            tuple[int, str, Any, Callable[[Any], None] | None, Exception | None]
        ] = queue.Queue()

        self._configure_theme()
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

    def _configure_theme(self) -> None:
        """Apply a portable, high-contrast dark theme using ttk's clam theme."""
        tk, ttk, colors = self.tk, self.ttk, PALETTE
        try:
            ttk.Style(self.root).theme_use("clam")
        except tk.TclError:
            pass
        style = ttk.Style(self.root)
        style.configure(
            ".",
            background=colors["background"],
            foreground=colors["text"],
            font=(FONT, 10),
        )
        style.configure("TFrame", background=colors["background"])
        style.configure("Root.TFrame", background=colors["background"])
        style.configure("Header.TFrame", background=colors["background"])
        style.configure("Sidebar.TFrame", background=colors["sidebar"])
        style.configure("SidebarContent.TFrame", background=colors["sidebar"])
        style.configure("Peer.TFrame", background=colors["panel"], padding=8)
        style.configure(
            "TLabel",
            background=colors["background"],
            foreground=colors["text"],
            font=(FONT, 10),
        )
        style.configure(
            "Sidebar.TLabel",
            background=colors["sidebar"],
            foreground=colors["text"],
        )
        style.configure(
            "Peer.TLabel",
            background=colors["panel"],
            foreground=colors["text"],
            font=(FONT, 9),
        )
        style.configure(
            "Muted.TLabel",
            foreground=colors["muted"],
            font=(FONT, 9),
        )
        style.configure(
            "Title.TLabel",
            background=colors["background"],
            foreground=colors["text"],
            font=(FONT, 16, "bold"),
        )
        style.configure(
            "ChatTitle.TLabel",
            background=colors["background"],
            foreground=colors["text"],
            font=(FONT, 13, "bold"),
            padding=(0, 0, 0, 8),
        )
        style.configure(
            "TButton",
            background=colors["panel"],
            foreground=colors["text"],
            font=(FONT, 9, "bold"),
            padding=(10, 7),
            borderwidth=0,
            focusthickness=2,
            focuscolor=colors["accent"],
        )
        style.map(
            "TButton",
            background=[
                ("disabled", colors["sidebar"]),
                ("pressed", colors["accent_hover"]),
                ("active", colors["panel_hover"]),
            ],
            foreground=[("disabled", colors["muted"])],
        )
        style.configure(
            "Accent.TButton",
            background=colors["accent"],
            foreground=colors["accent_text"],
            padding=(11, 7),
        )
        style.map(
            "Accent.TButton",
            background=[
                ("pressed", colors["accent_hover"]),
                ("active", colors["accent_hover"]),
            ],
            foreground=[("active", colors["accent_text"])],
        )
        style.configure(
            "Nav.TButton",
            background=colors["sidebar"],
            foreground=colors["muted"],
            anchor="w",
            justify="left",
            padding=(11, 12),
            font=(FONT, 9, "bold"),
        )
        style.map(
            "Nav.TButton",
            background=[("active", colors["panel"])],
            foreground=[("active", colors["text"])],
        )
        style.configure(
            "NavActive.TButton",
            background=colors["panel"],
            foreground=colors["accent"],
            anchor="w",
            justify="left",
            padding=(11, 12),
            font=(FONT, 9, "bold"),
        )
        style.configure(
            "TEntry",
            fieldbackground=colors["input"],
            foreground=colors["text"],
            insertcolor=colors["text"],
            padding=(8, 7),
            borderwidth=1,
        )
        style.map(
            "TEntry",
            fieldbackground=[("readonly", colors["panel"])],
            foreground=[("readonly", colors["muted"])],
        )
        style.configure("TSeparator", background=colors["border"])
        self.root.configure(background=colors["background"])

    def _pill_button(
        self,
        parent: Any,
        text: str,
        command: Callable[[], None],
        *,
        variant: str = "secondary",
        canvas_bg: str | None = None,
        width: int | None = None,
    ) -> PillButton:
        return PillButton(
            self.tk,
            parent,
            text,
            command,
            variant=variant,
            canvas_bg=canvas_bg or PALETTE["background"],
            width=width,
        )

    # -- layout ------------------------------------------------------------

    def _build_widgets(self, scrolledtext: Any) -> None:
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=12, style="Root.TFrame")
        outer.pack(fill=tk.BOTH, expand=True)

        identity_bar = ttk.Frame(outer, style="Header.TFrame")
        identity_bar.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(identity_bar, text="NICKNAME", style="Muted.TLabel").pack(
            side=tk.LEFT
        )
        self.nickname_entry = PillEntry(
            tk, identity_bar, canvas_bg=PALETTE["background"], width=20
        )
        self.nickname_entry.insert(0, self._nickname)
        self.nickname_entry.pack(side=tk.LEFT, padx=(5, 6))
        self._pill_button(
            identity_bar,
            "Set",
            self.set_nickname,
            variant="primary",
            canvas_bg=PALETTE["background"],
            width=64,
        ).pack(
            side=tk.LEFT
        )
        ttk.Label(
            identity_bar, text="YOUR PEER ID", style="Muted.TLabel"
        ).pack(side=tk.LEFT, padx=(16, 5))
        self.identity_id_entry = PillEntry(
            tk, identity_bar, canvas_bg=PALETTE["background"], width=54
        )
        self.identity_id_entry.insert(0, self.engine.peer_id or "")
        self.identity_id_entry.configure(state="readonly")
        self.identity_id_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._pill_button(
            identity_bar,
            "Copy ID",
            self.copy_identity_id,
            canvas_bg=PALETTE["background"],
            width=88,
        ).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        self._pill_button(
            identity_bar,
            "Addresses",
            self.show_addresses,
            canvas_bg=PALETTE["background"],
            width=96,
        ).pack(
            side=tk.LEFT, padx=(5, 0)
        )
        self._pill_button(
            identity_bar,
            "Help",
            self.show_help,
            canvas_bg=PALETTE["background"],
            width=72,
        ).pack(
            side=tk.LEFT, padx=(5, 0)
        )

        body = ttk.Frame(outer, style="Root.TFrame")
        body.pack(fill=tk.BOTH, expand=True)
        sidebar = ttk.Frame(body, width=385, style="Sidebar.TFrame")
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)

        sidebar_content = ttk.Frame(sidebar, style="SidebarContent.TFrame")
        sidebar_content.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._tab_views: dict[str, Any] = {}
        for name in NAV_TABS:
            self._tab_views[name] = ttk.Frame(
                sidebar_content,
                padding=(10, 8, 8, 8),
                style="Sidebar.TFrame",
            )
        self._build_dms_tab(self._tab_views["DMs"])
        self._build_topics_tab(self._tab_views["Topics"])
        self._build_peers_tab(self._tab_views["Peers"])
        self._build_identity_tab(self._tab_views["Identity"])

        tab_bar = ttk.Frame(
            sidebar, padding=(6, 8, 6, 8), style="Sidebar.TFrame"
        )
        tab_bar.pack(side=tk.LEFT, fill=tk.Y, before=sidebar_content)
        self._tab_buttons: dict[str, Any] = {}
        for name in NAV_TABS:
            button = self._pill_button(
                tab_bar,
                name,
                lambda selected=name: self._show_tab(selected),
                variant="nav",
                canvas_bg=PALETTE["sidebar"],
                width=94,
            )
            button.pack(fill=tk.X, pady=(0, 5))
            self._tab_buttons[name] = button

        ttk.Separator(body, orient=tk.VERTICAL).pack(
            side=tk.LEFT, fill=tk.Y, padx=(0, 8)
        )

        chat = ttk.Frame(body, padding=(14, 8, 4, 4), style="Root.TFrame")
        chat.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.chat_title_var = tk.StringVar(value="Select a DM or topic")
        ttk.Label(
            chat, textvariable=self.chat_title_var, anchor=tk.W,
            style="ChatTitle.TLabel",
        ).pack(fill=tk.X, pady=(0, 6))
        self.transcript = scrolledtext.ScrolledText(
            chat,
            state=tk.DISABLED,
            wrap=tk.WORD,
            height=20,
            background=PALETTE["panel"],
            foreground=PALETTE["text"],
            insertbackground=PALETTE["text"],
            selectbackground=PALETTE["accent_hover"],
            selectforeground=PALETTE["text"],
            highlightbackground=PALETTE["border"],
            highlightcolor=PALETTE["accent"],
            highlightthickness=1,
            borderwidth=0,
            padx=14,
            pady=12,
            font=(FONT, 10),
        )
        self.transcript.pack(fill=tk.BOTH, expand=True)
        self.transcript.vbar.configure(
            background=PALETTE["panel"],
            troughcolor=PALETTE["sidebar"],
            activebackground=PALETTE["accent"],
            borderwidth=0,
            highlightthickness=0,
        )

        chat_actions = ttk.Frame(chat, style="Root.TFrame")
        chat_actions.pack(fill=tk.X, pady=(9, 4))
        self._pill_button(
            chat_actions,
            "History",
            self.show_history,
            canvas_bg=PALETTE["background"],
            width=84,
        ).pack(
            side=tk.LEFT
        )
        self.message_entry = PillEntry(
            tk, chat_actions, canvas_bg=PALETTE["background"], width=32
        )
        self.message_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 6))
        self.message_entry.bind("<Return>", self.send_message)
        self._pill_button(
            chat_actions,
            "Send",
            self.send_message,
            variant="primary",
            canvas_bg=PALETTE["background"],
            width=76,
        ).pack(
            side=tk.RIGHT
        )

    def _build_dms_tab(self, frame: Any) -> None:
        ttk = self.ttk
        ttk.Label(
            frame, text="DIRECT MESSAGES", style="Sidebar.TLabel"
        ).pack(anchor="w", pady=(5, 8))
        list_frame, self.dm_listbox = self._make_listbox(frame)
        list_frame.pack(fill=self.tk.BOTH, expand=True)
        self.dm_listbox.bind("<Double-Button-1>", lambda _event: self.open_selected_dm())
        actions = ttk.Frame(frame, style="Sidebar.TFrame")
        actions.pack(fill=self.tk.X, pady=(6, 0))
        self._pill_button(
            actions,
            "Open",
            self.open_selected_dm,
            variant="primary",
            canvas_bg=PALETTE["sidebar"],
            width=72,
        ).pack(
            side=self.tk.LEFT
        )
        self._pill_button(
            actions, "History", self.show_history,
            canvas_bg=PALETTE["sidebar"], width=82,
        ).pack(
            side=self.tk.LEFT, padx=(5, 0)
        )
        self._pill_button(
            actions, "Disconnect", self.disconnect_selected_dm,
            canvas_bg=PALETTE["sidebar"], width=96,
        ).pack(
            side=self.tk.RIGHT
        )

    def _build_topics_tab(self, frame: Any) -> None:
        ttk = self.ttk
        ttk.Label(frame, text="GROUP TOPICS", style="Sidebar.TLabel").pack(
            anchor="w", pady=(5, 8)
        )
        list_frame, self.topic_listbox = self._make_listbox(frame)
        list_frame.pack(fill=self.tk.BOTH, expand=True)
        self.topic_listbox.bind(
            "<Double-Button-1>", lambda _event: self.open_selected_topic()
        )
        self.topic_listbox.bind(
            "<<ListboxSelect>>", self.activate_selected_topic
        )
        actions = ttk.Frame(frame, style="Sidebar.TFrame")
        actions.pack(fill=self.tk.X, pady=(6, 0))
        self._pill_button(
            actions, "Open", self.open_selected_topic,
            variant="primary", canvas_bg=PALETTE["sidebar"], width=72,
        ).pack(
            side=self.tk.LEFT
        )
        self._pill_button(
            actions, "Join…", self.join_topic_dialog,
            canvas_bg=PALETTE["sidebar"], width=76,
        ).pack(
            side=self.tk.LEFT, padx=(5, 0)
        )
        self._pill_button(
            actions, "Leave", self.leave_selected_topic,
            canvas_bg=PALETTE["sidebar"], width=76,
        ).pack(
            side=self.tk.RIGHT
        )
        self._pill_button(
            actions, "History", self.show_history,
            canvas_bg=PALETTE["sidebar"], width=82,
        ).pack(
            side=self.tk.RIGHT, padx=(0, 5)
        )

    def _build_peers_tab(self, frame: Any) -> None:
        ttk = self.ttk
        ttk.Label(frame, text="KNOWN PEERS", style="Sidebar.TLabel").pack(
            anchor="w", pady=(5, 8)
        )
        search_row = ttk.Frame(frame, style="Sidebar.TFrame")
        search_row.pack(fill=self.tk.X)
        ttk.Label(
            search_row, text="Search", style="Muted.TLabel"
        ).pack(side=self.tk.LEFT)
        self.peer_search_var = self.tk.StringVar()
        search = PillEntry(
            self.tk,
            search_row,
            canvas_bg=PALETTE["sidebar"],
            width=18,
            textvariable=self.peer_search_var,
        )
        search.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True, padx=(5, 0))
        self.peer_search_var.trace_add("write", self._on_peer_search)

        self.discovery_status_var = self.tk.StringVar(
            value="Automatic discovery starting…" if self.engine.config.enable_discovery
            else "Discovery disabled"
        )
        ttk.Label(
            frame,
            textvariable=self.discovery_status_var,
            wraplength=320,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(4, 2))
        self._pill_button(
            frame,
            "Discover now",
            self.discover_manually,
            variant="primary",
            canvas_bg=PALETTE["sidebar"],
            width=124,
        ).pack(anchor="w", pady=(0, 7))

        peer_list = ttk.Frame(frame, style="Sidebar.TFrame")
        peer_list.pack(fill=self.tk.BOTH, expand=True)
        self.peer_rows_canvas = self.tk.Canvas(
            peer_list,
            background=PALETTE["sidebar"],
            highlightthickness=0,
            borderwidth=0,
        )
        peer_scrollbar = ttk.Scrollbar(
            peer_list, orient=self.tk.VERTICAL, command=self.peer_rows_canvas.yview
        )
        self.peer_rows_canvas.configure(yscrollcommand=peer_scrollbar.set)
        self.peer_rows_frame = ttk.Frame(
            self.peer_rows_canvas, style="Sidebar.TFrame"
        )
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

        ttk.Label(
            frame, text="FULL PEER ID", style="Muted.TLabel"
        ).pack(anchor="w", pady=(7, 2))
        self.selected_peer_id_entry = PillEntry(
            self.tk,
            frame,
            canvas_bg=PALETTE["sidebar"],
            width=32,
            state="readonly",
        )
        self.selected_peer_id_entry.pack(fill=self.tk.X)
        self.selected_peer_addr_var = self.tk.StringVar(value="")
        ttk.Label(
            frame,
            textvariable=self.selected_peer_addr_var,
            wraplength=320,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(2, 4))
        ttk.Separator(frame, orient=self.tk.HORIZONTAL).pack(fill=self.tk.X, pady=4)
        ttk.Label(
            frame, text="CONNECT BY MULTIADDR", style="Muted.TLabel"
        ).pack(anchor="w", pady=(4, 3))
        connect_row = ttk.Frame(frame, style="Sidebar.TFrame")
        connect_row.pack(fill=self.tk.X)
        self.multiaddr_entry = PillEntry(
            self.tk, connect_row, canvas_bg=PALETTE["sidebar"], width=24
        )
        self.multiaddr_entry.pack(side=self.tk.LEFT, fill=self.tk.X, expand=True)
        self._pill_button(
            connect_row,
            "Connect",
            self.connect_multiaddr,
            canvas_bg=PALETTE["sidebar"],
            width=82,
        ).pack(side=self.tk.RIGHT, padx=(5, 0))

    def _build_identity_tab(self, frame: Any) -> None:
        self.ttk.Label(
            frame, text="IDENTITY PROFILES", style="Sidebar.TLabel"
        ).pack(anchor="w", pady=(5, 8))
        self.current_identity_var = self.tk.StringVar(
            value=f"Active: {self.engine.config.identity_name or 'default'}"
        )
        self.ttk.Label(
            frame, textvariable=self.current_identity_var, style="Muted.TLabel"
        ).pack(anchor="w", pady=(0, 6))
        list_frame, self.identity_listbox = self._make_listbox(frame)
        list_frame.pack(fill=self.tk.BOTH, expand=True)
        self.identity_listbox.bind(
            "<Double-Button-1>", lambda _event: self.switch_identity_selected()
        )
        self._refresh_identity_list()
        self._pill_button(
            frame,
            "Switch identity",
            self.switch_identity_selected,
            variant="primary",
            canvas_bg=PALETTE["sidebar"],
            width=140,
        ).pack(fill=self.tk.X, pady=(7, 0))

    def _refresh_identity_list(self) -> None:
        if not hasattr(self, "identity_listbox"):
            return
        current = self.engine.config.identity_name or "default"
        self._identity_profile_ids = list_identity_profiles(self.engine.config)
        self.identity_listbox.delete(0, self.tk.END)
        for index, profile in enumerate(self._identity_profile_ids):
            label = f"{profile}  ·  active" if profile == current else profile
            self.identity_listbox.insert(self.tk.END, label)
            if profile == current:
                self.identity_listbox.selection_set(index)
        self.current_identity_var.set(f"Active: {current}")

    def switch_identity_selected(self) -> None:
        selection = self.identity_listbox.curselection()
        if not selection:
            self._append("Select an identity profile first.")
            return
        index = selection[0]
        if index >= len(self._identity_profile_ids):
            return
        self._switch_identity(self._identity_profile_ids[index])

    def _switch_identity(self, name: str) -> None:
        if self._switching_identity:
            return
        old_engine = self.engine
        old_config = old_engine.config
        current_name = old_config.identity_name or "default"
        if name == current_name:
            self._append(f"Identity {name!r} is already active.")
            return
        try:
            new_config = select_identity_config(old_config, name)
        except ValueError as exc:
            self._append(f"Identity switch failed: {exc}")
            return

        self._switching_identity = True
        self.current_identity_var.set(f"Switching to {name}…")

        def operation() -> tuple[ChatEngine | None, str, bool]:
            try:
                old_engine.stop(wait=True, timeout=60)
            except Exception as exc:
                return old_engine, f"Could not stop the current identity: {exc}", False
            try:
                replacement = ChatEngine(new_config).start(timeout=30)
            except Exception as exc:
                try:
                    replacement = ChatEngine(old_config).start(timeout=30)
                except Exception as restore_exc:
                    return (
                        None,
                        f"Switch failed ({exc}); restoring the previous identity "
                        f"also failed ({restore_exc}).",
                        False,
                    )
                return replacement, f"Switch failed ({exc}); restored {current_name!r}.", False
            return replacement, f"Switched to identity {name!r}.", True

        def switched(result: tuple[ChatEngine | None, str, bool]) -> None:
            replacement, message, success = result
            self._switching_identity = False
            if replacement is None:
                self.current_identity_var.set(
                    f"Identity unavailable: {current_name}"
                )
                self._append(message + " Restart safechat.")
                return
            if replacement is not old_engine:
                old_subscription = self.subscription
                old_subscription.close()
                self._generation += 1
                self.engine = replacement
                self.subscription = replacement.subscribe()
                self._nickname = replacement.nickname or ""
                self.nickname_entry.delete(0, self.tk.END)
                self.nickname_entry.insert(0, self._nickname)
                self._set_entry(self.identity_id_entry, replacement.peer_id or "")
                self._known_peers.clear()
                self._dm_ids.clear()
                self._topics.clear()
                self._chat_logs.clear()
                self._active_peer = None
                self._active_topic = None
                self._selected_peer_id_value = None
                self._discovery_inflight = False
                self.discovery_status_var.set(
                    "Automatic discovery starting…"
                    if replacement.config.enable_discovery else "Discovery disabled"
                )
                self._refresh_identity_list()
                self._refresh_peer_tree()
                self._refresh_dm_list()
                self._refresh_topic_list()
                self._refresh_active_chat()
                self._run_background(
                    "Load chats",
                    self._load_initial_state,
                    self._accept_initial_state,
                )
                if replacement.config.enable_discovery:
                    self._begin_discovery("Automatic discovery")
            else:
                self.current_identity_var.set(f"Active: {current_name}")
            self._append(message)

        self._run_background("Switch identity", operation, switched)

    def _make_listbox(self, parent: Any) -> tuple[Any, Any]:
        tk, ttk = self.tk, self.ttk
        frame = ttk.Frame(parent, style="Sidebar.TFrame")
        listbox = tk.Listbox(
            frame,
            exportselection=False,
            background=PALETTE["panel"],
            foreground=PALETTE["text"],
            selectbackground=PALETTE["accent_hover"],
            selectforeground=PALETTE["text"],
            highlightbackground=PALETTE["border"],
            highlightcolor=PALETTE["accent"],
            highlightthickness=1,
            borderwidth=0,
            activestyle="none",
            font=(FONT, 10),
        )
        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=listbox.yview)
        listbox.configure(yscrollcommand=scrollbar.set)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4, pady=4)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        return frame, listbox

    def _show_tab(self, name: str) -> None:
        for view in self._tab_views.values():
            view.pack_forget()
        self._tab_views[name].pack(fill=self.tk.BOTH, expand=True)
        self._active_tab = name
        for tab_name, button in self._tab_buttons.items():
            button.set_active(tab_name == name)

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
            row = self.ttk.Frame(
                self.peer_rows_frame,
                padding=(8, 8),
                style="Peer.TFrame",
            )
            label = self.ttk.Label(
                row,
                text=(
                    f"{peer.nickname or '(no nick yet)'}\n"
                    f"{_short_peer_id(peer_id)} · {peer.source}"
                ),
                anchor=self.tk.W,
                style="Peer.TLabel",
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
            self._pill_button(
                row,
                text=button_text,
                command=lambda selected=peer_id: self._start_dm(selected),
                variant="primary",
                canvas_bg=PALETTE["panel"],
                width=94,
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
                generation, action, result, on_success, error = (
                    self._background_results.get_nowait()
                )
            except queue.Empty:
                break
            if generation != self._generation:
                continue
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
        generation = getattr(self, "_generation", 0)

        def run() -> None:
            try:
                result = operation()
            except Exception as exc:
                log.debug("Tkinter %s failed", action, exc_info=True)
                self._background_results.put((generation, action, None, None, exc))
            else:
                self._background_results.put(
                    (generation, action, result, on_success, None)
                )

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
