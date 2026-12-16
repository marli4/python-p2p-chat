"""Headless tests for the graphical Tkinter frontend."""

import queue
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace

from safechat.config import ENV_HOME, Config, parse_cli_args
from safechat.discovery import DiscoveredPeer
from safechat.engine import (
    ChatEngine,
    DiscoveryStatusEvent,
    ErrorEvent,
    HistoryEntry,
    MessageEvent,
    PeerDownEvent,
    PeerUpEvent,
    TopicEvent,
)
from safechat.identity import load_or_create_identity, set_nickname
from safechat.ui.tkinter_demo import (
    NAV_TABS,
    KnownPeer,
    TkinterDemo,
    _event_text,
)


class _FakeEntry:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def delete(self, _start, _end):
        self.value = ""

    def insert(self, _where, value):
        self.value = value


    def configure(self, **_kwargs):
        pass


class _FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _FakeListbox:
    def __init__(self):
        self.items = []
        self.selection = ()

    def delete(self, *_args):
        self.items.clear()
        self.selection = ()

    def insert(self, _where, item):
        self.items.append(item)

    def selection_set(self, index):
        self.selection = (index,)

    def curselection(self):
        return self.selection


class _FakeWidget:
    def __init__(self, parent=None, *, text="", command=None, **_kwargs):
        self.parent = parent
        self.text = text
        self.command = command
        self.children = []
        if parent is not None and hasattr(parent, "children"):
            parent.children.append(self)

    def pack(self, **_kwargs):
        pass

    def bind(self, *_args):
        pass

    def destroy(self):
        if self.parent is not None and self in self.parent.children:
            self.parent.children.remove(self)

    def winfo_children(self):
        return list(self.children)

    def invoke(self):
        if self.command:
            self.command()


class _FakeTtk:
    Frame = _FakeWidget
    Label = _FakeWidget
    Button = _FakeWidget


class _FakeCanvas(_FakeWidget):
    def __init__(self, parent=None, *, width=100, height=36, **kwargs):
        super().__init__(parent, **kwargs)
        self.width = width
        self.height = height
        self.bindings = {}

    def create_polygon(self, *_args, **_kwargs):
        pass

    def create_text(self, *_args, **_kwargs):
        pass

    def delete(self, *_args):
        pass

    def configure(self, **_kwargs):
        pass

    def winfo_width(self):
        return self.width

    def winfo_height(self):
        return self.height

    def bind(self, sequence, callback, *_args, **_kwargs):
        self.bindings[sequence] = callback

    def invoke(self):
        self.bindings["<Button-1>"](None)


class _FakeText:
    def __init__(self):
        self.lines = []

    def configure(self, **_kwargs):
        pass

    def delete(self, *_args):
        self.lines.clear()

    def insert(self, _where, text):
        self.lines.append(text)

    def see(self, _where):
        pass


def test_gui_has_left_navigation_for_all_sections():
    assert NAV_TABS == ("DMs", "Topics", "Peers", "Identity")


def test_gui_formats_events_and_silently_ignores_undecryptable_messages():
    assert _event_text(
        MessageEvent(
            peer_id="peer-a", nickname="alice", text="hello", direction="in",
            timestamp=10,
        )
    ) == "[10] <- alice: hello"
    assert _event_text(
        MessageEvent(
            peer_id="peer-a", nickname="me", text="hi", direction="out",
            timestamp=11,
        )
    ) == "[11] -> you: hi"
    assert _event_text(
        MessageEvent(
            peer_id="peer-a", nickname="", text="", direction="in",
            topic="room", undecryptable=True,
        )
    ) is None


def test_gui_formats_connection_topic_and_error_events():
    assert _event_text(PeerUpEvent(peer_id="peer-a", nickname="alice")) == (
        "Peer connected: peer-a (alice)"
    )
    assert _event_text(PeerDownEvent(peer_id="peer-a")) == "Peer disconnected: peer-a"
    assert _event_text(TopicEvent(topic="room", joined=True)) == "Topic 'room': joined"
    assert _event_text(DiscoveryStatusEvent(kind="ready", message="online")) == (
        "Discovery: online"
    )
    assert _event_text(ErrorEvent(error=ValueError("bad input"))) == "Error: bad input"


