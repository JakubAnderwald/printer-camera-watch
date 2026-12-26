"""Take, store and announce one photo. Shared by `camera photo` and the recorder."""

from . import capture, hooks, keychain, storage
from .config import Camera, Config
from .errors import Deadline


def take(config: Config, camera: Camera, deadline: Deadline, source: str = "manual") -> tuple[storage.Photo, str | None]:
    password = keychain.require(camera.name)
    with storage.camera_lock(camera.name, deadline):
        frame = capture.grab(camera, password, deadline)
        photo = storage.save(config, camera.name, frame, source)
    return photo, hooks.notify(photo)
