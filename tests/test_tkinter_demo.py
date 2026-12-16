"""Headless tests for the Tkinter demo's engine-event presentation."""

import queue

from safechat.config import Config
from safechat.engine import (
    ChatEngine,
    DiscoveryStatusEvent,
    ErrorEvent,
    MessageEvent,
    PeerDownEvent,
    PeerUpEvent,
    TopicEvent,
)
from safechat.identity import load_or_create_identity, set_nickname
from safechat.ui.tkinter_demo import TkinterDemo, _event_text


class _FakeTranscript:
    def __init__(self):
        self.lines: list[str] = []

    def configure(self, **_kwargs):
        pass

    def insert(self, _where, text):
        self.lines.append(text)

    def see(self, _where):
        pass


class _FakeEntry:
    def __init__(self):
        self.value = ""

    def delete(self, _start, _end):
        self.value = ""

    def insert(self, _where, value):
        self.value = value


class _FakeRoot:
    def after(self, *_args):
        pass


def test_tkinter_demo_formats_incoming_and_outgoing_messages():
    incoming = MessageEvent(
        peer_id="peer-a", nickname="alice", text="hello", direction="in", timestamp=10
    )
    outgoing = MessageEvent(
        peer_id="peer-a", nickname="me", text="hi", direction="out", timestamp=11
    )

    assert _event_text(incoming) == "[10] alice: hello"
    assert _event_text(outgoing) == "[11] you: hi"


def test_tkinter_demo_formats_engine_status_events():
    assert _event_text(PeerUpEvent(peer_id="peer-a", nickname="alice")) == (
        "Peer connected: peer-a (alice)"
    )
    assert _event_text(PeerDownEvent(peer_id="peer-a")) == "Peer disconnected: peer-a"
    assert _event_text(TopicEvent(topic="room", joined=True)) == "Topic room: joined"
    assert _event_text(DiscoveryStatusEvent(kind="ready", message="online")) == (
        "Discovery: online"
    )
    assert _event_text(ErrorEvent(error=ValueError("bad input"))) == (
        "Error: bad input"
    )


def test_tkinter_demo_polls_incoming_message_from_engine(tmp_path):
    cfg_a = Config(data_dir=tmp_path / "alice")
    cfg_b = Config(data_dir=tmp_path / "bob")
    set_nickname(cfg_a, load_or_create_identity(cfg_a), "alice")
    set_nickname(cfg_b, load_or_create_identity(cfg_b), "bob")
    alice = ChatEngine(cfg_a).start()
    bob = ChatEngine(cfg_b).start()
    app = None
    try:
        app = object.__new__(TkinterDemo)
        app.root = _FakeRoot()
        app.engine = bob
        app.subscription = bob.subscribe()
        app._active_peer = None
        app._background_results = queue.Queue()
        app._closed = False
        app.transcript = _FakeTranscript()
        app.peer_entry = _FakeEntry()

        alice.connect(bob.dial_multiaddr).result(timeout=15)
        alice.send_dm(bob.peer_id, "hello from the CLI side").result(timeout=15)
        app._poll()

        assert app._active_peer == alice.peer_id
        assert app.peer_entry.value == alice.peer_id
        assert any("alice: hello from the CLI side" in line for line in app.transcript.lines)
    finally:
        if app is not None:
            app.subscription.close()
        alice.stop()
        bob.stop()
