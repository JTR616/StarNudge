"""StarNudge motion sensor support: read checking and mounting learning.

No hardware here. The bad reads are built the way the real ones happen (one
wrong first bit in a byte of the 16-bit value); the telescope moves are built
with PiFinder's own quaternion conventions.
"""

import random

import numpy as np
import pytest
import quaternion

from PiFinder import starnudge_imu as sn_imu
from PiFinder.pointing_model.imu_dead_reckoning import ImuDeadReckoning
import PiFinder.pointing_model.quaternion_transforms as qt
from PiFinder.types.coordinates import RaDecRoll


# --------------------------------------------------------------------------- #
# Read checking
# --------------------------------------------------------------------------- #
def counts(q):
    """A quaternion as the sensor sends it: four signed 16-bit numbers."""
    return [int(round(c * sn_imu.QUAT_SCALE)) for c in q]


def from_counts(values):
    return tuple(v / sn_imu.QUAT_SCALE for v in values)


def flip_bit7(q, component, high):
    """The read error seen on the device: bit 7 of the low or high byte wrong."""
    values = counts(q)
    raw = values[component] & 0xFFFF
    raw ^= 0x8000 if high else 0x0080
    values[component] = raw - 0x10000 if raw & 0x8000 else raw
    return from_counts(values)


def unit(w, x, y, z):
    q = np.array([w, x, y, z], dtype=float)
    return from_counts(counts(q / np.linalg.norm(q)))


class Sensor:
    """Hands out readings in order and counts how many were asked for."""

    def __init__(self, readings):
        self.readings = list(readings)
        self.asked = 0

    def __call__(self):
        self.asked += 1
        value = self.readings.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


STEP = 1 / 30  # the sensor is sampled 30 times a second


class Checked:
    """A read checker with its own clock, already settled on ``pose``."""

    def __init__(self, pose=None, status_path=None):
        self.checker = sn_imu.QuaternionReadCheck(status_path=status_path)
        self.now = 100.0
        if pose is not None:
            for _ in range(2):
                assert self.read(pose, [pose]) == pose
            c = self.checker
            c.reads = c.clean = c.confirmed = c.repaired = 0  # count from here

    def read(self, first, later=()):
        self.now += STEP
        self.sensor = Sensor(later)
        return self.checker.check(first, self.sensor, now=self.now)

    def __getattr__(self, name):
        return getattr(self.checker, name)


REST = unit(0.7, 0.01, -0.02, 0.71)  # two components near zero, as on a desk


@pytest.mark.unit
def test_the_flip_sizes_match_what_pifinder_already_filters():
    # PiFinder's reader drops a change of exactly 0.0078125 and any jump past
    # 1.5; those are these two bit errors.
    assert sn_imu.FLIP_LOW == 0.0078125
    assert sn_imu.FLIP_HIGH == 2.0
    for component in range(4):
        low = flip_bit7(REST, component, high=False)
        high = flip_bit7(REST, component, high=True)
        assert abs(abs(low[component] - REST[component]) - 0.0078125) < 1e-9
        assert abs(abs(high[component] - REST[component]) - 2.0) < 1e-9


@pytest.mark.unit
def test_the_wrong_values_seen_on_the_device_are_these_bit_errors():
    # From the desk test, 8 Dec 2026 (gravity in m/s2 is sent as count/100):
    # each odd value is the good one with bit 7 of one byte turned over.
    seen = [
        (0.93, -326.75, 0x8000),
        (9.75, -317.93, 0x8000),
        (0.93, 2.21, 0x0080),
        (-9.78, -8.5, 0x0080),
        (-9.78, 319.18, 0x8080),
        (-0.44, -1.72, 0x0080),
    ]
    for good, odd, mask in seen:
        assert sn_imu._toggle(round(good * 100), mask) == round(odd * 100)


@pytest.mark.unit
def test_a_steady_sensor_costs_no_extra_reads():
    sensor = Checked(REST)
    for _ in range(50):
        assert sensor.read(REST) == REST
        assert sensor.sensor.asked == 0
    assert sensor.clean == 50 and sensor.repaired == 0 and sensor.dropped == 0


@pytest.mark.unit
@pytest.mark.parametrize("component", [0, 3])
def test_a_wrong_low_bit_on_a_big_component_is_put_right_from_the_read_itself(
    component,
):
    # w and z are large here, so the quaternion's length gives the error away
    sensor = Checked(REST)
    assert sensor.read(flip_bit7(REST, component, high=False)) == REST
    assert sensor.sensor.asked == 0 and sensor.repaired == 1


@pytest.mark.unit
@pytest.mark.parametrize("component", range(4))
def test_a_wrong_top_bit_is_put_right_from_the_read_itself(component):
    sensor = Checked(REST)
    assert sensor.read(flip_bit7(REST, component, high=True)) == REST
    assert sensor.sensor.asked == 0 and sensor.repaired == 1


