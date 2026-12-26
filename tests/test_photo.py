import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
from conftest import PASSWORD


def files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def test_photo_is_full_size_fresh_and_where_promised(cli):
    before = datetime.now().astimezone().replace(microsecond=0)
    code, out, _ = cli.json("photo", "side")
    photo = out["photos"][0]
    path, taken = Path(photo["path"]), datetime.fromisoformat(photo["taken_at"])
    assert (code, out["ok"], photo["resolution"]) == (0, True, "2304x1296")
    assert before <= taken <= datetime.now().astimezone()
    assert path == cli.root / "side" / f"{taken:%Y-%m-%d}" / f"{taken:%H-%M-%S}.jpg"
    assert path.read_bytes() == Path(photo["latest_path"]).read_bytes()
    size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
                          capture_output=True, text=True).stdout.strip()
    assert size == "2304,1296"
    time.sleep(1.1)
    second = cli.json("photo", "side")[1]["photos"][0]
    assert Path(second["path"]).read_bytes() != path.read_bytes()  # the picture moves, so a new frame differs
    assert len(files(cli.root)) == 3  # two photos and latest.jpg; no temporary files


def test_picture_is_not_held_back_before_it_is_returned(cli):
    """The test video has a keyframe every second, so waiting much longer means returning an old one."""
    assert min(cli.json("photo", "side")[2].seconds for _ in range(3)) < 2.5


def test_two_cameras_at_once_and_one_of_them_off(cli, cameras):
    code, out, _ = cli.json("photo")
    assert code == 0 and [p["camera"] for p in out["photos"]] == ["side", "front"]
    cameras["front"].power_off()
    code, out, _ = cli.json("photo", "all")
    assert code == 1 and [p["ok"] for p in out["photos"]] == [True, False]


def test_camera_off_never_returns_the_old_photo(cli, cameras):
    cli.json("photo", "side")
    saved = files(cli.root)
    cameras["side"].power_off()
    code, out, result = cli.json("photo", "side")
    assert code == 1 and out["photos"][0]["error"]["code"] == "port_closed"
    assert "Third-Party Compatibility" in out["photos"][0]["error"]["hint"]
    assert "path" not in out["photos"][0] and files(cli.root) == saved and result.seconds < 5


def test_wrong_password(cli):
    cli.set_password("side", "not-the-password")
    code, out, result = cli.json("photo", "side")
    assert code == 1 and out["photos"][0]["error"]["code"] == "auth_failed"
    assert "not-the-password" not in result.stdout + result.stderr


def test_camera_that_stops_answering_hits_the_time_limit(cli, cameras):
    cameras["side"].freeze()
    code, out, result = cli.json("photo", "side", "--timeout", "4")
    assert code == 1 and out["photos"][0]["error"]["code"] in ("timeout", "stream_broken")
    assert result.seconds < 5.5 and not files(cli.root)


def test_video_missing(cli, cameras):
    cameras["side"].stop_video()
    code, out, _ = cli.json("photo", "side")
    assert code == 1 and out["photos"][0]["error"]["code"] == "no_stream"


@pytest.mark.parametrize("cut_after", [0, 700, 20_000])
def test_connection_cut_mid_stream(cli, cameras, cut_after):
    """A relay that drops the connection after N bytes from the camera: at login, and inside a frame."""
    relay = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                client, _ = relay.accept()
            except OSError:
                return
            upstream = socket.create_connection(("127.0.0.1", cameras["side"].port))

            def upload():
                try:
                    while data := client.recv(4096):
                        upstream.sendall(data)
                except OSError:
                    pass

            threading.Thread(target=upload, daemon=True).start()
            left = cut_after
            while left > 0 and (data := upstream.recv(min(left, 4096))):
                client.sendall(data)
                left -= len(data)
            for sock in (client, upstream):
                sock.shutdown(socket.SHUT_RDWR)
                sock.close()

    threading.Thread(target=serve, daemon=True).start()
    cli.configure(rtsp_port=relay.getsockname()[1])
    code, out, result = cli.json("photo", "side")
    relay.close()
    assert code == 1 and out["photos"][0]["error"]["code"] in ("stream_broken", "timeout"), out
    assert not files(cli.root) and result.seconds < 16


def test_disk_full(cli, tmp_path):
    """A real 1 MB volume, really full."""
    image, mount = tmp_path / "small.dmg", tmp_path / "small"
    subprocess.run(["hdiutil", "create", "-size", "1m", "-fs", "HFS+", "-layout", "NONE", image], check=True, capture_output=True)
    subprocess.run(["hdiutil", "attach", image, "-mountpoint", mount, "-nobrowse"], check=True, capture_output=True)
    try:
        cli.root = mount / "Camera"
        cli.configure()
        with pytest.raises(OSError), open(mount / "filler", "wb", buffering=0) as filler:
            while True:
                filler.write(b"x" * 4096)
        code, out, _ = cli.json("photo", "side")
        assert code == 1 and out["photos"][0]["error"]["code"] == "disk_full"
        assert files(cli.root) == []
    finally:
        subprocess.run(["hdiutil", "detach", "-force", mount], check=True, capture_output=True)


def test_password_is_not_visible_in_the_process_list_and_no_audio_is_requested(cli, cameras):
    cameras["side"].freeze()  # keeps ffmpeg running long enough to look at it
    seen: list[str] = []
    runner = threading.Thread(target=lambda: cli.run("photo", "side", "--timeout", "4"))
    runner.start()
    while runner.is_alive():
        seen.append(subprocess.run(["ps", "-axww", "-o", "args"], capture_output=True, text=True).stdout)
        time.sleep(0.2)
    assert any("ffconcat" in s or "-f concat" in s for s in seen), "ffmpeg was never observed"
    leaks = {line for s in seen for line in s.splitlines() if PASSWORD[:12] in line}
    assert not leaks
    cameras["side"].unfreeze()
    cli.json("photo", "side")
    reads = [line for line in cameras["side"].log_text().splitlines() if "is reading" in line]
    assert reads and "1 track" in reads[-1] and "H264" in reads[-1], reads[-1:]


def test_hook_runs_after_each_photo_and_cannot_break_it(cli, tmp_path):
    hook = cli.config.with_name("hooks.py")
    hook.write_text(f"def on_new_photo(photo):\n    open({str(tmp_path / 'seen')!r}, 'a').write(photo['path'] + '\\n')\n")
    path = cli.json("photo", "side")[1]["photos"][0]["path"]
    assert (tmp_path / "seen").read_text() == path + "\n"
    hook.write_text("def on_new_photo(photo):\n    raise RuntimeError('boom')\n")
    code, out, _ = cli.json("photo", "side")
    assert code == 0 and "boom" in out["photos"][0]["warning"]


def test_usage_and_configuration_errors(cli):
    assert cli.json("photo", "kitchen")[1]["error"]["code"] == "unknown_camera"
    code, out, _ = cli.json("fly")
    assert code == 2 and out["error"]["code"] == "usage"
    assert cli.json("setup", "side")[1]["error"]["code"] == "needs_terminal"
    cli.config.write_text("[cameras.side]\nhost = 'x'\nusername = 'y'\npassword = 'hunter22'\n")
    code, out, result = cli.json("status")
    assert out["error"]["code"] == "bad_config" and "hunter22" not in result.stdout
