"""What every way of steering a camera must offer."""

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass

from ..errors import CameraError

# Failures that prove the camera did NOT carry out the request, so another driver may try.
# A timeout is not one of them (the camera may already be moving), and neither is a rejected
# password (more attempts can lock the login).
SAFE_TO_FALL_BACK = {"unsupported", "control_unavailable"}


def unsupported(message: str) -> CameraError:
    return CameraError(
        "unsupported", message, "Update the camera in the Tapo app, or set driver = \"tapo\" for it in the config."
    )


@dataclass
class Move:
    requested_pan: float
    requested_tilt: float
    pan: float  # degrees actually sent, after limits
    tilt: float
    limited: bool
    measured_pan: float | None = None  # degrees the camera reports having moved
    measured_tilt: float | None = None

    def as_dict(self) -> dict:
        return asdict(self)


class Controller(ABC):
    name: str

    @abstractmethod
    def info(self) -> dict:
        """Log in and return model and firmware. Moves nothing."""

    @abstractmethod
    def move(self, pan: float, tilt: float) -> Move:
        """Turn by degrees (positive = right, up) and wait until the camera stands still."""

    @abstractmethod
    def positions(self) -> dict[str, str]:
        """Saved positions: label -> id."""

    @abstractmethod
    def save_position(self, label: str) -> None: ...

    @abstractmethod
    def go_to_position(self, label: str) -> None: ...

    @abstractmethod
    def night(self, mode: str) -> None:
        """mode: auto, on (infrared) or off (daytime)."""


def find_position(saved: dict[str, str], label: str) -> str:
    if label not in saved:
        known = ", ".join(sorted(saved)) or "none"
        raise CameraError("unknown_position", f"No saved position '{label}'. Saved: {known}.", "Use `camera position save`.")
    return saved[label]


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
