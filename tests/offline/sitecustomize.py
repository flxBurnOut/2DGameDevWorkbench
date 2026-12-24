"""Loaded by Python subprocesses of the isolated launcher, including SAM."""
import os

if os.environ.get("FORGE_TEST_ISOLATED") == "1":
    from forge_offline import install
    install()
