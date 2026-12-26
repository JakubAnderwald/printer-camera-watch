"""Pieces tested without a simulated camera, including the Tapo driver against a stub of pytapo."""

import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from camera_watch import config, control, keychain, recorder, redact, storage
from camera_watch.capture import Frame, explain, jpeg_size
from camera_watch.config import Camera, Config
from camera_watch.control.tapo import TapoController
from camera_watch.errors import CameraError, Deadline

JPEG = bytes.fromhex("ffd8ffc0000b080510090001011100") + b"\0" * 1000 + b"\xff\xd9"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CAMERA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CAMERA_CONFIG", str(tmp_path / "config.toml"))


@pytest.mark.parametrize("stderr,code", [
    ("[rtsp @ 0x777b020280] method DESCRIBE failed: 401 (Unauthorized)", "auth_failed"),
    ("Error opening input: Server returned 403 Forbidden (access denied)", "auth_failed"),
    ("[out#0 @ 0x784010380] Nothing was written, port 54031, 0x7403c0", "stream_broken"),
    ("Error opening input: Server returned 404 Not Found", "no_stream"),
    ("Connection to tcp://10.0.0.1:554 failed: No route to host", "unreachable"),
    ("Error opening input: Operation timed out", "timeout"),
    ("", "stream_broken")])
def test_ffmpeg_errors_are_told_apart(stderr, code):
    assert explain(Camera("side", "10.0.0.1", "me"), stderr).code == code


# -- storage -----------------------------------------------------------------


def shoot(settings, when, source="recording", camera="side"):
    return storage.save(settings, camera, Frame(JPEG, *jpeg_size(JPEG), when.astimezone()), source).path


def test_jpeg_size():
    assert jpeg_size(JPEG) == (2304, 1296)
    assert jpeg_size(JPEG[:-1]) is None and jpeg_size(b"") is None


def test_same_second_does_not_overwrite(tmp_path):
    settings, now = Config(root=tmp_path / "Camera"), datetime(2026, 1, 2, 3, 4, 5)
    assert [shoot(settings, now).name for _ in range(3)] == ["03-04-05.jpg", "03-04-05-2.jpg", "03-04-05-3.jpg"]


def test_prune_by_age_only_touches_own_background_photos(tmp_path):
    settings, now = Config(root=tmp_path / "Camera"), datetime.now()
    old, fresh, by_hand = shoot(settings, now - timedelta(days=8)), shoot(settings, now), shoot(settings, now - timedelta(days=9), "manual")
    foreign = old.with_name("00-00-01.jpg")
    foreign.write_bytes(b"someone else's file with a matching name")
    edited = shoot(settings, now - timedelta(days=8, seconds=5))
    edited.write_bytes(b"edited by the user")
    assert storage.prune(settings) == 1
    assert not old.exists() and all(p.exists() for p in (fresh, by_hand, foreign, edited))
    assert (settings.root / "side" / "latest.jpg").exists()


def test_prune_by_size_deletes_oldest_first(tmp_path):
    now = datetime.now()
    settings = Config(root=tmp_path / "Camera", recording_max_gb=2.5 * len(JPEG) / 1e9)
    paths = [shoot(settings, now - timedelta(hours=h), camera=c) for h, c in ((4, "side"), (3, "front"), (2, "side"), (1, "front"))]
    assert storage.prune(settings) == 2
    assert [p.exists() for p in paths] == [False, False, True, True]


def test_prune_does_not_follow_a_swapped_folder(tmp_path):
    settings = Config(root=tmp_path / "Camera")
    old = shoot(settings, datetime.now() - timedelta(days=8))
    outside = tmp_path / "outside"
    old.parent.rename(outside)
    old.parent.symlink_to(outside)
    assert storage.prune(settings) == 0 and (outside / old.name).exists()


# -- config, secrets, retry ----------------------------------------------------


def test_adding_the_second_camera_keeps_the_rest_of_the_file():
    config.save_camera("side", "192.168.1.50", "me")
    path = config.config_path()
    path.write_text("# my note\n" + path.read_text().replace("every = 60", "every = 30"))
    config.save_camera("front", "192.168.1.51", "me")
    loaded = config.load()
    assert list(loaded.cameras) == ["side", "front"] and loaded.every == 30 and "# my note" in path.read_text()


@pytest.mark.parametrize("line", [
    "host = \"a'b\"", 'host = "x"\nrtsp_port = 99999', 'host = "x"\ndriver = "magic"', 'host = "x"\ntypo = 1', "host = 5"])
def test_bad_config_is_refused(line):
    config.config_path().write_text(f'[cameras.side]\nusername = "me"\n{line}\n')
    with pytest.raises(CameraError) as err:
        config.load()
    assert err.value.code == "bad_config"


def test_passwords_are_masked():
    redact.register("p@ss word")
    text = redact.redact("open rtsp://me:other@1.2.3.4/x failed, tried p@ss word and p%40ss%20word")
    assert "other" not in text and "ss" not in text.replace("***", "") and "1.2.3.4/x" in text


