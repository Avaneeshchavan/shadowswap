"""Run with the fresh environment's python -I outside the checkout."""

import subprocess
import sys
from pathlib import Path

from shadowswap import dashboard


def check_install():
    assert dashboard.WEB.resolve().is_relative_to(Path(sys.prefix).resolve())
    for asset in ("index.html", "dashboard.js", "style.css", "mark.svg"):
        assert (dashboard.WEB / asset).is_file(), asset

    cli = Path(sys.executable).with_name("shadowswap")
    help_text = subprocess.check_output([cli, "--help"], text=True)
    assert "usage: shadowswap " in help_text
    for command in ("run", "status", "resume", "abort"):
        subprocess.run([cli, command, "--help"], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    check_install()
