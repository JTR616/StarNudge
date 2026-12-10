"""StarNudge additions to the main program (field-readiness review)."""

import json
import multiprocessing
import os

import pytest

from PiFinder import main
from PiFinder import starnudge


def _exit_with(code):
    raise SystemExit(code)


@pytest.mark.unit
def test_web_server_watchdog_sees_a_dead_process_but_not_a_live_one():
    """With no screen the web server is the only way in; the main loop
    exits (for systemd to restart everything) once that process is gone."""
    crashed = multiprocessing.Process(target=_exit_with, args=(3,))
    crashed.start()
    crashed.join(10)
    assert main.web_server_has_died(crashed) is True

    event = multiprocessing.Event()
    alive = multiprocessing.Process(target=event.wait, args=(30,))
    alive.start()
    try:
        assert main.web_server_has_died(alive) is False
    finally:
        event.set()
        alive.join(10)


# --------------------------------------------------------------------------- #
# Restarting after a crash (audit finding F-03)
# --------------------------------------------------------------------------- #
class Proc:
    def __init__(self, exitcode=None):
        self.exitcode = exitcode


@pytest.mark.unit
def test_stopped_process_names_the_one_that_has_exited():
    running = {"Camera": Proc(), "Solver": Proc(), "Integrator": Proc()}
    assert main.stopped_process(running) is None
    assert main.stopped_process({}) is None

    killed = Proc(-9)
    name, process = main.stopped_process({"Camera": Proc(), "Solver": killed})
    assert name == "Solver" and process is killed
    # A clean exit is still an exit: nothing should leave while the device runs
    assert main.stopped_process({"Integrator": Proc(0)})[0] == "Integrator"
    # One that has already been given up on is not reported again
    both = {"Camera": Proc(1), "Solver": Proc(-11)}
    assert main.stopped_process(both, ignore={"Camera"})[0] == "Solver"
    assert main.stopped_process(both, ignore={"Camera", "Solver"}) is None


@pytest.mark.unit
def test_a_real_killed_process_is_seen(tmp_path):
    crashed = multiprocessing.Process(target=_exit_with, args=(7,))
    crashed.start()
    crashed.join(10)
    event = multiprocessing.Event()
    alive = multiprocessing.Process(target=event.wait, args=(30,))
    alive.start()
    try:
        name, process = main.stopped_process({"Camera": alive, "Solver": crashed})
        assert name == "Solver" and process.exitcode == 7
    finally:
        event.set()
        alive.join(10)


@pytest.mark.unit
def test_two_restarts_are_allowed_then_it_stays_up_to_report(tmp_path):
    from PiFinder import starnudge

    record = str(tmp_path / "watchdog.json")
    start = 1_000_000.0
    assert starnudge.restart_allowed("Camera", now=start, path=record) is True
    assert starnudge.restart_allowed("Camera", now=start + 70, path=record) is True
    # Third time in ten minutes: the fault is still there
    assert starnudge.restart_allowed("Camera", now=start + 140, path=record) is False
    assert starnudge.restart_allowed("Solver", now=start + 150, path=record) is False
    # Asking does not use up a turn
    assert starnudge.restart_allowed("Camera", now=start + 160, path=record) is False
    # Ten minutes after the first one, there is room again
    assert starnudge.restart_allowed("Camera", now=start + 601, path=record) is True
    assert starnudge.restart_allowed("Camera", now=start + 602, path=record) is False


@pytest.mark.unit
def test_the_restart_count_survives_whatever_is_in_its_file(tmp_path):
    from PiFinder import starnudge

    record = tmp_path / "watchdog.json"
    for rubbish in (
        "",
        "{not json",
        "[]",
        '{"restarts": "soon"}',
        '{"restarts": [[1, 2, 3], "x", null]}',
    ):
        record.write_text(rubbish)
        assert (
            starnudge.restart_allowed("Solver", now=5_000.0, path=str(record)) is True
        )
    # A clock that has since been set back does not count old entries forever
    record.write_text('{"restarts": [[9000.0, "Solver"], [9001.0, "Solver"]]}')
    assert starnudge.restart_allowed("Solver", now=5_000.0, path=str(record)) is True
    # Nowhere to keep the record: restart anyway
    missing = str(tmp_path / "no" / "such" / "folder" / "watchdog.json")
    assert starnudge.restart_allowed("Solver", now=5_000.0, path=missing) is True
    assert starnudge.restart_allowed("Solver", now=5_001.0, path=missing) is True


@pytest.mark.unit
def test_starnudge_turns_crash_restarts_on_and_a_stock_config_does_not(
    tmp_path, monkeypatch
):
    import json

    from PiFinder import config

    monkeypatch.setattr(config.utils, "data_dir", tmp_path)
    assert config.Config().get_option("restart_on_crash", False) is True
    (tmp_path / "config.json").write_text(json.dumps({"restart_on_crash": False}))
    assert config.Config().get_option("restart_on_crash", False) is False


