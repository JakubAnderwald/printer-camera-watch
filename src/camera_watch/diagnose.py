"""`camera diagnose`: the whole chain, one step at a time, each failure with a fix."""

import subprocess
import threading

from . import capture, control, keychain, launchd
from .config import Camera
from .errors import LOCAL_NETWORK_HINT, THIRD_PARTY_HINT, CameraError, Deadline

NUDGE = 5  # degrees


class Report:
    def __init__(self, camera: str):
        self.camera, self.steps = camera, []

    def add(self, step: str, status: str, detail: str, fix: str = "") -> None:
        self.steps.append({"step": step, "status": status, "detail": detail, "fix": fix})

    def skip(self, reason: str, *steps: str) -> None:
        for step in steps:
            self.add(step, "skipped", reason)

    def as_dict(self) -> dict:
        return {"camera": self.camera, "ok": all(s["status"] != "fail" for s in self.steps), "steps": self.steps}


def run(camera: Camera, deadline: Deadline, move: bool = True) -> Report:
    report = Report(camera.name)
    background: dict = {}
    thread = threading.Thread(target=_background, args=(camera, deadline, background), daemon=True)
    thread.start()
    try:
        _foreground(camera, deadline, report, move)
    except CameraError as err:
        report.add("time", "fail", err.message, err.hint)
    thread.join(max(0, deadline.remaining() - 0.2))
    report.add("background", **background.get("result", {
        "status": "fail", "detail": "The background test did not finish in time.", "fix": "Run it again with --timeout 30.",
    }))
    return report


def _foreground(camera: Camera, deadline: Deadline, report: Report, move: bool) -> None:
    ping = subprocess.run(
        ["/sbin/ping", "-c", "1", "-t", str(max(1, int(deadline.cap(2)))), camera.host], capture_output=True, text=True
    )
    try:
        capture.rtsp_options(camera.host, camera.rtsp_port, deadline.cap(3))
        port_error = None
    except CameraError as err:
        port_error = err
    if ping.returncode and port_error and port_error.code in ("timeout", "unreachable"):
        report.add("network", "fail", f"{camera.host} does not answer. {port_error.message}", LOCAL_NETWORK_HINT)
        report.skip("the camera is not reachable", "port", "login", "frame", "rotation")
        return
    report.add("network", "ok", f"{camera.host} answers.")
    if port_error:
        report.add("port", "fail", f"Video port {camera.rtsp_port}: {port_error.message}", THIRD_PARTY_HINT)
    else:
        report.add("port", "ok", f"Video port {camera.rtsp_port} is open and speaks RTSP.")

    try:
        password = keychain.require(camera.name)
    except CameraError as err:
        report.add("login", "fail", err.message, err.hint)
        report.skip("there is no password to log in with", "frame", "rotation")
        return
    if port_error:
        report.skip("the video port is closed", "login", "frame")
    else:
        try:
            frame = capture.grab(camera, password, Deadline(deadline.cap(7)))
            report.add("login", "ok", f"Logged in as {camera.username}.")
            report.add("frame", "ok", f"Received a fresh {frame.width}x{frame.height} picture (not saved).")
        except CameraError as err:
            if err.code == "auth_failed":
                report.add("login", "fail", err.message, err.hint)
                report.skip("login failed; further attempts could lock the camera", "frame", "rotation")
                return
            report.skip("no picture arrived, so the login could not be confirmed", "login")
            report.add("frame", "fail", err.message, err.hint)
    _rotation(camera, deadline, report, move)


def _rotation(camera: Camera, deadline: Deadline, report: Report, move: bool) -> None:
    try:
        driver, info = control.perform(camera, deadline, lambda c: c.info())
        about = f"{info['model'] or 'camera'}, firmware {info['firmware'] or 'unknown'}, via {driver}"
        if not move:
            report.add("rotation", "ok", f"Control answers ({about}). Movement was not tried.")
            return

        def there_and_back(controller):
            first = controller.move(NUDGE, 0)
            # At the right-hand end stop the first nudge does nothing; try the other way.
            step = first.pan if first.pan and not first.limited else controller.move(-NUDGE, 0).pan
            if step:
                controller.move(-step, 0)
            return step

        driver, step = control.perform(camera, deadline, there_and_back)
        if step:
            report.add("rotation", "ok", f"Turned {abs(step):g} degrees and back ({about}).")
        else:
            report.add("rotation", "fail", f"Control answers but the camera did not turn ({about}).",
                       "Turn it once in the Tapo app, then run `camera diagnose` again.")
    except CameraError as err:
        report.add("rotation", "fail", err.message, err.hint)


def _background(camera: Camera, deadline: Deadline, out: dict) -> None:
    try:
        answer = launchd.probe(camera.name, deadline.cap(10, reserve=1.5))
    except CameraError as err:
        out["result"] = {"status": "fail", "detail": err.message, "fix": err.hint}
        return
    except Exception as err:
        out["result"] = {"status": "fail", "detail": f"Background test failed: {err}", "fix": "Try again."}
        return
    if answer is None:
        return
    problems = [f"{part}: {code}" for part, code in answer.items() if code != "ok"]
    if not problems:
        out["result"] = {"status": "ok", "detail": "Programs started by launchd reach the camera and the Keychain.", "fix": ""}
        return
    out["result"] = {
        "status": "fail",
        "detail": f"Started by launchd: {', '.join(problems)}.",
        "fix": "If the steps above passed, macOS is blocking background programs: allow Python (and ffmpeg, if listed) "
        "in System Settings > Privacy & Security > Local Network, then run this again. See README, 'Local Network permission'.",
    }
