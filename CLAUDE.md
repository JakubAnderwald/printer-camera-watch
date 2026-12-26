# camera: photos of the 3D printer

Run `camera ... --json` from any folder. One JSON object on stdout; exit code 0 = ok, 1 = failed, 2 = wrong usage.
Cameras: `side`, later `front`. Look at a photo by reading the file at `path`.

```
camera photo side --json          # or front, or all (default)
{"ok": true, "photos": [{"ok": true, "camera": "side", "path": "/Users/me/Camera/side/2026-12-26/14-03-22.jpg", "latest_path": "/Users/me/Camera/side/latest.jpg", "taken_at": "2026-12-26T14:03:22+01:00", "width": 2304, "height": 1296, "resolution": "2304x1296", "source": "manual"}]}
{"ok": false, "photos": [{"camera": "side", "ok": false, "error": {"code": "port_closed", "message": "...", "hint": "..."}}]}

camera move side --pan 15 --tilt -5 --json      # degrees, + = right/up, approximate
{"ok": true, "camera": "side", "driver": "onvif", "unit": "degrees", "approximate": true, "requested_pan": 15.0, "requested_tilt": -5.0, "pan": 15.0, "tilt": -5.0, "limited": false, "measured_pan": 15.0, "measured_tilt": -5.0}

camera position save side first-layer --json    # also: position go side first-layer
{"ok": true, "camera": "side", "driver": "onvif", "position": "first-layer"}
camera position list side --json
{"ok": true, "camera": "side", "driver": "onvif", "positions": ["first-layer", "whole-print"]}

camera night side auto --json                   # auto | on (infrared) | off
camera status --json                            # exit 1 if any camera is not responding
{"ok": true, "cameras": [{"camera": "side", "host": "192.168.1.50", "responding": true, "error": null, "last_photo_at": "...", "last_photo_age_seconds": 42, "recording": {"last_success": "...", "last_error": null, "failures": 0, "next_attempt": "..."}}], "photos_root": "/Users/me/Camera", "free_gb": 210.4, "recording": {"enabled": true, "running": true, "every": 60}}

camera record start --every 60 --json           # background photos; stop: camera record stop
camera diagnose side --no-move --json           # steps with status ok|fail|skipped, detail, fix
```

- Any other failure: `{"ok": false, "error": {"code", "message", "hint"}}`. Follow `hint`.
- On an error there is no new photo. Do not use `latest.jpg` as if it were current; check `last_photo_age_seconds`.
- After `auth_failed` or `locked_out`, do not retry: repeated attempts lock the camera. Ask the user.
- Never ask for passwords. The user runs `camera setup <name>` in their own Terminal.
- `limited: true` means the move was cut short. If the picture matters, save the position before moving the camera.
- This tool cannot control the printer.

Code: `src/camera_watch/`. Tests: `uv run pytest -n 4` (simulated cameras). User guide: `README.md`.

Working on this repo: after each completed step, once the tests pass, commit and push straight to `main` without asking.
No pull requests and no feature branches. Never commit passwords, photos or real network addresses: the repo is public.