@pytest.mark.unit
@pytest.mark.parametrize("component", [1, 2])
def test_a_wrong_low_bit_on_a_near_zero_component_needs_one_more_read(component):
    # x and y are close to zero: the length cannot tell, so it asks again
    bad = flip_bit7(REST, component, high=False)
    assert sn_imu._norm_error(sn_imu._to_counts(bad)) < 0.001
    sensor = Checked(REST)
    assert sensor.read(bad, [REST]) == REST
    assert sensor.sensor.asked == 1 and sensor.repaired == 1


@pytest.mark.unit
def test_the_same_wrong_bit_twice_running_is_still_not_believed():
    bad = flip_bit7(REST, 1, high=False)
    sensor = Checked(REST)
    assert sensor.read(bad, [bad, REST]) == REST
    assert sensor.sensor.asked == 2
    # ... nor when the third read is wrong somewhere else
    sensor = Checked(REST)
    assert sensor.read(bad, [bad, flip_bit7(REST, 2, high=False)]) == REST


@pytest.mark.unit
def test_a_run_of_identical_bad_reads_never_gets_through():
    # Seen on the device: the same wrong bit for six readings in a row
    bad = flip_bit7(REST, 0, high=False)
    sensor = Checked(REST)
    for _ in range(6):
        assert sensor.read(bad, [bad, bad]) == REST
    assert sensor.read(REST) == REST


@pytest.mark.unit
def test_wrong_bits_in_several_bytes_at_once():
    sensor = Checked(REST)
    bad = flip_bit7(flip_bit7(flip_bit7(REST, 0, False), 3, True), 2, True)
    assert sensor.read(bad) == REST
    bad = flip_bit7(flip_bit7(REST, 1, False), 1, True)  # both bytes of one value
    assert sensor.read(bad, [REST]) == REST


def turning(step, rate):
    """A sensor turning steadily: ``rate`` radians of half-angle per sample."""
    angle = 0.3 + rate * step
    return unit(np.cos(angle), 0.5 * np.sin(angle), 0.02, 0.85 * np.sin(angle))


@pytest.mark.unit
@pytest.mark.parametrize(
    "rate", [0.0005, 0.004, 0.012]
)  # 0.06, 0.5 and 1.4 degrees a sample
def test_steady_movement_is_followed_without_extra_reads(rate):
    sensor = Checked()
    for step in range(60):
        truth = turning(step, rate)
        assert sensor.read(truth, [truth, truth]) == truth
        if step >= 3:
            assert sensor.sensor.asked == 0, step
    assert sensor.dropped == 0 and sensor.repaired == 0


@pytest.mark.unit
def test_a_wrong_bit_during_a_fast_move_is_put_right():
    sensor = Checked()
    for step in range(40):
        truth = turning(step, 0.012)
        read = (
            flip_bit7(truth, step % 4, high=bool(step % 3))
            if step > 5 and step % 5 == 0
            else truth
        )
        assert sensor.read(read, [truth, truth]) == truth, step
    assert sensor.repaired == 6 and sensor.dropped == 0


@pytest.mark.unit
def test_a_sudden_real_change_is_believed_once_it_repeats():
    # From rest to a hard shove: one component jumps by about one bit error.
    start = unit(0.7, 0.0, 0.0, 0.71)
    shoved = sn_imu._from_counts(
        [a + b for a, b in zip(sn_imu._to_counts(start), (0, 128, 5, 0))]
    )
    sensor = Checked(start)
    assert sensor.read(shoved, [shoved, shoved]) == shoved
    assert sensor.sensor.asked == 2 and sensor.confirmed == 1
    # a bigger jump that is nothing like a bit error needs only one repeat
    far = unit(0.66, 0.05, 0.03, 0.75)
    assert sensor.read(far, [far]) == far and sensor.sensor.asked == 1


@pytest.mark.unit
def test_the_first_reading_is_confirmed_before_it_is_believed():
    sensor = Checked()
    bad = flip_bit7(REST, 1, high=False)
    assert sensor.read(bad, [REST, REST]) == REST
    assert sensor.sensor.asked == 2


@pytest.mark.unit
def test_after_a_long_silence_the_old_reading_is_not_used_as_a_guide():
    sensor = Checked(REST)
    sensor.now += 30.0
    elsewhere = unit(0.5, 0.5, 0.5, 0.5)
    assert sensor.read(elsewhere, [elsewhere]) == elsewhere


@pytest.mark.unit
def test_rubbish_is_dropped_and_the_last_good_reading_kept():
    sensor = Checked(REST)
    garbage = [(0.9, 0.9, 0.9, 0.9), (-0.9, 0.3, 0.9, 0.0), (0.0, 0.0, 0.0, 0.0)]
    assert sensor.read(garbage[0], garbage[1:]) is None
    assert sensor.dropped == 1 and sensor.previous == REST
    assert sensor.read((None, None, None, None)) is None
    assert sensor.read((float("nan"), 0.0, 0.0, 1.0)) is None
    assert sensor.read(REST) == REST


