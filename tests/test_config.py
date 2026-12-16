"""Unit tests for T2: config module."""

from pathlib import Path

from safechat.config import (
    ENV_HOME,
    Config,
    load_config,
    load_nickname,
    parse_cli_args,
    list_identity_profiles,
    select_identity_config,
    save_nickname,
)
from safechat.identity import load_or_create_identity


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


def test_new_identity_profile_is_persistent_and_selectable(tmp_path: Path, monkeypatch):
    root = tmp_path / "safechat-home"
    monkeypatch.setenv(ENV_HOME, str(root))

    created = parse_cli_args(["--new"])
    assert created.identity_name
    assert created.data_dir == root / "profiles" / created.identity_name
    assert (root / "identities" / f"{created.identity_name}.json").is_file()
    peer_id = load_or_create_identity(created).peer_id_str

    selected = parse_cli_args(["--identity", created.identity_name])
    assert selected.data_dir == created.data_dir
    assert load_or_create_identity(selected).peer_id_str == peer_id


def test_identity_list_includes_default_and_created_profiles(
    tmp_path: Path, monkeypatch, capsys
):
    monkeypatch.setenv(ENV_HOME, str(tmp_path / "safechat-home"))
    created = parse_cli_args(["--new"])

    try:
        parse_cli_args(["--list-identities"])
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("--list-identities should exit")

    output = capsys.readouterr().out
    assert "default" in output
    assert created.identity_name in output


def test_unknown_identity_fails_without_creating_data(tmp_path: Path, monkeypatch):
    root = tmp_path / "safechat-home"
    monkeypatch.setenv(ENV_HOME, str(root))

    try:
        parse_cli_args(["--identity", "missing"])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("unknown identity should fail")
    assert not (root / "profiles" / "missing").exists()


def test_profiles_can_be_listed_and_resolved_from_active_config(tmp_path, monkeypatch):
    root = tmp_path / "profile-root"
    monkeypatch.setenv(ENV_HOME, str(root))
    created = parse_cli_args(["--new"])

    names = list_identity_profiles(created)
    assert "default" in names
    assert created.identity_name in names

    selected = select_identity_config(created, "default")
    assert selected.identity_name == "default"
    assert selected.identity_root == root
    assert selected.data_dir == root
