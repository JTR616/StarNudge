#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge: software updates from the phone page, with a way back.

A StarNudge has no screen or keys, and most of the people who own one will
never open a terminal. So the Setup tab can do what ``git pull`` and a restart
do over SSH: look for a newer version of the ``starnudge`` branch, install it,
and restart the software.

An update that leaves the device unreachable cannot be put right by the person
holding it, so the rule here is that an update either ends with the phone page
answering, or is undone:

* **Nothing is touched unless it can be taken back.** The device must be on the
  ``starnudge`` branch of the StarNudge repository, with no files changed by
  hand and no commits of its own. The update is a fast-forward to exactly the
  commit that was looked up, never a merge.

* **A new version with an obvious fault is never started.** Before the
  restart, every Python and JSON file the update changed is checked to be
  well-formed. If one is not, the old version is put back and nothing
  restarts.

* **A new version that does not come up is undone.** The update is remembered
  in ``MARKER_FILE`` as "pending". Each time the software starts it counts the
  start, and a background thread then waits for the phone page to answer on
  the device itself. When it does, the update is marked "ok". If it has not
  answered ``CONFIRM_SECONDS`` after a start, or the software has started
  ``MAX_STARTS`` times without the page ever answering, the old version is
  put back and the software restarts into it. That update is then not offered
  again; a newer one is.

What this cannot take back: the one-time system steps
(``pifinder_post_update.sh``: Python packages, migrations). They are run only
when the update changed them, and they are written to be run once and left.
Their output goes to ``LOG_FILE``. That script reports success even when a
step inside it failed, so a failed package install is seen only when the new
version then does not come up.

