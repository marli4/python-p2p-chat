"""Configuration and filesystem paths for safechat.

Data layout (under the data directory):
    <data>/identity/libp2p.key    - secp256k1 private key bytes (T3)
    <data>/identity/e2ee.key      - X25519 private key bytes (T3)
    <data>/identity/nickname.json - persisted nickname (T3)
    <data>/history/               - encrypted conversation logs (T10)

The data directory defaults to ~/.safechat and can be overridden with the
SAFECHAT_HOME environment variable.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ENV_HOME = "SAFECHAT_HOME"

#: Public Kademlia DHT bootstrap nodes used for WAN peer discovery (T9).
#: Source: py-libp2p docs, bootstrap example.
DHT_BOOTSTRAP_NODES: tuple[str, ...] = (
    "/dnsaddr/bootstrap.libp2p.io/p2p/QmbLHAnMoJPWSCR5Zhtx6BHJX9KiKNN6tpvbUcqanj75Nb",
    "/dnsaddr/bootstrap.libp2p.io/p2p/QmNnooDu7bfjPFoTZYxMNLWUQJyrVwtbZg5gBMjTezGAJN",
    "/dnsaddr/bootstrap.libp2p.io/p2p/QmcZf59bWwK5XFi76CZX8cbJ4BhTzzA3gU1ZjYZcYW3dwt",
    "/ip4/104.131.131.82/tcp/4001/p2p/QmaCpDMGvV2BGHeYERUEnRQAwe3N8SzbUtfsmvsqQLuvuJ",
)

#: Default TCP listen port. 0 means "pick a free port automatically".
DEFAULT_PORT = 0

#: libp2p stream protocol IDs.
DM_PROTOCOL_ID = "/safechat/dm/1.0.0"
HISTORY_KDF_INFO = b"safechat-history-v1"
TOPIC_KDF_INFO = b"safechat-topic-v1"


@dataclass(frozen=True)
class Config:
    """Resolved runtime configuration."""

    data_dir: Path
    port: int = DEFAULT_PORT
    bootstrap_nodes: tuple[str, ...] = DHT_BOOTSTRAP_NODES
    nickname: str | None = None
    #: Enable LAN (mDNS) + WAN (Kademlia DHT) discovery. Off by default so
    #: unit tests stay hermetic/offline; the CLI turns it on explicitly.
    enable_discovery: bool = False

    @property
    def identity_dir(self) -> Path:
        return self.data_dir / "identity"

    @property
    def history_dir(self) -> Path:
        return self.data_dir / "history"

    @property
    def libp2p_key_file(self) -> Path:
        return self.identity_dir / "libp2p.key"

    @property
    def e2ee_key_file(self) -> Path:
        return self.identity_dir / "e2ee.key"

    @property
    def nickname_file(self) -> Path:
        return self.identity_dir / "nickname.json"

    def ensure_dirs(self) -> None:
        """Create the data directory tree if missing."""
        self.identity_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)


def load_nickname(config: Config) -> str | None:
    """Read the persisted nickname, or None when not set."""
    try:
        raw = config.nickname_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    data = json.loads(raw)
    return data.get("nickname")


def save_nickname(config: Config, nickname: str) -> None:
    config.ensure_dirs()
    config.nickname_file.write_text(
        json.dumps({"nickname": nickname}, ensure_ascii=False), encoding="utf-8"
    )


def load_config(env: dict[str, str] | None = None, port: int = DEFAULT_PORT) -> Config:
    """Build a Config from the environment.

    `env` defaults to os.environ; tests pass their own mapping.
    """
    env = os.environ if env is None else env
    home = env.get(ENV_HOME, "").strip()
    if home:
        data_dir = Path(home).expanduser()
    else:
        data_dir = Path.home() / ".safechat"
    return Config(data_dir=data_dir, port=port)