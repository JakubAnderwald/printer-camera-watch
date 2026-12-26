"""Simulated cameras: MediaMTX serving a moving test picture, plus a fake ONVIF service."""

import fcntl
import hashlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from fake_onvif import FakeOnvif

CACHE = Path(__file__).parent.parent / ".cache"
MEDIAMTX = "v1.23.0"
SHA256 = {"arm64": "b1de2d7b13fa7c902c1bbd484f8ac90ff2b53cade58b1b893192aa734914b80a"}
# Random, so a search of the process list can only find what the program itself leaks.
# The punctuation needs escaping in a URL.
USERNAME, PASSWORD = "printer", f"{secrets.token_hex(6)}@t#&x"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def tools() -> dict:
    """Download MediaMTX (checksum verified) and render the test video, once."""
    CACHE.mkdir(exist_ok=True)
    binary, video = CACHE / f"mediamtx-{MEDIAMTX}", CACHE / "loop.mp4"
    with open(CACHE / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not binary.exists():
            arch = os.uname().machine
            if arch not in SHA256:
                pytest.skip(f"no pinned MediaMTX checksum for {arch}")
            name = f"mediamtx_{MEDIAMTX}_darwin_{arch}.tar.gz"
            url = f"https://github.com/bluenviron/mediamtx/releases/download/{MEDIAMTX}/{name}"
            with urllib.request.urlopen(url, timeout=60) as response:
                data = response.read()
            assert hashlib.sha256(data).hexdigest() == SHA256[arch], "MediaMTX checksum mismatch"
            archive = CACHE / name
            archive.write_bytes(data)
            with tarfile.open(archive) as tar:
                binary.write_bytes(tar.extractfile("mediamtx").read())
            binary.chmod(0o755)
            archive.unlink()
        if not video.exists():  # C210 resolution, with sound, so "no audio" is really tested
            part = CACHE / "part.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=2304x1296:r=10", "-f", "lavfi", "-i", "sine",
                 "-t", "10", "-c:v", "libx264", "-preset", "ultrafast", "-g", "10", "-pix_fmt", "yuv420p", "-c:a", "aac", part],
                check=True)
            part.rename(video)
    return {"mediamtx": binary, "video": video}


class SimulatedCamera:
    def __init__(self, tools: dict, folder: Path):
        self.tools, self.folder, self.port = tools, folder, free_port()
        self.onvif = FakeOnvif(USERNAME, PASSWORD)
        self.server = self.publisher = None
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "mediamtx.yml").write_text(f"""
logLevel: info
rtspAddress: 127.0.0.1:{self.port}
rtspTransports: [tcp]
rtmp: no
hls: no
webrtc: no
srt: no
moq: no
authInternalUsers:
  - {{user: any, pass: '', ips: ['127.0.0.1'], permissions: [{{action: publish}}]}}
  - {{user: {USERNAME}, pass: '{PASSWORD}', permissions: [{{action: read}}]}}
paths:
  stream1:
""")
        self.start()

    def start(self):
        if not self.server:
            self.log = open(self.folder / "mediamtx.log", "a")
            self.server = subprocess.Popen(
                [self.tools["mediamtx"], self.folder / "mediamtx.yml"], stdout=self.log, stderr=self.log, cwd=self.folder)
            wait_for(self._listening)
        if not self.publisher:
            url = f"rtsp://127.0.0.1:{self.port}/stream1"
            self.publisher = subprocess.Popen(
                ["ffmpeg", "-v", "error", "-re", "-stream_loop", "-1", "-i", self.tools["video"], "-c", "copy",
                 "-f", "rtsp", "-rtsp_transport", "tcp", url], stdin=subprocess.DEVNULL, stderr=self.log)
            before = self.log_text().count("is publishing")
            wait_for(lambda: self.log_text().count("is publishing") > before or before)

    def _listening(self):
        with socket.socket() as sock:
            return sock.connect_ex(("127.0.0.1", self.port)) == 0

    def log_text(self) -> str:
        return (self.folder / "mediamtx.log").read_text()

    def freeze(self):
        self.server.send_signal(signal.SIGSTOP)

    def unfreeze(self):
        self.server.send_signal(signal.SIGCONT)

    def stop_video(self):
        self._stop("publisher")

    def power_off(self):
        self._stop("publisher")
        self._stop("server")

    def _stop(self, which):
        if process := getattr(self, which):
            process.send_signal(signal.SIGCONT)
            process.kill()
            process.wait()
            setattr(self, which, None)

    def close(self):
        self.power_off()
        self.onvif.close()


