"""T7 tests: UI-agnostic ChatEngine driven from plain threads.

No pytest-trio here: the engine must be usable from ordinary synchronous
code (a CLI thread or a Tkinter main loop), which is exactly what a Tkinter
frontend will do later.
"""

from __future__ import annotations

import pathlib
import queue
import re
import time
from dataclasses import replace

import pytest

from safechat.config import Config
from safechat.engine import (
    ChatEngine,
    DiscoveryStatusEvent,
    ErrorEvent,
    MessageEvent,
    PeerDiscoveredEvent,
    PeerDownEvent,
    PeerUpEvent,
    TopicEvent,
)
from safechat.identity import load_or_create_identity, set_nickname


def _config_with_nickname(tmp_path: pathlib.Path, name: str) -> Config:
    cfg = Config(data_dir=tmp_path / name)
    set_nickname(cfg, load_or_create_identity(cfg), name)
    return cfg


@pytest.fixture
def engines(tmp_path):
    """Two started engines (alice, bob) on loopback; stopped on teardown."""
    cfg_a = _config_with_nickname(tmp_path, "alice")
    cfg_b = _config_with_nickname(tmp_path, "bob")
    engine_a = ChatEngine(cfg_a)
    engine_b = ChatEngine(cfg_b)
    engine_a.start()
    engine_b.start()
    try:
        yield engine_a, engine_b
    finally:
        engine_a.stop()
        engine_b.stop()


def test_engine_start_exposes_dialable_identity(engines):
    engine_a, engine_b = engines
    assert engine_a.is_running and engine_b.is_running
    assert engine_a.peer_id and engine_b.peer_id
    assert engine_a.peer_id != engine_b.peer_id
    assert engine_a.nickname == "alice"
    assert engine_a.multiaddrs
    assert engine_a.dial_multiaddr.endswith(f"/p2p/{engine_a.peer_id}")


def test_connect_send_dm_and_receive_event(engines):
    engine_a, engine_b = engines
    sub_a = engine_a.subscribe()
    sub_b = engine_b.subscribe()
    try:
        engine_a.connect(engine_b.dial_multiaddr).result(timeout=15)
        up = sub_a.get(timeout=5)
        assert isinstance(up, PeerUpEvent)
        assert up.peer_id == engine_b.peer_id

        engine_a.send_dm(engine_b.peer_id, "hello bob 👋").result(timeout=15)

        # B receives the decrypted message with A's nickname.
        incoming = sub_b.get(timeout=10)
        while isinstance(incoming, PeerUpEvent):  # handshake peer-up may come first
            incoming = sub_b.get(timeout=10)
        assert isinstance(incoming, MessageEvent)
        assert incoming.direction == "in"
        assert incoming.peer_id == engine_a.peer_id
        assert incoming.nickname == "alice"
        assert incoming.text == "hello bob 👋"
        assert incoming.timestamp > 0

        # A sees its own outgoing message as an event too.
        outgoing = sub_a.get(timeout=10)
        while not isinstance(outgoing, MessageEvent):
            outgoing = sub_a.get(timeout=10)
        assert outgoing.direction == "out"
        assert outgoing.peer_id == engine_b.peer_id

        # The handshake taught A that B is "bob" and the DM is open.
        peers = engine_a.list_peers().result(timeout=5)
        assert [
            (p.peer_id, p.nickname, p.dm_open, p.is_bootstrap) for p in peers
        ] == [
            (engine_b.peer_id, "bob", True, False)
        ]
    finally:
        sub_a.close()
        sub_b.close()


def test_anonymous_inbound_connection_is_marked_infrastructure(engines):
    """An inbound connection with no /connect, DM or nickname is DHT-style
    noise (like the public bootstrap/routing peers) and must be flagged so
    the UI can hide it — real chat peers are never flagged."""
    engine_a, engine_b = engines
    # B dials A: from A's perspective the peer is connected but never
    # explicitly remembered (no /connect on A, no DM opened by A).
    engine_b.connect(engine_a.dial_multiaddr).result(timeout=15)
    deadline = time.monotonic() + 15
    peers: list = []
    while time.monotonic() < deadline:
        peers = engine_a.list_peers().result(timeout=5)
        if peers:
            break
        time.sleep(0.2)
    assert [p.peer_id for p in peers] == [engine_b.peer_id]
    assert peers[0].is_bootstrap is True


def test_nickname_exchange_and_change_propagate_without_a_dm(engines):
    engine_a, engine_b = engines
    sub_a = engine_a.subscribe()
    try:
        engine_a.connect(engine_b.dial_multiaddr).result(timeout=15)
        peers = engine_a.list_peers().result(timeout=5)
        bob = next(peer for peer in peers if peer.peer_id == engine_b.peer_id)
        assert bob.nickname == "bob"
        assert bob.dm_open is False
        assert bob.is_bootstrap is False

        engine_b.set_nickname("robert").result(timeout=10)
        deadline = time.monotonic() + 5
        update_event = None
        while time.monotonic() < deadline and update_event is None:
            event = sub_a.poll()
            if (
                isinstance(event, PeerUpEvent)
                and event.peer_id == engine_b.peer_id
                and event.nickname == "robert"
            ):
                update_event = event
            elif event is None:
                time.sleep(0.02)

        peers = engine_a.list_peers().result(timeout=5)
        bob = next(peer for peer in peers if peer.peer_id == engine_b.peer_id)
        assert bob.nickname == "robert"
        assert bob.dm_open is False
        assert update_event is not None
    finally:
        sub_a.close()


