"""~/.config/camera/config.toml: camera names, addresses and limits. Never passwords."""

import os
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

import tomlkit

from .errors import CameraError

NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
RESERVED = {"all"}


def config_path() -> Path:
    return Path(os.environ.get("CAMERA_CONFIG") or "~/.config/camera/config.toml").expanduser()


def state_dir() -> Path:
    path = Path(os.environ.get("CAMERA_STATE_DIR") or "~/.local/state/camera").expanduser()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


@dataclass(frozen=True)
class Camera:
    name: str
    host: str
    username: str
    stream: str = "stream1"
    rtsp_port: int = 554
    onvif_port: int = 2020
    tapo_port: int = 443
    driver: str = "auto"  # auto | onvif | tapo
    # ONVIF uses unitless values. These defaults spread the C210's advertised travel
    # (360 pan, 114 tilt) over -1..1 and are estimates until measured on the camera.
    pan_degrees_per_unit: float = 180.0
    tilt_degrees_per_unit: float = 57.0
    pan_min: float = -180.0
    pan_max: float = 180.0
    tilt_min: float = -57.0
    tilt_max: float = 57.0
    settle_seconds: float = 3.0


@dataclass(frozen=True)
class Config:
    cameras: dict[str, Camera] = field(default_factory=dict)
    root: Path = Path("~/Camera").expanduser()
    recording_max_days: float = 7
    recording_max_gb: float = 10
    every: int = 60

    def camera(self, name: str) -> Camera:
        if name not in self.cameras:
            known = ", ".join(self.cameras) or "none"
            raise CameraError(
                "unknown_camera",
                f"No camera named '{name}'. Configured: {known}.",
                f"Run `camera setup {name}` in a Terminal window to add it.",
            )
        return self.cameras[name]

    def select(self, name: str) -> list[Camera]:
        if name != "all":
            return [self.camera(name)]
        if not self.cameras:
            raise CameraError(
                "no_cameras", "No cameras are configured.", "Run `camera setup side` in a Terminal window."
            )
        return list(self.cameras.values())


def _bad(message: str) -> CameraError:
    return CameraError("bad_config", f"{config_path()}: {message}", "Correct the file and try again.")


def check_name(name: str) -> str:
    if not NAME.fullmatch(name) or name in RESERVED:
        raise _bad(f"'{name}' is not a usable camera name (lowercase letters, digits, dashes; not 'all').")
    return name


def _number(section: str, key: str, value, positive: bool = True):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (positive and value <= 0):
        raise _bad(f"{section}.{key} must be a {'positive ' if positive else ''}number.")
    return value


def make_camera(name: str, table: dict) -> Camera:
    check_name(name)
    section = f"cameras.{name}"
    allowed = {f.name: f for f in fields(Camera) if f.name != "name"}
    if unknown := set(table) - set(allowed):
        raise _bad(f"unknown setting in [{section}]: {', '.join(sorted(unknown))}.")
    for key in ("host", "username"):
        if not isinstance(table.get(key), str) or not table[key]:
            raise _bad(f"{section}.{key} is missing.")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", table["host"]):
        raise _bad(f"{section}.host must be a plain IP address or host name.")
    if not re.fullmatch(r"[A-Za-z0-9_/-]+", str(table.get("stream", "stream1"))):
        raise _bad(f"{section}.stream contains unsupported characters.")
    if table.get("driver", "auto") not in ("auto", "onvif", "tapo"):
        raise _bad(f"{section}.driver must be auto, onvif or tapo.")
    for key, value in table.items():
        if allowed[key].type in (int, float):
            _number(section, key, value, positive=not key.endswith(("_min", "_max")))
        if key.endswith("_port") and (not isinstance(value, int) or value > 65535):
            raise _bad(f"{section}.{key} must be a port number.")
    return Camera(name=name, **table)


def load() -> Config:
    path = config_path()
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return Config()
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as err:
        raise _bad(f"not valid TOML: {err}") from None
    if unknown := set(data) - {"storage", "recording", "cameras"}:
        raise _bad(f"unknown section: {', '.join(sorted(unknown))}.")
    storage, recording = data.get("storage", {}), data.get("recording", {})
    if unknown := (set(storage) - {"root", "recording_max_days", "recording_max_gb"}) | (set(recording) - {"every"}):
        raise _bad(f"unknown setting: {', '.join(sorted(unknown))}.")
    root = Path(storage.get("root", "~/Camera")).expanduser()
    if not root.is_absolute():
        raise _bad("storage.root must be an absolute path or start with ~.")
    return Config(
        cameras={name: make_camera(name, table) for name, table in data.get("cameras", {}).items()},
        root=root,
        recording_max_days=_number("storage", "recording_max_days", storage.get("recording_max_days", 7)),
        recording_max_gb=_number("storage", "recording_max_gb", storage.get("recording_max_gb", 10)),
        every=int(_number("recording", "every", recording.get("every", 60))),
    )


def save_camera(name: str, host: str, username: str) -> None:
    """Add or update one camera, keeping comments and every other setting in the file."""
    path = config_path()
    if path.exists():
        doc = tomlkit.parse(path.read_text())
    else:
        doc = tomlkit.parse(
            '[storage]\nroot = "~/Camera"\n'
            "# Background photos are deleted after this many days, or oldest first above this size.\n"
            "recording_max_days = 7\nrecording_max_gb = 10\n\n[recording]\nevery = 60\n"
        )
    cameras = doc.setdefault("cameras", tomlkit.table(is_super_table=True))
    table = cameras.get(name) or tomlkit.table()
    table["host"], table["username"] = host, username
    make_camera(name, dict(table))
    cameras[name] = table
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(tomlkit.dumps(doc))
    tmp.chmod(0o600)
    tmp.replace(path)
