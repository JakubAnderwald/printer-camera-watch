"""Starting and stopping the background job through launchd."""

import json
import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

from .config import state_dir
from .errors import CameraError

LABEL = os.environ.get("CAMERA_LAUNCHD_LABEL") or "local.printer-camera-watch.recorder"
AGENTS = Path(os.environ.get("CAMERA_LAUNCHD_DIR") or "~/Library/LaunchAgents").expanduser()
LOG = Path("~/Library/Logs/camera/recorder.log").expanduser()
PASSED_ON = ("CAMERA_CONFIG", "CAMERA_STATE_DIR", "CAMERA_KEYCHAIN", "CAMERA_LOG")


def log_path() -> Path:
    return Path(os.environ.get("CAMERA_LOG") or LOG)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, timeout=8)
    except subprocess.TimeoutExpired:
        raise CameraError("launchd_error", f"launchctl {args[0]} did not finish.", "Try again.") from None


def _load(label: str, plist: Path, arguments: list[str], **extra) -> None:
    log_path().parent.mkdir(parents=True, exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    job = {
        "Label": label,
        "ProgramArguments": [sys.executable, "-m", "camera_watch", *arguments],
        "RunAtLoad": True,
        "EnvironmentVariables": {k: os.environ[k] for k in PASSED_ON if os.environ.get(k)},
        "StandardErrorPath": str(log_path().with_suffix(".err.log")),
        **extra,
    }
    plist.write_bytes(plistlib.dumps(job))
    unload(label)
    for _ in range(20):  # launchd needs a moment after an unload
        result = _launchctl("bootstrap", _domain(), str(plist))
        if result.returncode == 0:
            return
        time.sleep(0.2)
    plist.unlink(missing_ok=True)
    raise CameraError(
        "launchd_error", f"launchd did not accept the background job: {result.stderr.strip()}",
        "Log in on the Mac's own screen (not only over SSH) and try again.",
    )


def unload(label: str) -> bool:
    """True if it was loaded."""
    was_loaded = _launchctl("bootout", f"{_domain()}/{label}").returncode == 0
    for _ in range(25):
        if _launchctl("print", f"{_domain()}/{label}").returncode:
            break
        time.sleep(0.1)
    return was_loaded


def plist_path() -> Path:
    return AGENTS / f"{LABEL}.plist"


def start_recorder(every: int) -> None:
    # KeepAlive restarts it after a crash; RunAtLoad starts it at every login.
    _load(LABEL, plist_path(), ["record", "run", "--every", str(every)], KeepAlive=True, ThrottleInterval=10)


def stop_recorder() -> bool:
    was_loaded = unload(LABEL)
    plist_path().unlink(missing_ok=True)
    return was_loaded


def recorder_state() -> dict:
    printed = _launchctl("print", f"{_domain()}/{LABEL}")
    pid = re.search(r"^\s*pid = (\d+)", printed.stdout, re.M)
    every = None
    try:
        arguments = plistlib.loads(plist_path().read_bytes())["ProgramArguments"]
        every = int(arguments[arguments.index("--every") + 1])
    except (OSError, ValueError, KeyError, IndexError, plistlib.InvalidFileException):
        pass
    return {"enabled": printed.returncode == 0, "running": bool(pid), "every": every}


def probe(camera_name: str, seconds: float) -> dict | None:
    """Ask launchd to run one connection test. None if no answer came back in time.

    Needed because macOS never applies the Local Network block to programs started from Terminal.
    """
    label = f"{LABEL}.probe.{camera_name}"
    folder = state_dir()
    answer, plist = folder / f"probe-{camera_name}.json", folder / f"{label}.plist"
    answer.unlink(missing_ok=True)
    end = time.monotonic() + seconds
    try:
        _load(label, plist, ["probe", camera_name, str(answer)])
        while time.monotonic() < end:
            try:
                return json.loads(answer.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.1)
        return None
    finally:
        unload(label)
        plist.unlink(missing_ok=True)
        answer.unlink(missing_ok=True)