class Reached(BaseException):
    """The solver got as far as its work loop."""


@pytest.mark.unit
@pytest.mark.parametrize(
    "failure",
    [
        PermissionError(13, "Permission denied"),
        OSError(12, "Cannot allocate memory"),
        FileExistsError(17, "File exists"),
    ],
)
def test_a_star_detector_that_cannot_start_does_not_end_the_solver(
    monkeypatch, failure
):
    """Before this, anything but a missing file or a bad value escaped and
    the solver process was gone until a restart."""
    from PiFinder import solver

    def cannot_start():
        raise failure

    class Commands:
        def get(self, block=False):
            raise Reached

    monkeypatch.setattr(solver.MultiprocLogging, "configurer", lambda queue: None)
    monkeypatch.setattr(solver.tetra3, "Tetra3", lambda path: object())
    monkeypatch.setattr(solver, "PFCedarDetectClient", cannot_start)
    with pytest.raises(Reached):
        solver.solver(None, None, None, None, None, Commands(), None, None)


# --------------------------------------------------------------------------- #
# Upstream's operating-system migration (audit finding F-09)
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_the_hidden_unlock_reads_the_starnudge_repository_not_pifinders(monkeypatch):
    from PiFinder import starnudge
    from PiFinder.ui import software

    assert software.UPDATE_MANIFEST_URL.startswith(starnudge.UPDATE_RAW_URL)
    assert software.MIGRATION_GATE_URL.startswith(starnudge.UPDATE_RAW_URL)
    assert "brickbots" not in software.UPDATE_MANIFEST_URL

    asked = []

    class NotFound:
        status_code = 404

    def get(url, timeout=None):
        asked.append(url)
        return NotFound()

    monkeypatch.setattr(software.requests, "get", get)
    # StarNudge publishes no manifest, so there is nothing to migrate to
    assert software._migration_version_info_from_manifest() is None
    assert asked and all("JTR616/StarNudge" in url for url in asked)


class _Answer:
    def __init__(self, stdout):
        self.stdout = stdout


@pytest.mark.unit
@pytest.mark.parametrize(
    "policy, expected",
    [
        ("on-failure\n", True),
        ("always\n", True),
        ("no\n", False),
        ("on-abnormal\n", False),
        ("on-success\n", False),
        ("", False),
    ],
)
def test_it_only_counts_on_systemd_when_systemd_will_restart(policy, expected):
    asked = []

    def run(command, **kwargs):
        asked.append((command, kwargs))
        return _Answer(policy)

    started_by_systemd = {"INVOCATION_ID": "0123abcd"}
    assert starnudge.systemd_will_restart(environ=started_by_systemd, run=run) is (
        expected
    )
    assert asked[0][0] == [
        "systemctl",
        "show",
        "pifinder",
        "--property=Restart",
        "--value",
    ]
    assert asked[0][1]["timeout"] == 10


@pytest.mark.unit
def test_started_by_hand_or_without_systemd_it_does_not_count_on_a_restart():
    import subprocess

    def unused(command, **kwargs):
        raise AssertionError("systemctl must not be asked")

    assert starnudge.systemd_will_restart(environ={}, run=unused) is False

    def missing(command, **kwargs):
        raise FileNotFoundError("systemctl")

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, 10)

    def refused(command, **kwargs):
        raise PermissionError("systemctl")

    started_by_systemd = {"INVOCATION_ID": "0123abcd"}
    for run in (missing, slow, refused):
        assert (
            starnudge.systemd_will_restart(environ=started_by_systemd, run=run) is False
        )
    # The sandbox these tests run in has no INVOCATION_ID of systemd's
    assert starnudge.systemd_will_restart(environ={"INVOCATION_ID": ""}) is False


@pytest.mark.unit
def test_a_stopped_process_only_ends_the_program_when_it_will_be_started_again(
    tmp_path,
):
    record = str(tmp_path / "watchdog.json")
    yes, no = (lambda: True), (lambda: False)

    # Nothing would start it again: stay up, and count nothing
    for moment in (1_000.0, 1_010.0, 1_020.0):
        assert (
            starnudge.restart_decision(
                "Camera", now=moment, path=record, will_restart=no
            )
            == "unsupervised"
        )
    assert not os.path.exists(record)

    # Supervised: twice, then stay up and report
    decisions = [
        starnudge.restart_decision("Camera", now=moment, path=record, will_restart=yes)
        for moment in (1_030.0, 1_100.0, 1_170.0)
    ]
    assert decisions == ["restart", "restart", "limit"]
    with open(record) as stored:
        assert len(json.load(stored)["restarts"]) == 2
