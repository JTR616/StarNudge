"""StarNudge Wi-Fi: the saved mode, the fallback to the access point when no
known network is found at power-on, and the switch for the phone page.

Nothing here touches a real network: the mode file, the two state files, the
address probe, the clock and the system layer are all stand-ins. What the Pi
itself does when the mode changes (the switch scripts, hostapd, the reboot)
is not exercised by these tests.
"""

import json
import os
import socket
import threading

import pytest

from PiFinder import starnudge_wifi as wifi


class FakePi:
    """Stands in for the Pi: a mode file that the switch scripts rewrite, a
    reboot that clears what does not survive one, and a network that is
    there or is not."""

    def __init__(self, tmp_path, mode="Client", network=False, switch_works=True):
        self.mode_file = str(tmp_path / "wifi_status.txt")
        self.live_file = str(tmp_path / "live.json")
        self.marker_file = str(tmp_path / "marker.json")
        self.calls = []
        self.network = network
        self.switch_works = switch_works
        self.uptime = 30.0
        self.now = 0.0
        self.set_mode(mode)

    # -- the system layer (what sys_utils offers) --
    def go_wifi_ap(self):
        self.calls.append("ap")
        if self.switch_works:
            self.set_mode("AP")

    def go_wifi_cli(self):
        self.calls.append("client")
        if self.switch_works:
            self.set_mode("Client")

    def restart_system(self):
        self.calls.append("reboot")

    def shutdown(self):
        self.calls.append("shutdown")

    # -- the world --
    def set_mode(self, mode):
        with open(self.mode_file, "w") as out:
            out.write(mode)

    def mode(self):
        return wifi.saved_mode(self.mode_file)

    def address(self):
        return "192.168.1.50" if self.network else ""

    def sleep(self, seconds):
        self.now += seconds

    def reboot(self):
        """What a reboot does to the files: the live one is in memory."""
        if os.path.exists(self.live_file):
            os.remove(self.live_file)
        self.calls = []
        self.now = 0.0

    def fallback(self):
        return wifi.Fallback(
            sys_utils=self,
            live_file=self.live_file,
            marker_file=self.marker_file,
            mode_file=self.mode_file,
            address=self.address,
            uptime=lambda: self.uptime,
            sleep=self.sleep,
            clock=lambda: self.now,
        )

    def start(self):
        """One start of the program: the quick part, then the wait if asked."""
        fallback = self.fallback()
        found = fallback.at_startup()
        return fallback.watch() if found == "watch" else found

    def marker(self):
        if not os.path.exists(self.marker_file):
            return None
        with open(self.marker_file) as stored:
            return json.load(stored)

    def in_fallback(self):
        return wifi.fallback_active(self.marker_file, self.mode_file)


# --------------------------------------------------------------------------- #
# The small readers
# --------------------------------------------------------------------------- #


@pytest.mark.unit
@pytest.mark.parametrize(
    "content, expected",
    [("AP", "AP"), ("Client", "Client"), ("Client\n", "Client"), ("", ""), ("x", "")],
)
def test_the_saved_mode_is_ap_client_or_nothing(tmp_path, content, expected):
    path = tmp_path / "wifi_status.txt"
    path.write_text(content)
    assert wifi.saved_mode(str(path)) == expected


@pytest.mark.unit
def test_no_mode_file_is_no_mode_not_an_error(tmp_path):
    missing = str(tmp_path / "missing")
    assert wifi.saved_mode(missing) == ""
    assert wifi.live_state(missing) == ""
    assert wifi.marker_state(missing) == ""
    assert wifi.fallback_active(missing, missing) is False


@pytest.mark.unit
@pytest.mark.parametrize(
    "content", ["", "not json", "[1, 2]", '{"state": 5}', "{}", '{"state": "x"}']
)
def test_a_damaged_marker_is_never_a_fallback(tmp_path, content):
    pi = FakePi(tmp_path, mode="AP")
    with open(pi.marker_file, "w") as out:
        out.write(content)
    assert pi.in_fallback() is False
    assert pi.start() == "access-point"


