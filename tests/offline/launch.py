"""Run a command with private roots, inherited network denial and offline dependencies."""
import os
import subprocess
import sys
from tempfile import TemporaryDirectory

from forge_offline import ROOT, environment


def guarded(command):
    if sys.platform == "darwin":
        import ctypes
        # Nested seatbelt profiles cannot be applied inside an existing deny sandbox.
        if ctypes.CDLL(None).sandbox_check(os.getpid(), b"network-outbound", 0) == 1:
            return command
        return ["/usr/bin/sandbox-exec", "-p",
                '(version 1)(allow default)(deny network-outbound)'
                '(allow network-outbound (remote ip "localhost:*"))', *command]
    if sys.platform == "linux":
        return ["unshare", "--user", "--map-root-user", "--net", "--", *command]
    raise RuntimeError("offline acceptance requires process-tree network isolation")


def main():
    if not sys.argv[1:]:
        raise SystemExit("expected an offline test command")
    with TemporaryDirectory(prefix="forge-offline-") as isolated:
        env = environment(isolated, os.environ)
        env["TMPDIR"] = isolated
        return subprocess.run(guarded(sys.argv[1:]), cwd=ROOT, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
