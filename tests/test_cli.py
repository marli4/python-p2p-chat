"""Focused tests for CLI commands that route to engine APIs."""

import asyncio
from concurrent.futures import Future
from dataclasses import replace
from types import SimpleNamespace
import io

from safechat.config import parse_cli_args
from safechat.engine import ChatEngine, MessageEvent, PeerInfo
from safechat.ui.cli import SAFECHATUI


class _HistoryEngine:
    def __init__(self):
        self.calls = []

    def history(self, conversation, kind, limit):
        self.calls.append((conversation, kind, limit))
        future = Future()
        future.set_result([])
        return future


def test_history_routes_to_active_dm():
    ui = SAFECHATUI()
    engine = _HistoryEngine()
    ui.state.engine = engine
    ui.state.current_peer = "peer-id"

    ui._cmd_history(12)

    assert engine.calls == [("peer-id", "dm", 12)]
    assert ui.state.output_history[-1] == "No history."


def test_history_routes_to_active_group():
    ui = SAFECHATUI()
    engine = _HistoryEngine()
    ui.state.engine = engine
    ui.state.current_topic = "room"

    ui._cmd_history(4)

    assert engine.calls == [("room", "group", 4)]


def test_history_requires_an_active_conversation():
    ui = SAFECHATUI()
    engine = _HistoryEngine()
    ui.state.engine = engine

    ui._cmd_history(10)

    assert engine.calls == []
    assert "No active conversation" in ui.state.output_history[-1]


def test_cli_switches_identity_without_restarting_ui(tmp_path):
    profile_root = tmp_path / "profiles-root"
    default_config = replace(
        parse_cli_args(["--data-dir", str(profile_root)]),
        enable_discovery=False,
    )
    new_config = replace(
        parse_cli_args(["--data-dir", str(profile_root), "--new"]),
        enable_discovery=False,
    )
    old_engine = ChatEngine(default_config).start()
    ui = SAFECHATUI()
    ui.state.engine = old_engine
    ui.state.subscription = old_engine.subscribe()
    ui._output = ui.state.output_history.append
    try:
        ui._cmd_identity(new_config.identity_name)

        assert ui.state.engine is not old_engine
        assert ui.state.engine.config.identity_name == new_config.identity_name
        assert not old_engine.is_running
        assert ui.state.subscription is not None
        assert not ui.state.subscription.closed
        assert any("Switched to identity" in line for line in ui.state.output_history)
    finally:
        if ui.state.subscription:
            ui.state.subscription.close()
        if ui.state.engine and ui.state.engine.is_running:
            ui.state.engine.stop()


def test_join_requires_password_and_explains_it_must_match():
    ui = SAFECHATUI()
    ui._output = ui.state.output_history.append

    ui._handle_command("/join /b/")

    assert "Usage: /join <topic> <password>" in ui.state.output_history[-1]
    assert "same password" in ui.state.output_history[-1]


def test_undecryptable_group_message_is_ignored():
    ui = SAFECHATUI()
    ui._output = ui.state.output_history.append
    ui._process_event(
        MessageEvent(
            peer_id="16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS",
            nickname="",
            text="",
            direction="in",
            topic="/b/",
            undecryptable=True,
            timestamp=10,
        )
    )

    assert ui.state.output_history == []


def test_group_message_shows_sender_and_direction():
    ui = SAFECHATUI()
    ui._output = ui.state.output_history.append
    ui._process_event(
        MessageEvent(
            peer_id="peer-a",
            nickname="alice",
            text="hello room",
            direction="in",
            topic="/b/",
            timestamp=10,
        )
    )

    assert ui.state.output_history[-1] == "[10] #/b/ <- alice: hello room"


def test_peers_full_displays_complete_peer_ids():
    ui = SAFECHATUI()
    peer_ids = [
        "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS",
        "16Uiu2HAmLxyUjeAnkCvXx4C7DM9vBXm5L3",
    ]

    class _PeersEngine:
        def list_peers(self):
            future = Future()
            future.set_result(
                [
                    PeerInfo(peer_id=peer_id, nickname=nickname, dm_open=True)
                    for peer_id, nickname in zip(peer_ids, ("alice", "carol"))
                ]
            )
            return future

    ui.state.engine = _PeersEngine()

    ui._handle_command("/peers --full")

    assert all(peer_id in ui.state.output_history[-1] for peer_id in peer_ids)
    assert "nick=alice" in ui.state.output_history[-1]


def test_unique_short_peer_id_resolves_to_full_id():
    ui = SAFECHATUI()
    peer_id = "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS"
    ui.state.peers[peer_id] = "alice"

    assert ui._resolve_peer("16Uiu2HAmL") == peer_id


def test_peer_id_prefix_shorter_than_ten_chars_is_rejected():
    ui = SAFECHATUI()
    ui._output = ui.state.output_history.append
    ui.state.peers["16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS"] = "alice"

    assert ui._resolve_peer("16Uiu2HA") is None
    assert "at least 10 characters" in ui.state.output_history[-1]


def test_ambiguous_short_peer_id_is_rejected():
    ui = SAFECHATUI()
    ui._output = ui.state.output_history.append
    ui.state.peers.update({
        "16Uiu2HAmLprLMuEDE2U584Ajk2QBkNMjt6bkyY6W44XCALs93TyS": "alice",
        "16Uiu2HAmLxyUjeAnkCvXx4C7DM9vBXm5L3": "bob",
    })

    assert ui._resolve_peer("16Uiu2HAmL") is None
    assert "Ambiguous peer prefix" in ui.state.output_history[-1]


def test_prompt_polls_and_renders_events_before_input_finishes():
    ui = SAFECHATUI()
    message = MessageEvent(
        peer_id="peer-a", nickname="alice", text="hello", direction="in"
    )
    rendered = []
    ui._process_event = rendered.append

    class _Subscription:
        def __init__(self):
            self.events = [message]

        def poll(self):
            return self.events.pop(0) if self.events else None

    class _Session:
        def __init__(self):
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def prompt_async(self, _prompt):
            self.started.set()
            await self.release.wait()
            return "reply"

    async def run_test():
        session = _Session()

        async def release_after_event():
            await session.started.wait()
            await asyncio.sleep(0.05)
            assert rendered == [message]
            session.release.set()

        releaser = asyncio.create_task(release_after_event())
        line = await ui._prompt_while_polling(session, _Subscription())
        await releaser
        return line

    assert asyncio.run(run_test()) == "reply"


def test_status_line_shows_nickname_but_not_peer_list():
    ui = SAFECHATUI()
    ui.state.nickname = "bob"
    ui.state.peers["peer-a"] = "alice"

    status = ui._status_line()

    assert "nick=bob" in status
    assert "peers=" not in status


def test_run_initializes_nickname_from_engine(monkeypatch):
    class _Subscription:
        def poll(self):
            return None

        def close(self):
            pass

    class _Engine:
        config = SimpleNamespace(bootstrap_nodes=())
        nickname = "bob"

        def subscribe(self):
            return _Subscription()

        def list_peers(self):
            future = Future()
            future.set_result([])
            return future

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    ui = SAFECHATUI()
    ui.run(_Engine())

    assert ui.state.nickname == "bob"
