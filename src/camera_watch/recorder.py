"""The background job: a photo every N seconds from each camera."""

import logging
import os
import signal
import sys
import threading
import time
from contextlib import closing
from logging.handlers import RotatingFileHandler

from . import capture, config, launchd, photos, storage
from .errors import CameraError, Deadline
from .redact import RedactingFormatter

log = logging.getLogger("camera.recorder")
MAX_BACKOFF = 900
SLOW_RETRY = {"auth_failed", "no_password"}  # retrying quickly could lock the camera's login


def backoff(code: str, failures: int) -> float:
    if code in SLOW_RETRY:
        return MAX_BACKOFF
    return min(5 * 2 ** (min(failures, 20) - 1), MAX_BACKOFF)


def _report(camera: str, **values) -> None:
    columns = ", ".join(values)
    updates = ", ".join(f"{k}=excluded.{k}" for k in values)
    with closing(storage.database()) as db, db:
        db.execute(
            f"INSERT INTO recorder (camera, {columns}) VALUES (?{', ?' * len(values)}) "
            f"ON CONFLICT(camera) DO UPDATE SET {updates}",
            (camera, *values.values()),
        )


def state() -> dict[str, dict]:
    with closing(storage.database()) as db:
        rows = db.execute("SELECT camera, last_success, last_error, failures, next_attempt FROM recorder").fetchall()
    return {r[0]: {"last_success": r[1], "last_error": r[2], "failures": r[3], "next_attempt": r[4]} for r in rows}


def _record(settings: config.Config, camera: config.Camera, every: int, stop: threading.Event) -> None:
    failures = 0
    while not stop.is_set():
        started = time.monotonic()
        try:
            photo, warning = photos.take(settings, camera, Deadline(15), source="recording")
            if failures:
                log.info("%s: back after %d failed attempts", camera.name, failures)
            failures, wait = 0, max(0.0, every - (time.monotonic() - started))
            _report(camera.name, last_success=time.time(), last_error=None, failures=0, next_attempt=time.time() + wait)
            if warning:
                log.warning("%s", warning)
            storage.prune(settings)
        except Exception as err:
            failures += 1
            code = err.code if isinstance(err, CameraError) else "internal_error"
            wait = backoff(code, failures)
            log.warning("%s: %s: %s (attempt %d, next in %.0f s)", camera.name, code, err, failures, wait)
            try:
                _report(camera.name, last_error=code, failures=failures, next_attempt=time.time() + wait)
            except Exception as report_error:
                log.warning("%s: status not saved: %s", camera.name, report_error)
        stop.wait(wait)


def run(every: int) -> int:
    path = launchd.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2)
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    config_file = config.config_path()

    def version():
        try:
            return config_file.stat().st_mtime_ns
        except OSError:
            return None

    loaded = version()
    settings = config.load()
    log.info("recording %s every %d s (pid %d)", ", ".join(settings.cameras) or "nothing yet", every, os.getpid())
    threads = [
        threading.Thread(target=_record, args=(settings, camera, every, stop), daemon=True)
        for camera in settings.cameras.values()
    ]
    for thread in threads:
        thread.start()
    while not stop.wait(2):
        if version() != loaded:  # launchd starts it again with the new settings
            log.info("the configuration changed, restarting")
            stop.set()
    capture.kill_running()
    for thread in threads:
        thread.join(2)
    log.info("stopped")
    return 0


def probe(camera_name: str, answer: str) -> int:
    """Runs under launchd for `camera diagnose`: can background jobs reach the camera?"""
    import json
    from pathlib import Path

    from . import keychain

    camera = config.load().camera(camera_name)
    result = {}
    try:
        capture.rtsp_options(camera.host, camera.rtsp_port, 3)
        result["python"] = "ok"
    except CameraError as err:
        result["python"] = err.code
    # Without credentials the camera answers 401, which is proof enough that ffmpeg gets through.
    _, _, stderr = capture.run_ffmpeg([*capture.INPUT, "-frames:v", "1", "-f", "null", "-"], capture.stream_script(camera, "", 3), 4)
    code = capture.explain(camera, stderr).code if stderr else "ok"
    result["ffmpeg"] = "ok" if code in ("auth_failed", "no_stream") else code
    try:
        result["keychain"] = "ok" if keychain.load(camera_name) else "no_password"
    except CameraError as err:
        result["keychain"] = err.code
    partial = Path(answer + ".tmp")
    partial.write_text(json.dumps(result))
    partial.rename(answer)
    if "unreachable" in result.values():
        time.sleep(20)  # macOS only shows its permission question while the program is alive
    sys.stdout.flush()
    return 0