@pytest.mark.unit
def test_a_bus_failure_on_the_second_read_drops_the_sample():
    sensor = Checked(REST)
    bad = flip_bit7(REST, 1, high=False)
    assert sensor.read(bad, [OSError("Remote I/O error")]) is None
    assert sensor.errors == 1 and sensor.dropped == 1
    sensor.checker.bus_error()
    assert sensor.errors == 2 and sensor.dropped == 2
    assert sensor.read(REST) == REST


def corrupt(rng, q, per_byte):
    values = q
    for component in range(4):
        for high in (False, True):
            if rng.random() < per_byte:
                values = flip_bit7(values, component, high)
    return values


def long_run(per_byte, path, samples=30000, status_path=None):
    """Feed a checker a wandering sensor with wrong bits at ``per_byte``."""
    rng = random.Random(11)
    sensor = Checked(status_path=status_path)
    wrong = accepted = 0
    for step in range(samples):
        truth = path(step)
        result = sensor.checker.check(
            corrupt(rng, truth, per_byte),
            lambda: corrupt(rng, truth, per_byte),
            now=100.0 + step * STEP,
        )
        if result is None:
            continue
        accepted += 1
        if max(abs(a - b) for a, b in zip(result, truth)) > 0.001:
            wrong += 1
    return sensor, accepted, wrong


def at_rest(step):
    return REST


