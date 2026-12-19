#!/usr/bin/env python3
"""
This script is needed so that PyInstaller can refer to a script that does not
use relative imports.
https://github.com/pyinstaller/pyinstaller/issues/2560

Run from source, it offers to put scripts/oudedetai-from-source in place of the
installed launcher while it runs, so the desktop integrations can find it.
"""
import atexit
import json
import os
import re
import signal
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]))
import ou_dedetai.main  # noqa: E402
from ou_dedetai import constants  # noqa: E402


def _ask(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _install_dir() -> Path:
    try:
        with open(os.getenv("CONFIG_FILE") or constants.DEFAULT_CONFIG_PATH) as f:
            install_dir = json.load(f).get("install_dir")
    except (OSError, ValueError):
        install_dir = None
    return Path(install_dir or f"{constants.DATA_HOME}/{constants.BINARY_NAME}").expanduser()


def link_launcher() -> None:
    if getattr(sys, "frozen", False) or os.environ.get("OUDEDETAI_PYTHON") or not sys.stdin.isatty():
        return
    os.environ["OUDEDETAI_PYTHON"] = sys.executable
    wrapper = Path(__file__).resolve().with_name("oudedetai-from-source")
    launcher = _install_dir() / constants.BINARY_NAME
    moved = launcher.with_name(f"{constants.BINARY_NAME}.moved-by-run_app")

    if launcher.is_symlink() and launcher.resolve() == wrapper:
        launcher.unlink()
    if moved.exists() and not launcher.exists():
        moved.rename(launcher)

    if launcher.exists():
        if not _ask(f"Move the installed {launcher} aside while this runs, "
                    "so the desktop integrations use this checkout?"):
            return
        launcher.rename(moved)
    elif not launcher.parent.is_dir() or not _ask(
            f"Link {launcher} to this checkout while it runs, "
            "so the desktop integrations can find it?"):
        return
    launcher.symlink_to(wrapper)

    def unlink() -> None:
        if launcher.is_symlink() and launcher.resolve() == wrapper:
            launcher.unlink()
            if moved.exists():
                moved.rename(launcher)
    atexit.register(unlink)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))


if __name__ == '__main__':
    sys.argv[0] = re.sub(r'(-script\.pyw|\.exe)?$', '', sys.argv[0])
    link_launcher()
    sys.exit(ou_dedetai.main.main())
