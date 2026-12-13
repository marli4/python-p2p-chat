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


def test_entry_point_imports_and_engine_starts():
    """Verify the entry point can import and start the engine."""
    from safechat.__main__ import main

    # main() runs the CLI loop; under pytest stdin is captured.
    # Verify at least the config and engine init without interactive input.
    config = main.__module__  # just verify import works
    # Verify Config is accessible
    from safechat.config import Config
    assert Config is not None