"""Picks the driver: ONVIF first, Tapo's own protocol if ONVIF cannot do it."""

from .. import keychain
from ..config import Camera
from ..errors import CameraError, Deadline
from .base import SAFE_TO_FALL_BACK, Controller, Move
from .onvif import OnvifController
from .tapo import TapoController

DRIVERS: dict[str, type[Controller]] = {"onvif": OnvifController, "tapo": TapoController}

__all__ = ["DRIVERS", "Controller", "Move", "perform"]


def perform(camera: Camera, deadline: Deadline, action):
    """Run action(controller). Returns (driver name, result)."""
    password = keychain.require(camera.name)
    names = list(DRIVERS) if camera.driver == "auto" else [camera.driver]
    failures: list[CameraError] = []
    for name in names:
        try:
            return name, action(DRIVERS[name](camera, password, deadline))
        except CameraError as err:
            failures.append(err)
            if err.code not in SAFE_TO_FALL_BACK:
                break
    last = failures[-1]
    if len(failures) == 1:
        raise last
    raise CameraError(last.code, " ".join(e.message for e in failures), last.hint)
