"""
Auto-update from GitHub.

The app folder on the Pi is a git clone of the GitHub repo. Every minute the app
asks GitHub (in a background thread) whether there is newer code. If there is,
the app waits until it is idle, then exits with UPDATE_EXIT_CODE. start.sh sees
that code, pulls the new code (git reset to origin/main) and starts the app again.

data/ is in .gitignore, so the schedule, history and calibration are never touched.
"""

import os
import subprocess
import threading

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BRANCH = "main"
UPDATE_EXIT_CODE = 3      # start.sh: "pull the new code and start again"
CHECK_EVERY_SECONDS = 60


def _git(*args, timeout=30):
    r = subprocess.run(["git", *args], cwd=BASE_DIR, capture_output=True,
                       text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or f"git {args[0]} failed")
    return r.stdout.strip()


def enabled():
    return os.path.isdir(os.path.join(BASE_DIR, ".git"))


def version():
    """Short text for the Settings screen, e.g. 'a1b2c3d, 3 Dec 22:41'."""
    if not enabled():
        return "not linked to GitHub"
    try:
        return _git("log", "-1", "--format=%h, %cd", "--date=format:%d %b %H:%M", timeout=5)
    except Exception:            # noqa: BLE001
        return "unknown"


def update_waiting():
    """Asks GitHub for the latest code. True if it differs from what's running.
    Raises on network/git problems."""
    _git("fetch", "--quiet", "origin", BRANCH, timeout=45)
    return _git("rev-parse", "HEAD") != _git("rev-parse", f"origin/{BRANCH}")


class Checker:
    """Checks in the background. The Tk thread reads .available / .error / .checking."""

    def __init__(self):
        self.available = False
        self.error = None
        self.checking = False
        self._lock = threading.Lock()

    def check_now(self):
        with self._lock:
            if self.checking or not enabled():
                return False
            self.checking = True
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def _run(self):
        try:
            self.available = update_waiting()
            self.error = None
        except Exception as e:   # noqa: BLE001  (no Wi-Fi, GitHub down, ...)
            self.error = str(e).splitlines()[-1] if str(e) else e.__class__.__name__
        finally:
            self.checking = False
