"""Steering through Tapo's own local protocol, using pytapo."""

import re
import time

from .. import keychain
from ..config import Camera
from ..errors import AUTH_HINT, THIRD_PARTY_HINT, CameraError, Deadline
from .base import Controller, Move, clamp, find_position, unsupported

AT_LIMIT = "-64304"


class TapoController(Controller):
    name = "tapo"

    def __init__(self, camera: Camera, password: str, deadline: Deadline):
        self.camera, self.password, self.deadline = camera, password, deadline
        self._client = None

    def _call(self, action):
        self.deadline.cap(1)
        connected = self._client is not None
        try:
            if not connected:
                self._client = self._login()
                connected = True
            return action(self._client)
        except CameraError:
            raise
        except Exception as err:
            raise self._explain(err, connected) from None

    def _login(self):
        from pytapo import Tapo

        # One attempt with one set of credentials: failed logins count towards a lockout.
        # Newer firmware only accepts the TP-Link account password, so it wins when stored.
        cloud = keychain.load(self.camera.name, keychain.CLOUD_SERVICE)
        user, password = ("admin", cloud) if cloud else (self.camera.username, self.password)
        return Tapo(
            self.camera.host, user, password, cloudPassword=cloud or "",
            controlPort=self.camera.tapo_port, printWarnInformation=False,
        )

    def _explain(self, err: Exception, connected: bool) -> CameraError:
        # pytapo appends the camera's raw answer, which can hold session tokens. Drop it.
        text = str(err).split(", Response:")[0]
        where = f"{self.camera.name} ({self.camera.host}:{self.camera.tapo_port})"
        if "Temporary Suspension" in text:
            wait = re.search(r"\d+ seconds", text)
            return CameraError(
                "locked_out", f"Camera {where} has locked logins for {wait[0] if wait else 'a while'}.",
                "Wait, correct the password with `camera setup`, then try again.",
            )
        if "Invalid authentication" in text or "Invalid login" in text:
            return CameraError(
                "auth_failed", f"Camera {where} rejected the login.",
                AUTH_HINT + " Newer firmware wants the TP-Link account password for turning the camera; "
                "`camera setup` can store that too.",
            )
        if "Privacy mode" in text or "MOTOR_PRIVATE_AREA" in text:
            return CameraError("privacy_mode", f"Camera {where} is in privacy mode.", "Turn privacy mode off in the Tapo app.")
        if "PRESET_SATURATED" in text:
            return CameraError("positions_full", f"Camera {where} has no room for more positions.", "Delete one in the Tapo app.")
        if "Method does not exist" in text or "METHOD_DO_NOT_EXIST" in text or "UNSUPPORTED_METHOD" in text:
            return unsupported(f"Camera {where} does not support this.")
        if not connected:
            return CameraError(
                "control_unavailable", f"Camera {where} does not answer over the Tapo protocol ({type(err).__name__}).",
                THIRD_PARTY_HINT,
            )
        return CameraError("control_failed", f"Camera {where}: {text[:200]}", "Take a photo to check, then try again.")

    def _settle(self) -> None:
        time.sleep(clamp(self.camera.settle_seconds, 0, max(0, self.deadline.remaining() - 0.5)))

    def info(self) -> dict:
        basic = self._call(lambda t: t.getBasicInfo())
        basic = basic.get("device_info", {}).get("basic_info", basic)
        return {"model": basic.get("device_model"), "firmware": basic.get("sw_version")}

    def move(self, pan: float, tilt: float) -> Move:
        # The protocol takes whole degrees and never reports a position, so only the size of
        # a single move can be limited here; the camera itself stops at its end positions.
        c = self.camera
        x = round(clamp(pan, c.pan_min - c.pan_max, c.pan_max - c.pan_min))
        y = round(clamp(tilt, c.tilt_min - c.tilt_max, c.tilt_max - c.tilt_min))
        move = Move(pan, tilt, x, y, limited=abs(x - pan) > 0.5 or abs(y - tilt) > 0.5)
        if not x and not y:
            return move

        def action(tapo):
            try:
                tapo.moveMotor(x, y)
            except Exception as err:
                if AT_LIMIT not in str(err) and "MOTOR_LOCKED_ROTOR" not in str(err):
                    raise
                move.limited = True

        self._call(action)
        self._settle()
        return move

    def positions(self) -> dict[str, str]:
        return {name: str(id_) for id_, name in self._call(lambda t: t.getPresets()).items()}

    def save_position(self, label: str) -> None:
        old = self.positions().get(label)
        self._call(lambda t: t.savePreset(label))
        if old is not None:  # there is no overwrite, so drop the old one after the new one is safe
            self._call(lambda t: t.deletePreset(old))

    def go_to_position(self, label: str) -> None:
        position = find_position(self.positions(), label)
        self._call(lambda t: t.setPreset(position))
        self._settle()

    def night(self, mode: str) -> None:
        self._call(lambda t: t.setDayNightMode(mode))