def test_dm_history_is_persisted_encrypted(engines):
    engine_a, engine_b = engines
    sub_b = engine_b.subscribe()
    try:
        engine_a.connect(engine_b.dial_multiaddr).result(timeout=15)
        engine_a.send_dm(engine_b.peer_id, "persist me 💾").result(timeout=15)
        incoming = _find_event(
            sub_b,
            lambda e: isinstance(e, MessageEvent) and e.direction == "in",
            timeout=10.0,
        )
        assert incoming is not None and incoming.text == "persist me 💾"

        out = engine_a.history(engine_b.peer_id, "dm").result(timeout=10)
        assert [(e.direction, e.text) for e in out] == [
            ("out", "persist me 💾")
        ]
        assert out[0].peer_id == engine_b.peer_id
        assert out[0].nickname == "bob"
        assert engine_a.history_peers().result(timeout=10) == [engine_b.peer_id]
        assert engine_a.history_peer_nicknames().result(timeout=10) == {
            engine_b.peer_id: "bob"
        }

        # B's incoming record is written right after the event is published.
        deadline = time.monotonic() + 10
        received = []
        while not received and time.monotonic() < deadline:
            received = engine_b.history(engine_a.peer_id, "dm").result(timeout=10)
            if not received:
                time.sleep(0.1)
        assert [(e.direction, e.text) for e in received] == [
            ("in", "persist me 💾")
        ]

        # At rest it is ciphertext, not JSON.
        raw = next(
            path for path in (engine_b.config.history_dir).glob("dm-*.bin")
        ).read_bytes()
        assert b"persist me" not in raw
    finally:
        sub_b.close()


def test_disconnect_reports_peer_down(engines):
    engine_a, engine_b = engines
    sub = engine_a.subscribe()
    try:
        engine_a.connect(engine_b.dial_multiaddr).result(timeout=15)
        engine_a.send_dm(engine_b.peer_id, "hey").result(timeout=15)
        engine_a.disconnect(engine_b.peer_id).result(timeout=15)
        events = []
        for _ in range(10):
            event = sub.get(timeout=5)
            events.append(event)
            if isinstance(event, PeerDownEvent):
                break
        assert any(isinstance(e, PeerDownEvent) for e in events)
        assert engine_a.list_peers().result(timeout=5) == []
    finally:
        sub.close()


def test_group_message_roundtrip_between_engines(engines, tmp_path):
    engine_a, engine_b = engines
    sub_a = engine_a.subscribe()
    sub_b = engine_b.subscribe()
    third = ChatEngine(_config_with_nickname(tmp_path, "carol"))
    third.start()
    sub_c = third.subscribe()
    try:
        engine_a.connect(engine_b.dial_multiaddr).result(timeout=15)
        third.connect(engine_a.dial_multiaddr).result(timeout=15)

        assert engine_a.join("lobby", "shared pw").result(timeout=10) == "lobby"
        assert engine_b.join("lobby", "shared pw").result(timeout=10) == "lobby"
        assert third.join("lobby", "wrong pw").result(timeout=10) == "lobby"
        assert engine_a.list_topics().result(timeout=5) == ["lobby"]

        joined = _find_event(
            sub_a, lambda e: isinstance(e, TopicEvent) and e.topic == "lobby"
        )
        assert joined is not None and joined.joined

        # Gossipsub mesh formation is heartbeat-driven; retry until the
        # subscription announcements have propagated.
        seen_b = None
        deadline = time.monotonic() + 20
        while seen_b is None and time.monotonic() < deadline:
            engine_a.send_group("lobby", "hello group").result(timeout=10)
            seen_b = _find_event(
                sub_b,
                lambda e: isinstance(e, MessageEvent) and e.topic == "lobby",
                timeout=1.0,
            )
            if seen_b is None:
                time.sleep(0.3)
        assert seen_b is not None
        assert seen_b.direction == "in"
        assert seen_b.text == "hello group"
        assert seen_b.nickname == "alice"
        assert seen_b.peer_id == engine_a.peer_id
        assert seen_b.undecryptable is False

        # The host that joined with the wrong password only sees a placeholder.
        seen_c = None
        deadline = time.monotonic() + 20
        while seen_c is None and time.monotonic() < deadline:
            engine_a.send_group("lobby", "hello group").result(timeout=10)
            seen_c = _find_event(
                sub_c,
                lambda e: isinstance(e, MessageEvent) and e.topic == "lobby",
                timeout=1.0,
            )
            if seen_c is None:
                time.sleep(0.3)
        assert seen_c is not None
        assert seen_c.undecryptable is True
        assert seen_c.text == ""
        assert seen_c.peer_id == engine_a.peer_id

        with pytest.raises(Exception):
            engine_a.send_group("missing", "x").result(timeout=5)

        # Leave emits TopicEvent and stops publishing to that topic.
        assert engine_a.leave("lobby").result(timeout=10) is True
        assert engine_a.list_topics().result(timeout=5) == []
        while True:
            event = sub_a.get(timeout=5)
            if isinstance(event, TopicEvent) and not event.joined:
                break
        assert engine_a.leave("lobby").result(timeout=5) is False
    finally:
        sub_a.close()
        sub_b.close()
        sub_c.close()
        third.stop()


