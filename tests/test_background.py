"""The LaunchAgent, loaded into launchd for real under a throwaway label."""

import plistlib
import subprocess
from pathlib import Path

import pytest
from conftest import PASSWORD, wait_for

pytestmark = pytest.mark.launchd


def shots(cli, name="side"):
    return [p for p in (cli.root / name).rglob("*.jpg") if p.name != "latest.jpg"]


def test_recording_survives_an_outage_and_stops(cli, cameras):
    code, out, _ = cli.json("record", "start", "--every", "1")
    assert code == 0 and out["cameras"] == ["side", "front"]
    plist = plistlib.loads((Path(cli.env["CAMERA_LAUNCHD_DIR"]) / f"{cli.label}.plist").read_bytes())
    assert plist["RunAtLoad"] and plist["KeepAlive"] and PASSWORD[:12] not in str(plist)
    wait_for(lambda: len(shots(cli)) >= 2 and len(shots(cli, "front")) >= 2, 20)

    cameras["side"].power_off()
    wait_for(lambda: cli.json("status")[1]["cameras"][0]["recording"]["failures"] >= 1, 15)
    code, status, _ = cli.json("status")
    assert code == 1 and status["recording"] == {"enabled": True, "running": True, "every": 1}
    assert status["cameras"][0]["responding"] is False and status["cameras"][0]["recording"]["last_error"]
    assert status["cameras"][1]["responding"] is True and status["cameras"][1]["last_photo_age_seconds"] < 8

    count = len(shots(cli))
    cameras["side"].start()
    wait_for(lambda: len(shots(cli)) > count, 25)  # reconnects by itself

    code, out, _ = cli.json("record", "stop")
    assert code == 0 and out["was_recording"] and not list(Path(cli.env["CAMERA_LAUNCHD_DIR"]).iterdir())
    assert cli.json("status")[1]["recording"]["enabled"] is False
    assert cli.json("record", "stop")[1]["was_recording"] is False
    log = Path(cli.env["CAMERA_LOG"]).read_text()
    assert PASSWORD[:12] not in log and "back after" in log and "stopped" in log


def test_new_camera_in_the_config_is_picked_up(cli, cameras):
    everything = cli.cameras
    cli.cameras = {"side": cameras["side"]}
    cli.configure()
    cli.json("record", "start", "--every", "1")
    wait_for(lambda: shots(cli), 15)
    cli.cameras = everything
    cli.configure()
    wait_for(lambda: shots(cli, "front"), 30)


def test_diagnose_healthy(cli, cameras):
    code, out, result = cli.json("diagnose", "side")
    steps = {s["step"]: s["status"] for s in out["cameras"][0]["steps"]}
    assert code == 0, out
    assert steps == dict.fromkeys(["network", "port", "login", "frame", "rotation", "background"], "ok")
    fake = cameras["side"].onvif
    assert fake.calls.count("RelativeMove") == 2 and abs(fake.pan) < 1e-6 and result.seconds < 15
    left = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
    assert f"{cli.label}.probe" not in left


def test_diagnose_problems_come_with_a_fix(cli, cameras):
    def run(*args):
        code, out, _ = cli.json("diagnose", "side", *args)
        assert code == 1 and all(s["fix"] for s in out["cameras"][0]["steps"] if s["status"] == "fail")
        return {s["step"]: s for s in out["cameras"][0]["steps"]}

    cli.set_password("side", "not-the-password")
    steps = run()
    assert steps["login"]["status"] == "fail" and steps["rotation"]["status"] == "skipped"
    assert cameras["side"].onvif.calls == []  # no second login attempt

    cameras["side"].power_off()
    steps = run("--no-move")
    assert steps["port"]["status"] == "fail" and "Third-Party Compatibility" in steps["port"]["fix"]
    assert steps["background"]["status"] == "fail"