@pytest.mark.unit
def test_a_fallback_is_an_access_point_with_the_marker_and_nothing_else(tmp_path):
    pi = FakePi(tmp_path, mode="AP")
    assert pi.in_fallback() is False
    for state in ("pending", "fallback"):
        with open(pi.marker_file, "w") as out:
            json.dump({"state": state}, out)
        pi.set_mode("AP")
        assert pi.in_fallback() is True
        pi.set_mode("Client")
        assert pi.in_fallback() is False, "Client mode is never a fallback"


class _Probe:
    """A socket that reports the given address, or fails to find a route."""

    answer = ""
    closed = 0

    def __init__(self, *args):
        pass

    def connect(self, where):
        if not _Probe.answer:
            raise OSError(101, "Network is unreachable")

    def getsockname(self):
        return (_Probe.answer, 54321)

    def close(self):
        _Probe.closed += 1


@pytest.mark.unit
@pytest.mark.parametrize(
    "seen, expected",
    [
        ("192.168.1.50", "192.168.1.50"),
        ("10.0.0.7", "10.0.0.7"),
        ("172.20.10.3", "172.20.10.3"),
        ("", ""),  # no route: not on any network
        ("169.254.12.9", ""),  # joined, but the network gave no address
        ("127.0.0.1", ""),
        ("0.0.0.0", ""),
    ],
)
def test_only_a_real_network_address_counts_as_connected(monkeypatch, seen, expected):
    _Probe.answer, _Probe.closed = seen, 0
    monkeypatch.setattr(wifi.socket, "socket", _Probe)
    assert wifi.network_address() == expected
    assert _Probe.closed == 1


@pytest.mark.unit
def test_the_real_probe_sends_nothing_and_does_not_raise():
    # Whatever this machine's network is, the answer is a string
    assert isinstance(wifi.network_address(), str)
    assert socket.socket is not _Probe


@pytest.mark.unit
@pytest.mark.parametrize(
    "uptime, expected",
    [(None, 90.0), (0.0, 90.0), (30.0, 60.0), (70.0, 20.0), (89.0, 20.0), (5000, 20.0)],
)
def test_a_network_gets_until_90_seconds_after_power_on(uptime, expected):
    assert wifi.seconds_to_wait(uptime) == expected


# --------------------------------------------------------------------------- #
# The fallback, one start at a time
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_in_access_point_mode_nothing_is_done(tmp_path):
    pi = FakePi(tmp_path, mode="AP")
    assert pi.start() == "access-point"
    assert pi.calls == [] and pi.mode() == "AP"
    assert not os.path.exists(pi.live_file) and pi.marker() is None


@pytest.mark.unit
def test_without_a_mode_file_nothing_is_done(tmp_path):
    pi = FakePi(tmp_path)
    os.remove(pi.mode_file)
    assert pi.start() == "unknown"
    assert pi.calls == []


@pytest.mark.unit
def test_a_network_that_is_there_means_no_fallback(tmp_path):
    pi = FakePi(tmp_path, network=True)
    assert pi.start() == "connected"
    assert pi.calls == [] and pi.mode() == "Client"
    assert wifi.live_state(pi.live_file) == "connected"
    assert pi.now == 0.0, "no waiting when the network is already there"


@pytest.mark.unit
def test_a_network_that_turns_up_during_the_wait_means_no_fallback(tmp_path):
    pi = FakePi(tmp_path)
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        pi.now += seconds
        if len(naps) == 9:  # 27 seconds in
            pi.network = True

    fallback = pi.fallback()
    fallback.sleep = sleep
    assert fallback.at_startup() == "watch"
    assert fallback.watch() == "connected"
    assert naps == [3.0] * 9 and pi.calls == []


@pytest.mark.unit
def test_no_network_switches_to_the_access_point_and_reboots(tmp_path):
    pi = FakePi(tmp_path)
    assert pi.start() == "falling-back"
    # The mode is saved before the reboot is asked for
    assert pi.calls == ["ap", "reboot"]
    assert pi.mode() == "AP"
    assert pi.marker() == {"state": "pending", "attempts": 1}
    # 30 s after power-on when it started looking: it waited the other 60
    assert 60.0 <= pi.now <= 63.0