def test_discovery_peer_is_reported_and_discover_returns_it(tmp_path):
    """A local host used as a bootstrap node is found and listed by /discover."""
    cfg_b = _config_with_nickname(tmp_path, "bob")
    engine_b = ChatEngine(cfg_b).start()
    cfg_a = replace(
        _config_with_nickname(tmp_path, "alice"),
        enable_discovery=True,
        bootstrap_nodes=(engine_b.dial_multiaddr,),
    )
    engine_a = ChatEngine(cfg_a).start()
    sub = engine_a.subscribe()
    try:
        found = _find_event(
            sub,
            lambda e: isinstance(e, PeerDiscoveredEvent)
            and e.peer_id == engine_b.peer_id,
            timeout=30.0,
        )
        assert found is not None
        assert found.source == "bootstrap"
        assert found.multiaddrs

        peers = engine_a.discover(timeout=5).result(timeout=30)
        by_id = {p.peer_id: p for p in peers}
        assert engine_b.peer_id in by_id
        assert all(
            addr.endswith(f"/p2p/{engine_b.peer_id}")
            for addr in by_id[engine_b.peer_id].multiaddrs
        )

        # Discovery status is surfaced for UIs (ready or degraded both fine
        # here: the stand-in bootstrap node does not speak the DHT protocol).
        status = _find_event(
            sub, lambda e: isinstance(e, DiscoveryStatusEvent), timeout=10.0
        )
        assert status is not None
        assert engine_a.is_running
    finally:
        sub.close()
        engine_a.stop()
        engine_b.stop()


def _find_event(sub, predicate, timeout: float = 2.0):
    """Drain `sub` until a matching event arrives or timeout elapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            event = sub.get(timeout=0.2)
        except queue.Empty:
            continue
        if predicate(event):
            return event
    return None


def test_nickname_change_is_applied(engines):
    engine_a, _ = engines
    engine_a.set_nickname("alice2").result(timeout=5)
    assert engine_a.nickname == "alice2"
    # Persisted for the next start.
    again = load_or_create_identity(engine_a.config)
    assert again.nickname == "alice2"


def test_commands_after_stop_raise(tmp_path):
    engine = ChatEngine(Config(data_dir=tmp_path / "solo"))
    engine.start()
    engine.stop()
    assert not engine.is_running
    with pytest.raises(RuntimeError):
        engine.send_dm("16Uiu2HAmNotRunning", "hi")


def test_error_events_reach_subscribers(tmp_path):
    """A failed connect surfaces on the command future and as ErrorEvent."""
    cfg = _config_with_nickname(tmp_path, "lonely")
    engine = ChatEngine(cfg)
    engine.start()
    sub = engine.subscribe()
    try:
        bad = (
            "/ip4/127.0.0.1/tcp/1/p2p/"
            "16Uiu2HAkzmMa9chjq3HK7ZrEEvJiNpyS9E9XB57fx5bEBfWiwYxN"
        )
        with pytest.raises(Exception):
            engine.connect(bad).result(timeout=20)
        assert engine.is_running  # a failed command must not kill the engine
        event = sub.get(timeout=5)
        assert isinstance(event, ErrorEvent)
    finally:
        sub.close()
        engine.stop()


def test_core_modules_have_no_ui_imports():
    """Static check from PLAN T7: no UI toolkits outside safechat/ui/."""
    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "safechat"
    pattern = re.compile(r"^\s*(?:from|import)\s+(prompt_toolkit|tkinter|rich)\b", re.M)
    offenders = []
    for path in root.rglob("*.py"):
        if "ui" in path.parts:
            continue
        match = pattern.search(path.read_text(encoding="utf-8"))
        if match is not None:
            offenders.append(f"{path.name}: {match.group(1)}")
    assert offenders == []


def test_subscriptions_are_independent(engines):
    engine_a, engine_b = engines
    one = engine_a.subscribe()
    two = engine_a.subscribe()
    try:
        engine_a.connect(engine_b.dial_multiaddr).result(timeout=15)
        first = one.get(timeout=5)
        second = two.get(timeout=5)
        assert isinstance(first, PeerUpEvent) and isinstance(second, PeerUpEvent)
        # Connect may now publish a second PeerUpEvent when the nickname
        # exchange fills in the peer's name.
        while two.poll() is not None:
            pass
        one.close()
        engine_b.set_nickname("bobby").result(timeout=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            event = two.poll()
            if isinstance(event, PeerUpEvent) and event.nickname == "bobby":
                break
            if event is None:
                time.sleep(0.02)
        else:
            raise AssertionError("remaining subscription missed nickname update")
    finally:
        one.close()
        two.close()