def test_incoming_dm_does_not_change_active_tab_or_conversation():
    app = object.__new__(TkinterDemo)
    app._known_peers = {}
    app._dm_ids = []
    app._topics = ["room"]
    app._chat_logs = {}
    app._bootstrap_ids = set()
    app._active_peer = None
    app._active_topic = "room"
    app._active_tab = "Topics"
    output = []
    app._append = output.append
    app._refresh_peer_tree = lambda: None
    app._refresh_dm_list = lambda: None
    app._refresh_topic_list = lambda: None
    app._refresh_active_chat = lambda: None

    incoming = MessageEvent(
        peer_id="peer-other",
        nickname="alice",
        text="background DM",
        direction="in",
        timestamp=10,
    )
    app._handle_event(incoming)

    assert app._active_peer is None
    assert app._active_topic == "room"
    assert app._active_tab == "Topics"
    assert app._chat_logs["dm:peer-other"] == ["[10] <- alice: background DM"]
    assert output == []


def test_active_chat_shows_only_its_conversation():
    app = object.__new__(TkinterDemo)
    app._active_peer = "peer-a"
    app._active_topic = None
    app._known_peers = {"peer-a": KnownPeer(peer_id="peer-a", nickname="alice")}
    app._chat_logs = {
        "dm:peer-a": ["message for alice"],
        "dm:peer-b": ["message for bob"],
        "topic:room": ["message for room"],
    }
    app.chat_title_var = _FakeVar()
    app.transcript = _FakeText()
    app.tk = SimpleNamespace(END="end")

    app._refresh_active_chat()
    assert app.transcript.lines == ["message for alice\n"]

    app._active_peer = None
    app._active_topic = "room"
    app._refresh_active_chat()
    assert app.transcript.lines == ["message for room\n"]


def test_peer_search_matches_nickname_and_full_peer_id():
    first = "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS"
    second = "16Uiu2HAmLxyUjeAnkCvXx4C7DM9vBXm5L3"
    app = object.__new__(TkinterDemo)
    app._known_peers = {
        first: KnownPeer(peer_id=first, nickname="alice"),
        second: KnownPeer(peer_id=second, nickname="carol"),
    }
    app._bootstrap_ids = set()
    app._dm_ids = []
    app.peer_search_var = _FakeVar("carol")
    app.peer_rows_frame = _FakeWidget()
    app.ttk = _FakeTtk()
    app.tk = SimpleNamespace(
        W="w", X="x", LEFT="left", RIGHT="right", END="end", Canvas=_FakeCanvas
    )
    app._selected_peer_id_value = None
    app.selected_peer_id_entry = _FakeEntry()
    app.selected_peer_addr_var = _FakeVar()
    started = []
    app._start_dm = started.append

    app._refresh_peer_tree()
    assert len(app.peer_rows_frame.children) == 1
    row = app.peer_rows_frame.children[0]
    assert any("carol" in child.text for child in row.children)
    next(child for child in row.children if isinstance(child, _FakeCanvas)).invoke()
    assert started == [second]

    app.peer_search_var.set(first[-8:])
    app._refresh_peer_tree()
    assert len(app.peer_rows_frame.children) == 1
    assert any("alice" in child.text for child in app.peer_rows_frame.children[0].children)


def test_saved_dm_conversations_are_added_even_when_peer_is_offline():
    peer_id = "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS"
    app = object.__new__(TkinterDemo)
    app._known_peers = {}
    app._dm_ids = []
    app._topics = []
    app._bootstrap_ids = set()
    app._refresh_peer_tree = lambda: None
    app._refresh_dm_list = lambda: None
    app._refresh_topic_list = lambda: None

    app._accept_initial_state(([], [], [(peer_id, "alice")]))

    assert app._dm_ids == [peer_id]
    assert app._known_peers[peer_id].nickname == "alice"
    assert app._known_peers[peer_id].connected is False
    assert app._known_peers[peer_id].source == "history"