@pytest.mark.unit
def test_a_program_that_starts_late_still_looks_for_20_seconds(tmp_path):
    pi = FakePi(tmp_path)
    pi.uptime = 400.0
    assert pi.start() == "falling-back"
    assert 20.0 <= pi.now <= 23.0


@pytest.mark.unit
def test_after_a_fallback_it_is_an_access_point_and_remembers_why(tmp_path):
    pi = FakePi(tmp_path)
    assert pi.start() == "falling-back"
    pi.reboot()

    assert pi.start() == "fallback"
    assert pi.calls == [], "nothing is switched and nothing reboots again"
    assert pi.mode() == "AP", "the saved mode is the one it is running in"
    assert pi.marker() == {"state": "fallback"} and pi.in_fallback() is True

    # The software restarting, and later power-ons, change nothing by themselves
    assert pi.start() == "fallback"
    pi.reboot()
    assert pi.start() == "fallback"
    assert pi.calls == [] and pi.mode() == "AP" and pi.in_fallback() is True


@pytest.mark.unit
def test_it_is_decided_once_per_boot(tmp_path):
    """The network dropping out later, or the software restarting, must not
    send a working device off to reboot."""
    pi = FakePi(tmp_path, network=True)
    assert pi.start() == "connected"
    pi.network = False
    for _ in range(3):
        assert pi.start() == "settled"
    assert pi.calls == [] and pi.mode() == "Client"


@pytest.mark.unit
def test_a_switch_that_does_not_take_is_tried_twice_then_left_alone(tmp_path):
    """No reboot loop: if the device keeps coming back in Client mode the
    fallback stops, and starts working again once a network has been seen."""
    pi = FakePi(tmp_path, switch_works=False)
    assert pi.start() == "falling-back"
    assert pi.marker() == {"state": "pending", "attempts": 1}
    pi.reboot()
    assert pi.start() == "falling-back"
    assert pi.marker() == {"state": "pending", "attempts": 2}
    pi.reboot()
    for _ in range(4):
        assert pi.start() == "gave-up"
        assert pi.calls == [], "no third reboot"
        assert wifi.live_state(pi.live_file) == "failed"
        pi.reboot()

    # Seen on a network again: the count is cleared
    pi.network = True
    assert pi.start() == "connected" and pi.marker() is None
    pi.reboot()
    pi.network, pi.switch_works = False, True
    assert pi.start() == "falling-back"
    assert pi.marker() == {"state": "pending", "attempts": 1}


@pytest.mark.unit
def test_a_power_cut_between_marking_and_switching_costs_one_attempt(tmp_path):
    pi = FakePi(tmp_path)
    with open(pi.marker_file, "w") as out:
        json.dump({"state": "pending", "attempts": 1}, out)  # the switch never ran
    assert pi.start() == "falling-back"
    assert pi.marker() == {"state": "pending", "attempts": 2}
    assert pi.calls == ["ap", "reboot"]
    pi.reboot()
    assert pi.start() == "fallback" and pi.mode() == "AP"


@pytest.mark.unit
def test_a_switch_script_that_fails_does_not_reboot(tmp_path):
    pi = FakePi(tmp_path)

    def broken():
        pi.calls.append("ap")
        raise RuntimeError("sudo: a password is required")

    pi.go_wifi_ap = broken
    assert pi.start() == "switch-failed"
    assert pi.calls == ["ap"], "no reboot into the same dead end"
    assert wifi.live_state(pi.live_file) == "failed"
    # And it is not tried again and again by a restarting program
    assert pi.start() == "settled"


@pytest.mark.unit
def test_a_reboot_that_fails_leaves_the_access_point_for_the_next_power_on(tmp_path):
    pi = FakePi(tmp_path)

    def broken():
        raise RuntimeError("shutdown: not permitted")

    pi.restart_system = broken
    assert pi.start() == "switch-failed"
    assert pi.mode() == "AP"
    pi.reboot()  # the user pulls the plug
    assert pi.start() == "fallback"