def wait_for(condition, seconds: float = 10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if value := condition():
            return value
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


@pytest.fixture(scope="session")
def _cameras(tools, tmp_path_factory):
    base = tmp_path_factory.mktemp("cameras")
    cameras = {name: SimulatedCamera(tools, base / name) for name in ("side", "front")}
    yield cameras
    for camera in cameras.values():
        camera.close()


@pytest.fixture
def cameras(_cameras):
    """Two healthy cameras; whatever a test breaks is repaired for the next one."""
    for camera in _cameras.values():
        camera.unfreeze() if camera.server else None
        camera.start()
        camera.onvif.reset()
    yield _cameras
    for camera in _cameras.values():
        camera.unfreeze() if camera.server else None


class Cli:
    """Runs the installed `camera` command with its own config, state, photos and Keychain."""

    def __init__(self, folder: Path, cameras: dict):
        self.folder, self.cameras = folder, cameras
        self.root = folder / "Camera"
        self.config = folder / "config" / "config.toml"
        self.config.parent.mkdir()
        self.keychain = folder / "test.keychain-db"
        self.label = f"local.printer-camera-watch.test-{uuid.uuid4().hex[:8]}"
        self.env = {
            **os.environ, "CAMERA_CONFIG": str(self.config), "CAMERA_STATE_DIR": str(folder / "state"),
            "CAMERA_KEYCHAIN": str(self.keychain), "CAMERA_LAUNCHD_LABEL": self.label,
            "CAMERA_LAUNCHD_DIR": str(folder / "agents"), "CAMERA_LOG": str(folder / "logs" / "recorder.log"),
        }
        self.security("create-keychain", "-p", "test", self.keychain)
        self.security("set-keychain-settings", self.keychain)  # no auto-lock
        for name in cameras:
            self.set_password(name, PASSWORD)
        self.configure()

    @staticmethod
    def security(*args):
        subprocess.run(["/usr/bin/security", *map(str, args)], check=True, capture_output=True)

    def set_password(self, name, password):
        self.security("add-generic-password", "-U", "-a", name, "-s", "printer-camera-watch",
                      "-X", password.encode().hex(), self.keychain)  # hex, so `ps` tests only see the program's own leaks

    def configure(self, storage: str = "", **settings):
        text = f'[storage]\nroot = "{self.root}"\n{storage}\n'
        for name, camera in self.cameras.items():
            values = {"host": "127.0.0.1", "username": USERNAME, "rtsp_port": camera.port,
                      "onvif_port": camera.onvif.port, "tapo_port": 1, "settle_seconds": 0.2, **settings}
            text += f"[cameras.{name}]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in values.items())
        self.config.write_text(text)

    def run(self, *args, timeout=40, cwd="/"):
        started = time.monotonic()
        result = subprocess.run(
            [Path(sys.executable).with_name("camera"), *map(str, args)], env=self.env, cwd=cwd,
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        result.seconds = time.monotonic() - started
        for secret in (PASSWORD, quote(PASSWORD, safe="")):  # holds for every command in every test
            assert secret not in result.stdout + result.stderr, "password leaked"
        return result

    def json(self, *args, **kwargs):
        result = self.run(*args, "--json", **kwargs)
        assert result.stdout.count("\n") == 1, result.stdout + result.stderr
        return result.returncode, json.loads(result.stdout), result


@pytest.fixture
def cli(tmp_path, cameras):
    cli = Cli(tmp_path, cameras)
    yield cli
    subprocess.run(["/bin/launchctl", "bootout", f"gui/{os.getuid()}/{cli.label}"], capture_output=True)
    subprocess.run(["/usr/bin/security", "delete-keychain", str(cli.keychain)], capture_output=True)