@pytest.mark.parametrize("password", ["simple123", 'a"b\\c d', "zażółć-🔑", "0x4142"])
def test_keychain_round_trip(tmp_path, monkeypatch, password):
    path = tmp_path / "t.keychain-db"
    monkeypatch.setenv("CAMERA_KEYCHAIN", str(path))
    subprocess.run(["/usr/bin/security", "create-keychain", "-p", "x", path], check=True)
    try:
        assert keychain.load("side") is None
        keychain.store("side", "older-one")
        keychain.store("side", password)
        assert keychain.load("side") == password
    finally:
        subprocess.run(["/usr/bin/security", "delete-keychain", path], check=True)


def test_backoff_grows_and_is_slow_for_wrong_passwords():
    assert [recorder.backoff("timeout", n) for n in (1, 2, 3, 8, 9, 500)] == [5, 10, 20, 640, 900, 900]
    assert recorder.backoff("auth_failed", 1) == 900


def test_camera_lock_waits_only_until_the_deadline():
    with storage.camera_lock("side", Deadline(1)):
        started = time.monotonic()
        with pytest.raises(CameraError), storage.camera_lock("side", Deadline(0.3)):
            pass
        assert time.monotonic() - started < 1


# -- Tapo driver -----------------------------------------------------------------


class StubTapo:
    """Same method names and signatures as pytapo 3.4.46 (checked below)."""

    fail: Exception | None = None

    def __init__(self, host, user, password, cloudPassword="", controlPort=443, printWarnInformation=True):
        StubTapo.login = (user, password)
        self.presets, self.moves, self.mode = {"1": "whole-print"}, [], None

    def moveMotor(self, x, y):
        if StubTapo.fail:
            raise StubTapo.fail
        self.moves.append((x, y))

    def getPresets(self):
        return dict(self.presets)

    def savePreset(self, name):
        self.presets[str(max(map(int, self.presets), default=0) + 1)] = name

    def deletePreset(self, presetID):
        del self.presets[presetID]

    def setPreset(self, presetID):
        self.at = presetID

    def setDayNightMode(self, mode):
        self.mode = mode

    def getBasicInfo(self):
        return {"device_info": {"basic_info": {"device_model": "C210", "sw_version": "1.5.2"}}}


@pytest.fixture
def tapo(monkeypatch):
    import inspect

    import pytapo

    for name in [n for n in vars(StubTapo) if not n.startswith("_") and callable(getattr(StubTapo, n))] + ["__init__"]:
        real = inspect.signature(getattr(pytapo.Tapo, name)).parameters
        assert set(inspect.signature(getattr(StubTapo, name)).parameters) <= set(real), f"pytapo changed {name}"
    monkeypatch.setattr(pytapo, "Tapo", StubTapo)
    monkeypatch.setattr(keychain, "load", lambda name, service=keychain.SERVICE: None if service == keychain.CLOUD_SERVICE else "pw-123")
    StubTapo.fail = None
    return TapoController(Camera("side", "127.0.0.1", "me", settle_seconds=0), "pw-123", Deadline(5))


def test_tapo_commands(tapo):
    move = tapo.move(10.4, -5)
    assert tapo._client.moves == [(10, -5)] and (move.pan, move.limited, move.measured_pan) == (10, False, None)
    assert tapo.move(1000, 0).pan == 360
    tapo.save_position("first-layer")
    tapo.save_position("whole-print")  # replaces the old one
    assert tapo.positions() == {"first-layer": "2", "whole-print": "3"}
    tapo.go_to_position("whole-print")
    tapo.night("on")
    assert (tapo._client.at, tapo._client.mode) == ("3", "on")
    assert tapo.info() == {"model": "C210", "firmware": "1.5.2"} and StubTapo.login == ("me", "pw-123")


@pytest.mark.parametrize("message,code", [
    ("Invalid authentication data", "auth_failed"),
    ("Temporary Suspension: Try again in 1800 seconds", "locked_out"),
    ("Error: Privacy mode is ON, not able to execute, Response: {}", "privacy_mode"),
    ('Error: Method does not exist, Response: {"error_code": -40105}', "unsupported"),
    ('Error: odd, Response: {"stok": "SESSIONTOKEN"}', "control_failed")])
def test_tapo_errors(tapo, message, code):
    StubTapo.fail = Exception(message)
    with pytest.raises(CameraError) as err:
        tapo.move(5, 0)
    assert err.value.code == code and "SESSIONTOKEN" not in err.value.message


def test_tapo_end_stop_is_not_an_error(tapo):
    StubTapo.fail = Exception("Error: Maximum Pan/Tilt range reached (MOTOR_LOCKED_ROTOR), Response: {}")
    assert tapo.move(50, 0).limited


def test_fallback_uses_tapo_when_onvif_has_no_pan_tilt(tapo, monkeypatch):
    class NoPanTilt(TapoController):
        def move(self, pan, tilt):
            raise CameraError("unsupported", "no pan/tilt")

    monkeypatch.setitem(control.DRIVERS, "onvif", NoPanTilt)
    driver, move = control.perform(tapo.camera, Deadline(5), lambda c: c.move(5, 0))
    assert driver == "tapo" and move.pan == 5
