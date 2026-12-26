"""`camera setup` with a person at a terminal, played by a pseudo-terminal."""

import os
import pty
import subprocess
import sys
from pathlib import Path

from conftest import PASSWORD, USERNAME


def talk(cli, name, answers):
    """Answer each question when it appears. Returns (exit code, everything shown on screen)."""
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [Path(sys.executable).with_name("camera"), "setup", name], env=cli.env, stdin=slave, stdout=slave, stderr=slave,
        start_new_session=True, preexec_fn=lambda: __import__("fcntl").ioctl(0, __import__("termios").TIOCSCTTY, 0))
    os.close(slave)
    screen = ""

    def read():
        try:
            return os.read(master, 4096).decode()
        except OSError:  # the program closed the terminal
            return ""

    for question, answer in answers:
        seen = len(screen)
        while question not in screen[seen:]:
            data = read()
            assert data, screen
            screen += data
        os.write(master, (answer + "\n").encode())
    while data := read():
        screen += data
    os.close(master)
    return process.wait(10), screen


def test_setup_stores_the_password_in_the_keychain_only(cli, cameras):
    before = cli.config.read_text()
    code, screen = talk(cli, "third", [
        ("IP address", "127.0.0.1"), ("username", USERNAME), ("password (not shown)", PASSWORD), ("TP-Link account password (optional", "")])
    assert code == 0 and "Keychain" in screen and PASSWORD not in screen
    text = cli.config.read_text()
    assert "[cameras.third]" in text and "[cameras.side]" in text and PASSWORD not in text and text.startswith(before[:20])
    stored = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", "third", "-s", "printer-camera-watch", "-w", cli.keychain],
                            capture_output=True, text=True).stdout.strip()
    assert stored == PASSWORD

    # The new entry is all it takes: point it at the simulated port and take a photo.
    cli.config.write_text(text.replace("[cameras.third]", f"[cameras.third]\nrtsp_port = {cameras['front'].port}"))
    assert cli.json("photo", "third")[0] == 0


def test_setup_without_a_password_changes_nothing(cli):
    before = cli.config.read_text()
    code, _ = talk(cli, "third", [("IP address", "127.0.0.1"), ("username", USERNAME), ("password (not shown)", "")])
    assert code == 1 and cli.config.read_text() == before
