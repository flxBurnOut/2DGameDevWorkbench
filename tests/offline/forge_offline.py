"""One allowlisted, process-local test environment for pytest and the Node gates."""
import hashlib
import ipaddress
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ALLOWED = ("PATH", "SYSTEMROOT", "COMSPEC", "WINDIR", "TEMP", "TMP", "TMPDIR",
           "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "TERM", "DISPLAY",
           "XDG_RUNTIME_DIR", "WORKBENCH_TEST_RUN", "GODOT_47_BIN", "REQUIRE_GODOT_47",
           "REQUIRE_LOCAL_SAM", "WORKBENCH_TEST_PYTHON")


def environment(home, source):
    home = Path(home).resolve()
    env = {key: source[key] for key in ALLOWED if key in source}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"),
               XDG_DATA_HOME=str(home / "data"), SPRITE_PIPELINE_DATA_DIR=str(home / "sprite-data"),
               SPRITE_PIPELINE_EXPORTS_DIR=str(home / "exports"),
               GRADIO_ANALYTICS_ENABLED="False", HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_OFFLINE="1",
               TRANSFORMERS_OFFLINE="1", FORGE_COIP_OFFLINE="1", FORGE_TEST_ISOLATED="1",
               SPRITE_PIPELINE_IMPORT_USER_ASSETS="0", SPRITE_PIPELINE_IMPORT_USER_CREDENTIALS="0",
               PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1",
               PYTHONPATH=os.pathsep.join((str(HERE), str(ROOT / "Tools" / "SpritePipeline"))),
               PYTEST_ADDOPTS="-p no:cacheprovider",
               NODE_OPTIONS="--import=" + (HERE / "guard.mjs").as_uri(),
               npm_config_offline="true", npm_config_audit="false", npm_config_update_notifier="false")
    return env


def loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def install():
    if getattr(sys, "_forge_offline", False):
        return
    def audit(event, args):
        if event == "forge.transport":
            op = args[0]
        elif event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
            target = args[0] if event == "socket.getaddrinfo" else args[-1]
            if event != "socket.getaddrinfo":
                if not isinstance(target, tuple):  # Unix domain sockets
                    return
                target = target[0]
            if target is None or loopback(target):
                return
            op = "egress"
        else:
            return
        log = os.getenv("FORGE_TRANSPORT_LOG")
        if log:
            with open(log, "a", encoding="ascii") as file:
                file.write(op + "\n")
        if op in {"egress", "live"}:
            raise PermissionError("external network or live provider blocked by offline gate")
    sys.addaudithook(audit)
    sys._forge_offline = True
    if sys.platform == "darwin":
        try:
            from sprite_pipeline import macos_keychain
        except ModuleNotFoundError as exc:
            if exc.name == "sprite_pipeline":  # independent SAM runtime
                return
            raise
        folder = os.environ.get("SPRITE_PIPELINE_TEST_KEYCHAIN_DIR")
        isolate_keychain(macos_keychain, Path(folder) if folder else Path.home() / "keychain")


def isolate_keychain(module, folder):
    def path(account):
        return folder / hashlib.sha256(account.encode()).hexdigest()

    def put(account, value):
        folder.mkdir(exist_ok=True, parents=True)
        path(account).write_bytes(value)

    def get(account):
        try:
            return path(account).read_bytes()
        except FileNotFoundError as exc:
            raise RuntimeError("isolated test keychain item not found") from exc

    module.put = put
    module.get = get
    module.delete = lambda account: path(account).unlink(missing_ok=True)
