"""One fresh frame from a camera, through ffmpeg over RTSP/TCP. Never audio."""

import os
import re
import shutil
import signal
import socket
import subprocess
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from .config import Camera
from .errors import AUTH_HINT, LOCAL_NETWORK_HINT, THIRD_PARTY_HINT, CameraError, Deadline
from .redact import redact

_running: set[subprocess.Popen] = set()


@dataclass(frozen=True)
class Frame:
    jpeg: bytes
    width: int
    height: int
    taken_at: datetime


def ffmpeg_path() -> str:
    # launchd starts programs with a minimal PATH that lacks Homebrew.
    path = shutil.which("ffmpeg", path=os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin")
    if not path:
        raise CameraError("no_ffmpeg", "ffmpeg is not installed.", "Run `brew install ffmpeg`.")
    return path


def kill_running() -> None:
    for process in list(_running):
        _kill(process)


def _kill(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def run_ffmpeg(args: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes, str]:
    process = subprocess.Popen(
        [ffmpeg_path(), "-hide_banner", "-v", "error", *args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True,
    )
    _running.add(process)
    try:
        out, err = process.communicate(stdin, timeout=timeout)
        return process.returncode, out, err.decode(errors="replace")
    except subprocess.TimeoutExpired:
        return -1, b"", "Operation timed out"
    finally:
        if process.poll() is None:
            _kill(process)
            process.wait()
        _running.discard(process)


def stream_script(camera: Camera, credentials: str, io_timeout: float) -> bytes:
    """An ffconcat script sent over stdin: a URL on the command line would show the password in `ps`."""
    return (
        "ffconcat version 1.0\n"
        f"file 'rtsp://{credentials}{camera.host}:{camera.rtsp_port}/{camera.stream}'\n"
        "option rtsp_transport tcp\n"
        "option allowed_media_types video\n"
        # By default ffmpeg studies the stream for seconds and then returns the first, by now old, frame.
        "option analyzeduration 100000\n"
        f"option timeout {int(io_timeout * 1_000_000)}\n"
    ).encode()


INPUT = ["-f", "concat", "-safe", "0", "-protocol_whitelist", "pipe,rtsp,rtp,tcp", "-skip_frame", "nokey", "-i", "pipe:0"]


def grab(camera: Camera, password: str, deadline: Deadline) -> Frame:
    """Open a new session and return its first keyframe, or raise. Nothing is ever cached."""
    timeout = deadline.cap(deadline.seconds, reserve=min(1.0, deadline.seconds * 0.25))
    credentials = f"{quote(camera.username, safe='')}:{quote(password, safe='')}@"
    code, jpeg, stderr = run_ffmpeg(
        [*INPUT, "-an", "-frames:v", "1", "-q:v", "2", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"],
        stream_script(camera, credentials, timeout),
        timeout,
    )
    taken_at = datetime.now().astimezone()
    size = jpeg_size(jpeg)
    if code or not size:
        raise explain(camera, stderr)
    return Frame(jpeg, *size, taken_at)


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) of a complete JPEG, else None."""
    if not data.startswith(b"\xff\xd8") or not data.rstrip(b"\0").endswith(b"\xff\xd9"):
        return None
    pos = 2
    while pos + 9 <= len(data) and data[pos] == 0xFF:
        marker, length = data[pos + 1], int.from_bytes(data[pos + 2 : pos + 4])
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[pos + 7 : pos + 9]), int.from_bytes(data[pos + 5 : pos + 7])
        pos += 2 + length
    return None


def explain(camera: Camera, stderr: str) -> CameraError:
    where = f"{camera.name} ({camera.host}:{camera.rtsp_port})"
    text = stderr.lower()
    if re.search(r"40[13] \(?(unauthorized|forbidden)", text):  # bare digits also occur in ports and addresses
        return CameraError("auth_failed", f"Camera {where} rejected the username or password.", AUTH_HINT)
    if "connection refused" in text:
        return CameraError("port_closed", f"Camera {where} is reachable but its video port is closed.", THIRD_PARTY_HINT)
    if any(s in text for s in ("no route to host", "host is down", "network is unreachable", "failed to resolve")):
        return CameraError("unreachable", f"Camera {where} cannot be reached.", LOCAL_NETWORK_HINT)
    if "timed out" in text:
        return CameraError("timeout", f"Camera {where} sent no picture in time.", LOCAL_NETWORK_HINT)
    if "server returned 4" in text:
        return CameraError(
            "no_stream", f"Camera {where} has no stream called '{camera.stream}'.", "The C210 uses stream1 and stream2."
        )
    last = redact(stderr.strip().splitlines()[-1]) if stderr.strip() else "the stream ended without a picture"
    return CameraError(
        "stream_broken", f"Camera {where} broke off the video: {last}", "Try again. If it repeats, check the Wi-Fi signal and restart the camera."
    )


def rtsp_options(host: str, port: int, timeout: float) -> None:
    """Ask the RTSP server for a sign of life. Needs no password. Raises CameraError."""
    where = f"{host}:{port}"
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(f"OPTIONS rtsp://{host}:{port}/ RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            answer = sock.recv(256)
    except ConnectionRefusedError:
        raise CameraError("port_closed", f"{where} refused the connection.", THIRD_PARTY_HINT) from None
    except TimeoutError:
        raise CameraError("timeout", f"{where} did not answer within {timeout:.0f} s.", LOCAL_NETWORK_HINT) from None
    except OSError as err:
        raise CameraError("unreachable", f"{where} cannot be reached: {err.strerror or err}.", LOCAL_NETWORK_HINT) from None
    if not answer.startswith(b"RTSP/"):
        raise CameraError("not_rtsp", f"{where} answered, but not as a video server.", THIRD_PARTY_HINT)