@pytest.mark.unit
def test_an_unwritable_marker_does_not_stop_the_fallback(tmp_path):
    pi = FakePi(tmp_path)
    pi.marker_file = str(tmp_path / "no-such-folder" / "marker.json")
    assert pi.start() == "falling-back"
    assert pi.calls == ["ap", "reboot"]
    pi.reboot()
    # Without the marker it is simply an access point from now on
    assert pi.start() == "access-point"


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    ["", "junk", "[]", '{"state": "pending", "attempts": "many"}', '{"attempts": 9}'],
)
def test_a_damaged_marker_counts_as_no_attempts(tmp_path, content):
    pi = FakePi(tmp_path)
    with open(pi.marker_file, "w") as out:
        out.write(content)
    assert pi.start() == "falling-back"
    assert pi.marker() == {"state": "pending", "attempts": 1}


@pytest.mark.unit
def test_a_leftover_fallback_marker_in_client_mode_does_no_harm(tmp_path):
    """Someone switched to Client on PiFinder's own Network page during a
    fallback: that page knows nothing of the marker."""
    pi = FakePi(tmp_path, network=True)
    with open(pi.marker_file, "w") as out:
        json.dump({"state": "fallback"}, out)
    assert pi.in_fallback() is False
    assert pi.start() == "connected" and pi.marker() is None

    pi.reboot()
    with open(pi.marker_file, "w") as out:
        json.dump({"state": "fallback"}, out)
    pi.network = False
    assert pi.start() == "falling-back"
    assert pi.marker() == {"state": "pending", "attempts": 1}


# --------------------------------------------------------------------------- #
# Shutting down from the page after a fallback
# --------------------------------------------------------------------------- #


class FakeNetwork:
    networks = [{"ssid": "Observatory"}, {"ssid": "DarkSite"}]
    ssid = "Observatory"
    ap_name = "StarNudgeAP"

    def get_wifi_networks(self):
        return FakeNetwork.networks

    def get_connected_ssid(self):
        return FakeNetwork.ssid

    def get_ap_name(self):
        return FakeNetwork.ap_name


@pytest.fixture
def page_pi(tmp_path, monkeypatch):
    """The module pointed at a fake Pi, the way the web server uses it."""
    pi = FakePi(tmp_path, mode="Client", network=True)
    pi.Network = FakeNetwork
    monkeypatch.setattr(FakeNetwork, "networks", list(FakeNetwork.networks))
    monkeypatch.setattr(FakeNetwork, "ssid", "Observatory")
    monkeypatch.setattr(FakeNetwork, "ap_name", "StarNudgeAP")
    monkeypatch.setattr(wifi, "SAVED_MODE_FILE", pi.mode_file)
    monkeypatch.setattr(wifi, "LIVE_FILE", pi.live_file)
    monkeypatch.setattr(wifi, "MARKER_FILE", pi.marker_file)
    monkeypatch.setattr(wifi, "network_address", pi.address)
    return pi


def _into_fallback(pi):
    pi.network = False
    assert pi.start() == "falling-back"
    pi.reboot()
    assert pi.start() == "fallback"
    pi.calls = []


@pytest.mark.unit
def test_a_shutdown_from_the_page_makes_the_next_start_look_again(page_pi):
    _into_fallback(page_pi)
    assert wifi.before_shutdown(page_pi) is True
    assert page_pi.calls == ["client"] and page_pi.mode() == "Client"
    assert page_pi.marker() is None

    # Next power-on at the observatory: it joins
    page_pi.reboot()
    page_pi.network = True
    assert page_pi.start() == "connected" and page_pi.calls == []


@pytest.mark.unit
def test_night_after_night_without_a_network_it_falls_back_each_time(page_pi):
    for night in range(3):
        _into_fallback(page_pi)
        assert wifi.before_shutdown(page_pi) is True, night
        page_pi.reboot()
        assert page_pi.marker() is None


@pytest.mark.unit
def test_pulling_the_plug_after_a_fallback_leaves_an_access_point(page_pi):
    _into_fallback(page_pi)
    page_pi.reboot()  # no shutdown from the page
    assert page_pi.start() == "fallback"
    assert page_pi.mode() == "AP" and page_pi.calls == []
    assert wifi.status(page_pi)["fallback"] is True, "and the page still says why"


