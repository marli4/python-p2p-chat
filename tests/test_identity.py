"""Unit tests for T3: identity & key persistence (SPEC F1)."""

from pathlib import Path

import pytest

from safechat.config import Config
from safechat.identity import load_or_create_identity, set_nickname


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(data_dir=tmp_path / "data")


def test_first_run_creates_files(cfg: Config):
    ident = load_or_create_identity(cfg)
    assert cfg.libp2p_key_file.exists()
    assert cfg.e2ee_key_file.exists()
    assert len(cfg.libp2p_key_file.read_bytes()) == 32
    assert len(cfg.e2ee_key_file.read_bytes()) == 32
    assert ident.nickname is None


def test_reload_is_stable(cfg: Config):
    first = load_or_create_identity(cfg)
    second = load_or_create_identity(cfg)
    assert first.peer_id_str == second.peer_id_str
    assert (
        first.libp2p_key_pair.public_key.to_bytes()
        == second.libp2p_key_pair.public_key.to_bytes()
    )
    assert (
        first.e2ee_private_key.to_bytes() == second.e2ee_private_key.to_bytes()
    )
    assert (
        first.e2ee_public_key.to_bytes() == second.e2ee_public_key.to_bytes()
    )


def test_different_data_dirs_differ(cfg: Config, tmp_path: Path):
    a = load_or_create_identity(cfg)
    b = load_or_create_identity(Config(data_dir=tmp_path / "other"))
    assert a.peer_id_str != b.peer_id_str


def test_nickname_roundtrip(cfg: Config):
    ident = load_or_create_identity(cfg)
    assert ident.nickname is None
    updated = set_nickname(cfg, ident, "alice")
    assert updated.nickname == "alice"
    reloaded = load_or_create_identity(cfg)
    assert reloaded.nickname == "alice"
    assert reloaded.peer_id_str == ident.peer_id_str


def test_corrupt_key_file_rejected(cfg: Config):
    cfg.ensure_dirs()
    cfg.libp2p_key_file.write_bytes(b"short")
    with pytest.raises(ValueError, match="corrupt libp2p key"):
        load_or_create_identity(cfg)


def test_short_id_format(cfg: Config):
    ident = load_or_create_identity(cfg)
    assert "…" in ident.short_id
    assert len(ident.short_id) <= 14