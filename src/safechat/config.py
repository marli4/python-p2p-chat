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
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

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
NICK_PROTOCOL_ID = "/safechat/nick/1.0.0"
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
    #: Selected persistent identity profile name, when launched by the CLI.
    identity_name: str | None = None
    #: Root containing the identities/ and profiles/ directories.
    identity_root: Path | None = None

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


USAGE = """\
usage: python -m safechat [--new | --identity NAME] [--data-dir DIR] [--port N]

options:
  --new             Create and start a fresh persistent identity profile.
                    Its generated name is printed at startup.
  --identity NAME   Start with an existing identity profile.
  --list-identities List available profiles and exit.
  --data-dir DIR    Use DIR as the identity/history directory (persists
                    across restarts). Overrides SAFECHAT_HOME / ~/.safechat
                    and is also the root for identity profiles.
  --port N          TCP listen port (0 = pick a free port automatically).
  -h, --help        Show this message and exit.

The default profile uses ~/.safechat. Profiles are listed as files in
~/.safechat/identities/; their key and history data persist under profiles/.
Use --new to create one, then --identity NAME to select it in later runs.
"""


_IDENTITY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def _identity_catalog(data_root: Path) -> Path:
    return data_root / "identities"


def _identity_data_dir(data_root: Path, name: str) -> Path:
    # Preserve the original default profile layout for existing installations.
    return data_root if name == "default" else data_root / "profiles" / name


def _profile_root(config: Config) -> Path:
    if config.identity_root is not None:
        return config.identity_root
    if (
        config.identity_name not in (None, "default")
        and config.data_dir.parent.name == "profiles"
    ):
        return config.data_dir.parent.parent
    return config.data_dir


def list_identity_profiles(config: Config) -> list[str]:
    """List valid persistent identity profile names for a resolved config."""
    data_root = _profile_root(config)
    names = {"default"}
    catalog = _identity_catalog(data_root)
    try:
        profiles = list(catalog.glob("*.json"))
    except OSError:
        profiles = []
    for path in profiles:
        name = path.stem
        try:
            _validate_profile(data_root, name)
        except ValueError:
            continue
        names.add(name)
    return sorted(names)


def select_identity_config(config: Config, name: str) -> Config:
    """Return a config selecting an existing named identity profile."""
    data_root = _profile_root(config)
    if name == "default" and not (_identity_catalog(data_root) / "default.json").exists():
        _register_identity(data_root, "default")
    _validate_profile(data_root, name)
    return replace(
        config,
        data_dir=_identity_data_dir(data_root, name),
        identity_name=name,
        identity_root=data_root,
    )


def _register_identity(data_root: Path, name: str) -> None:
    catalog = _identity_catalog(data_root)
    catalog.mkdir(parents=True, exist_ok=True)
    profile_file = catalog / f"{name}.json"
    try:
        with profile_file.open("x", encoding="utf-8") as handle:
            json.dump({"name": name}, handle)
            handle.write("\n")
    except FileExistsError:
        raise ValueError(f"identity profile {name!r} already exists") from None


def _validate_profile(data_root: Path, name: str) -> None:
    if not _IDENTITY_NAME_RE.fullmatch(name):
        raise ValueError(
            "identity name must start with a letter or digit and contain "
            "only letters, digits, '.', '_' or '-' (max 64 characters)"
        )
    profile_file = _identity_catalog(data_root) / f"{name}.json"
    if not profile_file.is_file():
        raise ValueError(f"unknown identity profile: {name}")
    try:
        profile = json.loads(profile_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read identity profile {name!r}: {exc}") from exc
    if not isinstance(profile, dict) or profile.get("name") != name:
        raise ValueError(f"invalid identity profile file: {profile_file}")


def parse_cli_args(argv: list[str] | None = None) -> Config:
    """Parse CLI flags and build a Config.

    Shared by every entry point (``python -m safechat`` and ``safechat-cli``)
    so flag handling cannot diverge. Unknown flags are a hard error (a
    silently ignored ``--new`` would quietly reuse the default identity).

    ``--new`` creates a persistent profile file in ``<data root>/identities``;
    ``--identity`` selects one of those profiles. ``--data-dir`` points at a
    specific data root. Defaults to ``SAFECHAT_HOME`` or ``~/.safechat``.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    data_root = Path(
        os.environ.get(ENV_HOME, str(Path.home() / ".safechat"))
    ).expanduser()
    port = DEFAULT_PORT
    create_new = False
    identity_name: str | None = None
    list_identities = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print(USAGE, end="")
            raise SystemExit(0)
        elif arg == "--new":
            if create_new or identity_name is not None:
                print("safechat: --new and --identity are mutually exclusive", file=sys.stderr)
                raise SystemExit(2)
            create_new = True
            i += 1
        elif arg == "--identity" and i + 1 < len(argv):
            if create_new or identity_name is not None:
                print("safechat: --new and --identity may be specified only once", file=sys.stderr)
                raise SystemExit(2)
            identity_name = argv[i + 1]
            i += 2
        elif arg.startswith("--identity="):
            if create_new or identity_name is not None:
                print("safechat: --new and --identity may be specified only once", file=sys.stderr)
                raise SystemExit(2)
            identity_name = arg.split("=", 1)[1]
            i += 1
        elif arg == "--list-identities":
            list_identities = True
            i += 1
        elif arg == "--data-dir" and i + 1 < len(argv):
            data_root = Path(argv[i + 1]).expanduser()
            i += 2
        elif arg.startswith("--data-dir="):
            data_root = Path(arg.split("=", 1)[1]).expanduser()
            i += 1
        elif arg == "--port" and i + 1 < len(argv):
            port = int(argv[i + 1])
            i += 2
        elif arg.startswith("--port="):
            port = int(arg.split("=", 1)[1])
            i += 1
        else:
            print(f"safechat: unknown option: {arg}\n", file=sys.stderr)
            print(USAGE, end="", file=sys.stderr)
            raise SystemExit(2)

    catalog = _identity_catalog(data_root)
    if list_identities:
        names = {"default"}
        if catalog.is_dir():
            names.update(path.stem for path in catalog.glob("*.json"))
        print("Available identities:")
        for name in sorted(names):
            print(f"  {name}")
        raise SystemExit(0)

    if create_new:
        catalog.mkdir(parents=True, exist_ok=True)
        while True:
            identity_name = f"identity-{uuid4().hex[:8]}"
            try:
                _register_identity(data_root, identity_name)
                break
            except ValueError:
                continue
    else:
        identity_name = identity_name or "default"
        try:
            if identity_name == "default" and not (catalog / "default.json").exists():
                _register_identity(data_root, "default")
            _validate_profile(data_root, identity_name)
        except ValueError as exc:
            print(f"safechat: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc

    return Config(
        data_dir=_identity_data_dir(data_root, identity_name),
        port=port,
        enable_discovery=True,
        identity_name=identity_name,
        identity_root=data_root,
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
