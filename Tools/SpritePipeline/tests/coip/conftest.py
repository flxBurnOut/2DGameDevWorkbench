"""Offline isolation fixtures for COIP tests."""
from __future__ import annotations

import sys

import pytest

from sprite_pipeline import macos_keychain


@pytest.fixture(autouse=True)
def _isolated_macos_keychain(monkeypatch):
    """Keep COIP tests isolated from the host macOS login Keychain under private HOME."""
    if sys.platform != "darwin":
        return
    secrets: dict[str, bytes] = {}

    def _put(account: str, value: bytes) -> None:
        secrets[account] = bytes(value)

    def _get(account: str) -> bytes:
        if account not in secrets:
            raise RuntimeError("isolated test keychain item not found")
        return secrets[account]

    def _delete(account: str) -> None:
        secrets.pop(account, None)

    monkeypatch.setattr(macos_keychain, "put", _put)
    monkeypatch.setattr(macos_keychain, "get", _get)
    monkeypatch.setattr(macos_keychain, "delete", _delete)