def test_offline_dm_label_uses_saved_peer_nickname():
    peer_id = "peer-a"
    entry = HistoryEntry(
        timestamp=1,
        kind="dm",
        conversation=peer_id,
        direction="in",
        text="old message",
        peer_id=peer_id,
    )

    class _Engine:
        def list_peers(self):
            future = Future()
            future.set_result([])
            return future

        def list_topics(self):
            future = Future()
            future.set_result([])
            return future

        def history_peer_nicknames(self):
            future = Future()
            future.set_result({peer_id: "alice"})
            return future

        def history_peers(self):
            future = Future()
            future.set_result([peer_id])
            return future

        def history(self, *_args, **_kwargs):
            future = Future()
            future.set_result([entry])
            return future

    app = object.__new__(TkinterDemo)
    app.engine = _Engine()

    peers, topics, offline_dms = app._load_initial_state()

    assert peers == []
    assert topics == []
    assert offline_dms == [(peer_id, "alice")]


def test_start_dm_connects_discovered_peer_then_opens_chat():
    peer_id = "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS"
    address = f"/ip4/127.0.0.1/tcp/1234/p2p/{peer_id}"

    class _Engine:
        def __init__(self):
            self.calls = []

        def connect(self, multiaddr):
            self.calls.append(("connect", multiaddr))
            future = Future()
            future.set_result(None)
            return future

        def open_dm(self, target):
            self.calls.append(("open_dm", target))
            future = Future()
            future.set_result("alice")
            return future

    app = object.__new__(TkinterDemo)
    app.engine = _Engine()
    app._known_peers = {
        peer_id: KnownPeer(peer_id=peer_id, multiaddrs=(address,), source="mdns")
    }
    app._dm_ids = []
    app._active_peer = None
    app._active_topic = None
    app._background_results = queue.Queue()
    app._refresh_peer_tree = lambda: None
    app._refresh_active_chat = lambda: None
    selected_tabs = []
    output = []
    app._show_tab = selected_tabs.append
    app._append = output.append

    app._start_dm(peer_id)
    _generation, action, nickname, on_success, error = app._background_results.get(timeout=3)

    assert action == "Open DM"
    assert error is None
    on_success(nickname)
    assert app.engine.calls == [("connect", address), ("open_dm", peer_id)]
    assert app._active_peer == peer_id
    assert selected_tabs == ["DMs"]


def test_offline_saved_dm_opens_and_displays_history():
    peer_id = "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS"
    saved = HistoryEntry(
        timestamp=42,
        kind="dm",
        conversation=peer_id,
        direction="in",
        text="saved while alice was online",
        peer_id=peer_id,
        nickname="alice",
    )

    class _Engine:
        def __init__(self):
            self.open_calls = 0

        def open_dm(self, _peer_id):
            self.open_calls += 1
            raise AssertionError("offline history view must not require a live DM")

        def history(self, conversation, kind, limit):
            assert (conversation, kind, limit) == (peer_id, "dm", 20)
            future = Future()
            future.set_result([saved])
            return future

    app = object.__new__(TkinterDemo)
    app.engine = _Engine()
    app._known_peers = {
        peer_id: KnownPeer(peer_id=peer_id, nickname="alice", source="history")
    }
    app._dm_ids = [peer_id]
    app._topics = []
    app._bootstrap_ids = set()
    app._chat_logs = {}
    app._active_peer = None
    app._active_topic = None
    app._background_results = queue.Queue()
    app._refresh_peer_tree = lambda: None
    app._refresh_dm_list = lambda: None
    app._refresh_topic_list = lambda: None
    app._show_tab = lambda _tab: None
    output = []
    app._append = output.append
    app._refresh_active_chat = lambda: None

    app._start_dm(peer_id)
    _generation, action, result, on_success, error = app._background_results.get(timeout=3)
    assert action == "Open DM"
    assert error is None
    on_success(result)

    (
        _generation,
        history_action,
        entries,
        render,
        history_error,
    ) = app._background_results.get(timeout=3)
    assert history_action == "Read history"
    assert history_error is None
    assert app.engine.open_calls == 0
    assert app._active_peer == peer_id
    render(entries)
    assert app._chat_logs[f"dm:{peer_id}"][0].endswith(
        "alice: saved while alice was online"
    )


