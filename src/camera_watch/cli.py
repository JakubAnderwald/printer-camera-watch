"""The `camera` command."""

import argparse
import getpass
import json
import math
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime

from . import capture, config, control, diagnose, keychain, launchd, photos, recorder, storage
from .errors import CameraError, CommandTimeout, Deadline
from .redact import redact, redact_all

DEFAULT_TIMEOUT = 15


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CameraError("usage", message, f"See `{self.prog} --help`.")


def _positive(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise ValueError
    return value


def _degrees(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def _seconds(text: str) -> int:
    value = int(text)
    if value < 1:
        raise ValueError
    return value


_positive.__name__, _degrees.__name__, _seconds.__name__ = "positive number", "number of degrees", "whole number of seconds"


def build_parser() -> Parser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="print one JSON object")
    common.add_argument("--timeout", type=_positive, default=DEFAULT_TIMEOUT, metavar="S", help="give up after S seconds (default 15)")

    parser = Parser(prog="camera", description="Photos and pan/tilt control for the cameras watching the 3D printer.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, help_text, to=commands):
        return to.add_parser(name, help=help_text, description=help_text, parents=[common])

    p = add("photo", "Take a fresh photo and save it.")
    p.add_argument("camera", nargs="?", default="all", help="camera name, or all (default)")

    p = add("move", "Turn a camera by an angle, relative to where it points now.")
    p.add_argument("camera")
    p.add_argument("--pan", type=_degrees, default=0, metavar="DEG", help="positive = right")
    p.add_argument("--tilt", type=_degrees, default=0, metavar="DEG", help="positive = up")

    position = commands.add_parser("position", help="Save, list or return to views.").add_subparsers(
        dest="action", required=True, metavar="save|go|list"
    )
    for name, text in (("save", "Save the current view under a label."), ("go", "Turn to a saved view.")):
        p = add(name, text, position)
        p.add_argument("camera")
        p.add_argument("label", help="for example whole-print or first-layer")
    add("list", "List saved views.", position).add_argument("camera")

    p = add("night", "Set the infrared night mode.")
    p.add_argument("camera")
    p.add_argument("mode", choices=["auto", "on", "off"])

    add("status", "Cameras, last photos, disk space and recording.")

    record = commands.add_parser("record", help="Take photos in the background.").add_subparsers(
        dest="action", required=True, metavar="start|stop"
    )
    add("start", "Start background photos, now and at every login.", record).add_argument(
        "--every", type=_seconds, metavar="S", help="seconds between photos (default 60)"
    )
    add("stop", "Stop background photos.", record)
    record.add_parser("run").add_argument("--every", type=_seconds, required=True)  # what launchd starts

    p = add("diagnose", "Check network, port, login, frame, rotation and background access.")
    p.add_argument("camera", nargs="?", default="all")
    p.add_argument("--no-move", action="store_true", help="do not turn the camera")

    p = add("setup", "Add a camera or change its password (interactive).")
    p.add_argument("camera", nargs="?")

    p = commands.add_parser("probe")  # what launchd starts for `diagnose`
    p.add_argument("camera")
    p.add_argument("answer")
    return parser


# -- commands: each returns (JSON fields, text lines); "ok" is False if something failed ---------


def for_each(cameras, work) -> list:
    """Run work(camera) for all cameras at once; one slow camera must not hold up another."""
    results: dict = {}

    def one(camera):
        try:
            results[camera.name] = work(camera)
        except CameraError as err:
            results[camera.name] = err
        except Exception as err:
            results[camera.name] = CameraError("internal_error", f"{type(err).__name__}: {err}")

    threads = [threading.Thread(target=one, args=(c,), daemon=True) for c in cameras]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [(c, results[c.name]) for c in cameras]


def cmd_photo(args, deadline):
    settings = config.load()
    items, lines, ok = [], [], True
    for camera, result in for_each(settings.select(args.camera), lambda c: photos.take(settings, c, deadline)):
        if isinstance(result, CameraError):
            ok = False
            items.append({"camera": camera.name, "ok": False, "error": result.as_dict()})
            lines += error_lines(result)
            continue
        photo, warning = result
        items.append({"ok": True, **photo.as_dict(), **({"warning": warning} if warning else {})})
        lines.append(f"{camera.name}: {photo.path}  ({photo.width}x{photo.height}, {photo.taken_at})")
        if warning:
            lines.append(f"  warning: {warning}")
    return {"ok": ok, "photos": items}, lines


def cmd_move(args, deadline):
    if not args.pan and not args.tilt:
        raise CameraError("usage", "Give --pan and/or --tilt in degrees.", "Example: camera move side --pan 15 --tilt -5")
    camera = config.load().camera(args.camera)
    driver, move = control.perform(camera, deadline, lambda c: c.move(args.pan, args.tilt))
    line = f"{camera.name}: turned pan {move.pan:g}, tilt {move.tilt:g} degrees (approximate, via {driver})"
    if move.limited:
        line += f"; asked for {args.pan:g}, {args.tilt:g} but reached the limit"
    return {"ok": True, "camera": camera.name, "driver": driver, "unit": "degrees", "approximate": True, **move.as_dict()}, [line]


def cmd_position(args, deadline):
    camera = config.load().camera(args.camera)
    if args.action == "list":
        driver, saved = control.perform(camera, deadline, lambda c: c.positions())
        return {"ok": True, "camera": camera.name, "driver": driver, "positions": sorted(saved)}, sorted(saved) or ["No saved positions."]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", args.label):
        raise CameraError("usage", "A label is 1-32 letters, digits, dashes or underscores.", "Example: first-layer")
    if args.action == "save":
        driver, _ = control.perform(camera, deadline, lambda c: c.save_position(args.label))
        text = "saved position"
    else:
        driver, _ = control.perform(camera, deadline, lambda c: c.go_to_position(args.label))
        text = "now at position"
    return {"ok": True, "camera": camera.name, "driver": driver, "position": args.label}, [f"{camera.name}: {text} {args.label}"]


def cmd_night(args, deadline):
    camera = config.load().camera(args.camera)
    driver, _ = control.perform(camera, deadline, lambda c: c.night(args.mode))
    return {"ok": True, "camera": camera.name, "driver": driver, "night": args.mode}, [f"{camera.name}: night mode {args.mode}"]


def _iso(timestamp: float | None) -> str | None:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds") if timestamp else None


def cmd_status(args, deadline):
    settings = config.load()
    background, history = launchd.recorder_state(), recorder.state()
    cameras, lines, ok = [], [], True
    checks = for_each(
        settings.cameras.values(), lambda c: capture.rtsp_options(c.host, c.rtsp_port, deadline.cap(5))
    )
    for camera, result in checks:
        failed = isinstance(result, CameraError)
        ok = ok and not failed
        last = storage.last_photo_time(settings, camera.name)
        age = round(time.time() - last) if last else None
        past = history.get(camera.name, {})
        cameras.append({
            "camera": camera.name, "host": camera.host, "responding": not failed,
            "error": result.as_dict() if failed else None,
            "last_photo_at": _iso(last), "last_photo_age_seconds": age,
            "recording": {
                "last_success": _iso(past.get("last_success")), "last_error": past.get("last_error"),
                "failures": past.get("failures", 0), "next_attempt": _iso(past.get("next_attempt")),
            },
        })
        lines.append(f"{camera.name}: {'NOT responding' if failed else 'responding'}, "
                     + (f"last photo {age} s ago" if age is not None else "no photos yet"))
        if failed:
            lines += error_lines(result)
        elif background["enabled"] and past.get("last_error"):
            lines.append(f"  background photos failing: {past['last_error']}, next attempt {_iso(past['next_attempt'])}")
    if not cameras:
        lines.append("No cameras configured. Run `camera setup side`.")
    free = storage.free_bytes(settings)
    lines.append(f"free space: {free / 1e9:.1f} GB in {settings.root}")
    if background["enabled"]:
        lines.append(f"recording: {'on' if background['running'] else 'on, but not running right now'}, every {background['every']} s")
    else:
        lines.append("recording: off")
    return {"ok": ok, "cameras": cameras, "photos_root": str(settings.root),
            "free_gb": round(free / 1e9, 1), "recording": background}, lines


def cmd_record(args, deadline):
    if args.action == "stop":
        was = launchd.stop_recorder()
        return {"ok": True, "recording": False, "was_recording": was}, ["Recording stopped." if was else "Recording was not on."]
    settings = config.load()
    names = [c.name for c in settings.select("all")]
    for name in names:
        keychain.require(name)
    capture.ffmpeg_path()
    every = args.every or settings.every
    launchd.start_recorder(every)
    while not launchd.recorder_state()["running"]:
        deadline.cap(1)
        time.sleep(0.2)
    return {"ok": True, "recording": True, "every": every, "cameras": names, "log": str(launchd.log_path())}, [
        f"Recording {', '.join(names)} every {every} s, also after the next login. Check with `camera status`."
    ]


def cmd_diagnose(args, deadline):
    results = for_each(config.load().select(args.camera), lambda c: diagnose.run(c, deadline, move=not args.no_move))
    reports, lines = [], []
    for camera, result in results:
        if isinstance(result, CameraError):
            raise result
        reports.append(result.as_dict())
        lines.append(f"{camera.name}:")
        for step in result.steps:
            lines.append(f"  [{step['status']:^7}] {step['step']}: {step['detail']}")
            if step["fix"]:
                lines.append(f"            -> {step['fix']}")
    return {"ok": all(r["ok"] for r in reports), "cameras": reports}, lines


def cmd_setup(args, deadline):
    if not sys.stdin.isatty():
        raise CameraError("needs_terminal", "Setup asks for passwords, so it needs a person at a Terminal window.",
                          "Open Terminal and run `camera setup` there yourself.")
    known = config.load().cameras
    name = config.check_name(args.camera or input("Camera name (for example side or front): ").strip())
    old = known.get(name)

    def ask(question, default):
        return input(f"{question}{f' [{default}]' if default else ''}: ").strip() or default or ""

    host = ask("IP address (Tapo app: camera settings > Device Info)", old and old.host)
    username = ask("Camera Account username (Tapo app: Advanced Settings > Camera Account)", old and old.username)
    password = getpass.getpass("Camera Account password (not shown): ")
    if not password and not (old and keychain.load(name)):
        raise CameraError("no_password", "No password entered. Nothing was changed.", "Run `camera setup` again.")
    print("Optional: some newer firmware only lets programs turn the camera with your TP-Link account password.\n"
          "Leave this empty for now; come back if `camera diagnose` says rotation needs it.")
    cloud = getpass.getpass("TP-Link account password (optional, not shown): ")
    config.save_camera(name, host, username)
    if password:
        keychain.store(name, password)
    if cloud:
        keychain.store(name, cloud, keychain.CLOUD_SERVICE)
    return {"ok": True, "camera": name, "config": str(config.config_path())}, [
        f"Saved. The password is in the Keychain. Next: camera diagnose {name}"
    ]


COMMANDS = {
    "photo": cmd_photo, "move": cmd_move, "position": cmd_position, "night": cmd_night, "status": cmd_status,
    "record": cmd_record, "diagnose": cmd_diagnose, "setup": cmd_setup,
}


def error_lines(err: CameraError) -> list[str]:
    return [f"error: {err.message}", *([f"  -> {err.hint}"] if err.hint else [])]


def _on_alarm(*_):
    raise CommandTimeout


def main(argv: list[str]) -> int:
    as_json, args = "--json" in argv, None
    out, sys.stdout = sys.stdout, sys.stderr  # libraries that print must not corrupt the JSON
    try:
        args = build_parser().parse_args(argv)
        if args.command == "record" and args.action == "run":
            return recorder.run(args.every)
        if args.command == "probe":
            return recorder.probe(args.camera, args.answer)
        if args.command != "setup":  # setup waits for a person
            signal.signal(signal.SIGALRM, _on_alarm)
            signal.setitimer(signal.ITIMER_REAL, args.timeout)
            # Last resort if the alarm cannot interrupt a blocked call.
            threading.Timer(args.timeout + 2, lambda: (capture.kill_running(), os._exit(1))).start()
        else:
            sys.stdout = out
        result, lines = COMMANDS[args.command](args, Deadline(args.timeout))
    except CommandTimeout:
        err = CameraError("timeout", f"Not finished within {args.timeout:g} s.", "Try again, or pass a larger --timeout.")
        result, lines = {"ok": False, "error": err.as_dict()}, error_lines(err)
    except CameraError as err:
        result, lines = {"ok": False, "error": err.as_dict()}, error_lines(err)
    except (KeyboardInterrupt, EOFError):
        err = CameraError("cancelled", "Cancelled.")
        result, lines = {"ok": False, "error": err.as_dict()}, error_lines(err)
    except Exception as exc:
        err = CameraError("internal_error", f"{type(exc).__name__}: {exc}", "This is a bug in the program.")
        result, lines = {"ok": False, "error": err.as_dict()}, error_lines(err)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        sys.stdout = out
        capture.kill_running()
    if as_json:
        print(json.dumps(redact_all(result), ensure_ascii=False))
    else:
        for line in lines:
            print(redact(line), file=sys.stderr if line.startswith(("error", "  ->")) else sys.stdout)
    usage = result.get("error", {}).get("code") == "usage"
    return 0 if result["ok"] else 2 if usage else 1


def entry() -> None:
    try:
        code = main(sys.argv[1:])
    except SystemExit as exc:  # --help
        code = exc.code or 0
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)  # do not wait for threads stuck on a dead camera