@pytest.mark.unit
def test_an_ordinary_shutdown_changes_no_wifi_setting(page_pi):
    # Client mode, on a network
    assert wifi.before_shutdown(page_pi) is False
    # An access point the user chose
    page_pi.set_mode("AP")
    assert wifi.before_shutdown(page_pi) is False
    assert page_pi.calls == [] and page_pi.mode() == "AP"


@pytest.mark.unit
def test_with_no_network_saved_a_shutdown_leaves_it_an_access_point(page_pi):
    """Nothing to look for, so looking again would only cost two reboots."""
    _into_fallback(page_pi)
    FakeNetwork.networks = []
    assert wifi.before_shutdown(page_pi) is False
    assert page_pi.calls == [] and page_pi.mode() == "AP"
    assert page_pi.in_fallback() is True


@pytest.mark.unit
def test_a_shutdown_goes_ahead_even_if_client_mode_cannot_be_saved(page_pi):
    _into_fallback(page_pi)

    def broken():
        raise RuntimeError("sudo: a password is required")

    page_pi.go_wifi_cli = broken
    assert wifi.before_shutdown(page_pi) is False  # and does not raise
    assert page_pi.mode() == "AP" and page_pi.in_fallback() is True

    def no_network_class():
        raise FileNotFoundError("wifi_status.txt")

    page_pi.Network = no_network_class
    assert wifi.before_shutdown(page_pi) is False


# --------------------------------------------------------------------------- #
# start(): what the main program calls
# --------------------------------------------------------------------------- #


class _Recorded:
    def __init__(self, found, fail=False):
        self.found, self.fail = found, fail
        self.watched = threading.Event()
        self.thread = None

    def at_startup(self):
        if self.fail:
            raise RuntimeError("boom")
        return self.found

    def watch(self):
        self.thread = threading.current_thread()
        self.watched.set()
        raise RuntimeError("a watch that goes wrong must not be heard of")


@pytest.mark.unit
def test_start_waits_in_the_background_and_only_in_client_mode():
    for found in ("settled", "fallback", "access-point", "unknown"):
        quiet = _Recorded(found)
        assert wifi.start(quiet) == found
        assert not quiet.watched.wait(0.05)

    busy = _Recorded("watch")
    assert wifi.start(busy) == "watch"
    assert busy.watched.wait(2.0)
    assert busy.thread is not threading.main_thread() and busy.thread.daemon


@pytest.mark.unit
def test_start_never_raises():
    assert wifi.start(_Recorded("watch", fail=True)) == "error"


@pytest.mark.unit
def test_the_default_config_turns_the_fallback_on_and_a_stock_one_does_not():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "..", "..", "default_config.json")) as source:
        assert json.load(source)["wifi_fallback"] is True
    with open(os.path.join(here, "..", "PiFinder", "main.py")) as source:
        assert 'cfg.get_option("wifi_fallback", False)' in source.read()


# --------------------------------------------------------------------------- #
# For the phone page: status and switch
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_status_in_client_mode_names_the_network(page_pi):
    assert wifi.status(page_pi) == {
        "available": True,
        "mode": "Client",
        "fallback": False,
        "ssid": "Observatory",
        "address": "192.168.1.50",
        "ap_name": "StarNudgeAP",
        "saved": 2,
        "host": socket.gethostname(),
    }


@pytest.mark.unit
def test_status_in_access_point_mode(page_pi):
    page_pi.set_mode("AP")
    report = wifi.status(page_pi)
    assert report["mode"] == "AP" and report["fallback"] is False
    assert report["ssid"] == "" and report["address"] == ""
    assert report["ap_name"] == "StarNudgeAP" and report["saved"] == 2


@pytest.mark.unit
def test_status_during_a_fallback_says_so(page_pi):
    _into_fallback(page_pi)
    report = wifi.status(page_pi)
    assert report["mode"] == "AP" and report["fallback"] is True
    assert report["ssid"] == "" and report["address"] == ""


@pytest.mark.unit
def test_status_where_there_is_no_wifi_to_set(page_pi):
    os.remove(page_pi.mode_file)
    report = wifi.status(page_pi)
    assert report["available"] is False and report["mode"] is None


