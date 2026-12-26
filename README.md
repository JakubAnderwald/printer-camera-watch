# printer-camera-watch

`camera` is a command line program for macOS. It takes photos of a 3D printer (Bambu Lab A1) with
TP-Link Tapo C210 cameras and turns the cameras. It is made to be run by a person or by Claude Code.

Everything stays on the local network: no cloud, no open ports, no web server, no sound. It does not control the printer.

> **Not yet tried on a real C210.** Everything below was tested against a simulated camera.
> See [What still needs a real camera](#what-still-needs-a-real-camera).

## Install

Needs macOS, [Homebrew](https://brew.sh) and a logged-in user account.

```sh
brew install uv ffmpeg
uv tool install git+https://github.com/JakubAnderwald/printer-camera-watch
uv tool update-shell      # puts ~/.local/bin on the PATH, if it is not there yet
```

Open a **new** Terminal window and run `camera --help`. It works from any folder.

To upgrade: `uv tool upgrade printer-camera-watch`, then `camera record start` again if you were recording.

## First run with a real camera

Do this in Terminal **on the Mac that will run it, at its own screen** (screen sharing is fine). Over SSH the
Keychain is locked and macOS cannot show its permission questions.

1. In the Tapo app, add the camera to the same Wi-Fi network as the Mac.
2. Create the camera's own login: camera > gear icon > **Advanced Settings > Camera Account**. This is not your TP-Link login.
3. Turn on **Me > Third-Party Services > Third-Party Compatibility**. After updating to firmware 1.5.2, users
   [reported](https://community.tp-link.com/en/home/forum/topic/857058) that local connections stopped until this was on.
4. Do not use an SD card *and* Tapo Care together: that
   [turns off local video](https://www.tp-link.com/ph/support/faq/4465).
5. Find the camera's address under **Device Info**, and reserve that address in your router so it does not change.
6. Run `camera setup side` and enter the address, username and password. Passwords go to the macOS Keychain only.
7. Run `camera diagnose side`. It checks each link in turn and says what to do about any failure. It turns the camera
   5 degrees and back; add `--no-move` to prevent that.
8. If macOS asks whether Python may find devices on the local network, choose **Allow** and run step 7 again.
9. Take a photo with `camera photo side` and open it.
10. If diagnose says rotation needs your TP-Link account password, run `camera setup side` again and enter it at the
    optional question. [pytapo documents](https://github.com/JurajNyiri/pytapo#authentication) that some newer firmware wants it.
11. Point the camera at the printer, then save the view: `camera position save side whole-print`.
12. Start background photos: `camera record start`.

For the second camera, run `camera setup front`. A running recorder picks it up by itself.

## Commands

| Command | What it does |
| --- | --- |
| `camera photo [side\|front\|all]` | Fresh, full-resolution photo from each camera (default `all`) |
| `camera move <name> --pan <deg> --tilt <deg>` | Turn relative to the current view; positive is right and up |
| `camera position save\|go <name> <label>` | Save a view, or return to it |
| `camera position list <name>` | Saved views |
| `camera night <name> auto\|on\|off` | Infrared night mode |
| `camera status` | Cameras, age of the last photo, free space, recording |
| `camera record start [--every 60]` / `stop` | Background photos, also after the next login |
| `camera diagnose [name] [--no-move]` | Step-by-step check with fixes |
| `camera setup [name]` | Add a camera or change its password |

Every command takes `--json` and `--timeout` (seconds, default 15). Exit codes: 0 success, 1 failure, 2 wrong usage.
`photo` and `status` also exit with 1 if only one of the cameras fails. A photo is always a new frame or an error, never an old picture.

## Files

| Path | Content |
| --- | --- |
| `~/Camera/<name>/YYYY-MM-DD/HH-MM-SS.jpg` | Photos (`-2`, `-3` are added within the same second) |
| `~/Camera/<name>/latest.jpg` | The newest photo, replaced atomically |
| `~/.config/camera/config.toml` | Settings, no passwords |
| `~/.config/camera/hooks.py` | Optional, see below |
| `~/.local/state/camera/` | Index of files the program created |
| `~/Library/Logs/camera/` | Recorder log |

Background photos are deleted after 7 days, or oldest first above 10 GB. Photos taken with `camera photo` are kept.
Only files listed in the program's own index, and unchanged since it wrote them, are ever deleted.

```toml
[storage]
root = "~/Camera"
recording_max_days = 7
recording_max_gb = 10

[recording]
every = 60

[cameras.side]
host = "192.168.1.50"
username = "printer"
# Optional, with defaults:
# stream = "stream1"            # stream2 is the low-quality one
# driver = "auto"               # onvif first, then tapo; or force one of them
# pan_degrees_per_unit = 180.0  # see Accuracy
# tilt_degrees_per_unit = 57.0
# pan_min = -180.0              # limits, in degrees from the centre
# pan_max = 180.0
# tilt_min = -57.0
# tilt_max = 57.0
# settle_seconds = 3.0          # wait after a move if the camera does not report its position
```

## Accuracy of movement

The `onvif` driver has no degrees, only values from -1 to 1. They are converted with
`pan_degrees_per_unit` and `tilt_degrees_per_unit`. The defaults assume that this range covers the C210's advertised
travel (360 degrees pan, 114 tilt). **They are estimates**, so the angle can be off by a constant factor.

To calibrate: aim at a mark, run `camera move side --pan 90`, and measure the real angle. New value = old value × real angle ÷ 90.
Do the same for tilt.

The `tapo` driver sends whole degrees. It cannot read the camera's position, so there `pan_min` and the other limits only cap
the size of one move, and the camera stops at its own end positions. To return to a view exactly, use saved positions.

If **Invert Image** is on in the Tapo app, directions may be reversed.

## Local Network permission

macOS 15 and newer can block background programs from the local network. The sign is `unreachable` or "No route to host" in the
recorder log, while the same command works in Terminal.
[Apple exempts programs started from Terminal or SSH, but not LaunchAgents](https://developer.apple.com/documentation/technotes/tn3179-understanding-local-network-privacy),
so a test in Terminal proves nothing. The `background` step of `camera diagnose` therefore runs its check through launchd.

If only that step fails:

1. Open **System Settings > Privacy & Security > Local Network** and allow **Python** (it may be listed as `python3.12`), and `ffmpeg` if it is there.
2. Run `camera diagnose` again, then `camera record start`.
3. If nothing is listed, run `camera diagnose` once more at the Mac's screen and watch for the question. Restarting the Mac can also help.

Upgrading Python or ffmpeg may make macOS ask again.

## Running code after every photo

Create `~/.config/camera/hooks.py`:

```python
def on_new_photo(photo):
    print(photo["camera"], photo["path"], photo["source"])  # source: "manual" or "recording"
```

It is called after every saved photo with the same fields as `camera photo --json`. An error in it is reported as a warning
and never affects the photo. `camera photo` waits for it within its time limit, so keep it short.

## Passwords

Passwords are typed during `camera setup` and stored only in your login Keychain, as `printer-camera-watch`. They are masked in all
output and logs, and never appear in the process list. They are stored through Apple's `security` tool so that the
background job can read them unattended. The trade-off: other programs running under your user account can read them that way too.

Video travels unencrypted over your own network, because that is how RTSP on these cameras works.

## Uninstall

```sh
camera record stop
uv tool uninstall printer-camera-watch
security delete-generic-password -s printer-camera-watch          # once per camera
security delete-generic-password -s printer-camera-watch-cloud    # only if you stored the TP-Link password
rm -r ~/.config/camera ~/.local/state/camera ~/Library/Logs/camera
```

Your photos stay in `~/Camera`; delete that folder yourself if you no longer want them.
Finally, remove the Camera Account in the Tapo app.

## Development

```sh
uv sync
uv run pytest -n 4
```

The tests need ffmpeg and download [MediaMTX](https://github.com/bluenviron/mediamtx) once (pinned checksum, Apple silicon) into `.cache/`.
They use their own Keychain file, folders and launchd label, so they do not touch your real setup.

### Tested against the simulation

Photos from a real RTSP server at 2304x1296: camera off, wrong password, frozen camera, connection cut at login and mid-picture,
full disk, two cameras at once. The real LaunchAgent: outage, reconnect, new camera, stop. ONVIF requests against a fake
service written from the ONVIF specification. The `tapo` driver only against a stub with pytapo's method signatures.

### What still needs a real camera

- Whether ONVIF can turn the C210 at all. One [write-up](https://zenn.dev/niku9mofumofu/articles/e4903b393a53b1?locale=en) says firmware 1.5.x dropped it.
- Whether pytapo can log in to your firmware, and with which password.
- Real angles, directions, end positions, and whether the position is reported.
- Saved positions and night mode through either driver.
- The real picture: sharpness, time until the first keyframe, behaviour on weak Wi-Fi.
- The Local Network permission on the Mac that will run it.
