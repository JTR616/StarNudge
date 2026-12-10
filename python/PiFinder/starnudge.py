#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge build profile.

StarNudge is a screenless, keypad-less, GPS-less plate-solving finder built
on PiFinder's software (https://github.com/brickbots/PiFinder, GPL-3.0).
This module holds the few helpers that make PiFinder behave as a StarNudge;
everything is driven by options in ``default_config.json`` so a stock
PiFinder config keeps stock behaviour.
"""

import json
import os
import subprocess
import tempfile
import time
from typing import Any, FrozenSet, List, Optional

PRODUCT_NAME = "StarNudge"

# Where a StarNudge gets its software from (the fork of PiFinder).
UPDATE_REPO = "JTR616/StarNudge"
UPDATE_BRANCH = "starnudge"
UPDATE_RAW_URL = f"https://raw.githubusercontent.com/{UPDATE_REPO}/{UPDATE_BRANCH}"


def excluded_catalogs(cfg: Any = None) -> FrozenSet[str]:
    """Catalog codes that are never loaded into memory.

    The WDS double-star catalog alone is ~131k of PiFinder's ~152k catalog
    entries and most of the main process's memory; leaving it out is what
    lets StarNudge run on a 1 GB Raspberry Pi.
    """
    if cfg is None:
        from PiFinder import config

        cfg = config.Config()
    codes = cfg.get_option("excluded_catalogs", []) or []
    return frozenset(str(code) for code in codes)


# --------------------------------------------------------------------------- #
# Restarting after a crash
# --------------------------------------------------------------------------- #
# The main process watches the processes the device cannot work without. If
# one stops, the whole program exits and the service manager starts it again,
# which takes about a minute. That cures a one-off crash. It does not cure a
# fault that is still there (a camera ribbon that has come loose), and
# restarting for ever would leave a page that keeps dropping out instead of
# one that says what is wrong. So the restarts are counted, in memory-backed
# storage that survives the restart but not a reboot, and after two in ten
# minutes the program stays up and reports the fault instead.
#
# Exiting only helps if something starts the program again. That is systemd,
# through the restart drop-in that migration starnudge_3 installs. Where that
# is not in place (the migration did not run, or the program was started by
# hand) the program stays up, because a page that reports a stopped camera is
# better than no page at all.
WATCHDOG_FILE = "/dev/shm/starnudge_watchdog.json"
WATCHDOG_WINDOW_SECONDS = 600.0
WATCHDOG_MAX_RESTARTS = 2
SERVICE_UNIT = "pifinder"


def systemd_will_restart(
    unit: str = SERVICE_UNIT, environ: Any = None, run: Any = None
) -> bool:
    """True only when this program was started by systemd and ``unit`` is set
    to be started again after it exits with an error. Never raises: any doubt
    (no systemd, no answer in ten seconds, another policy) is False."""
    environ = os.environ if environ is None else environ
    run = subprocess.run if run is None else run
    # systemd sets INVOCATION_ID for everything it starts
    if not environ.get("INVOCATION_ID"):
        return False
    try:
        answer = run(
            ["systemctl", "show", unit, "--property=Restart", "--value"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return str(answer.stdout).strip() in ("on-failure", "always")
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _recent_restarts(path: str, now: float) -> List[List[Any]]:
    try:
        with open(path) as source:
            stored = json.load(source)
        entries = stored.get("restarts", []) if isinstance(stored, dict) else []
        return [
            [float(entry[0]), str(entry[1])]
            for entry in entries
            if isinstance(entry, list)
            and len(entry) == 2
            and 0 <= now - float(entry[0]) <= WATCHDOG_WINDOW_SECONDS
        ]
    except (OSError, ValueError, TypeError):
        return []


def restart_allowed(
    name: str, now: Optional[float] = None, path: Optional[str] = None
) -> bool:
    """The process called ``name`` has stopped: should the program exit to be
    started again?

    True, and the restart is recorded, unless the program has already been
    restarted ``WATCHDOG_MAX_RESTARTS`` times in the last ten minutes. Never
    raises: if the record cannot be kept the answer is still True, because a
    device that might restart once too often is better than one that sits
    there broken.
    """
    now = time.time() if now is None else now
    path = path or WATCHDOG_FILE
    recent = _recent_restarts(path, now)
    if len(recent) >= WATCHDOG_MAX_RESTARTS:
        return False
    recent.append([now, name])
    try:
        folder = os.path.dirname(path) or "."
        handle, tmp = tempfile.mkstemp(dir=folder, prefix=os.path.basename(path) + ".")
        with os.fdopen(handle, "w") as out:
            json.dump({"restarts": recent}, out)
        os.replace(tmp, path)
    except OSError:
        pass
    return True


def restart_decision(
    name: str,
    now: Optional[float] = None,
    path: Optional[str] = None,
    will_restart: Any = None,
) -> str:
    """What to do about the essential process ``name`` having stopped.

    "restart": exit, and systemd starts everything again. Otherwise the
    reason to stay up and leave the phone page to report the fault:
    "unsupervised" (nothing would start the program again) or "limit"
    (restarted twice in the last ten minutes already). A restart is only
    counted when it is going to happen.
    """
    check = systemd_will_restart if will_restart is None else will_restart
    if not check():
        return "unsupervised"
    if not restart_allowed(name, now=now, path=path):
        return "limit"
    return "restart"