The way back depends on the new version still being able to start this module
and reach ``at_startup``. The check before the restart covers a file that does
not parse; it does not cover every way a program can fail to start.
"""

import json
import logging
import os
import subprocess
import threading
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

from PiFinder import starnudge
from PiFinder import starnudge_wifi
from PiFinder import utils

logger = logging.getLogger("StarNudge.Update")

REMOTE = "origin"
BRANCH = starnudge.UPDATE_BRANCH
# The repository a device must be following for the button to work, compared
# without regard to case, "https://", a trailing "/" or ".git"
REPO_KEY = f"github.com/{starnudge.UPDATE_REPO}".lower()

MARKER_FILE = str(utils.data_dir / "starnudge_update.json")
LOG_FILE = str(utils.data_dir / "starnudge_update.log")

# How long the phone page gets to answer after a start, and how many starts
# an update gets. The software restarts itself at most twice in ten minutes
# for a stopped camera or solver (see starnudge.restart_allowed); those starts
# must not be mistaken for a bad update, so the third unanswered start is the
# one that undoes it.
CONFIRM_SECONDS = 240.0
CONFIRM_POLL_SECONDS = 5.0
MAX_STARTS = 2

FETCH_TIMEOUT = 90.0
GIT_TIMEOUT = 60.0
STEPS_TIMEOUT = 1500.0
WEB_PORTS = (80, 8080)

# Changed paths that mean the one-time system steps have to run
_STEP_PATHS = ("python/requirements.txt", "pifinder_post_update.sh", ".gitmodules")
_STEP_FOLDERS = ("migration_source/",)


class UpdateError(ValueError):
    """Something the person holding the phone should be told, in words for
    them. (A ValueError, so the page's routes pass the words on.)"""


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #


def _git(repo: str, *args: str, timeout: float = GIT_TIMEOUT) -> Tuple[int, str]:
    """Run git in ``repo``. Returns (exit code, output); never raises. A
    command that cannot be run or runs out of time returns 255."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        done = subprocess.run(
            ["git", "-C", repo, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env=env,
        )
        return done.returncode, done.stdout.decode(errors="replace").strip()
    except subprocess.TimeoutExpired:
        return 255, "timed out"
    except OSError as error:
        return 255, str(error)


def _repo(repo: Optional[str]) -> str:
    return str(repo or utils.pifinder_dir)


def _rev(repo: str, name: str) -> str:
    code, out = _git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    return out if code == 0 else ""


def _describe(repo: str, commit: str) -> Dict[str, str]:
    code, out = _git(repo, "show", "-s", "--date=short", "--format=%H%n%cd", commit)
    lines = out.splitlines() if code == 0 else []
    full = lines[0] if lines else ""
    return {"commit": full[:8], "date": lines[1] if len(lines) > 1 else ""}


def _base_version(repo: str) -> str:
    try:
        with open(os.path.join(repo, "version.txt")) as source:
            return source.read().strip()
    except OSError:
        return ""


def installed(repo: Optional[str] = None) -> Dict[str, str]:
    """The version this device is running from: the commit, its date, the
    branch, and the PiFinder release it is built on."""
    repo = _repo(repo)
    report = _describe(repo, "HEAD")
    code, branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    report["branch"] = branch if code == 0 else ""
    report["base"] = _base_version(repo)
    return report


def _remote_key(repo: str) -> str:
    code, url = _git(repo, "config", "--get", f"remote.{REMOTE}.url")
    if code != 0:
        return ""
    url = url.strip().lower()
    for prefix in ("https://", "http://", "git@", "ssh://git@"):
        if url.startswith(prefix):
            url = url[len(prefix) :]
    url = url.replace("github.com:", "github.com/").rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _changed_by_hand(repo: str) -> bool:
    code, out = _git(
        repo, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all"
    )
    return code != 0 or bool(out)


# --------------------------------------------------------------------------- #
# The marker
# --------------------------------------------------------------------------- #

# One spelling of the file helpers for the whole of StarNudge
_read_json = starnudge_wifi._read_json
_write_json = starnudge_wifi._write_json


def marker(path: Optional[str] = None) -> Dict[str, Any]:
    return _read_json(path or MARKER_FILE)


def _log_line(text: str, log_file: Optional[str] = None) -> None:
    """Also kept in the update's own log, which survives a restart and is
    what to read when an update went wrong."""
    logger.info(text)
    try:
        with open(log_file or LOG_FILE, "a") as out:
            out.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Looking for an update
# --------------------------------------------------------------------------- #


def _no_internet_message() -> str:
    if starnudge_wifi.saved_mode() == "AP":
        return (
            "StarNudge is on its own Wi-Fi network, which has no internet. "
            "Switch it to Client on a Wi-Fi network that has internet (Wi-Fi, "
            "above), then check again."
        )
    return (
        "Could not reach GitHub. Check that this Wi-Fi network has internet, "
        "then check again."
    )


def check(
    repo: Optional[str] = None, marker_file: Optional[str] = None
) -> Dict[str, Any]:
    """Ask the StarNudge repository whether there is a newer version. Returns
    what is installed, what is published, and ``available`` true when the
    button may install it; ``blocked`` says why not when there is a newer
    version this device cannot move to by itself. Raises UpdateError when the
    question could not be asked at all."""
    repo = _repo(repo)
    here = installed(repo)
    if here["branch"] != BRANCH:
        raise UpdateError(
            f"This device is running a test version (\"{here['branch'] or 'unknown'}\"), "
            "which is updated over SSH, not from this page."
        )
    if _remote_key(repo) != REPO_KEY:
        raise UpdateError(
            "This device does not get its software from the StarNudge "
            "repository, so it cannot be updated from this page."
        )

    code, out = _git(
        repo,
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        REMOTE,
        f"+refs/heads/{BRANCH}:refs/remotes/{REMOTE}/{BRANCH}",
        timeout=FETCH_TIMEOUT,
    )
    if code != 0:
        logger.info("Update check: fetch failed: %s", out)
        raise UpdateError(_no_internet_message())

    head = _rev(repo, "HEAD")
    target = _rev(repo, f"refs/remotes/{REMOTE}/{BRANCH}")
    if not head or not target:
        raise UpdateError("Could not read the software version on this device.")

    report: Dict[str, Any] = {
        "installed": here,
        "latest": _describe(repo, target),
        "target": target,
        "behind": 0,
        "changes": [],
        "available": False,
        "blocked": "",
    }
    if head == target:
        return report

    code, behind = _git(repo, "rev-list", "--count", f"{head}..{target}")
    code2, ahead = _git(repo, "rev-list", "--count", f"{target}..{head}")
    if code != 0 or code2 != 0:
        raise UpdateError("Could not compare this device's software with the latest.")
    report["behind"] = int(behind or 0)
    if report["behind"] == 0:
        # Newer than what is published: nothing to do
        return report

    code, subjects = _git(repo, "log", "--format=%s", "-n", "6", f"{head}..{target}")
    if code == 0:
        report["changes"] = [
            line[len("StarNudge: ") :] if line.startswith("StarNudge: ") else line
            for line in subjects.splitlines()
            if line.strip()
        ]

    last = marker(marker_file)
    if int(ahead or 0) > 0:
        report["blocked"] = (
            "The published software was rebuilt, and this device cannot move "
            "to it by itself. It has to be updated over SSH."
        )
    elif _changed_by_hand(repo):
        report["blocked"] = (
            "Software files on this device have been changed by hand, so it "
            "cannot update itself. It has to be updated over SSH."
        )
    elif last.get("state") == "rolled-back" and last.get("to") == target:
        report["blocked"] = (
            "This update did not start on this device last time and was "
            "undone, so it is not offered again. A newer one will be."
        )
    else:
        report["available"] = True
    return report


# --------------------------------------------------------------------------- #
# Installing it
# --------------------------------------------------------------------------- #


def _changes(repo: str, old: str, new: str) -> Tuple[List[str], bool]:
    """The paths that differ between two commits, and whether the one-time
    system steps have to run for them."""
    code, out = _git(repo, "diff", "--raw", "--no-abbrev", "--no-renames", old, new)
    if code != 0:
        raise UpdateError("Could not read what the update changes.")
    paths: List[str] = []
    steps = False
    for line in out.splitlines():
        if not line.startswith(":") or "\t" not in line:
            continue
        head, path = line.split("\t", 1)
        fields = head.split()
        paths.append(path)
        # Mode 160000 is a submodule: fetching it is one of the steps
        if "160000" in fields[:2]:
            steps = True
        if path in _STEP_PATHS or path.startswith(_STEP_FOLDERS):
            steps = True
    return paths, steps


def well_formed(repo: str, paths: List[str]) -> str:
    """Check that every changed Python and JSON file that is still there can
    be read by Python. Returns "" when all can, or the first fault found.

    ``logconf*.json`` is left out: PiFinder's logging files carry comments
    and are read by its own loader."""
    for path in paths:
        full = os.path.join(repo, path)
        if not os.path.isfile(full):
            continue
        try:
            if path.endswith(".py"):
                with open(full, "rb") as source:
                    compile(source.read(), path, "exec")
            elif path.endswith(".json") and not os.path.basename(path).startswith(
                "logconf"
            ):
                with open(full, "rb") as source:
                    json.loads(source.read().decode("utf-8"))
        except (SyntaxError, ValueError, OSError) as error:
            return f"{path}: {error}"
    return ""


def run_steps(repo: str, log_file: str, timeout: float = STEPS_TIMEOUT) -> bool:
    """Run the one-time system steps the way ``pifinder_update.sh`` does."""
    script = os.path.join(repo, "pifinder_post_update.sh")
    try:
        with open(log_file, "ab") as out:
            done = subprocess.run(
                ["bash", "-c", 'source "$1"', "post-update", script],
                cwd=repo,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        return done.returncode == 0
    except (subprocess.TimeoutExpired, OSError) as error:
        _log_line(f"The system steps did not finish: {error}", log_file)
        return False


def _put_back(repo: str, old: str, log_file: Optional[str] = None) -> bool:
    """Return the software files to ``old``. The files were unchanged before
    the update, so nothing of the user's is lost by this."""
    code, out = _git(repo, "reset", "--hard", old)
    if code != 0:
        _log_line(f"Could not put the old version back: {out}", log_file)
        return False
    # Best effort: a submodule the update moved goes back with it
    _git(repo, "submodule", "update", "--init", "--recursive", timeout=FETCH_TIMEOUT)
    return True


class Updater:
    """One update at a time, with its progress kept for the page to show."""

    def __init__(
        self,
        repo: Optional[str] = None,
        marker_file: Optional[str] = None,
        log_file: Optional[str] = None,
        steps: Callable[[str, str], bool] = run_steps,
    ):
        self.repo = _repo(repo)
        self.marker_file = marker_file or MARKER_FILE
        self.log_file = log_file or LOG_FILE
        self.steps = steps
        self._lock = threading.Lock()
        self._progress: Dict[str, Any] = {"running": False, "step": "", "error": ""}

    def progress(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._progress)

    def _set(self, **changes: Any) -> None:
        with self._lock:
            self._progress.update(changes)

    def begin(self, restart: Callable[[], Any]) -> bool:
        """Start an update in the background. False when one is running."""
        with self._lock:
            if self._progress["running"]:
                return False
            self._progress = {"running": True, "step": "checking", "error": ""}
        threading.Thread(
            target=self._run_quietly, args=(restart,), name="sn-update", daemon=True
        ).start()
        return True

    def _run_quietly(self, restart: Callable[[], Any]) -> None:
        try:
            self.run(restart)
        except UpdateError as error:
            self._set(running=False, step="", error=str(error))
        except Exception:  # noqa: BLE001 - the page must be told, whatever it was
            logger.exception("Update failed")
            self._set(
                running=False,
                step="",
                error="The update failed. Nothing was changed.",
            )

    def run(self, restart: Callable[[], Any]) -> str:
        """Install the latest version and ask for a restart. Returns the
        commit installed. Raises UpdateError, with the old version in place,
        when it could not."""
        found = check(self.repo, self.marker_file)
        if not found["available"]:
            raise UpdateError(found["blocked"] or "StarNudge is already up to date.")
        old = _rev(self.repo, "HEAD")
        new = found["target"]
        self._set(step="downloading")
        _log_line(f"Update from {old[:8]} to {new[:8]} started", self.log_file)
        paths, steps = _changes(self.repo, old, new)

        if not _write_json(
            self.marker_file, {"state": "applying", "from": old, "to": new}
        ):
            raise UpdateError(
                "Could not write to the memory card, so the update was not started."
            )

        code, out = _git(self.repo, "merge", "--ff-only", new)
        if code != 0 or _rev(self.repo, "HEAD") != new:
            _log_line(f"Could not move to the new version: {out}", self.log_file)
            _put_back(self.repo, old, self.log_file)
            self._failed(old, new, "The new version could not be installed.")

        fault = well_formed(self.repo, paths)
        if fault:
            _log_line(f"The new version has a fault: {fault}", self.log_file)
            _put_back(self.repo, old, self.log_file)
            self._failed(
                old, new, "The new version has a fault, so it was not installed."
            )

        if steps:
            self._set(step="installing")
            _log_line("Running the one-time system steps", self.log_file)
            if not self.steps(self.repo, self.log_file):
                _put_back(self.repo, old, self.log_file)
                self._failed(
                    old, new, "The update's system steps failed, so it was undone."
                )

        if not _write_json(
            self.marker_file, {"state": "pending", "from": old, "to": new, "starts": 0}
        ):
            _put_back(self.repo, old, self.log_file)
            self._failed(old, new, "Could not write to the memory card.")

        _log_line(f"Installed {new[:8]}; restarting the software", self.log_file)
        self._set(step="restarting")
        restart()
        return new

    def _failed(self, old: str, new: str, message: str) -> None:
        _write_json(
            self.marker_file,
            {"state": "failed", "from": old, "to": new, "reason": message},
        )
        raise UpdateError(message + " StarNudge is still on the version it had.")


# --------------------------------------------------------------------------- #
# After the restart: did it come up?
# --------------------------------------------------------------------------- #


def web_answers(ports: Tuple[int, ...] = WEB_PORTS, timeout: float = 4.0) -> bool:
    """True when the phone page's own data answers on this device."""
    for port in ports:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/sn/state", timeout=timeout
            ) as reply:
                if reply.status == 200 and isinstance(json.loads(reply.read()), dict):
                    return True
        except Exception:  # noqa: BLE001 - not answering, for whatever reason
            continue
    return False