def star_hopping(step):
    """Rest, a push that speeds up and slows down, rest, and again."""
    phase = step % 300
    travelled = (step // 300) * 0.35
    if phase >= 150:
        travelled += 0.35 * (1 - np.cos(np.pi * (phase - 150) / 150)) / 2
    angle = 0.2 + travelled
    return unit(
        np.cos(angle),
        0.6 * np.sin(angle),
        0.03 * np.cos(3 * angle),
        0.8 * np.sin(angle),
    )


@pytest.mark.unit
@pytest.mark.parametrize("path", [at_rest, star_hopping])
def test_a_long_run_at_the_error_rate_seen_on_the_device(tmp_path, path):
    """The first StarNudge misread about 23 % of six-byte readings: 4.3 % of
    bytes. A quaternion is eight bytes, so roughly 30 % of readings."""
    sensor, accepted, wrong = long_run(
        0.043, path, status_path=tmp_path / "sensor.json"
    )
    assert accepted >= 29950, f"only {accepted} of 30000 samples were usable"
    assert wrong <= 6, f"{wrong} bad readings got through out of {accepted}"
    assert sensor.repaired > 7000
    stats = sn_imu.read_json(tmp_path / "sensor.json")
    assert stats and stats["found"] is True and stats["reads"] > 0


@pytest.mark.unit
def test_a_long_run_at_twice_the_error_rate_seen(tmp_path):
    _, accepted, wrong = long_run(0.086, star_hopping)
    assert accepted >= 29800
    assert wrong <= 30, f"{wrong} bad readings got through out of {accepted}"


@pytest.mark.unit
def test_a_healthy_sensor_is_left_alone_over_a_long_run():
    sensor, accepted, wrong = long_run(0.0, star_hopping)
    assert accepted == 30000 and wrong == 0
    assert sensor.repaired == 0 and sensor.dropped == 0
    assert sensor.clean >= 29990


# --------------------------------------------------------------------------- #
# Mounting
# --------------------------------------------------------------------------- #
def axis(q, v):
    """Where the body axis ``v`` of a frame points, in its parent's coordinates."""
    return (q * quaternion.quaternion(0, *v) * q.conj()).vec


@pytest.mark.unit
def test_there_are_24_square_mountings_and_they_are_all_different():
    assert len(sn_imu.MOUNTINGS) == 24
    for code, q in sn_imu.MOUNTINGS.items():
        assert abs(abs(q) - 1.0) < 1e-12
        matrix = quaternion.as_rotation_matrix(q)
        assert np.allclose(matrix @ matrix.T, np.eye(3)) and np.isclose(
            np.linalg.det(matrix), 1
        )
        assert sn_imu._mount_code(matrix) == code
    for a in sn_imu.MOUNTINGS.values():
        same = [
            b
            for b in sn_imu.MOUNTINGS.values()
            if qt.get_quat_angular_diff(a, b) < 1e-6
        ]
        assert len(same) == 1


@pytest.mark.unit
def test_the_code_names_the_camera_axes_in_sensor_terms():
    # The first StarNudge, measured on the desk: sensor X toward the back of
    # the case, Y to the right, Z up. With the picture upright the camera
    # looks along -X, image-up is +Z and image-left is -Y.
    q = sn_imu.MOUNTINGS["-y+z-x"]
    assert np.allclose(axis(q, (0, 0, 1)), (-1, 0, 0))  # out of the lens
    assert np.allclose(axis(q, (0, 1, 0)), (0, 0, 1))  # image up
    assert np.allclose(axis(q, (1, 0, 0)), (0, -1, 0))  # image left


@pytest.mark.unit
@pytest.mark.parametrize(
    "variant",
    [
        "left",
        "right",
        "straight",
        "flat",
        "as_bloom",
        "as_heart",
        "rev4_left",
        "rev4_right",
    ],
)
def test_pifinders_own_square_mountings_are_among_the_24(variant):
    """Same convention as PiFinder's table, or this would not hold."""
    theirs = ImuDeadReckoning._q_imu2cam(variant)
    matches = [
        code
        for code, ours in sn_imu.MOUNTINGS.items()
        if qt.get_quat_angular_diff(theirs, ours) < 1e-6
    ]
    assert len(matches) == 1


def altaz_pose(alt_deg, az_deg):
    """Camera attitude for an alt-az telescope at a mid-northern site, in the
    equatorial frame, built from first principles (not from radec2q_eq)."""
    lat = np.deg2rad(39.0)
    alt, az = np.deg2rad(alt_deg), np.deg2rad(az_deg)
    east = np.array([0.0, 1.0, 0.0])
    north = np.array([-np.sin(lat), 0.0, np.cos(lat)])
    up = np.array([np.cos(lat), 0.0, np.sin(lat)])
    look = np.cos(alt) * (np.cos(az) * north + np.sin(az) * east) + np.sin(alt) * up
    image_up = (
        -np.sin(alt) * (np.cos(az) * north + np.sin(az) * east) + np.cos(alt) * up
    )
    image_left = np.cross(image_up, look)
    return quaternion.from_rotation_matrix(
        np.column_stack([image_left, image_up, look])
    )


def radecroll(q_eq2cam):
    return RaDecRoll.from_quaternion(q_eq2cam)


def small_rotation(rng, degrees):
    v = np.array([rng.gauss(0, 1) for _ in range(3)])
    return qt.axis_angle2quat(v, np.deg2rad(degrees))


class Scope:
    """A telescope with a sensor fitted in a given mounting."""

    def __init__(self, mount_code, tilt_deg=0.0, gyro_error=0.0, seed=1):
        self.rng = random.Random(seed)
        self.q_imu2cam = sn_imu.MOUNTINGS[mount_code]
        if tilt_deg:
            self.q_imu2cam = self.q_imu2cam * small_rotation(self.rng, tilt_deg)
        self.q_eq2x = small_rotation(self.rng, 77.0)  # the sensor's own reference
        self.gyro_error = gyro_error
        self.clock = 1000.0
        self.q_imu_true = None
        self.q_imu_read = None

    def at(self, alt, az, seconds=10.0):
        """Point there; returns what a solved frame would carry."""
        self.clock += seconds
        q_cam = altaz_pose(alt, az)
        q_imu = (self.q_eq2x.conj() * q_cam * self.q_imu2cam.conj()).normalized()
        if self.q_imu_true is None:
            self.q_imu_read = q_imu
        else:
            step = self.q_imu_true.conj() * q_imu
            if self.gyro_error:
                angle = 2 * np.arctan2(np.linalg.norm(step.vec), step.w)
                if angle > 1e-9:
                    step = qt.axis_angle2quat(step.vec, angle * (1 + self.gyro_error))
            self.q_imu_read = (self.q_imu_read * step).normalized()
        self.q_imu_true = q_imu
        return radecroll(q_cam), self.q_imu_read, self.clock


def learner(tmp_path):
    return sn_imu.MountLearner(
        store_path=tmp_path / "mount.json", status_path=tmp_path / "status.json"
    )


TOUR = [(30, 100), (30, 130), (55, 130), (62, 200), (25, 215), (40, 180)]


@pytest.mark.unit
def test_radecroll_round_trips_through_the_hand_built_pose():
    # Guards the test rig itself: the pose built from first principles must
    # survive PiFinder's RA/Dec/Roll conversion, or the tests prove nothing.
    for alt, az in TOUR:
        q = altaz_pose(alt, az)
        rdr = radecroll(q)
        back = qt.radec2q_eq(rdr.ra, rdr.dec, rdr.roll)
        assert qt.get_quat_angular_diff(q, back) < 1e-6


@pytest.mark.unit
@pytest.mark.parametrize("code", sorted(sn_imu.MOUNTINGS))
def test_every_mounting_is_found_from_a_few_moves(tmp_path, code):
    scope, learn = Scope(code), learner(tmp_path)
    assert not learn.ready and learn.q_imu2cam is None
    changed = [learn.observe(*scope.at(alt, az)) for alt, az in TOUR]
    assert learn.ready and learn.mount == code
    assert changed.count(True) == 1, "it is announced once, when it is learned"
    assert qt.get_quat_angular_diff(learn.q_imu2cam, sn_imu.MOUNTINGS[code]) < 1e-9


@pytest.mark.unit
def test_it_copes_with_a_tilted_sensor_and_an_imperfect_gyro(tmp_path):
    # 5 degrees off square (the desk test showed up to about that) and a gyro
    # that over-reads every move by 3 %.
    for seed in range(12):
        scope = Scope("-y+z-x", tilt_deg=5.0, gyro_error=0.03, seed=seed)
        learn = sn_imu.MountLearner(
            store_path=tmp_path / f"m{seed}.json", status_path=None
        )
        for alt, az in TOUR:
            learn.observe(*scope.at(alt, az))
        assert learn.mount == "-y+z-x", (seed, learn.scores())


@pytest.mark.unit
def test_moves_in_altitude_alone_cannot_decide_and_it_says_so(tmp_path):
    # Tipping the tube up and down turns about one axis only; four mountings
    # explain that equally well. It must keep waiting, not guess.
    scope, learn = Scope("-y+z-x"), learner(tmp_path)
    for alt in (20, 35, 50, 30, 60, 25, 45):
        learn.observe(*scope.at(alt, 140))
    assert learn.moves_seen >= 5 and not learn.ready
    tied = [code for code, score in learn.scores().items() if score < 0.05]
    assert len(tied) == 4 and "-y+z-x" in tied
    # One swing sideways settles it
    assert learn.observe(*scope.at(45, 190)) is True
    assert learn.mount == "-y+z-x"


@pytest.mark.unit
def test_one_move_is_never_enough(tmp_path):
    scope, learn = Scope("+x+y+z"), learner(tmp_path)
    learn.observe(*scope.at(30, 100))
    learn.observe(*scope.at(50, 150))
    assert learn.moves_seen == 1 and not learn.ready


@pytest.mark.unit
def test_what_does_not_count_as_a_move(tmp_path):
    scope, learn = Scope("-y+z-x"), learner(tmp_path)
    learn.observe(*scope.at(40, 100))
    learn.observe(*scope.at(40.2, 100.1))  # sitting on an object
    learn.observe(*scope.at(41.5, 100.5))  # a nudge, under 3 degrees
    assert learn.moves_seen == 0
    learn.observe(*scope.at(50, 130, seconds=300))  # came back after five minutes
    assert learn.moves_seen == 0
    learn.observe(*scope.at(58, 150))  # a normal hop
    assert learn.moves_seen == 1


@pytest.mark.unit
def test_a_slow_sweep_counts_once_it_has_gone_far_enough(tmp_path):
    scope, learn = Scope("-y+z-x"), learner(tmp_path)
    learn.observe(*scope.at(40, 100))
    for step in range(1, 5):
        learn.observe(*scope.at(40, 100 + step, seconds=2))  # one degree each
    assert learn.moves_seen == 1
    assert (
        3.0 <= learn.last_move_deg <= 4.0
    )  # turning in azimuth is a turn of that angle


@pytest.mark.unit
def test_a_reading_that_disagrees_on_the_size_of_the_move_is_left_out(tmp_path):
    scope, learn = Scope("-y+z-x"), learner(tmp_path)
    camera, q_imu, when = scope.at(40, 100)
    learn.observe(camera, q_imu, when)
    camera, _, when = scope.at(40, 125)
    learn.observe(camera, q_imu, when)  # the sensor says it never moved
    assert learn.moves_seen == 0
    # and nonsense input is ignored outright
    assert learn.observe(camera, None, when) is False
    assert learn.observe(camera, quaternion.quaternion(0, 0, 0, 0), when) is False
    assert learn.observe(None, q_imu, when) is False
    assert learn.observe(camera, q_imu, None) is False


@pytest.mark.unit
def test_the_mounting_is_remembered_for_the_next_night(tmp_path):
    scope, learn = Scope("+z-y+x"), learner(tmp_path)
    for alt, az in TOUR:
        learn.observe(*scope.at(alt, az))
    assert learn.mount == "+z-y+x"
    tomorrow = learner(tmp_path)
    assert tomorrow.ready and tomorrow.mount == "+z-y+x" and tomorrow.moves_seen == 0
    status = sn_imu.read_json(tmp_path / "status.json")
    assert status["state"] == "ready" and status["mount"] == "+z-y+x"


@pytest.mark.unit
def test_a_sensor_refitted_another_way_is_noticed_and_relearned(tmp_path):
    scope, learn = Scope("-y+z-x"), learner(tmp_path)
    for alt, az in TOUR:
        learn.observe(*scope.at(alt, az))
    assert learn.mount == "-y+z-x"
    # The case is rebuilt with the sensor turned half-way round
    rebuilt = Scope("+y+z+x", seed=5)
    again = learner(tmp_path)
    assert again.mount == "-y+z-x"
    changes = [again.observe(*rebuilt.at(alt, az)) for alt, az in TOUR + TOUR[::-1]]
    assert again.mount == "+y+z+x" and changes.count(True) == 1
    assert learner(tmp_path).mount == "+y+z+x"


@pytest.mark.unit
def test_a_damaged_or_unknown_stored_mounting_is_ignored(tmp_path):
    (tmp_path / "mount.json").write_text("{not json")
    assert not learner(tmp_path).ready
    (tmp_path / "mount.json").write_text('{"mount": "sideways"}')
    assert not learner(tmp_path).ready


@pytest.mark.unit
def test_the_learned_mounting_makes_pifinders_dead_reckoning_right(tmp_path):
    """The point of it all: with the learned rotation, PiFinder's own
    dead-reckoning predicts where the camera went from the sensor alone."""
    scope, learn = Scope("-y+z-x"), learner(tmp_path)
    for alt, az in TOUR:
        learn.observe(*scope.at(alt, az))
    idr = ImuDeadReckoning("right")
    idr.q_imu2cam = learn.q_imu2cam
    camera, q_imu, _ = scope.at(35, 120)
    idr.solve(camera, camera, q_imu)
    truth, q_imu, _ = scope.at(52, 171)
    predicted, _ = idr.predict(q_imu)
    off = qt.get_quat_angular_diff(
        qt.radec2q_eq(predicted.ra, predicted.dec, predicted.roll),
        qt.radec2q_eq(truth.ra, truth.dec, truth.roll),
    )
    assert np.rad2deg(off) < 0.01

    # ... and the mounting PiFinder would have assumed for this config gets
    # the same move badly wrong, which is why the sensor was left off.
    stock = ImuDeadReckoning("right")
    camera, q_imu, _ = scope.at(35, 120)
    stock.solve(camera, camera, q_imu)
    truth, q_imu, _ = scope.at(52, 171)
    predicted, _ = stock.predict(q_imu)
    off = qt.get_quat_angular_diff(
        qt.radec2q_eq(predicted.ra, predicted.dec, predicted.roll),
        qt.radec2q_eq(truth.ra, truth.dec, truth.roll),
    )
    assert np.rad2deg(off) > 10


# --------------------------------------------------------------------------- #
# The summary the phone page shows
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_sensor_report_states(tmp_path):
    sensor, mount = tmp_path / "sensor.json", tmp_path / "mount.json"

    def report(enabled=True, has_sample=True, uptime=120.0):
        return sn_imu.sensor_report(
            enabled, has_sample, uptime, sensor, mount, now=10_000.0
        )

    assert report(enabled=False)["state"] == "off"
    assert report(has_sample=False)["state"] == "settling"
    assert report()["state"] == "learning"

    sn_imu.write_json(
        mount, {"state": "learning", "mount": None, "moves": 1, "time": 9_990.0}
    )
    assert report()["state"] == "learning" and report()["moves"] == 1
    sn_imu.write_json(
        mount, {"state": "ready", "mount": "-y+z-x", "moves": 4, "time": 9_995.0}
    )
    ready = report()
    assert ready["state"] == "ready" and ready["mount"] == "-y+z-x"

    sn_imu.write_json(
        sensor,
        {"found": True, "reads": 2000, "repaired": 460, "dropped": 4, "time": 9_999.0},
    )
    checks = report()["read_checks"]
    assert checks["repaired_pct"] == 23.0 and checks["dropped_pct"] == 0.2

    sn_imu.report_sensor_missing("No I2C device at address: 0x28", sensor)
    stale = sn_imu.read_json(sensor)
    stale["time"] = 9_999.0
    sn_imu.write_json(sensor, stale)
    assert report()["state"] == "missing"
    # A status file from before the last restart says nothing about this run
    stale["time"] = 9_000.0
    sn_imu.write_json(sensor, stale)
    assert report(uptime=30.0)["state"] == "ready"


# --------------------------------------------------------------------------- #
# Through the real integrator loop
# --------------------------------------------------------------------------- #
class LoopState:
    """Just enough shared state to run ``integrator.integrator`` in-process.
    ``power_state`` is called once per pass, so it doubles as the script's
    clock: each pass plays the next step, and the script ending stops the loop
    the way a vanished main process does (EOFError)."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.sample = None
        self.published = []
        self.passes = 0

    def power_state(self):
        if not self.steps:
            raise EOFError
        self.passes += 1
        self.steps.pop(0)(self)
        return 1

    def imu(self):
        return self.sample

    def set_solution(self, estimate):
        self.published.append((self.passes, estimate))

    def location(self):
        return None

    def datetime(self):
        return None

    def __getattr__(self, name):  # anything else the loop pokes at
        raise AttributeError(name)


def run_integrator(monkeypatch, tmp_path, steps, solver_queue):
    from PiFinder import config, integrator

    monkeypatch.setattr(config.utils, "data_dir", tmp_path)
    monkeypatch.setattr(sn_imu, "MOUNT_STATUS_PATH", tmp_path / "mount_status.json")
    monkeypatch.setattr(integrator.MultiprocLogging, "configurer", lambda queue: None)
    monkeypatch.setattr(
        integrator.state_utils, "sleep_for_framerate", lambda s: s.power_state()
    )
    state = LoopState(steps)
    integrator.integrator(state, solver_queue, console_queue=None, log_queue=None)
    return state


def loop_script(scope, tour, solver_queue):
    """For each stop on the tour: a solved frame, then the telescope pushed
    2 degrees further with only the sensor to say so."""
    from PiFinder.types.positioning import ImuSample, Pointing, SuccessfulSolve

    import time

    # The loop only publishes estimates newer than its own start
    scope.clock = time.time() + 5.0
    truths = {}
    steps = []

    def solved(alt, az):
        def step(state):
            camera, q_imu, when = scope.at(alt, az)
            pointing = Pointing(
                RA=float(np.rad2deg(camera.ra)) % 360,
                Dec=float(np.rad2deg(camera.dec)),
                Roll=float(np.rad2deg(camera.roll)),
            )
            state.sample = ImuSample(quat=q_imu, timestamp=when, status=3, moving=False)
            solver_queue.put(
                SuccessfulSolve(
                    camera=pointing,
                    aligned=pointing,
                    imu_anchor=q_imu,
                    last_solve_attempt=when,
                    last_solve_success=when,
                )
            )

        return step

    def pushed(alt, az):
        def step(state):
            camera, q_imu, when = scope.at(alt, az, seconds=1.0)
            state.sample = ImuSample(quat=q_imu, timestamp=when, status=3, moving=True)
            truths[state.passes] = camera

        return step

    for alt, az in tour:
        steps += [
            solved(alt, az),
            lambda state: None,
            pushed(alt + 1.5, az + 2.0),
            lambda state: None,
        ]
    return steps, truths


@pytest.mark.unit
def test_the_integrator_holds_the_sensor_back_until_the_mounting_is_learned(
    monkeypatch, tmp_path
):
    import queue as queue_module

    solver_queue = queue_module.Queue()
    scope = Scope("-y+z-x")
    steps, truths = loop_script(scope, TOUR, solver_queue)
    state = run_integrator(monkeypatch, tmp_path, steps, solver_queue)

    by_sensor = [(n, e) for n, e in state.published if e.solve_source.value == "IMU"]
    by_camera = [(n, e) for n, e in state.published if e.solve_source.value == "CAM"]
    assert len(by_camera) == len(TOUR)
    # Stops 1 and 2 give one move, stop 3 the second: learned at the third
    # solve, so only the pushes after stops 3, 4, 5 and 6 are followed.
    assert len(by_sensor) == len(TOUR) - 2, [n for n, _ in by_sensor]
    assert min(n for n, _ in by_sensor) > by_camera[2][0]
    for passes, estimate in by_sensor:
        truth = truths[passes]
        got = estimate.pointing.camera.estimate
        off = qt.get_quat_angular_diff(
            qt.radec2q_eq(
                np.deg2rad(got.RA), np.deg2rad(got.Dec), np.deg2rad(got.Roll)
            ),
            qt.radec2q_eq(truth.ra, truth.dec, truth.roll),
        )
        assert (
            np.rad2deg(off) < 0.01
        ), f"pass {passes}: {np.rad2deg(off):.3f} degrees out"
    assert sn_imu.read_json(tmp_path / "starnudge_imu_mount.json")["mount"] == "-y+z-x"

    # The next night it is known from the start: every push is followed
    solver_queue = queue_module.Queue()
    steps, truths = loop_script(Scope("-y+z-x", seed=3), TOUR, solver_queue)
    state = run_integrator(monkeypatch, tmp_path, steps, solver_queue)
    assert len([e for _, e in state.published if e.solve_source.value == "IMU"]) == len(
        TOUR
    )


@pytest.mark.unit
def test_a_stock_pifinder_config_never_builds_the_learner(monkeypatch, tmp_path):
    import json
    import queue as queue_module

    # A PiFinder's own config has no "imu_mount": its mounting table is used
    # from the first solve, exactly as before this change.
    (tmp_path / "config.json").write_text(json.dumps({"imu_mount": None}))
    solver_queue = queue_module.Queue()
    steps, _ = loop_script(Scope("-y+z-x"), TOUR[:2], solver_queue)
    state = run_integrator(monkeypatch, tmp_path, steps, solver_queue)
    assert len([e for _, e in state.published if e.solve_source.value == "IMU"]) == 2
    assert not (tmp_path / "starnudge_imu_mount.json").exists()


# --------------------------------------------------------------------------- #
# Through the real sensor reader, with a stand-in for the chip
# --------------------------------------------------------------------------- #
class FakeChip:
    """Stands in for adafruit_bno055.BNO055_I2C: hands out scripted readings."""

    script: list = []
    starts_to_fail = 0

    def __init__(self, i2c):
        if FakeChip.starts_to_fail > 0:
            FakeChip.starts_to_fail -= 1
            raise RuntimeError("bad chip id (20 != a0)")
        self.mode = None
        self.reads = 0

    @property
    def calibration_status(self):
        return (3, 3, 3, 3)

    @property
    def quaternion(self):
        self.reads += 1
        value = FakeChip.script.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture
def imu_pi(monkeypatch, tmp_path):
    """PiFinder's real sensor reader, imported with stand-ins for the two
    hardware libraries (which only exist on a Raspberry Pi)."""
    import importlib
    import sys
    import types

    from PiFinder import config

    monkeypatch.setattr(config.utils, "data_dir", tmp_path)
    monkeypatch.setattr(sn_imu, "SENSOR_STATUS_PATH", tmp_path / "sensor.json")
    board = types.ModuleType("board")
    board.I2C = lambda: object()
    chip = types.ModuleType("adafruit_bno055")
    chip.BNO055_I2C = FakeChip
    chip.IMUPLUS_MODE = 0x08
    chip.NDOF_MODE = 0x0C
    monkeypatch.setitem(sys.modules, "board", board)
    monkeypatch.setitem(sys.modules, "adafruit_bno055", chip)
    monkeypatch.delitem(sys.modules, "PiFinder.imu_pi", raising=False)
    module = importlib.import_module("PiFinder.imu_pi")
    FakeChip.script, FakeChip.starts_to_fail = [], 0
    yield module
    sys.modules.pop("PiFinder.imu_pi", None)


def sample(imu, module):
    imu.last_sample_time = 0.0  # do not wait out the 30 Hz throttle
    imu.update()
    return tuple(imu.avg_quat)


@pytest.mark.unit
def test_the_sensor_reader_uses_the_read_check(imu_pi):
    imu = imu_pi.Imu()
    assert imu._read_check is not None, "StarNudge's default config turns it on"
    moved = unit(0.69, 0.02, 0.015, 0.72)
    FakeChip.script = [
        REST,
        REST,  # first reading, confirmed
        flip_bit7(REST, 0, high=True),  # top bit wrong: put right from the read
        flip_bit7(REST, 1, high=False),
        REST,  # low bit, near-zero part: re-read
        OSError("Remote I/O error"),  # the bus fails outright
        moved,
        moved,  # the telescope really moves
    ]
    assert sample(imu, imu_pi) == REST
    assert sample(imu, imu_pi) == REST
    assert sample(imu, imu_pi) == REST
    assert sample(imu, imu_pi) == REST, "a failed read keeps the last good value"
    assert sample(imu, imu_pi) == moved
    assert FakeChip.script == []
    checks = imu._read_check
    assert checks.repaired == 2 and checks.errors == 1 and checks.dropped == 1


@pytest.mark.unit
def test_without_the_setting_the_sensor_is_read_exactly_as_pifinder_does(
    imu_pi, tmp_path
):
    import json

    (tmp_path / "config.json").write_text(json.dumps({"imu_read_check": False}))
    imu = imu_pi.Imu()
    assert imu._read_check is None
    bad = flip_bit7(REST, 0, high=False)
    FakeChip.script = [REST, bad]
    assert sample(imu, imu_pi) == REST
    # One read per sample, and PiFinder's own filter is what drops the bad one
    assert sample(imu, imu_pi) == REST
    assert FakeChip.script == [] and imu.sensor.reads == 2


class StopLoop(Exception):
    pass


class OneShotState:
    def __init__(self):
        self.samples = []

    def set_imu(self, sample):
        self.samples.append(sample)
        raise StopLoop


@pytest.mark.unit
def test_a_misread_at_start_up_is_tried_again(imu_pi, monkeypatch, tmp_path):
    import queue as queue_module

    monkeypatch.setattr(imu_pi.MultiprocLogging, "configurer", lambda queue: None)
    monkeypatch.setattr(imu_pi.time, "sleep", lambda seconds: None)
    FakeChip.starts_to_fail = 2  # two bad starts, third works
    FakeChip.script = [REST] * 40
    console, state = queue_module.Queue(), OneShotState()
    with pytest.raises(StopLoop):
        imu_pi.imu_monitor(state, console, None)
    said = []
    while not console.empty():
        said.append(console.get_nowait())
    assert not [m for m in said if "Error" in m or "DEGRADED" in m], said
    assert state.samples and state.samples[0].status == 3
    assert (
        not (tmp_path / "sensor.json").exists()
        or sn_imu.read_json(tmp_path / "sensor.json")["found"]
    )


@pytest.mark.unit
def test_a_sensor_that_never_answers_is_reported_as_missing(
    imu_pi, monkeypatch, tmp_path
):
    import queue as queue_module

    monkeypatch.setattr(imu_pi.MultiprocLogging, "configurer", lambda queue: None)
    calls = {"n": 0}

    def sleep(seconds):
        calls["n"] += 1
        if calls["n"] > 6:
            raise StopLoop

    monkeypatch.setattr(imu_pi.time, "sleep", sleep)
    FakeChip.starts_to_fail = 99
    console = queue_module.Queue()
    with pytest.raises(StopLoop):
        imu_pi.imu_monitor(OneShotState(), console, None)
    assert FakeChip.starts_to_fail == 96, "three attempts, no more"
    assert console.get_nowait().startswith("IMU: Error starting physical IMU")
    report = sn_imu.read_json(tmp_path / "sensor.json")
    assert report["found"] is False and "chip id" in report["error"]
