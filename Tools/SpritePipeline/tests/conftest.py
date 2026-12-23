"""Default offline & telemetry-disabled environment for SpritePipeline tests."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import sys

import pytest

from sprite_pipeline import macos_keychain

os.environ["GRADIO_ANALYTICS_ENABLED"] = "False"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["SPRITE_PIPELINE_IMPORT_USER_CREDENTIALS"] = "0"
os.environ["SPRITE_PIPELINE_IMPORT_USER_ASSETS"] = "0"
# Neutralize inherited host home/credential overrides so tests stay strictly isolated (CR-H1).
for _inherited_var in (
    "SPRITE_PIPELINE_HOME",
    "PIXELLAB_API_KEY",
    "TOKENHUB_API_KEY",
    "VIDU_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "FAL_KEY",
    "REPLICATE_API_TOKEN",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
):
    os.environ.pop(_inherited_var, None)

_SITECUSTOMIZE_SOURCE = """\
import base64
import json
import os
from pathlib import Path
import sys

_store_env = os.environ.get("SPRITE_PIPELINE_TEST_KEYCHAIN_FILE")
if sys.platform == "darwin" and _store_env:
    from sprite_pipeline import macos_keychain

    _store_path = Path(_store_env)

    def _load():
        if not _store_path.is_file():
            return {}
        return json.loads(_store_path.read_text(encoding="utf-8"))

    def _save(data):
        _store_path.parent.mkdir(parents=True, exist_ok=True)
        _store_path.write_text(json.dumps(data), encoding="utf-8")

    def _put(account: str, value: bytes) -> None:
        data = _load()
        data[account] = base64.b64encode(bytes(value)).decode("ascii")
        _save(data)

    def _get(account: str) -> bytes:
        data = _load()
        if account not in data:
            raise RuntimeError("isolated test keychain item not found")
        return base64.b64decode(data[account].encode("ascii"))

    def _delete(account: str) -> None:
        data = _load()
        if account in data:
            del data[account]
            _save(data)

    macos_keychain.put = _put
    macos_keychain.get = _get
    macos_keychain.delete = _delete
"""


@pytest.fixture(autouse=True)
def _isolated_macos_keychain(monkeypatch, tmp_path):
    """Keep all SpritePipeline tests (and child subprocesses) isolated from the host macOS Keychain."""
    if sys.platform != "darwin":
        return
    store_path = tmp_path / ".isolated-macos-keychain.json"
    hook_dir = tmp_path / ".isolated-sitecustomize"
    hook_dir.mkdir(parents=True, exist_ok=True)
    (hook_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE_SOURCE, encoding="utf-8")

    def _load() -> dict[str, str]:
        if not store_path.is_file():
            return {}
        return json.loads(store_path.read_text(encoding="utf-8"))

    def _save(data: dict[str, str]) -> None:
        store_path.write_text(json.dumps(data), encoding="utf-8")

    def _put(account: str, value: bytes) -> None:
        data = _load()
        data[account] = base64.b64encode(bytes(value)).decode("ascii")
        _save(data)

    def _get(account: str) -> bytes:
        data = _load()
        if account not in data:
            raise RuntimeError("isolated test keychain item not found")
        return base64.b64decode(data[account].encode("ascii"))

    def _delete(account: str) -> None:
        data = _load()
        if account in data:
            del data[account]
            _save(data)

    monkeypatch.setattr(macos_keychain, "put", _put)
    monkeypatch.setattr(macos_keychain, "get", _get)
    monkeypatch.setattr(macos_keychain, "delete", _delete)
    monkeypatch.setenv("SPRITE_PIPELINE_TEST_KEYCHAIN_FILE", str(store_path))
    existing_pp = os.environ.get("PYTHONPATH", "")
    new_pp = f"{hook_dir}{os.pathsep}{existing_pp}" if existing_pp else str(hook_dir)
    monkeypatch.setenv("PYTHONPATH", new_pp)
