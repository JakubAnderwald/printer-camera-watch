"""Photo files, and an index of exactly which files this program created."""

import errno
import fcntl
import os
import shutil
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .capture import Frame
from .config import Config, state_dir
from .errors import CameraError, Deadline

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    root TEXT, rel TEXT, camera TEXT, taken_at REAL, size INTEGER, mtime_ns INTEGER, source TEXT,
    PRIMARY KEY (root, rel)
);
CREATE TABLE IF NOT EXISTS recorder (
    camera TEXT PRIMARY KEY, last_success REAL, last_error TEXT, failures INTEGER, next_attempt REAL
);
"""


@dataclass(frozen=True)
class Photo:
    camera: str
    path: Path
    latest_path: Path
    taken_at: str
    width: int
    height: int
    source: str  # "manual" or "recording"

    def as_dict(self) -> dict:
        return {
            "camera": self.camera, "path": str(self.path), "latest_path": str(self.latest_path),
            "taken_at": self.taken_at, "width": self.width, "height": self.height,
            "resolution": f"{self.width}x{self.height}", "source": self.source,
        }


def database() -> sqlite3.Connection:
    db = sqlite3.connect(state_dir() / "state.db", timeout=5)
    db.executescript(SCHEMA)
    return db


@contextmanager
def camera_lock(name: str, deadline: Deadline):
    """One session per camera at a time: the C210 only allows a few streams."""
    with open(state_dir() / f"{name}.lock", "w") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                deadline.cap(1)
                time.sleep(0.05)
        yield


def save(config: Config, camera: str, frame: Frame, source: str) -> Photo:
    """Write the photo and latest.jpg. Call with camera_lock held."""
    base = config.root / camera
    folder = base / f"{frame.taken_at:%Y-%m-%d}"
    latest = base / "latest.jpg"
    stamp = frame.taken_at.timestamp()
    temporary: list[Path] = []
    try:
        folder.mkdir(parents=True, exist_ok=True)
        # Both copies are complete on disk before either gets its real name.
        for directory in (folder, base):
            tmp = directory / f".{uuid.uuid4().hex}.tmp"
            temporary.append(tmp)
            with open(tmp, "xb") as handle:
                handle.write(frame.jpeg)
                handle.flush()
                os.fsync(handle.fileno())
            os.utime(tmp, (stamp, stamp))
        final, n = folder / f"{frame.taken_at:%H-%M-%S}.jpg", 2
        while final.exists() or final.is_symlink():
            final, n = folder / f"{frame.taken_at:%H-%M-%S}-{n}.jpg", n + 1
        info = temporary[0].stat()
        with closing(database()) as db, db:  # commits only if the rename succeeds
            db.execute(
                "INSERT OR REPLACE INTO photos VALUES (?,?,?,?,?,?,?)",
                (str(config.root), str(final.relative_to(config.root)), camera, stamp, info.st_size, info.st_mtime_ns, source),
            )
            temporary[0].rename(final)
        temporary[1].replace(latest)
    except (OSError, sqlite3.Error) as err:
        if getattr(err, "errno", None) in (errno.ENOSPC, errno.EDQUOT) or "disk is full" in str(err):
            raise CameraError(
                "disk_full", f"No space left to save the photo in {config.root}.",
                "Free up disk space, or lower recording_max_gb in the config.",
            ) from None
        raise CameraError(
            "storage_error", f"The photo could not be saved in {config.root}: {err}",
            "Check that the folder exists and is writable.",
        ) from None
    finally:
        for tmp in temporary:
            tmp.unlink(missing_ok=True)
    return Photo(camera, final, latest, frame.taken_at.isoformat(timespec="seconds"), frame.width, frame.height, source)


def prune(config: Config, now: float | None = None) -> int:
    """Delete background photos past the age or size limit. Returns how many were deleted.

    Only files in the index are candidates, and only while they are still the file that
    was written. Photos taken by hand are never deleted.
    """
    oldest_allowed = (now or time.time()) - config.recording_max_days * 86400
    deleted = 0
    with closing(database()) as db:
        rows = db.execute(
            "SELECT rel, taken_at, size, mtime_ns FROM photos WHERE root=? AND source='recording' ORDER BY taken_at",
            (str(config.root),),
        ).fetchall()
        total = sum(row[2] for row in rows)
        for rel, taken_at, size, mtime_ns in rows:
            if taken_at >= oldest_allowed and total <= config.recording_max_gb * 1e9:
                break
            deleted += _delete_own(config.root, rel, size, mtime_ns)
            total -= size
            with db:
                db.execute("DELETE FROM photos WHERE root=? AND rel=?", (str(config.root), rel))
    return deleted


def _delete_own(root: Path, rel: str, size: int, mtime_ns: int) -> bool:
    path = root / rel
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    inside = path.parent.resolve() == root.resolve() / Path(rel).parent
    if not (inside and stat.S_ISREG(info.st_mode) and (info.st_size, info.st_mtime_ns) == (size, mtime_ns)):
        return False  # replaced or edited since, so it is not ours any more
    path.unlink()
    try:
        path.parent.rmdir()  # only succeeds when the day's folder is empty
    except OSError:
        pass
    return True


def last_photo_time(config: Config, camera: str) -> float | None:
    try:
        return (config.root / camera / "latest.jpg").stat().st_mtime
    except OSError:
        return None


def free_bytes(config: Config) -> int:
    path = config.root
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free
