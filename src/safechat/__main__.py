"""Entry point: python -m safechat.

Usage (T11+):
    python -m safechat                   # starts engine + CLI TUI
    python -m safechat --new             # create and start a persistent identity
    python -m safechat --identity NAME   # reuse a saved identity profile
    python -m safechat --data-dir DIR --port N   # custom profile root / port
    safechat-cli                         # same, alias for the prompt_toolkit TUI

T10 and below: shows a stub until the engine/CLI wiring is complete.
"""

from __future__ import annotations

import logging

from safechat.config import Config, parse_cli_args
from safechat.engine import ChatEngine
from safechat.ui.cli import SAFECHATUI, main as ui_main

# Silence noisy py-libp2p transport/muxer/logging that floods the CLI stdout.
# These messages (logger.error on unreachable peers, MultiAddr IDNA errors,
# kad_dht peer_routing warnings) are operational noise in a LAN/dev
# environment; we suppress them entirely so the CLI TUI output stays clean.
_LOG_SUPPRESS = [
    "libp2p",
    "libp2p.transport.manager",
    "libp2p.host.basic_host",
    "libp2p.protocol_muxer.multiselect_client",
    "libp2p.network.swarm",
    "libp2p.network.auto_connector",
    "libp2p.transport.tcp.tcp",
    "libp2p.kad_dht.peer_routing",
    "multiaddr",
    "idna",
]

for name in _LOG_SUPPRESS:
    logging.getLogger(name).setLevel(logging.CRITICAL)


def _make_config(argv: list[str] | None = None) -> Config:
    """Build the runtime Config (thin wrapper over :func:`parse_cli_args`).

    Kept for backwards compatibility; the real parsing lives in
    ``safechat.config.parse_cli_args`` so ``safechat-cli`` behaves the same.
    """
    return parse_cli_args(argv)


def main() -> None:
    config = _make_config()
    engine = ChatEngine(config)
    engine.start()

    # Show which personality is active so it is verifiable at a glance.
    print(f"[safechat] identity: {config.identity_name}")
    print(f"[safechat] data dir: {config.data_dir}")
    print(f"[safechat] peer id:  {engine.peer_id}")

    try:
        ui = SAFECHATUI()
        ui.run(engine)
    finally:
        # The engine thread is a daemon: on CLI exit we do not block on
        # engine.stop() (which can hang if the discovery service's cleanup
        # is slow) — skip the join.
        engine.stop(wait=False)


if __name__ == "__main__":
    main()