def test_topic_history_uses_active_topic_and_renders_entries():
    entry = HistoryEntry(
        timestamp=42,
        kind="group",
        conversation="room",
        direction="in",
        text="saved group message",
        peer_id="peer-a",
        topic="room",
    )

    class _Engine:
        def __init__(self):
            self.calls = []

        def history(self, conversation, kind, limit):
            self.calls.append((conversation, kind, limit))
            future = Future()
            future.set_result([entry])
            return future

    app = object.__new__(TkinterDemo)
    app.engine = _Engine()
    app._active_peer = None
    app._active_topic = None
    app._topics = ["room"]
    app._background_results = queue.Queue()
    app._chat_logs = {}
    app._known_peers = {}
    shown_tabs = []
    rendered = []
    app._show_tab = shown_tabs.append
    app._refresh_active_chat = lambda: rendered.extend(
        app._chat_logs.get("topic:room", [])
    )
    app._append = rendered.append

    app._set_active_topic("room")
    app.show_history()
    _generation, action, entries, on_success, error = app._background_results.get(timeout=3)

    assert action == "Read history"
    assert error is None
    assert app.engine.calls == [("room", "group", 20)]
    on_success(entries)
    assert shown_tabs == ["Topics"]
    assert "[42] #room <- peer-a: saved group message" in rendered


def test_automatic_discovery_populates_searchable_peer_model():
    found = DiscoveredPeer(
        peer_id="peer-auto",
        multiaddrs=("/ip4/127.0.0.1/tcp/4001/p2p/peer-auto",),
        source="mdns",
    )

    class _Engine:
        config = SimpleNamespace(enable_discovery=True)

        def discover(self, timeout):
            future = Future()
            future.set_result([found])
            return future

    class _Root:
        def __init__(self):
            self.after_calls = []

        def after(self, *args):
            self.after_calls.append(args)

    app = object.__new__(TkinterDemo)
    app.engine = _Engine()
    app.root = _Root()
    app._closed = False
    app._discovery_inflight = False
    app._bootstrap_ids = set()
    app._known_peers = {}
    app._background_results = queue.Queue()
    app.discovery_status_var = _FakeVar()
    app._refresh_peer_tree = lambda: None

    app._automatic_discover()
    _generation, action, peers, on_success, error = app._background_results.get(timeout=3)

    assert action == "Automatic discovery"
    assert error is None
    on_success(peers)
    assert app._known_peers["peer-auto"].source == "mdns"
    assert app._known_peers["peer-auto"].multiaddrs == found.multiaddrs
    assert app.root.after_calls[0][0] > 0


