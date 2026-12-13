"""DM teardown hang repro with full trio task-stack dump on timeout."""

from __future__ import annotations

import faulthandler
import logging
import pathlib
import tempfile
import traceback

import trio
from libp2p.peer.peerinfo import info_from_p2p_addr

from safechat.chat.dm import DMService
from safechat.config import Config
from safechat.identity import load_or_create_identity, set_nickname
from safechat.node import create_host, peer_multiaddr, run_host, wait_for_identify

OUT = pathlib.Path(tempfile.gettempdir()) / "opencode" / "repro2.txt"
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text("", encoding="utf-8")


def log(msg: str) -> None:
    with OUT.open("a", encoding="utf-8") as f:
        f.write(msg + "\n")


def _coro_chain(coro):
    chain = []
    seen = set()
    while coro is not None and id(coro) not in seen:
        seen.add(id(coro))
        frame = getattr(coro, "cr_frame", None)
        if frame is None:
            frame = getattr(coro, "gi_frame", None)
        chain.append(frame)
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None)
    return [f for f in chain if f is not None]


def dump_tasks(tag: str) -> None:
    log(f"===== TASK DUMP ({tag}) =====")
    try:
        from trio._core._run import GLOBAL_RUN_CONTEXT

        runner = GLOBAL_RUN_CONTEXT.runner
        tasks = list(runner.tasks)
        log(f"total tasks: {len(tasks)}")
        for task in tasks:
            log(f"--- task: {task.name}")
            for frame in _coro_chain(task.coro):
                code = frame.f_code
                log(f"      {code.co_filename}:{frame.f_lineno} in {code.co_name}")
    except Exception:
        log("task dump failed:\n" + traceback.format_exc())


def _identity(tmp: pathlib.Path, name: str):
    cfg = Config(data_dir=tmp / name)
    ident = load_or_create_identity(cfg)
    return cfg, set_nickname(cfg, ident, name)


async def scenario() -> None:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="safechat-repro-"))
    cfg_a, ident_a = _identity(tmp, "alice")
    cfg_b, ident_b = _identity(tmp, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    log("enter hosts")
    async with run_host(host_a, cfg_a), run_host(host_b, cfg_b):
        log("hosts running; connecting")
        await host_a.connect(info_from_p2p_addr(peer_multiaddr(host_b)))
        await wait_for_identify(host_a, ident_b.peer_id)
        log("connected; enter dm_a")
        async with DMService(host_a, ident_a) as dm_a:
            log("dm_a entered; enter dm_b")
            async with DMService(host_b, ident_b) as dm_b:
                log("dm_b entered; open_dm")
                channel = await dm_a.open_dm(ident_b.peer_id)
                log(f"open_dm done nick={channel.peer_nickname}")
                with trio.move_on_after(5.0) as scope:
                    while ident_a.peer_id not in dm_b.channels:
                        await trio.sleep(0.05)
                log(
                    f"settle done cancelled={scope.cancelled_caught} "
                    f"a={len(dm_a.channels)} b={len(dm_b.channels)}"
                )
                assert channel.peer_id == ident_b.peer_id
                assert channel.peer_nickname == "bob"
                assert set(dm_a.channels) == {ident_b.peer_id}
                assert set(dm_b.channels) == {ident_a.peer_id}
                log("asserts pass; exiting dm_b")
            log("dm_b exited")
        log("dm_a exited")
    log("hosts exited")
    log("SCENARIO COMPLETE")


async def main() -> None:
    async with trio.open_nursery() as nursery:
        nursery.start_soon(scenario, name="scenario")

        async def watchdog() -> None:
            await trio.sleep(30)
            dump_tasks("watchdog 30s")
            nursery.cancel_scope.cancel()

        nursery.start_soon(watchdog, name="watchdog")
    log("nursery exited")


if __name__ == "__main__":
    logging.basicConfig(level=logging.CRITICAL)
    logging.getLogger("libp2p").setLevel(logging.CRITICAL)
    fh = (OUT.parent / "repro2_faulthandler.txt").open("w", encoding="utf-8")
    faulthandler.dump_traceback_later(120, exit=True, file=fh)
    try:
        trio.run(main)
    except BaseException:
        log("trio.run raised:\n" + traceback.format_exc())
        raise
    log("PROCESS COMPLETE")