@pytest.mark.unit
def test_status_survives_a_system_layer_that_knows_nothing(page_pi):
    class Unhelpful:
        def get_wifi_networks(self):
            return ""  # what the development stand-in returns

        def get_connected_ssid(self):
            return "UNKN"

        def get_ap_name(self):
            return "UNKN"

    page_pi.Network = Unhelpful
    report = wifi.status(page_pi)
    assert report["saved"] == 0 and report["ssid"] == ""
    assert report["ap_name"] == "StarNudgeAP"

    def broken():
        raise FileNotFoundError("wifi_status.txt")

    page_pi.Network = broken
    assert wifi.status(page_pi)["available"] is True


@pytest.mark.unit
def test_switching_to_the_access_point_saves_it_and_asks_for_a_reboot(page_pi):
    assert wifi.switch("AP", page_pi) == {
        "mode": "AP",
        "changed": True,
        "restart": True,
    }
    assert page_pi.calls == ["ap"] and page_pi.mode() == "AP"
    # Asking again changes nothing
    page_pi.calls = []
    assert wifi.switch("AP", page_pi) == {
        "mode": "AP",
        "changed": False,
        "restart": False,
    }
    assert page_pi.calls == []


@pytest.mark.unit
def test_switching_to_client_saves_it_and_asks_for_a_reboot(page_pi):
    page_pi.set_mode("AP")
    assert wifi.switch("Client", page_pi) == {
        "mode": "Client",
        "changed": True,
        "restart": True,
    }
    assert page_pi.calls == ["client"] and page_pi.mode() == "Client"
    page_pi.calls = []
    assert wifi.switch("Client", page_pi)["changed"] is False
    assert page_pi.calls == []


@pytest.mark.unit
def test_client_mode_is_refused_with_no_network_saved(page_pi):
    page_pi.set_mode("AP")
    FakeNetwork.networks = []
    with pytest.raises(ValueError, match="No Wi-Fi network is saved"):
        wifi.switch("Client", page_pi)
    assert page_pi.calls == [] and page_pi.mode() == "AP"


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["", "ap", "client", "Home", None, 3])
def test_only_the_two_modes_are_accepted(page_pi, mode):
    with pytest.raises(ValueError):
        wifi.switch(mode, page_pi)
    assert page_pi.calls == []


@pytest.mark.unit
def test_nothing_is_switched_where_there_is_no_wifi_to_set(page_pi):
    os.remove(page_pi.mode_file)
    with pytest.raises(ValueError, match="not available"):
        wifi.switch("AP", page_pi)
    assert page_pi.calls == []


@pytest.mark.unit
def test_staying_an_access_point_after_a_fallback_needs_no_reboot(page_pi):
    _into_fallback(page_pi)
    assert wifi.switch("AP", page_pi) == {
        "mode": "AP",
        "changed": True,
        "restart": False,
    }
    assert page_pi.calls == [], "it is an access point already: nothing to run"
    assert page_pi.mode() == "AP" and page_pi.marker() is None
    assert wifi.status(page_pi)["fallback"] is False
    # And it stays one: a shutdown no longer sends it looking
    assert wifi.before_shutdown(page_pi) is False
    page_pi.reboot()
    assert page_pi.start() == "access-point" and page_pi.calls == []


@pytest.mark.unit
def test_looking_again_after_a_fallback_is_a_switch_to_client(page_pi):
    _into_fallback(page_pi)
    assert wifi.switch("Client", page_pi) == {
        "mode": "Client",
        "changed": True,
        "restart": True,
    }
    assert page_pi.calls == ["client"] and page_pi.marker() is None
    page_pi.reboot()
    page_pi.network = True
    assert page_pi.start() == "connected"


@pytest.mark.unit
def test_choosing_a_mode_clears_an_old_marker(page_pi):
    with open(page_pi.marker_file, "w") as out:
        json.dump({"state": "pending", "attempts": 2}, out)
    wifi.switch("AP", page_pi)
    assert page_pi.marker() is None
    # So a chosen access point is not mistaken for a fallback next time
    page_pi.reboot()
    assert page_pi.start() == "access-point" and page_pi.mode() == "AP"
