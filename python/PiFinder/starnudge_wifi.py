#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge: Wi-Fi mode, and the way back to the device's own network.

A PiFinder has two Wi-Fi modes. In "AP" it makes its own network (the access
point, ``StarNudgeAP``). In "Client" it joins a network it has been given the
password for. The mode is saved in ``wifi_status.txt`` by the two switch
scripts (``switch-ap.sh``, ``switch-cli.sh``) and takes effect at the next
boot. Nothing here changes that, nothing here reconfigures the network while
it is running, and the saved mode is always the one the device is running in
(the one exception is the second before a shutdown, below).

What this adds for a device with no screen or keys:

* **The way back.** A StarNudge that starts in Client mode where there is no
  network it knows cannot be reached, and so cannot be told to switch. So when
  it starts in Client mode and has no network address by
  ``NETWORK_WAIT_SECONDS`` after power-on, it switches to the access point and
  reboots, using the same script and the same reboot PiFinder's Network page
  uses. It comes up as ``StarNudgeAP`` and remembers that this was a fallback.

* **It looks again after a clean shutdown.** While it remembers a fallback,
  shutting down from the phone page saves Client mode first, so the next
  power-on looks for a known network again. If the plug is pulled instead it
  simply stays an access point, which is the safe side to err on. The user
  can also end the fallback either way from the Setup tab.

* **It cannot loop.** The fallback is tried at most ``MAX_ATTEMPTS`` times in
  a row; if the device still comes back in Client mode after that, it is left
  alone until it has been seen on a network again. And it is decided once per
  boot: a restart of the software, or a network that drops out later, never
  triggers it.

* **The switch itself**, for the phone page's Setup tab (``status``,
  ``switch``).

It is switched on by ``"wifi_fallback": true`` in ``default_config.json``, so
a stock PiFinder config keeps stock behaviour.
"""

import json
import logging
import os
import socket
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Optional

from PiFinder import utils

logger = logging.getLogger("StarNudge.WiFi")

MODES = ("AP", "Client")

# How long after power-on a network gets to appear before the fallback, and
# the least time to keep looking once the program has started (for a program
# that starts late in the boot).
NETWORK_WAIT_SECONDS = 90.0
MIN_WAIT_SECONDS = 20.0
POLL_SECONDS = 3.0
MAX_ATTEMPTS = 2

# Whether the network has been looked for this boot, and how that went.
# Memory-backed, so a reboot clears it and a restart of the software does not.
LIVE_FILE = "/dev/shm/starnudge_wifi.json"
# The fallback's memory. On the card, because it has to survive the reboot:
#   {"state": "pending", "attempts": n}   a fallback reboot is under way
#   {"state": "fallback"}                 an access point because of a fallback
MARKER_FILE = str(utils.data_dir / "starnudge_wifi_fallback.json")
SAVED_MODE_FILE = str(utils.pifinder_dir / "wifi_status.txt")

DEFAULT_AP_NAME = "StarNudgeAP"


# --------------------------------------------------------------------------- #
# Small file helpers: none of these raise
# --------------------------------------------------------------------------- #


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path) as source:
            stored = json.load(source)
        return stored if isinstance(stored, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: str, content: Dict[str, Any]) -> bool:
    """Write the whole file or none of it, and have it on the card before
    returning (a reboot may follow at once)."""
    try:
        folder = os.path.dirname(path) or "."
        handle, tmp = tempfile.mkstemp(dir=folder, prefix=os.path.basename(path) + ".")
        with os.fdopen(handle, "w") as out:
            json.dump(content, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
        try:
            folder_handle = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(folder_handle)
            finally:
                os.close(folder_handle)
        except OSError:
            pass
        return True
    except OSError:
        logger.exception("Could not write %s", path)
        return False


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def saved_mode(path: Optional[str] = None) -> str:
    """The saved Wi-Fi mode, "AP" or "Client"; "" where there is none (a
    development machine)."""
    try:
        with open(path or SAVED_MODE_FILE) as source:
            mode = source.read().strip()
    except OSError:
        return ""
    return mode if mode in MODES else ""


def live_state(path: Optional[str] = None) -> str:
    """How looking for a network went this boot: "" (not looked yet),
    "connected" or "failed"."""
    return str(_read_json(path or LIVE_FILE).get("state") or "")


def marker_state(path: Optional[str] = None) -> str:
    """The fallback's memory: "", "pending" or "fallback"."""
    state = _read_json(path or MARKER_FILE).get("state")
    return state if state in ("pending", "fallback") else ""


def fallback_active(
    marker_file: Optional[str] = None, mode_file: Optional[str] = None
) -> bool:
    """True while the device is an access point because no known network was
    found, and has not been told to stay one."""
    return saved_mode(mode_file) == "AP" and marker_state(marker_file) != ""


