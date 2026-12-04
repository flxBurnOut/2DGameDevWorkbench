"""Only implemented adapters appear in the registry."""
from pathlib import Path

from .base import MotionBackend
from .fixture import FixtureBackend


def load_backend(name: str, root: Path) -> MotionBackend:
    if name == "fixture":
        return FixtureBackend(root)
    raise ValueError(f"unknown COIP animation backend: {name}")


__all__ = ["FixtureBackend", "MotionBackend", "load_backend"]
