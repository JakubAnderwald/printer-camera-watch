"""Errors that reach the user, always with a stable code and a next step."""

import time


class CameraError(Exception):
    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "hint": self.hint}


class CommandTimeout(BaseException):
    """Raised by the SIGALRM handler. BaseException so no `except Exception` can swallow it."""


class Deadline:
    def __init__(self, seconds: float):
        self.seconds = seconds
        self._end = time.monotonic() + seconds

    def remaining(self) -> float:
        return self._end - time.monotonic()

    def cap(self, seconds: float, reserve: float = 0) -> float:
        """At most `seconds`, never past the deadline, leaving `reserve` for later work."""
        left = min(seconds, self.remaining() - reserve)
        if left <= 0:
            raise CameraError(
                "timeout",
                f"Not finished within {self.seconds:g} s.",
                "Try again, or pass a larger --timeout.",
            )
        return left


THIRD_PARTY_HINT = (
    "In the Tapo app check: (1) Me > Third-Party Services > Third-Party Compatibility is on "
    "(firmware 1.5.2 is reported to drop local connections without it); (2) a Camera Account exists "
    "under the camera's Advanced Settings; (3) an SD card and Tapo Care are not both in use, which "
    "turns RTSP off. Then restart the camera."
)
LOCAL_NETWORK_HINT = (
    "Check that the camera is powered and on this network and that its IP address has not changed. "
    "If the same command works in Terminal but not in the background, allow Python under System "
    "Settings > Privacy & Security > Local Network."
)
AUTH_HINT = (
    "Use the Camera Account from the Tapo app (camera > Advanced Settings > Camera Account), not your "
    "TP-Link login. Run `camera setup <name>` to enter it again. Repeated wrong passwords can lock "
    "the camera's login for a while."
)
