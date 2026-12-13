"""Phase-timed repro for the DM teardown hang (T6 debugging).

Mirrors tests/test_dm.py::test_open_dm_handshake but wraps every step in a
trio.move_on_after phase so we can see exactly where the deadlock happens.
Exits non-zero on the first phase timeout; faulthandler backstop at 90s.
"""

from __future__ import annotations

import faulthandler
import pathlib
import sys
import tempfile
import time

import trio
from libp2p.peer.peerinfo import info_from_p2p_addr

from safechat.chat.dm import DMService
from safechat.config import Config
from safechat.identity import load_or_create_identity, set_nickname
from safechat.node import create_host, peer_multiaddr, run_host, wait_for_identify

PHASE_TIMEOUT = 12.0


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def phase(name: str, coro) -> None:
    log(f"PHASE START: {name}")
    with trio.move_on_after(PHASE_TIMEOUT) as scope:
        await coro
    if scope.cancelled_caught:
        log(f"*** PHASE TIMEOUT: {name} ***")
        sys.exit(2)
    log(f"PHASE DONE: {name}")


def _identity(tmp: pathlib.Path, name: str):
    cfg = Config(data_dir=tmp / name)
    ident = load_or_create_identity(cfg)
    return cfg, set_nickname(cfg, ident, name)


async def main() -> None:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="safechat-repro-"))
    cfg_a, ident_a = _identity(tmp, "alice")
    cfg_b, ident_b = _identity(tmp, "bob")
    host_a = create_host(ident_a, cfg_a)
    host_b = create_host(ident_b, cfg_b)

    ctx_a = run_host(host_a, cfg_a)
    ctx_b = run_host(host_b, cfg_b)
    await phase("enter host_a", ctx_a.__aenter__())
    await phase("enter host_b", ctx_b.__aenter__())

    try:
        await phase(
            "connect", host_a.connect(info_from_p2p_addr(peer_multiaddr(host_b)))
        )
        await phase("identify", wait_for_identify(host_a, ident_b.peer_id))

        dm_a = DMService(host_a, ident_a)
        dm_b = DMService(host_b, ident_b)
        await phase("enter dm_a", dm_a.__aenter__())
        await phase("enter dm_b", dm_b.__aenter__())

        async def open_and_settle() -> None:
            channel = await dm_a.open_dm(ident_b.peer_id)
            log(f"  open_dm returned: peer={channel.peer_short_id} nick={channel.peer_nickname}")
            ok = False
            for _ in range(100):
                if ident_a.peer_id in dm_b.channels:
                    ok = True
                    break
                await trio.sleep(0.05)
            log(f"  B sees channel: {ok}; A channels={len(dm_a.channels)} B channels={len(dm_b.channels)}")

        await phase("open_dm+settle", open_and_settle())

        # --- teardown, mirroring 'async with' exit order (dm_b first) ---
        await phase("dm_b.shutdown", dm_b.shutdown())
        await phase("dm_b.nursery-exit", dm_b._stack.aclose())
        await phase("dm_a.shutdown", dm_a.shutdown())
        await phase("dm_a.nursery-exit", dm_a._stack.aclose())
    finally:
        await phase("exit host_b", ctx_b.__aexit__(None, None, None))
        await phase("exit host_a", ctx_a.__aexit__(None, None, None))

    log("ALL PHASES DONE -- no hang")


if __name__ == "__main__":
    faulthandler.dump_traceback_later(100, exit=True)
    trio.run(main)
    log("SCRIPT FINISHED")
