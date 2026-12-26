"""Calls on_new_photo(photo) from ~/.config/camera/hooks.py after every saved photo, if it exists.

`photo` is the same dict that `camera photo --json` prints. A failing hook never
affects the photo; the problem comes back as text.
"""

import runpy

from .config import config_path
from .redact import redact
from .storage import Photo


def notify(photo: Photo) -> str | None:
    path = config_path().with_name("hooks.py")
    if not path.exists():
        return None
    try:
        hook = runpy.run_path(str(path)).get("on_new_photo")
        if hook:
            hook(photo.as_dict())
    except Exception as err:
        return redact(f"{path} failed: {type(err).__name__}: {err}")
    return None
