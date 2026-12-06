"""StarNudge additions to the main program (field-readiness review)."""

import multiprocessing

import pytest

from PiFinder import main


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
