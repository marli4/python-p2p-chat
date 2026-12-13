"""Smoke tests for T1 scaffolding. Expanded per task in PLAN.md."""

import importlib

import pytest


def test_package_importable():
    import safechat

    assert safechat.__version__ == "0.1.0"


@pytest.mark.parametrize(
    "module",
    ["libp2p", "trio", "prompt_toolkit", "rich", "cryptography"],
)
def test_dependencies_installed(module):
    importlib.import_module(module)


def test_stub_entry_point_fails_cleanly():
    from safechat.__main__ import main

    with pytest.raises(SystemExit):
        main()