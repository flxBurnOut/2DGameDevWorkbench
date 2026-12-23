"""Offline isolation hooks for COIP tests.

Authoritative macOS Keychain & subprocess isolation lives in parent `tests/conftest.py`
(avoiding duplicate autouse fixture shadowing, CR-H1).
"""
from __future__ import annotations