def network_address() -> str:
    """This device's address on a network it has joined, or "" when it has
    none. Nothing is sent: asking for the route to an outside address is
    enough to learn which of our addresses would be used.

    A self-assigned 169.254 address means a network was joined but gave no
    address, which no phone can reach, so it does not count."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.255.255.255", 1))
        address = str(probe.getsockname()[0])
    except OSError:
        return ""
    finally:
        probe.close()
    if address.startswith(("127.", "169.254.", "0.")):
        return ""
    return address


def uptime_seconds() -> Optional[float]:
    """Seconds since power-on, or None where that cannot be read."""
    try:
        with open("/proc/uptime") as source:
            return float(source.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def seconds_to_wait(uptime: Optional[float]) -> float:
    """How long to keep looking for a network from now."""
    if uptime is None:
        return NETWORK_WAIT_SECONDS
    return max(MIN_WAIT_SECONDS, NETWORK_WAIT_SECONDS - uptime)


# --------------------------------------------------------------------------- #
# The fallback
# --------------------------------------------------------------------------- #


class Fallback:
    """The fallback's two steps, with everything it touches passed in so it
    can be tested without a Pi."""

    def __init__(
        self,
        sys_utils: Any = None,
        live_file: Optional[str] = None,
        marker_file: Optional[str] = None,
        mode_file: Optional[str] = None,
        address: Callable[[], str] = network_address,
        uptime: Callable[[], Optional[float]] = uptime_seconds,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.sys_utils = sys_utils
        self.live_file = live_file or LIVE_FILE
        self.marker_file = marker_file or MARKER_FILE
        self.mode_file = mode_file or SAVED_MODE_FILE
        self.address = address
        self.uptime = uptime
        self.sleep = sleep
        self.clock = clock

    def _sys_utils(self) -> Any:
        if self.sys_utils is None:
            self.sys_utils = utils.get_sys_utils()
        return self.sys_utils

    def _attempts(self) -> int:
        """Fallback reboots already made in a row without landing in access
        point mode."""
        marker = _read_json(self.marker_file)
        if marker.get("state") != "pending":
            return 0
        try:
            return max(0, int(marker.get("attempts") or 0))
        except (TypeError, ValueError):
            return 0

    def at_startup(self) -> str:
        """The quick part. Returns "watch" when the device is in Client mode
        and a network has to be waited for (``watch``, in a thread).
        Otherwise why not: "settled" (looked for earlier this boot),
        "fallback" (an access point because of a fallback), "access-point"
        or "unknown"."""
        if live_state(self.live_file):
            return "settled"
        mode = saved_mode(self.mode_file)
        if mode == "Client":
            return "watch"
        if mode != "AP":
            return "unknown"
        marker = marker_state(self.marker_file)
        if marker == "pending":
            # The reboot that followed a fallback: now an access point
            _write_json(self.marker_file, {"state": "fallback"})
            logger.warning(
                "No known Wi-Fi network was found at the last start, so the "
                "device has started as an access point."
            )
            return "fallback"
        return "fallback" if marker == "fallback" else "access-point"

    def watch(self) -> str:
        """Wait for a network. If none comes, switch to the access point and
        reboot. Returns "connected", "falling-back", or why it did neither:
        "gave-up" (the fallback has been tried and did not take) or
        "switch-failed"."""
        deadline = self.clock() + seconds_to_wait(self.uptime())
        address = self.address()
        while not address and self.clock() < deadline:
            self.sleep(POLL_SECONDS)
            address = self.address()

        if address:
            _write_json(self.live_file, {"state": "connected"})
            _remove(self.marker_file)
            # The time is there to judge NETWORK_WAIT_SECONDS by: it is when
            # the network was first seen, or when the program started looking
            up = self.uptime()
            logger.info(
                "Wi-Fi: on a network as %s, %s after power-on",
                address,
                "an unknown time" if up is None else f"{up:.0f} s",
            )
            return "connected"

        attempts = self._attempts()
        if attempts >= MAX_ATTEMPTS:
            _write_json(self.live_file, {"state": "failed"})
            logger.error(
                "No Wi-Fi network found, and switching to the access point "
                "has been tried %d times without effect. Leaving it.",
                attempts,
            )
            return "gave-up"

        logger.warning(
            "No Wi-Fi network this device knows was found. Switching to the "
            "access point and restarting the device."
        )
        _write_json(self.marker_file, {"state": "pending", "attempts": attempts + 1})
        try:
            self._sys_utils().go_wifi_ap()
        except Exception:  # noqa: BLE001 - never stop the program for this
            _write_json(self.live_file, {"state": "failed"})
            logger.exception("Could not switch to the access point")
            return "switch-failed"
        try:
            self._sys_utils().restart_system()
        except Exception:  # noqa: BLE001
            # The mode is saved; the next power-on comes up as the access point
            _write_json(self.live_file, {"state": "failed"})
            logger.exception("Could not restart the device after switching")
            return "switch-failed"
        return "falling-back"


def start(fallback: Optional[Fallback] = None) -> str:
    """Called once when the program starts. Never raises and never waits:
    the waiting is done in a background thread. Returns what ``at_startup``
    found."""
    try:
        fallback = fallback or Fallback()
        found = fallback.at_startup()
        if found == "watch":
            threading.Thread(
                target=_watch_quietly,
                args=(fallback,),
                name="wifi-fallback",
                daemon=True,
            ).start()
        return found
    except Exception:  # noqa: BLE001 - the Wi-Fi watch must never stop a start
        logger.exception("Wi-Fi fallback could not start")
        return "error"


def _watch_quietly(fallback: Fallback) -> None:
    try:
        fallback.watch()
    except Exception:  # noqa: BLE001
        logger.exception("Wi-Fi fallback stopped")


# --------------------------------------------------------------------------- #
# For the phone page
# --------------------------------------------------------------------------- #


def _network(sys_utils: Any) -> Any:
    try:
        return sys_utils.Network()
    except Exception:  # noqa: BLE001 - e.g. no wifi_status.txt
        return None


def _count_saved(network: Any) -> int:
    if network is None:
        return 0
    try:
        return len(network.get_wifi_networks() or [])
    except Exception:  # noqa: BLE001
        return 0


def status(sys_utils: Any = None) -> Dict[str, Any]:
    """Where the Wi-Fi stands, for the Setup tab."""
    sys_utils = sys_utils or utils.get_sys_utils()
    mode = saved_mode()
    report: Dict[str, Any] = {
        "available": mode in MODES,
        "mode": mode or None,
        "fallback": False,
        "ssid": "",
        "address": "",
        "ap_name": DEFAULT_AP_NAME,
        "saved": 0,
        "host": socket.gethostname(),
    }
    if not report["available"]:
        return report
    report["fallback"] = fallback_active()
    network = _network(sys_utils)
    report["saved"] = _count_saved(network)
    if network is not None:
        try:
            name = str(network.get_ap_name() or "")
            if name and name != "UNKN":
                report["ap_name"] = name
        except Exception:  # noqa: BLE001
            pass
        if mode == "Client":
            try:
                ssid = str(network.get_connected_ssid() or "")
                report["ssid"] = "" if ssid in ("ssid_not_found", "UNKN") else ssid
            except Exception:  # noqa: BLE001
                pass
    if mode == "Client":
        report["address"] = network_address()
    return report


def switch(mode: str, sys_utils: Any = None) -> Dict[str, Any]:
    """Save the Wi-Fi mode the user chose. Returns what happened, with
    ``restart`` true when the device has to reboot for it to take effect
    (the caller does the reboot). Raises ValueError with a message for the
    user when it cannot be done."""
    if mode not in MODES:
        raise ValueError("Choose Access Point or Client")
    sys_utils = sys_utils or utils.get_sys_utils()
    saved = saved_mode()
    if saved not in MODES:
        raise ValueError("Wi-Fi settings are not available on this device")

    if mode == "Client":
        if not _count_saved(_network(sys_utils)):
            raise ValueError(
                "No Wi-Fi network is saved yet. Add one first with "
                '"Add or remove Wi-Fi networks" below.'
            )
        if saved == "Client":
            return {"mode": mode, "changed": False, "restart": False}
        _remove(MARKER_FILE)
        sys_utils.go_wifi_cli()
        return {"mode": mode, "changed": True, "restart": True}

    if saved == "AP":
        # Already an access point. After a fallback, choosing it means "stay
        # one": forget the fallback, and nothing needs to restart.
        stayed = fallback_active()
        _remove(MARKER_FILE)
        return {"mode": mode, "changed": stayed, "restart": False}
    _remove(MARKER_FILE)
    sys_utils.go_wifi_ap()
    return {"mode": mode, "changed": True, "restart": True}


def before_shutdown(sys_utils: Any = None) -> bool:
    """Called just before a shutdown from the phone page. After a fallback,
    saves Client mode so the next power-on looks for a known network again.
    Returns True when it did. Never raises: the shutdown goes ahead whatever
    happens here.

    With no network saved there is nothing to look for, so it stays an
    access point."""
    try:
        if not fallback_active():
            return False
        sys_utils = sys_utils or utils.get_sys_utils()
        if not _count_saved(_network(sys_utils)):
            return False
        sys_utils.go_wifi_cli()
        _remove(MARKER_FILE)
        logger.info(
            "Shut down after a fallback: the next start looks for a Wi-Fi "
            "network again."
        )
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Could not save Client mode before shutting down")
        return False