class Confirmer:
    """Decides, each time the software starts, whether a pending update has
    come up or has to be undone."""

    def __init__(
        self,
        repo: Optional[str] = None,
        marker_file: Optional[str] = None,
        log_file: Optional[str] = None,
        answers: Callable[[], bool] = web_answers,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.repo = _repo(repo)
        self.marker_file = marker_file or MARKER_FILE
        self.log_file = log_file or LOG_FILE
        self.answers = answers
        self.clock = clock
        self.sleep = sleep

    def undo(self, reason: str) -> bool:
        """Put the old version back and remember why."""
        state = marker(self.marker_file)
        old, new = str(state.get("from") or ""), str(state.get("to") or "")
        _log_line(f"Undoing the update to {new[:8]}: {reason}", self.log_file)
        done = bool(old) and _put_back(self.repo, old, self.log_file)
        _write_json(
            self.marker_file,
            {
                "state": "rolled-back" if done else "stuck",
                "from": old,
                "to": new,
                "reason": reason,
            },
        )
        return done

    def at_startup(self) -> str:
        """Called once, early, each time the software starts.

        * "none": no update is waiting to be confirmed.
        * "watch": a pending update has started; ``watch`` decides it.
        * "undone": it had already used its starts; the old version is back
          on the card and the caller must exit so it is the one that runs.
        * "stuck": it had to be undone and could not be."""
        state = marker(self.marker_file)
        kind = state.get("state")
        if kind not in ("pending", "applying"):
            return "none"
        head = _rev(self.repo, "HEAD")
        if not head or head != state.get("to"):
            # Interrupted before the new version was in place, or the
            # software was changed some other way since: nothing to confirm
            _write_json(
                self.marker_file,
                {
                    "state": "failed",
                    "from": state.get("from"),
                    "to": state.get("to"),
                    "reason": "The update was interrupted before it was installed.",
                },
            )
            return "none"

        starts = int(state.get("starts") or 0) + 1
        if starts > MAX_STARTS:
            done = self.undo(
                f"the phone page did not answer in {MAX_STARTS} starts of the new version"
            )
            return "undone" if done else "stuck"
        state["state"] = "pending"
        state["starts"] = starts
        _write_json(self.marker_file, state)
        _log_line(
            f"Start {starts} of {MAX_STARTS} on the new version {head[:8]}",
            self.log_file,
        )
        return "watch"

    def watch(self) -> str:
        """Wait for the phone page to answer. Returns "ok", or "undone" /
        "stuck" when it did not in time."""
        deadline = self.clock() + CONFIRM_SECONDS
        while self.clock() < deadline:
            if self.answers():
                state = marker(self.marker_file)
                _write_json(
                    self.marker_file,
                    {
                        "state": "ok",
                        "from": state.get("from"),
                        "to": state.get("to"),
                        "when": int(time.time()),
                    },
                )
                _log_line("The new version is up: update complete", self.log_file)
                return "ok"
            self.sleep(CONFIRM_POLL_SECONDS)
        done = self.undo(
            f"the phone page did not answer within {int(CONFIRM_SECONDS)} seconds"
        )
        return "undone" if done else "stuck"


def _watch_then_exit(confirmer: Confirmer) -> None:
    try:
        if confirmer.watch() != "undone":
            return
    except Exception:  # noqa: BLE001
        logger.exception("Update confirmation stopped")
        return
    # The old version is back on the card; this process is still the new one.
    # Leave so systemd starts the old one. Where nothing would start it again
    # (run by hand), stay up: the next start runs the old version anyway.
    if starnudge.systemd_will_restart():
        time.sleep(1)
        os._exit(1)
    logger.error("The update was undone. Restart StarNudge to run the old version.")


def start(confirmer: Optional[Confirmer] = None) -> str:
    """Called once when the program starts, before anything else is set up.
    Never raises. Returns what ``at_startup`` found; on "undone" the caller
    must exit with a failure so the old version is started."""
    try:
        if not os.path.exists((confirmer.marker_file if confirmer else MARKER_FILE)):
            return "none"
        confirmer = confirmer or Confirmer()
        found = confirmer.at_startup()
        if found == "watch":
            threading.Thread(
                target=_watch_then_exit,
                args=(confirmer,),
                name="sn-update-confirm",
                daemon=True,
            ).start()
        return found
    except Exception:  # noqa: BLE001 - this must never stop a start
        logger.exception("Update confirmation could not start")
        return "error"


# --------------------------------------------------------------------------- #
# For the phone page
# --------------------------------------------------------------------------- #

_updater: Optional[Updater] = None
_updater_lock = threading.Lock()


def updater() -> Updater:
    global _updater
    with _updater_lock:
        if _updater is None:
            _updater = Updater()
        return _updater


def _last(state: Dict[str, Any]) -> Dict[str, str]:
    """What the page should say about the most recent update."""
    kind = str(state.get("state") or "")
    to = str(state.get("to") or "")[:8]
    if kind == "rolled-back":
        text = (
            f"The last update ({to}) did not start properly on this device "
            "and was undone. StarNudge is on the version it had before."
        )
    elif kind == "stuck":
        text = (
            f"The last update ({to}) did not start properly and could not be "
            "undone. Restart the whole device; if this message stays, it has "
            "to be put right over SSH."
        )
    elif kind in ("pending", "applying"):
        text = "Finishing the update. This takes a minute or two."
    else:
        text = ""
    return {"state": kind, "to": to, "text": text}


def status(repo: Optional[str] = None, marker_file: Optional[str] = None) -> Dict:
    """What is installed and how the last update went. Does not use the
    network."""
    return {
        "installed": installed(repo),
        "progress": updater().progress(),
        "last": _last(marker(marker_file)),
    }
