#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge motion sensor support
===============================

PiFinder already knows how to use a BNO055 motion sensor to keep the pointing
moving between plate solves (``pointing_model/imu_dead_reckoning.py``). Two
things stop a StarNudge from simply switching that on, and this module deals
with both:

1. **Bad reads.** On a Raspberry Pi the BNO055 sometimes returns a byte with
   its first bit wrong (the chip stretches the I2C clock and the Pi mishandles
   it). Measured on the first StarNudge at the stock 10 kHz bus speed: about
   one reading in four. :class:`QuaternionReadCheck` confirms any reading that
   looks wrong with a second (and if needed a third) read.

2. **Mounting.** PiFinder holds a table of how the sensor sits relative to the
   camera in each PiFinder model. A StarNudge is not in it, and a home-built
   one may have the sensor (or the camera) fitted another way round.
   :class:`MountLearner` works the mounting out from real use: every time the
   telescope is moved between two plate solves, the camera says how it turned
   and so does the sensor; only one mounting makes the two agree. Until the
   mounting is known the sensor is not used at all, so a wrong guess can never
   move the pointing the wrong way.

Nothing here touches hardware; the readers and the integrator call in.
"""

import json
import logging
import os
import tempfile
import time
from collections import deque
from itertools import permutations, product
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

import numpy as np
import quaternion

from PiFinder import utils
import PiFinder.pointing_model.quaternion_transforms as qt

logger = logging.getLogger("StarNudge.IMU")

Quat = Tuple[float, float, float, float]

# Live status, rewritten while running: kept in memory (tmpfs), not on the card
SENSOR_STATUS_PATH = Path("/dev/shm/starnudge_imu_sensor.json")
MOUNT_STATUS_PATH = Path("/dev/shm/starnudge_imu_mount.json")


def mount_file() -> Path:
    """Where the learned mounting is kept between runs."""
    return Path(utils.data_dir, "starnudge_imu_mount.json")


def write_json(path: Path, data: Dict[str, Any]) -> bool:
    """Replace ``path`` with ``data`` in one step. Never raises: a status file
    that cannot be written must not stop the sensor or the integrator."""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
        try:
            with os.fdopen(handle, "w") as out:
                json.dump(data, out)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception as error:  # noqa: BLE001 - status only, see docstring
        logger.debug("Could not write %s: %s", path, error)
        return False


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    """The contents of a status file, or None if it is missing or damaged."""
    try:
        with open(path) as source:
            data = json.load(source)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def report_sensor_missing(error: Any, path: Optional[Path] = None) -> None:
    """Record that the sensor did not answer at start-up."""
    write_json(
        path or SENSOR_STATUS_PATH,
        {"found": False, "error": str(error)[:200], "time": time.time()},
    )


# --------------------------------------------------------------------------- #
# Read checking
# --------------------------------------------------------------------------- #
# The sensor sends each quaternion component as a signed 16-bit count, 16384
# to 1.0. The only fault seen is the FIRST bit of a byte arriving wrong: in the
# low byte that moves a component by 128 counts, in the high byte by 32768.
#
# Because the fault is that specific, most bad reads can be put right from the
# read itself, without asking the sensor again:
#   * a count beyond +-16384 is impossible for a unit quaternion, so its top
#     bit is wrong;
#   * a component that sits 128 counts from where the last two readings say it
#     should be, and lands on it when the low byte's first bit is put back,
#     has that bit wrong. The quaternion's length backs this up whenever the
#     component is big enough to change it.
# Anything that cannot be settled that way gets a second and, if needed, a
# third read.
QUAT_SCALE = 16384.0
FLIP_LOW = 128 / QUAT_SCALE  # 0.0078125
FLIP_HIGH = 32768 / QUAT_SCALE  # 2.0
_LOW_BIT, _HIGH_BIT = 0x0080, 0x8000
_MAX_COUNT = 16384

# A component within this of its expected value is where it should be (half a
# low-bit error, so the two cases cannot be confused)
_NEAR = 64
# Two reads taken one after the other agree if every component is this close
_SAME = 48
# The repaired reading must have a length this much closer to 1 than the raw
# one before length alone is taken as proof (in units of w2+x2+y2+z2)
_NORM_MARGIN = 0.001
# A rebuilt reading further than this from unit length is nonsense
_NORM_REJECT = 0.02
# Readings older than this say nothing about where the sensor is now
_HISTORY_SECONDS = 1.0
# ... and only closely spaced ones show how fast it is turning
_STEP_SECONDS = 0.2

_STATUS_EVERY_SECONDS = 15.0

Counts = Tuple[int, int, int, int]


def _to_counts(q: Any) -> Optional[Counts]:
    """A reading as the four 16-bit counts the sensor sent, or None if it is
    not four finite numbers."""
    try:
        if q is None or len(q) != 4:
            return None
        counts = tuple(int(round(float(c) * QUAT_SCALE)) for c in q)
    except (TypeError, ValueError, OverflowError):
        return None
    if any(abs(c) > 40000 for c in counts):
        return None
    return counts  # type: ignore[return-value]


def _from_counts(counts: Sequence[float]) -> Quat:
    return tuple(c / QUAT_SCALE for c in counts)  # type: ignore[return-value]


def _toggle(count: int, mask: int) -> int:
    """``count`` with the given bit(s) of its 16-bit pattern turned over."""
    raw = (count & 0xFFFF) ^ mask
    return raw - 0x10000 if raw & 0x8000 else raw


def _norm_error(counts: Sequence[float]) -> float:
    return abs(sum(c * c for c in counts) / (QUAT_SCALE * QUAT_SCALE) - 1.0)


def _agree(a: Sequence[float], b: Sequence[float]) -> bool:
    return all(abs(x - y) <= _SAME for x, y in zip(a, b))


class QuaternionReadCheck:
    """Decide whether a quaternion read can be trusted; repair or re-read it
    if not.

    ``check(first, reread)`` returns the reading to use, or None to skip this
    sample. ``reread`` is called (at most twice) only when the first read
    cannot be settled on its own, so a healthy read costs nothing extra.
    """

    def __init__(self, status_path: Optional[Path] = SENSOR_STATUS_PATH):
        self._last: Optional[Tuple[Counts, float]] = None
        self._before: Optional[Tuple[Counts, float]] = None
        self.reads = 0  # samples offered
        self.clean = 0  # used exactly as read
        self.confirmed = 0  # looked odd, further reads agreed: a real change
        self.repaired = 0  # a wrong bit was put right, or a bad read replaced
        self.dropped = 0  # no trustworthy reading could be had
        self.errors = 0  # the bus itself reported a failure
        self._status_path = status_path
        self._last_status = 0.0

    @property
    def previous(self) -> Optional[Quat]:
        """The last reading that was accepted."""
        return _from_counts(self._last[0]) if self._last else None

    # -- pieces ---------------------------------------------------------------- #
    @staticmethod
    def _fix_top_bits(counts: Counts) -> Tuple[Counts, bool]:
        """Put back any top bit that makes a component impossible."""
        fixed = tuple(
            _toggle(c, _HIGH_BIT) if abs(c) > _MAX_COUNT + 8 else c for c in counts
        )
        return fixed, fixed != counts  # type: ignore[return-value]

    def _expected(self, now: float) -> Optional[Tuple[float, ...]]:
        """Where the components should be now, from the last one or two good
        readings. None when there is nothing recent to go on."""
        if self._last is None:
            return None
        last, last_time = self._last
        age = now - last_time
        if age < 0 or age > _HISTORY_SECONDS:
            return None
        if self._before is None or age > _STEP_SECONDS:
            return tuple(float(c) for c in last)
        before, before_time = self._before
        step = last_time - before_time
        if step <= 0 or step > _STEP_SECONDS:
            return tuple(float(c) for c in last)
        ratio = min(age / step, 3.0)
        return tuple(a + (a - b) * ratio for a, b in zip(last, before))

    @staticmethod
    def _explain(counts: Counts, expected: Sequence[float]):
        """Compare a read with where the sensor should be.

        Returns ("clean", counts), ("flip", repaired) when turning the low
        byte's first bit back in one or more components puts every component
        where it should be, or ("jump", None) when it does not fit either way.
        """
        repaired = list(counts)
        flipped = False
        for index, (count, want) in enumerate(zip(counts, expected)):
            if abs(count - want) <= _NEAR:
                continue
            other = _toggle(count, _LOW_BIT)
            if abs(other - want) <= _NEAR:
                repaired[index] = other
                flipped = True
            else:
                return "jump", None
        if flipped:
            return "flip", tuple(repaired)
        return "clean", counts

    def _read_again(self, reread: Callable[[], Any]) -> Optional[Counts]:
        try:
            counts = _to_counts(reread())
        except (OSError, RuntimeError):
            self.errors += 1
            return None
        if counts is None:
            return None
        return self._fix_top_bits(counts)[0]

    def _accept(self, counts: Sequence[float], now: float, tally: str) -> Quat:
        whole = tuple(int(round(c)) for c in counts)
        self._before, self._last = self._last, (whole, now)  # type: ignore[assignment]
        setattr(self, tally, getattr(self, tally) + 1)
        return _from_counts(whole)

    def _drop(self) -> Optional[Quat]:
        self.dropped += 1
        return None

    def _settle_by_vote(
        self, reads: List[Counts], reread, now: float
    ) -> Optional[Quat]:
        """No usable history: believe two reads that agree, else the middle
        value of three."""
        while len(reads) < 3:
            again = self._read_again(reread)
            if again is None:
                return self._drop()
            if _agree(reads[-1], again):
                if _norm_error(again) > _NORM_REJECT:
                    return self._drop()
                return self._accept(again, now, "confirmed")
            reads.append(again)
        middle = tuple(sorted(parts)[1] for parts in zip(*reads))
        if _norm_error(middle) > _NORM_REJECT:
            return self._drop()
        return self._accept(middle, now, "repaired")

    # -- the check ------------------------------------------------------------ #
    def check(
        self, first: Any, reread: Callable[[], Any], now: Optional[float] = None
    ) -> Optional[Quat]:
        self.reads += 1
        try:
            return self._check(first, reread, time.monotonic() if now is None else now)
        finally:
            self._publish()

    def _check(
        self, first: Any, reread: Callable[[], Any], now: float
    ) -> Optional[Quat]:
        raw = _to_counts(first)
        if raw is None:
            return self._drop()
        counts, top_fixed = self._fix_top_bits(raw)

        expected = self._expected(now)
        if expected is None:
            return self._settle_by_vote([counts], reread, now)

        verdict, repaired = self._explain(counts, expected)
        if verdict == "clean":
            if _norm_error(counts) > _NORM_REJECT:
                return self._drop()
            return self._accept(counts, now, "repaired" if top_fixed else "clean")
        if verdict == "flip" and _norm_error(repaired) + _NORM_MARGIN < _norm_error(
            counts
        ):
            # The length of the quaternion agrees that the bit was wrong.
            return self._accept(repaired, now, "repaired")

        # Not settled by this read alone. A real change shows up again in the
        # next read; a wrong bit (usually) does not.
        reads = [counts]
        needed = 2 if verdict == "flip" else 1  # a flip look-alike must repeat twice
        repeats = 0
        for _ in range(2):
            again = self._read_again(reread)
            if again is None:
                return self._drop()
            reads.append(again)
            if self._explain(again, expected)[0] == "clean":
                if _norm_error(again) > _NORM_REJECT:
                    return self._drop()
                return self._accept(again, now, "repaired")
            if _agree(again, counts):
                repeats += 1
                if repeats >= needed:
                    if _norm_error(again) > _NORM_REJECT:
                        return self._drop()
                    return self._accept(again, now, "confirmed")
        if verdict == "flip":
            # It repeated once but not twice: go with the repair.
            return self._accept(repaired, now, "repaired")
        middle = tuple(sorted(parts)[1] for parts in zip(*reads))
        if _norm_error(middle) > _NORM_REJECT:
            return self._drop()
        return self._accept(middle, now, "repaired")

    def bus_error(self) -> None:
        """The first read itself failed."""
        self.reads += 1
        self.errors += 1
        self.dropped += 1
        self._publish()

    # -- status --------------------------------------------------------------- #
    def stats(self) -> Dict[str, Any]:
        return {
            "found": True,
            "reads": self.reads,
            "clean": self.clean,
            "confirmed": self.confirmed,
            "repaired": self.repaired,
            "dropped": self.dropped,
            "errors": self.errors,
            "time": time.time(),
        }

    def _publish(self, force: bool = False) -> None:
        if self._status_path is None:
            return
        now = time.time()
        if force or now - self._last_status >= _STATUS_EVERY_SECONDS:
            self._last_status = now
            write_json(self._status_path, self.stats())


# --------------------------------------------------------------------------- #
# Mounting
# --------------------------------------------------------------------------- #
_AXES = "xyz"


def _mount_code(matrix: np.ndarray) -> str:
    """Name a mounting by where the camera's axes lie in the sensor's frame:
    camera x (image left), y (image up) and z (looking out of the lens), each
    as a signed sensor axis. ``-y+z-x`` is the first StarNudge: sensor X
    toward the back of the case, Y to the right, Z up, picture upright."""
    code = ""
    for column in range(3):
        row = int(np.argmax(np.abs(matrix[:, column])))
        code += ("+" if matrix[row, column] > 0 else "-") + _AXES[row]
    return code


def _all_mountings() -> Dict[str, quaternion.quaternion]:
    """The 24 ways a sensor can sit square to the camera, as ``q_imu2cam``
    (PiFinder's convention: the matrix columns are the camera axes written in
    sensor coordinates)."""
    found: Dict[str, quaternion.quaternion] = {}
    for order in permutations(range(3)):
        for signs in product((1.0, -1.0), repeat=3):
            matrix = np.zeros((3, 3))
            for column in range(3):
                matrix[order[column], column] = signs[column]
            if np.linalg.det(matrix) < 0:
                continue  # a mirror image, not a rotation
            found[_mount_code(matrix)] = quaternion.from_rotation_matrix(matrix)
    return found


MOUNTINGS: Dict[str, quaternion.quaternion] = _all_mountings()
_CODES: List[str] = sorted(MOUNTINGS)

# A move counts when the telescope turned at least this far between two solves
_MIN_MOVE = np.deg2rad(3.0)
_MAX_MOVE = np.deg2rad(120.0)
# ... within this long (the sky itself turns 0.25 degrees a minute)
_MAX_GAP_SECONDS = 60.0
# Below this the telescope has not moved: keep the reference pose fresh
_STILL = np.deg2rad(0.5)
# Camera and sensor must agree on HOW FAR it turned, whatever the mounting
_ANGLE_SLACK = np.deg2rad(1.0)
_ANGLE_SLACK_REL = 0.15
# Verdict: the best mounting explains the moves to within 20 % of their size,
# and no other mounting comes close
_MIN_MOVES = 2
_GOOD = 0.20
_CLEARLY_WORSE = 0.50
_WINDOW = 12


def _angle(q: quaternion.quaternion) -> float:
    return qt.get_quat_angular_diff(quaternion.one, q)


def _is_unit(q: Any) -> bool:
    if not isinstance(q, quaternion.quaternion):
        return False
    norm = float(np.abs(q))
    return norm == norm and abs(norm - 1.0) < 0.01


class MountLearner:
    """Work out, from use, how the motion sensor is mounted.

    Feed it every successful plate solve with the sensor reading taken with
    that frame. ``ready`` turns True once a mounting is known (straight away
    if one was learned on an earlier night); ``q_imu2cam`` is then the
    rotation PiFinder's dead-reckoning needs. It keeps checking for as long as
    it runs, so a sensor refitted another way round is noticed and relearned.
    """

    def __init__(
        self,
        store_path: Optional[Path] = None,
        status_path: Optional[Path] = MOUNT_STATUS_PATH,
    ):
        self._store_path = Path(store_path) if store_path else mount_file()
        self._status_path = status_path
        self.mount: Optional[str] = None
        self.learned_at: Optional[float] = None
        self._errors: Deque[np.ndarray] = deque(maxlen=_WINDOW)
        self._ref: Optional[Tuple[quaternion.quaternion, quaternion.quaternion, float]]
        self._ref = None
        self.moves_seen = 0
        self.last_move_deg: Optional[float] = None
        self._load()
        self._publish()

    # -- persistence ---------------------------------------------------------- #
    def _load(self) -> None:
        stored = read_json(self._store_path)
        if stored and stored.get("mount") in MOUNTINGS:
            self.mount = stored["mount"]
            self.learned_at = stored.get("learned_at")
            logger.info("Motion sensor mounting from an earlier run: %s", self.mount)

    def _save(self) -> None:
        write_json(
            self._store_path,
            {
                "mount": self.mount,
                "learned_at": self.learned_at,
                "moves": self.moves_seen,
            },
        )

    def _publish(self) -> None:
        if self._status_path is None:
            return
        write_json(
            self._status_path,
            {
                "state": "ready" if self.ready else "learning",
                "mount": self.mount,
                "moves": self.moves_seen,
                "last_move_deg": self.last_move_deg,
                "time": time.time(),
            },
        )

    # -- what the integrator needs -------------------------------------------- #
    @property
    def ready(self) -> bool:
        return self.mount is not None

    @property
    def q_imu2cam(self) -> Optional[quaternion.quaternion]:
        return MOUNTINGS[self.mount] if self.mount else None

    # -- learning -------------------------------------------------------------- #
    def scores(self) -> Dict[str, float]:
        """How badly each mounting explains the recent moves: 0 is perfect,
        1 means wrong by as much as the telescope moved."""
        if not self._errors:
            return {}
        stacked = np.vstack(self._errors)
        rms = np.sqrt(np.mean(stacked**2, axis=0))
        return {code: float(value) for code, value in zip(_CODES, rms)}

    def _verdict(self) -> Optional[str]:
        if len(self._errors) < _MIN_MOVES:
            return None
        ranked = sorted(self.scores().items(), key=lambda item: item[1])
        (best, best_score), (_, next_score) = ranked[0], ranked[1]
        if best_score > _GOOD:
            return None
        if next_score < max(_CLEARLY_WORSE, 3.0 * best_score):
            return None  # another mounting fits nearly as well: keep watching
        return best

    def observe(self, camera: Any, q_x2imu: Any, when: Optional[float]) -> bool:
        """Take one solved frame: ``camera`` is its RaDecRoll (radians),
        ``q_x2imu`` the sensor reading taken with it, ``when`` its epoch.
        Returns True if the mounting was just learned or changed."""
        if (
            camera is None
            or not getattr(camera, "valid", False)
            or not _is_unit(q_x2imu)
        ):
            return False
        if when is None or when != when:
            return False
        q_cam = qt.radec2q_eq(camera.ra, camera.dec, camera.roll)
        if self._ref is None:
            self._ref = (q_cam, q_x2imu, when)
            return False

        ref_cam, ref_imu, ref_when = self._ref
        turn_cam = (ref_cam.conj() * q_cam).normalized()
        turn_imu = (ref_imu.conj() * q_x2imu).normalized()
        moved_cam, moved_imu = _angle(turn_cam), _angle(turn_imu)
        gap = when - ref_when

        if gap < 0 or gap > _MAX_GAP_SECONDS or moved_cam < _STILL:
            # Stale, or simply sitting still: start again from here
            self._ref = (q_cam, q_x2imu, when)
            return False
        if moved_cam < _MIN_MOVE:
            return False  # a slow move still under way: keep the reference
        self._ref = (q_cam, q_x2imu, when)
        if moved_cam > _MAX_MOVE:
            return False
        if abs(moved_cam - moved_imu) > max(_ANGLE_SLACK, _ANGLE_SLACK_REL * moved_cam):
            # Camera and sensor disagree on the size of the move itself, which
            # no mounting can explain: a bad reading. Leave it out.
            return False

        errors = np.empty(len(_CODES))
        for index, code in enumerate(_CODES):
            mounting = MOUNTINGS[code]
            expected = mounting.conj() * turn_imu * mounting
            errors[index] = qt.get_quat_angular_diff(expected, turn_cam) / moved_cam
        self._errors.append(errors)
        self.moves_seen += 1
        self.last_move_deg = round(float(np.rad2deg(moved_cam)), 1)

        changed = False
        verdict = self._verdict()
        if verdict is not None and verdict != self.mount:
            logger.info(
                "Motion sensor mounting %s: %s (was %s)",
                "learned" if self.mount is None else "changed",
                verdict,
                self.mount,
            )
            self.mount = verdict
            self.learned_at = time.time()
            self._save()
            changed = True
        self._publish()
        return changed


# --------------------------------------------------------------------------- #
# What the phone page shows
# --------------------------------------------------------------------------- #
_STATUS_FRESH_SECONDS = 60.0


def sensor_report(
    enabled: bool,
    has_sample: bool,
    uptime: float,
    sensor_path: Optional[Path] = None,
    mount_path: Optional[Path] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """One summary of the motion sensor for the Setup tab.

    ``enabled``: the sensor is switched on in the settings. ``has_sample``:
    the sensor process has published a reading. ``uptime``: seconds since the
    software started (status files from before that belong to an earlier run).
    """
    now = time.time() if now is None else now
    report: Dict[str, Any] = {
        "on": bool(enabled),
        "state": "off",
        "mount": None,
        "moves": 0,
        "read_checks": None,
    }
    if not enabled:
        return report

    started = now - max(0.0, uptime)
    sensor = read_json(sensor_path or SENSOR_STATUS_PATH)
    if sensor and sensor.get("time", 0) < started - 5:
        sensor = None  # left over from before the last restart
    mount = read_json(mount_path or MOUNT_STATUS_PATH)
    if mount and mount.get("time", 0) < started - 5:
        mount = None

    if sensor and sensor.get("found") is False:
        report["state"] = "missing"
        return report
    if sensor and sensor.get("reads"):
        reads = sensor["reads"]
        report["read_checks"] = {
            "reads": reads,
            "repaired": sensor.get("repaired", 0),
            "dropped": sensor.get("dropped", 0),
            "repaired_pct": round(100.0 * sensor.get("repaired", 0) / reads, 1),
            "dropped_pct": round(100.0 * sensor.get("dropped", 0) / reads, 1),
        }
    if mount:
        report["mount"] = mount.get("mount")
        report["moves"] = mount.get("moves", 0)

    if not has_sample:
        report["state"] = "settling"
    elif report["mount"]:
        report["state"] = "ready"
    else:
        report["state"] = "learning"
    return report