def test_gui_identity_tab_lists_profiles_and_switches_engine(tmp_path, monkeypatch):
    profile_root = tmp_path / "identity-root"
    monkeypatch.setenv(ENV_HOME, str(profile_root))
    default_config = replace(parse_cli_args([]), enable_discovery=False)
    new_config = replace(parse_cli_args(["--new"]), enable_discovery=False)
    old_engine = ChatEngine(default_config).start()
    app = object.__new__(TkinterDemo)
    app.engine = old_engine
    app.subscription = old_engine.subscribe()
    app._switching_identity = False
    app._generation = 0
    app._background_results = queue.Queue()
    app.current_identity_var = _FakeVar()
    app.identity_listbox = _FakeListbox()
    app.nickname_entry = _FakeEntry()
    app.identity_id_entry = _FakeEntry()
    app.tk = SimpleNamespace(END="end")
    app._known_peers = {}
    app._dm_ids = []
    app._topics = []
    app._chat_logs = {}
    app._active_peer = None
    app._active_topic = None
    app._selected_peer_id_value = None
    app._discovery_inflight = False
    app.discovery_status_var = _FakeVar()
    output = []
    app._append = output.append
    app._refresh_peer_tree = lambda: None
    app._refresh_dm_list = lambda: None
    app._refresh_topic_list = lambda: None
    app._refresh_active_chat = lambda: None

    try:
        app._refresh_identity_list()
        assert app._identity_profile_ids == ["default", new_config.identity_name]
        assert app.identity_listbox.curselection() == (0,)

        app._switch_identity(new_config.identity_name)
        _generation, action, result, on_success, error = (
            app._background_results.get(timeout=10)
        )
        assert action == "Switch identity"
        assert error is None

        # Don't start a second worker just to reload peer lists in this test.
        app._run_background = lambda *_args, **_kwargs: None
        on_success(result)

        assert app.engine is not old_engine
        assert app.engine.config.identity_name == new_config.identity_name
        assert app.identity_id_entry.value == app.engine.peer_id
        assert app.current_identity_var.value == f"Active: {new_config.identity_name}"
        assert any("Switched to identity" in line for line in output)
    finally:
        app.subscription.close()
        if app.engine and app.engine.is_running:
            app.engine.stop()


def test_group_message_entry_sends_to_active_topic():
    class _Engine:
        def __init__(self):
            self.sent = []

        def send_group(self, topic, text):
            self.sent.append((topic, text))
            future = Future()
            future.set_result(None)
            return future

    app = object.__new__(TkinterDemo)
    app.engine = _Engine()
    app._active_peer = None
    app._active_topic = "room"
    app.tk = SimpleNamespace(END="end")
    app.message_entry = _FakeEntry("hello group")
    app._background_results = queue.Queue()

    app.send_message()
    app._background_results.get(timeout=3)

    assert app.engine.sent == [("room", "hello group")]


def test_tkinter_frontend_receives_engine_dm_event(tmp_path):
    cfg_a = Config(data_dir=tmp_path / "alice")
    cfg_b = Config(data_dir=tmp_path / "bob")
    set_nickname(cfg_a, load_or_create_identity(cfg_a), "alice")
    set_nickname(cfg_b, load_or_create_identity(cfg_b), "bob")
    alice = ChatEngine(cfg_a).start()
    bob = ChatEngine(cfg_b).start()
    app = None
    try:
        app = object.__new__(TkinterDemo)
        app.engine = bob
        app.subscription = bob.subscribe()
        app._active_peer = None
        app._active_topic = None
        app._known_peers = {}
        app._dm_ids = []
        app._topics = []
        app._chat_logs = {}
        app._bootstrap_ids = set()
        displayed: list[str] = []
        app._append = displayed.append
        app._refresh_peer_tree = lambda: None
        app._refresh_dm_list = lambda: None
        app._refresh_topic_list = lambda: None
        app._refresh_active_chat = lambda: None
        app._show_tab = lambda _name: None

        alice.connect(bob.dial_multiaddr).result(timeout=15)
        alice.send_dm(bob.peer_id, "hello from another frontend").result(timeout=15)
        while event := app.subscription.poll():
            app._handle_event(event)

        assert app._active_peer is None
        assert app._active_topic is None
        received_lines = app._chat_logs[f"dm:{alice.peer_id}"]
        assert len(received_lines) == 1
        assert "<- alice: hello from another frontend" in received_lines[0]
        assert all("hello from another frontend" not in line for line in displayed)
    finally:
        if app is not None:
            app.subscription.close()
        alice.stop()
        bob.stop()
