"""Unit tests for T2: config module."""

from pathlib import Path

from safechat.config import (
    ENV_HOME,
    Config,
    load_config,
    load_nickname,
    save_nickname,
)


def test_default_data_dir_under_home(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(ENV_HOME, raising=False)
    cfg = load_config(env={})
    assert cfg.data_dir == Path.home() / ".safechat"
    assert cfg.port == 0


def test_env_override_honored(tmp_path: Path):
    cfg = load_config(env={ENV_HOME: str(tmp_path / "chatdata")})
    assert cfg.data_dir == tmp_path / "chatdata"
    assert cfg.identity_dir == tmp_path / "chatdata" / "identity"


def test_ensure_dirs_creates_tree(tmp_path: Path):
    cfg = load_config(env={ENV_HOME: str(tmp_path / "d1")})
    assert not cfg.data_dir.exists()
    cfg.ensure_dirs()
    assert cfg.identity_dir.is_dir()
    assert cfg.history_dir.is_dir()


def test_nickname_roundtrip(tmp_path: Path):
    cfg = load_config(env={ENV_HOME: str(tmp_path / "d2")})
    assert load_nickname(cfg) is None
    save_nickname(cfg, "alice")
    assert load_nickname(cfg) == "alice"
    # reload via a fresh Config pointing at the same dir
    cfg2 = Config(data_dir=cfg.data_dir)
    assert load_nickname(cfg2) == "alice"


def test_bootstrap_nodes_nonempty():
    cfg = load_config(env={})
    assert len(cfg.bootstrap_nodes) > 0
    assert all(a.startswith("/") for a in cfg.bootstrap_nodes)