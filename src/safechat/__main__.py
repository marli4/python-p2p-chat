"""Entry point: python -m safechat.

Usage (T11+):
    python -m safechat                   # starts engine + CLI TUI
    safechat-cli                         # same, alias for the prompt_toolkit TUI

T10 and below: shows a stub until the engine/CLI wiring is complete.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from safechat.config import Config
from safechat.engine import ChatEngine
from safechat.ui.cli import SAFECHATUI, main as ui_main


def _make_config() -> Config:
    data_dir = Path(
        os.environ.get("SAFECHAT_HOME", str(Path.home() / ".safechat"))
    )
    return Config(data_dir=data_dir, enable_discovery=True)


def main() -> None:
    config = _make_config()
    engine = ChatEngine(config)
    engine.start()

    try:
        ui = SAFECHATUI()
        ui.run(engine)
    finally:
        engine.stop()


if __name__ == "__main__":
    main()
