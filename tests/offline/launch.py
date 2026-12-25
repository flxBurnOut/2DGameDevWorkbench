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
        probe = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--net", "--", "/bin/true"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            return ["unshare", "--user", "--map-root-user", "--net", "--", *command]
        strict = (
            os.environ.get("REQUIRE_GODOT_47") in ("1", "true")
            or os.environ.get("REQUIRE_LOCAL_SAM") in ("1", "true")
        )
        if os.environ.get("CI") == "true" and not strict:
            print(
                "NOTE: Linux unshare(--user --net) unavailable under CI AppArmor; "
                "falling back to in-process Python audit + Node offline socket guards.",
                file=sys.stderr,
            )
            return command
        raise RuntimeError(
            "Linux unshare(--user --net) failed: "
            + (probe.stderr.strip() or f"exit {probe.returncode}")
        )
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
