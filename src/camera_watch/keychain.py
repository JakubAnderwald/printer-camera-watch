"""Passwords live only in the macOS Keychain, reached through /usr/bin/security.

`security` rather than Python's own Keychain access: items stay readable from the
background job without a prompt after Python is upgraded. New passwords travel over
stdin, so they never show up in the process list.
"""

import os
import re
import subprocess

from .errors import AUTH_HINT, CameraError
from .redact import register

SERVICE = "printer-camera-watch"
CLOUD_SERVICE = "printer-camera-watch-cloud"
_NOT_FOUND = 44
_LOCKED = {36, 51, 128}


def _keychain() -> list[str]:
    path = os.environ.get("CAMERA_KEYCHAIN")  # used by the tests; default is the login keychain
    return [path] if path else []


def _run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["/usr/bin/security", *args], input=stdin, capture_output=True, text=True, timeout=5
        )
    except subprocess.TimeoutExpired:
        raise CameraError(
            "keychain_locked",
            "The Keychain did not answer within 5 s.",
            "A Keychain prompt may be waiting on the Mac's screen. Over SSH, run `security unlock-keychain` first.",
        ) from None


def store(name: str, password: str, service: str = SERVICE) -> None:
    register(password)
    keychain = "".join(f' "{path}"' for path in _keychain())
    label = f"camera: {name}" + (" (TP-Link account)" if service == CLOUD_SERVICE else "")
    command = f'add-generic-password -U -a {name} -s {service} -l "{label}" -X {password.encode().hex()}{keychain}\n'
    result = _run(["-i"], command)
    # `security -i` can exit 0 after a failed command, so read the password back.
    if result.returncode or load(name, service) != password:
        raise CameraError(
            "keychain_error",
            "The password could not be saved in the Keychain.",
            "Unlock it with `security unlock-keychain` and run `camera setup` again.",
        )


def load(name: str, service: str = SERVICE) -> str | None:
    """The password, or None if there is none for this camera."""
    result = _run(["find-generic-password", "-a", name, "-s", service, "-g", *_keychain()])
    if result.returncode == _NOT_FOUND:
        return None
    if result.returncode in _LOCKED:
        raise CameraError(
            "keychain_locked",
            "The Keychain is locked or refused access.",
            "Log in on the Mac's screen, or run `security unlock-keychain` in this SSH session.",
        )
    match = re.search(r'^password: (?:0x([0-9A-F]+)|"(.*)"$)', result.stderr, re.M)
    if result.returncode or not match:
        raise CameraError("keychain_error", "The password could not be read from the Keychain.", "Run `camera setup`.")
    password = bytes.fromhex(match[1]).decode() if match[1] else match[2]
    register(password)
    return password


def require(name: str) -> str:
    password = load(name)
    if not password:
        raise CameraError("no_password", f"No password is stored for camera '{name}'.", AUTH_HINT)
    return password
