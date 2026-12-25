"""Default offline & telemetry-disabled environment for SpritePipeline tests."""
from __future__ import annotations

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

_OFFLINE = Path(__file__).resolve().parents[3] / "tests" / "offline"
sys.path.insert(0, str(_OFFLINE))
from forge_offline import environment, install, isolate_keychain

_private = TemporaryDirectory(prefix="sprite-tests-")
_clean = environment(_private.name, os.environ)
os.environ.clear()
os.environ.update(_clean)
install()

from sprite_pipeline import macos_keychain


def pytest_unconfigure(config):
    _private.cleanup()


@pytest.fixture(autouse=True)
def _isolated_macos_keychain(monkeypatch, tmp_path):
    """Give each test and its Python children the same disposable keychain."""
    if sys.platform == "darwin":
        folder = tmp_path / "keychain"
        monkeypatch.setenv("SPRITE_PIPELINE_TEST_KEYCHAIN_DIR", str(folder))
        isolate_keychain(macos_keychain, folder)
