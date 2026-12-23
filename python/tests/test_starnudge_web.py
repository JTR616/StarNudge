"""Tests for the StarNudge phone interface (PiFinder.starnudge_web).

StarNudge has no screen, keypad or GPS; the phone page is how it gets the
time, an observing site, a target, focus and alignment. These tests pin the
pieces that decide what the user is told to do: which object a search
finds, what is offered "tonight" (never anything near the Sun), and that
the time / site / alignment the phone sends reach the rest of PiFinder in
the form it expects.
"""

import datetime
import io
import json
import time

import numpy as np
import pytest
from PIL import Image

from PiFinder import catalog_cache, config
from PiFinder import server as server_module
from PiFinder import starnudge, starnudge_web
from PiFinder.starnudge_web import (
    ObjectFinder,
    _is_common_name,
    angular_separation,
    parse_designation,
)


class RecordingQueue:
    def __init__(self):
        self.messages = []

    def put(self, message):
        self.messages.append(message)


class FakeLocation:
    def __init__(self, lock=True):
        self.lat = 38.9
        self.lon = -94.7
        self.altitude = 300.0
        self.lock = lock


class FakeState:
    """Just enough of SharedStateObj for the phone page."""

    def __init__(self):
        self.now = None
        self.where = None
        self.pixel = (256.0, 256.0)

    def datetime(self):
        return self.now

    def location(self):
        return self.where

    def solution(self):
        return None

    def solve_state(self):
        return False

    def target_pixel(self):
        return self.pixel

    def set_target_pixel(self, pixel):
        self.pixel = pixel


class FakeCamera:
    def __init__(self, image):
        self.image = image

    def copy(self):
        return self.image.copy()


NIGHT = datetime.datetime(2026, 12, 7, 3, 0, tzinfo=datetime.timezone.utc)  # 9 pm CST
NOON = datetime.datetime(2026, 12, 6, 18, 0, tzinfo=datetime.timezone.utc)  # noon CST


@pytest.fixture
def sn(monkeypatch, tmp_path):
    """A test client plus the queues and fake state behind it."""
    monkeypatch.setattr(config.utils, "data_dir", tmp_path)
    state = FakeState()
    gps_queue, ui_queue, camera_queue = (RecordingQueue() for _ in range(3))
    server = server_module.Server(
        gps_queue=gps_queue,
        ui_queue=ui_queue,
        shared_state=state,
        camera_command_queue=camera_queue,
    )
    server.app.testing = True

    class Kit:
        pass

    kit = Kit()
    kit.client = server.app.test_client()
    kit.server = server
    kit.web = server.starnudge
    kit.state = state
    kit.gps = gps_queue
    kit.ui = ui_queue
    kit.camera = camera_queue
    return kit


def located(kit, when=NIGHT):
    kit.state.now = when
    kit.state.where = FakeLocation()


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #


@pytest.mark.unit
@pytest.mark.parametrize(
    "text, expected",
    [
        ("m31", ("M", 31)),
        ("M 31", ("M", 31)),
        ("messier 13", ("M", 13)),
        ("NGC 7000", ("NGC", 7000)),
        ("ngc7000", ("NGC", 7000)),
        ("c 14", ("C", 14)),
        ("caldwell 14", ("C", 14)),
        ("sh2-155", ("Sh2", 155)),
        ("IC434", ("IC", 434)),
        ("orion nebula", None),
        ("vega", None),
        ("", None),
    ],
)
def test_parse_designation(text, expected):
    assert parse_designation(text) == expected


@pytest.mark.unit
def test_common_names_exclude_other_listings():
    assert _is_common_name("Andromeda Galaxy")
    assert _is_common_name("47 Tucanae")
    assert not _is_common_name("NGC 224")
    assert not _is_common_name("M31")
    assert not _is_common_name("H VIII 22")
    assert not _is_common_name("WDS J00568+3830")


@pytest.mark.unit
def test_angular_separation():
    assert angular_separation(10, 20, 10, 20) == pytest.approx(0)
    assert angular_separation(0, 0, 90, 0) == pytest.approx(90)
    assert angular_separation(0, 89, 180, 89) == pytest.approx(2)


# --------------------------------------------------------------------------- #
# Object search (real objects database)
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def finder():
    return ObjectFinder(excluded={"WDS"})


@pytest.mark.unit
def test_search_by_designation_finds_exactly_that_object(finder):
    results = finder.search("m31")
    assert [r["title"] for r in results] == ["M 31"]
    assert results[0]["name"] == "Andromeda Galaxy"
    assert results[0]["type"] == "Galaxy"
    assert results[0]["ra"] == pytest.approx(10.68, abs=0.05)
    assert results[0]["dec"] == pytest.approx(41.27, abs=0.05)


@pytest.mark.unit
def test_search_titles_by_the_catalog_typed(finder):
    # NGC 7000 is also Caldwell 20: show what the user asked for
    assert finder.search("ngc 7000")[0]["title"] == "NGC 7000"
    assert finder.search("c 20")[0]["title"] == "C 20"
    # "c 14" must not also return NGC 14, NGC 140, ... via the name search
    assert [r["title"] for r in finder.search("c 14")] == ["C 14"]


@pytest.mark.unit
def test_search_by_name(finder):
    titles = [r["title"] for r in finder.search("orion neb")]
    assert "M 42" in titles
    assert finder.search("vega")[0]["title"] == "Vega"
    assert finder.search("no such thing xyzzy") == []


@pytest.mark.unit
def test_excluded_catalog_is_not_searchable(finder):
    # WDS 5000 is listed in WDS and nowhere else
    assert finder.search("wds 5000") == []
    assert ObjectFinder(excluded=set()).search("wds 5000") != []


@pytest.mark.unit
def test_showpieces_are_messier_caldwell_and_named_stars(finder):
    catalogs = {r["catalog"] for r in finder.showpieces()}
    # Titles prefer M, then NGC/IC, so Caldwell objects appear under NGC/IC
    assert "M" in catalogs and "Str" in catalogs
    assert len(finder.showpieces()) > 250


# --------------------------------------------------------------------------- #
# Time and site
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_phone_time_is_forced_onto_the_device(sn):
    epoch_ms = NIGHT.timestamp() * 1000
    response = sn.client.post("/sn/time", json={"epoch_ms": epoch_ms})
    assert response.get_json() == {"set": True}
    kind, when = sn.gps.messages[-1]
    assert kind == "time_force"
    assert when == NIGHT


@pytest.mark.unit
def test_phone_time_is_left_alone_when_already_right(sn):
    sn.state.now = NIGHT
    response = sn.client.post("/sn/time", json={"epoch_ms": NIGHT.timestamp() * 1000})
    assert response.get_json() == {"set": False}
    assert sn.gps.messages == []


@pytest.mark.unit
@pytest.mark.parametrize("body", [{}, {"epoch_ms": "soon"}, {"epoch_ms": 1000}])
def test_bad_time_is_rejected_not_stored(sn, body):
    assert sn.client.post("/sn/time", json=body).status_code == 400
    assert sn.gps.messages == []


@pytest.mark.unit
def test_adding_a_site_saves_it_and_locks_the_location(sn):
    response = sn.client.post(
        "/sn/site", json={"name": "Backyard", "lat": 38.9, "lon": -94.7, "alt": 300}
    )
    assert response.status_code == 200
    # reset first, so a different site can replace an earlier web location
    assert [kind for kind, _ in sn.gps.messages] == ["reset", "fix"]
    fix = sn.gps.messages[-1][1]
    assert (fix["lat"], fix["lon"], fix["altitude"]) == (38.9, -94.7, 300.0)
    assert fix["lock"] is True and fix["source"] == "WEB"

    sites = sn.client.get("/sn/sites").get_json()["sites"]
    assert [(s["name"], s["is_default"]) for s in sites] == [("Backyard", True)]


@pytest.mark.unit
@pytest.mark.parametrize("lat, lon", [(95, 0), (0, 200), ("x", 3)])
def test_impossible_site_is_rejected(sn, lat, lon):
    response = sn.client.post("/sn/site", json={"name": "Bad", "lat": lat, "lon": lon})
    assert response.status_code == 400
    assert sn.gps.messages == []
    assert sn.client.get("/sn/sites").get_json()["sites"] == []


@pytest.mark.unit
def test_saved_default_site_loads_itself_once_per_boot(sn):
    sn.client.post("/sn/site", json={"name": "Home", "lat": 38.9, "lon": -94.7})
    sn.gps.messages.clear()
    sn.web._default_site_tried = False  # as after a restart
    sn.web.site_name = None

    sn.client.get("/sn/state")
    sn.client.get("/sn/state")
    assert [kind for kind, _ in sn.gps.messages] == ["reset", "fix"]
    assert sn.web.site_name == "Home"


# --------------------------------------------------------------------------- #
# Targets and the "tonight" list
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_tonight_needs_time_and_site(sn):
    assert sn.client.get("/sn/tonight").get_json()["ready"] is False


@pytest.mark.unit
def test_tonight_lists_only_objects_well_above_the_horizon(sn):
    located(sn)
    listing = sn.client.get("/sn/tonight").get_json()
    assert listing["ready"] is True and listing["sun_up"] is False
    assert listing["objects"], "something is always up at night"
    assert all(o["alt"] >= 20 for o in listing["objects"])
    # 9 pm in early December from Kansas: Andromeda is near the zenith
    assert "M 31" in [o["title"] for o in listing["objects"]]
    # stars are their own group, not mixed into the default list
    assert not any(o["type_code"] == "*" for o in listing["objects"])
    stars = sn.client.get("/sn/tonight?group=stars").get_json()["objects"]
    assert stars and all(o["type_code"] in ("*", "D*", "***") for o in stars)


@pytest.mark.unit
def test_nothing_near_the_sun_is_ever_offered(sn):
    located(sn, NOON)
    listing = sn.client.get("/sn/tonight?group=planets").get_json()
    assert listing["sun_up"] is True
    sun = sn.web._sun
    for obj in listing["objects"]:
        assert angular_separation(sun["ra"], sun["dec"], obj["ra"], obj["dec"]) >= 30


@pytest.mark.unit
def test_target_near_the_sun_is_refused(sn):
    located(sn, NOON)
    sn.web._planets(NOON)
    sun = sn.web._sun
    # Any object within the keep-out zone: build one right at the Sun
    sn.web.finder.get = lambda object_id: {
        "key": "o:1",
        "title": "Too close",
        "ra": sun["ra"],
        "dec": sun["dec"],
    }
    response = sn.client.post("/sn/target", json={"key": "o:1"})
    assert response.status_code == 400
    assert "Sun" in response.get_json()["error"]
    assert sn.web.target is None


@pytest.mark.unit
def test_choosing_and_clearing_a_target(sn):
    located(sn)
    m31 = sn.web.finder.search("m31")[0]
    chosen = sn.client.post("/sn/target", json={"key": m31["key"]}).get_json()
    assert chosen["target"]["title"] == "M 31"

    target = sn.client.get("/sn/state").get_json()["target"]
    assert target["title"] == "M 31"
    assert target["alt"] > 60  # high in the December evening sky
    # no plate solve yet, so no directions, and certainly not "on target"
    assert target["d_az"] is None and target["on_target"] is False

    sn.client.post("/sn/target/clear", json={})
    assert sn.client.get("/sn/state").get_json()["target"] is None


@pytest.mark.unit
def test_unknown_target_is_rejected(sn):
    assert sn.client.post("/sn/target", json={"key": "o:999999999"}).status_code == 400
    assert sn.client.post("/sn/target", json={"key": "nonsense"}).status_code == 400
    assert sn.client.post("/sn/target", json={}).status_code == 400


# --------------------------------------------------------------------------- #
# Camera, alignment, power
# --------------------------------------------------------------------------- #


def star_frame(x, y):
    """A dark 512x512 frame with one soft star centred on (x, y)."""
    ys, xs = np.mgrid[0:512, 0:512]
    star = 200 * np.exp(-(((xs - x) ** 2 + (ys - y) ** 2) / (2 * 2.0**2)))
    return Image.fromarray((10 + star).astype(np.uint8), mode="L").convert("RGB")


@pytest.mark.unit
def test_alignment_is_stored_as_y_then_x(sn):
    response = sn.client.post("/sn/align", json={"x": 300, "y": 200, "snap": False})
    assert response.get_json() == {"x": 300.0, "y": 200.0}
    assert sn.state.pixel == (200.0, 300.0)  # (Y, X): what the solver reads
    assert config.Config().active_target_pixel() == (200.0, 300.0)
    assert "reload_config" in sn.ui.messages


@pytest.mark.unit
def test_alignment_snaps_a_tap_onto_the_star_beside_it(sn):
    sn.server.camera_image = FakeCamera(star_frame(300.0, 200.0))
    result = sn.client.post(
        "/sn/align", json={"x": 306, "y": 195, "snap": True}
    ).get_json()
    assert result["x"] == pytest.approx(300.5, abs=1.0)
    assert result["y"] == pytest.approx(200.5, abs=1.0)


@pytest.mark.unit
def test_alignment_keeps_the_tap_when_there_is_no_star(sn):
    blank = Image.new("RGB", (512, 512), (12, 12, 12))
    sn.server.camera_image = FakeCamera(blank)
    result = sn.client.post(
        "/sn/align", json={"x": 100, "y": 400, "snap": True}
    ).get_json()
    assert result == {"x": 100.0, "y": 400.0}


@pytest.mark.unit
@pytest.mark.parametrize("x, y", [(-1, 10), (10, 600), (None, 5)])
def test_alignment_outside_the_frame_is_rejected(sn, x, y):
    assert sn.client.post("/sn/align", json={"x": x, "y": y}).status_code == 400
    assert sn.state.pixel == (256.0, 256.0)


@pytest.mark.unit
def test_daylight_exposure_is_always_handed_back(sn, monkeypatch):
    sn.client.post("/sn/camera/mode", json={"mode": "day"})
    assert sn.camera.messages == ["set_exp:native"]
    assert sn.client.get("/sn/state").get_json()["camera"]["day_mode"] is True

    # The page went away without switching back: the next poll after the
    # hold time restores night exposure by itself.
    real_time = starnudge_web.time.time
    monkeypatch.setattr(starnudge_web.time, "time", lambda: real_time() + 600)
    assert sn.client.get("/sn/state").get_json()["camera"]["day_mode"] is False
    assert sn.camera.messages == ["set_exp:native", "set_exp:auto"]


@pytest.mark.unit
def test_camera_and_focus_without_a_camera(sn):
    assert sn.client.get("/sn/camera.jpg").status_code == 503
    assert sn.client.get("/sn/focus").get_json() == {"available": False}


@pytest.mark.unit
def test_focus_reports_a_star_size(sn):
    sn.server.camera_image = FakeCamera(star_frame(256.0, 256.0))
    reading = sn.client.get("/sn/focus").get_json()
    assert reading["available"] is True
    assert reading["stars"] >= 1
    assert 1.0 < reading["hfd"] < 12.0
    jpeg = sn.client.get("/sn/camera.jpg")
    assert jpeg.status_code == 200 and jpeg.data[:2] == b"\xff\xd8"


@pytest.mark.unit
def test_unknown_power_action_does_nothing(sn):
    assert sn.client.post("/sn/power", json={"action": "explode"}).status_code == 400


# --------------------------------------------------------------------------- #
# Front door and build profile
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_front_door_is_the_phone_page(sn):
    response = sn.client.get("/")
    assert response.status_code == 302 and response.headers["Location"] == "/go"
    assert sn.client.get("/?classic=1").status_code == 200
    page = sn.client.get("/go")
    assert page.status_code == 200 and b"StarNudge" in page.data


@pytest.mark.unit
def test_excluded_catalogs_come_from_config_and_key_the_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(config.utils, "data_dir", tmp_path)
    assert starnudge.excluded_catalogs() == frozenset({"WDS"})  # shipped default
    assert catalog_cache._fingerprint()["excluded_catalogs"] == ["WDS"]

    cfg = config.Config()
    cfg.set_option("excluded_catalogs", [])
    assert starnudge.excluded_catalogs() == frozenset()
    assert catalog_cache._fingerprint()["excluded_catalogs"] == []


# --------------------------------------------------------------------------- #
# Is the pointing current? (field-readiness review)
#
# shared_state.solve_state() turns True on the first solve and never goes
# back, and a failed solve keeps the old position. The phone page must not
# present that old position as a live lock.
# --------------------------------------------------------------------------- #

M31_RA, M31_DEC = 10.6847, 41.269


def pointing_at(ra, dec, source, fix_age, attempt_age=0.0, matches=40):
    """A PointingEstimate as the integrator publishes it."""
    import time as _time

    from PiFinder.types.positioning import (
        Pointing,
        PointingAxis,
        PointingEstimate,
        SolveDiagnostics,
        SolveSource,
    )

    now = _time.time()
    here = Pointing(RA=ra, Dec=dec, Roll=0.0)
    estimate = PointingEstimate()
    estimate.pointing.camera = PointingAxis(solve=here, estimate=here)
    estimate.pointing.aligned = PointingAxis(solve=here, estimate=here)
    estimate.solve_source = SolveSource(source)
    estimate.estimate_time = now - fix_age
    estimate.last_solve_success = now - fix_age
    estimate.last_solve_attempt = now - attempt_age
    estimate.diagnostics = SolveDiagnostics(Matches=matches)
    return estimate


def aim_at_m31(sn, estimate):
    """Target M31 with the device reporting ``estimate`` as its pointing."""
    sn.state.solution = lambda: estimate
    sn.state.solve_state = lambda: True  # the flag that never clears
    key = sn.client.get("/sn/search?q=m31").get_json()["objects"][0]["key"]
    assert sn.client.post("/sn/target", json={"key": key}).status_code == 200
    return sn.client.get("/sn/state").get_json()


@pytest.mark.unit
def test_a_fresh_camera_solve_on_the_target_is_on_target(sn):
    state = aim_at_m31(sn, pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5))
    assert state["solve"]["status"] == "locked"
    assert state["solve"]["solved"] is True
    assert state["target"]["on_target"] is True


@pytest.mark.unit
def test_an_old_position_is_never_shown_as_a_lock_or_on_target(sn):
    """Clouds, a blocked lens or a dead solver: the last position is still
    on the target, but it is 40 seconds old."""
    estimate = pointing_at(M31_RA, M31_DEC, "CAM_FAILED", fix_age=40, matches=0)
    state = aim_at_m31(sn, estimate)
    assert state["solve"]["status"] == "lost"
    assert state["solve"]["solved"] is False
    assert state["solve"]["age"] == pytest.approx(40, abs=1)
    assert state["target"]["on_target"] is False
    # The last known position and distance are still reported
    assert state["solve"]["ra"] == pytest.approx(M31_RA, abs=0.01)
    assert state["target"]["sep"] == pytest.approx(0, abs=0.05)


@pytest.mark.unit
def test_a_stale_camera_solve_with_no_newer_attempt_is_lost(sn):
    """The solver process has died: source still says CAM, nothing updates."""
    state = aim_at_m31(sn, pointing_at(M31_RA, M31_DEC, "CAM", fix_age=75))
    assert state["solve"]["status"] == "lost"
    assert state["target"]["on_target"] is False


@pytest.mark.unit
def test_one_failed_frame_right_after_a_good_one_keeps_the_lock(sn):
    estimate = pointing_at(M31_RA, M31_DEC, "CAM_FAILED", fix_age=1.5, matches=0)
    state = aim_at_m31(sn, estimate)
    assert state["solve"]["status"] == "locked"
    assert state["target"]["on_target"] is True


@pytest.mark.unit
def test_a_motion_sensor_estimate_is_reported_as_tracking(sn):
    state = aim_at_m31(sn, pointing_at(M31_RA, M31_DEC, "IMU", fix_age=0.2))
    assert state["solve"]["status"] == "tracking"
    assert state["solve"]["solved"] is True


@pytest.mark.unit
def test_no_pointing_yet(sn):
    state = sn.client.get("/sn/state").get_json()
    assert state["solve"]["status"] == "none"
    assert state["solve"]["solved"] is False


# -- has part of the device stopped? ----------------------------------------- #


def with_camera(sn, frame_age, estimate):
    import time as _time

    sn.server.camera_image = FakeCamera(Image.new("RGB", (512, 512)))
    sn.state.last_image_metadata = lambda: {"exposure_end": _time.time() - frame_age}
    sn.state.solution = lambda: estimate
    # As if the device had been up for a while
    sn.web._started -= 600
    return sn.client.get("/sn/state").get_json()["health"]


@pytest.mark.unit
def test_health_is_fine_while_frames_and_solves_keep_coming(sn):
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=1, attempt_age=1)
    assert with_camera(sn, 0.5, estimate) == {"ok": True, "problem": None}


@pytest.mark.unit
def test_health_reports_a_camera_that_stopped_sending_frames(sn):
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=200, attempt_age=200)
    assert with_camera(sn, 200, estimate) == {"ok": False, "problem": "camera"}


@pytest.mark.unit
def test_health_reports_a_solver_that_stopped_looking_at_frames(sn):
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=200, attempt_age=200)
    assert with_camera(sn, 0.5, estimate) == {"ok": False, "problem": "solver"}


@pytest.mark.unit
def test_health_allows_the_slow_frames_of_power_save(sn):
    """Asleep, the camera takes one frame every 30 seconds."""
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=29, attempt_age=29)
    assert with_camera(sn, 29, estimate)["ok"] is True


@pytest.mark.unit
def test_health_reports_when_the_main_program_is_gone(sn):
    def gone():
        raise BrokenPipeError()

    sn.server.camera_image = FakeCamera(Image.new("RGB", (512, 512)))
    sn.state.last_image_metadata = gone
    response = sn.client.get("/sn/state")
    assert response.status_code == 200
    assert response.get_json()["health"] == {"ok": False, "problem": "main"}


@pytest.mark.unit
def test_health_is_quiet_without_a_camera_feed(sn):
    assert sn.client.get("/sn/state").get_json()["health"]["ok"] is True


# -- smaller review fixes ------------------------------------------------------ #


@pytest.mark.unit
def test_a_huge_search_string_is_cut_short_not_run_whole(sn):
    response = sn.client.get("/sn/search?q=" + "andromeda" + "x" * 6000)
    assert response.status_code == 200
    assert response.get_json()["objects"] == []
    assert len("andromeda") < starnudge_web._MAX_QUERY_LENGTH


@pytest.mark.unit
def test_database_connections_are_closed_after_use(finder):
    import sqlite3

    with finder._connect() as conn:
        conn.execute("SELECT 1").fetchone()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


@pytest.mark.unit
def test_planets_are_recomputed_when_the_site_changes(sn):
    located(sn)
    sn.web._location()
    first = sn.web._planets(NIGHT)
    assert first, "expected planet positions"
    assert sn.web._planets(NIGHT) is first  # cached for the same site

    sn.state.where.lat = -33.9  # Sydney-ish: every altitude differs
    sn.state.where.lon = 151.2
    sn.web._location()
    second = sn.web._planets(NIGHT)
    assert second is not first
    assert second["MOON"]["alt"] != first["MOON"]["alt"]


@pytest.mark.unit
def test_motion_sensor_is_off_by_default_until_its_mounting_is_confirmed(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(config.utils, "data_dir", tmp_path)
    assert config.Config().get_option("imu_type") == "none"


# --------------------------------------------------------------------------- #
# Browsing a whole catalog
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_browsable_catalogs_are_listed_with_their_sizes(sn):
    catalogs = sn.client.get("/sn/catalogs").get_json()["catalogs"]
    by_code = {c["code"]: c for c in catalogs}
    assert by_code["M"] == {"code": "M", "name": "Messier", "count": 110}
    assert by_code["C"]["count"] == 109
    assert by_code["H"]["name"] == "Herschel 400"
    # Long catalogs are left to search; the trimmed one is never offered
    assert "NGC" not in by_code and "WDS" not in by_code


@pytest.mark.unit
def test_a_catalog_lists_every_object_in_order_titled_by_that_catalog(sn):
    """No time or site yet: nothing can be called "up", so the whole list
    comes back even though up-only is the default."""
    data = sn.client.get("/sn/catalog?code=M").get_json()
    assert data["ready"] is False
    assert data["catalog"] == {"code": "M", "name": "Messier", "total": 110}
    titles = [o["title"] for o in data["objects"]]
    assert titles == [f"M {n}" for n in range(1, 111)]
    m31 = data["objects"][30]
    assert m31["name"] == "Andromeda Galaxy" and m31["key"].startswith("o:")


@pytest.mark.unit
def test_catalog_code_is_case_insensitive_and_unknown_ones_are_refused(sn):
    assert sn.client.get("/sn/catalog?code=m").get_json()["catalog"]["code"] == "M"
    for bad in ("NGC", "WDS", "", "'; drop table objects;--"):
        response = sn.client.get("/sn/catalog", query_string={"code": bad})
        assert response.status_code == 400, bad


@pytest.mark.unit
def test_up_now_only_is_the_default_and_hides_what_is_below_the_horizon(sn):
    located(sn)
    data = sn.client.get("/sn/catalog?code=M").get_json()
    assert data["ready"] is True
    assert 0 < len(data["objects"]) < 110
    assert all(o["alt"] > 0 for o in data["objects"])
    assert data["up"] == len(data["objects"])
    # Still in catalog order
    numbers = [o["seq"] for o in data["objects"]]
    assert numbers == sorted(numbers)
    # Low objects are marked, not hidden
    for o in data["objects"]:
        assert o["low"] == (o["alt"] < 20)


@pytest.mark.unit
def test_up_now_off_returns_the_whole_catalog_with_the_count_that_is_up(sn):
    located(sn)
    up_only = sn.client.get("/sn/catalog?code=M&up=1").get_json()
    everything = sn.client.get("/sn/catalog?code=M&up=0").get_json()
    assert len(everything["objects"]) == 110
    assert everything["up"] == len(up_only["objects"])
    below = [o for o in everything["objects"] if o["alt"] <= 0]
    assert below and all(o["low"] is False for o in below)


@pytest.mark.unit
def test_catalog_can_be_sorted_highest_first(sn):
    located(sn)
    data = sn.client.get("/sn/catalog?code=C&sort=alt").get_json()
    altitudes = [o["alt"] for o in data["objects"]]
    assert altitudes == sorted(altitudes, reverse=True)


@pytest.mark.unit
def test_a_catalog_object_can_be_set_as_the_target(sn):
    located(sn)
    obj = sn.client.get("/sn/catalog?code=M&up=0").get_json()["objects"][12]
    assert obj["title"] == "M 13"
    target = sn.client.post("/sn/target", json={"key": obj["key"]}).get_json()
    assert target["target"]["ra"] == pytest.approx(obj["ra"])


@pytest.mark.unit
def test_bright_stars_are_listed_by_name(sn):
    data = sn.client.get("/sn/catalog?code=Str").get_json()
    titles = {o["title"] for o in data["objects"]}
    assert {"Vega", "Sirius"} <= titles


@pytest.mark.unit
def test_catalog_hides_objects_near_the_sun_in_daylight(sn):
    located(sn, when=NOON)
    data = sn.client.get("/sn/catalog?code=M&up=0").get_json()
    assert data["sun_up"] is True
    sun = sn.web._sun
    for o in data["objects"]:
        sep = starnudge_web.angular_separation(sun["ra"], sun["dec"], o["ra"], o["dec"])
        assert sep >= 30
    assert len(data["objects"]) < 110


# --------------------------------------------------------------------------- #
# Near here: what is close to where the telescope points right now
# --------------------------------------------------------------------------- #


def near(sn, estimate, query=""):
    sn.state.solution = lambda: estimate
    return sn.client.get("/sn/near" + query).get_json()


@pytest.mark.unit
def test_near_here_needs_time_and_site(sn):
    listing = near(sn, pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5))
    assert listing["ready"] is False and listing["objects"] == []


@pytest.mark.unit
def test_near_here_needs_a_current_fix(sn):
    located(sn)
    nothing = sn.client.get("/sn/near").get_json()
    assert nothing["ready"] is True and nothing["fixed"] is False
    assert nothing["objects"] == []
    # An old position is somewhere the telescope used to point
    old = near(sn, pointing_at(M31_RA, M31_DEC, "CAM", fix_age=120, attempt_age=120))
    assert old["fixed"] is False and old["status"] == "lost"
    assert old["objects"] == []


@pytest.mark.unit
def test_near_here_lists_what_is_close_nearest_first(sn):
    located(sn)
    listing = near(sn, pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5))
    assert listing["fixed"] is True and listing["radius"] == 20.0
    titles = [obj["title"] for obj in listing["objects"]]
    assert titles[0] == "M 31" and listing["objects"][0]["sep"] < 0.2
    # Its two companions and the Triangulum galaxy are all inside 20 degrees
    assert {"M 32", "M 110", "M 33"} <= set(titles)
    seps = [obj["sep"] for obj in listing["objects"]]
    assert seps == sorted(seps) and max(seps) <= 20.0
    for obj in listing["objects"]:
        assert obj["alt"] >= starnudge_web._NEAR_MIN_ALT
        assert obj["type_code"] not in starnudge_web._STAR_TYPES
        assert obj["key"].startswith(("o:", "p:"))


@pytest.mark.unit
def test_near_here_can_include_bright_stars(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    without = near(sn, estimate)["objects"]
    with_stars = near(sn, estimate, "?stars=1")["objects"]
    extra = [o for o in with_stars if o["type_code"] in starnudge_web._STAR_TYPES]
    assert extra, "Mirach and Alpheratz are within 20 degrees of M31"
    assert len(with_stars) == len(without) + len(extra)


@pytest.mark.unit
def test_near_here_radius_is_one_of_the_offered_circles(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    tight = near(sn, estimate, "?radius=10")
    wide = near(sn, estimate, "?radius=40")
    assert tight["radius"] == 10.0 and wide["radius"] == 40.0
    assert all(obj["sep"] <= 10.0 for obj in tight["objects"])
    assert len(wide["objects"]) > len(tight["objects"])
    assert "M 33" not in [obj["title"] for obj in tight["objects"]]  # 14.8 deg away
    # Anything else falls back to the default instead of scanning the whole sky
    for odd in ("?radius=180", "?radius=-5", "?radius=wide"):
        assert near(sn, estimate, odd)["radius"] == 20.0


@pytest.mark.unit
def test_near_here_says_which_way_each_object_lies(sn):
    located(sn)
    m33_ra, m33_dec = 23.462, 30.660
    listing = near(sn, pointing_at(m33_ra, m33_dec, "CAM", fix_age=0.5))
    here_alt, here_az = sn.web._altaz(m33_ra, m33_dec, NIGHT)
    m31 = next(obj for obj in listing["objects"] if obj["title"] == "M 31")
    assert m31["d_alt"] == pytest.approx(m31["alt"] - here_alt, abs=0.2)
    expected_az = (m31["az"] - here_az + 180.0) % 360.0 - 180.0
    assert m31["d_az"] == pytest.approx(expected_az, abs=0.2)
    # A mount set to reversed azimuth arrows gets the same reversal here
    sn.web._option = lambda name, default=None: (
        "Reverse" if name == "pushto_az_arrows" else default
    )
    flipped = near(sn, pointing_at(m33_ra, m33_dec, "CAM", fix_age=0.5))
    m31_flipped = next(obj for obj in flipped["objects"] if obj["title"] == "M 31")
    assert m31_flipped["d_az"] == pytest.approx(-m31["d_az"], abs=0.2)


@pytest.mark.unit
def test_near_here_never_offers_anything_beside_the_sun(sn):
    located(sn, NOON)
    sun = sn.web._sun_danger(NOON)
    assert sun is not None
    listing = near(
        sn, pointing_at(sun["ra"], sun["dec"], "CAM", fix_age=0.5), "?stars=1"
    )
    assert listing["sun_up"] is True and listing["objects"] == []


def deep_sky(listing):
    return [
        obj
        for obj in listing["objects"]
        if obj["type_code"] != "Pla"
        and obj["type_code"] not in starnudge_web._STAR_TYPES
    ]


@pytest.mark.unit
def test_near_here_hides_faint_objects_unless_asked(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    everything = near(sn, estimate, "?mag=any")
    default = near(sn, estimate)
    assert everything["mag"] is None and everything["hidden"] == 0
    assert default["mag"] == 9.0
    # The default is the suburban limit: nothing fainter than magnitude 9
    assert all(
        obj["mag"] is not None and obj["mag"] <= 9.0 for obj in deep_sky(default)
    )
    faint = [
        obj for obj in deep_sky(everything) if obj["mag"] is None or obj["mag"] > 9.0
    ]
    assert faint, "M 76 (mag 10.1) is within 20 degrees of M31"
    assert "M 76" in [obj["title"] for obj in faint]
    assert default["hidden"] == len(faint)
    assert len(default["objects"]) == len(everything["objects"]) - len(faint)
    # What is left is the same list in the same order
    kept = [obj["title"] for obj in everything["objects"] if obj not in faint]
    assert [obj["title"] for obj in default["objects"]] == kept
    assert {"M 31", "M 32", "M 110", "M 33"} <= set(kept)


@pytest.mark.unit
def test_near_here_city_limit_is_stricter(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    suburb = near(sn, estimate, "?mag=9")
    city = near(sn, estimate, "?mag=7")
    assert city["mag"] == 7.0
    assert all(obj["mag"] <= 7.0 for obj in deep_sky(city))
    titles = [obj["title"] for obj in city["objects"]]
    assert "M 31" in titles and "M 32" not in titles  # M 32 is magnitude 8.1
    assert city["hidden"] > suburb["hidden"]
    assert (
        len(city["objects"]) + city["hidden"]
        == len(suburb["objects"]) + suburb["hidden"]
    )


@pytest.mark.unit
def test_near_here_limit_never_hides_stars_or_planets(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    stars_any = [
        obj["title"]
        for obj in near(sn, estimate, "?stars=1&mag=any")["objects"]
        if obj["type_code"] in starnudge_web._STAR_TYPES
    ]
    stars_city = [
        obj["title"]
        for obj in near(sn, estimate, "?stars=1&mag=7")["objects"]
        if obj["type_code"] in starnudge_web._STAR_TYPES
    ]
    assert stars_any and stars_city == stars_any
    # A planet with no magnitude worked out is still listed
    high = [p for p in sn.web._planets(NIGHT).values() if p["alt"] >= 20.0]
    assert high, "at least one planet is well up at the test time"
    planet = high[0]
    name = planet["key"].split(":")[1]
    sn.web._planets = lambda dt: {name: dict(planet, mag=None)}
    here = near(
        sn, pointing_at(planet["ra"], planet["dec"], "CAM", fix_age=0.5), "?mag=7"
    )
    assert planet["title"] in [obj["title"] for obj in here["objects"]]


@pytest.mark.unit
def test_near_here_limit_hides_objects_with_no_listed_brightness(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    real = sn.web.finder.showpieces()
    m31 = next(obj for obj in real if obj["title"] == "M 31")
    sn.web.finder.showpieces = lambda: [dict(m31, mag=None)]
    assert near(sn, estimate)["objects"] == [] and near(sn, estimate)["hidden"] == 1
    shown = near(sn, estimate, "?mag=any")
    assert [obj["title"] for obj in shown["objects"]] == ["M 31"]


@pytest.mark.unit
def test_near_here_limit_is_one_of_the_offered_ones(sn):
    located(sn)
    estimate = pointing_at(M31_RA, M31_DEC, "CAM", fix_age=0.5)
    assert near(sn, estimate, "?mag=ANY")["mag"] is None
    for odd in ("?mag=", "?mag=3", "?mag=bright", "?mag=-1", "?mag=nan"):
        assert near(sn, estimate, odd)["mag"] == 9.0
    # Called directly, no limit means no limit
    sn.state.solution = lambda: estimate
    assert sn.web.near(mag=None)["mag"] is None


# --------------------------------------------------------------------------- #
# Object photographs
# --------------------------------------------------------------------------- #


def file_picture(tmp_path, name, size=1024):
    folder = tmp_path / "catalog_images" / name[-1]
    folder.mkdir(parents=True, exist_ok=True)
    Image.new("L", (size, size), 90).save(folder / f"{name}_POSS.jpg")


def key_of(sn, text):
    return sn.client.get(f"/sn/search?q={text}").get_json()["objects"][0]["key"]


@pytest.mark.unit
def test_an_object_photograph_is_served_phone_sized(sn, tmp_path):
    file_picture(tmp_path, "M31")
    key = key_of(sn, "m31")
    reply = sn.client.get(f"/sn/object.jpg?key={key}")
    assert reply.status_code == 200 and reply.data[:2] == b"\xff\xd8"
    assert "max-age" in reply.headers["Cache-Control"]
    import io as _io

    picture = Image.open(_io.BytesIO(reply.data))
    assert picture.size == (512, 512) and picture.mode == "L"
    # ...and the chosen target says a picture exists
    target = sn.client.post("/sn/target", json={"key": key}).get_json()["target"]
    assert target["image"] is True


@pytest.mark.unit
def test_a_photograph_filed_under_another_designation_is_found(sn, tmp_path):
    file_picture(tmp_path, "NGC224")  # M31's NGC number
    assert sn.client.get(f"/sn/object.jpg?key={key_of(sn, 'm31')}").status_code == 200


@pytest.mark.unit
def test_no_photograph_is_a_plain_404_not_an_error(sn, tmp_path):
    key = key_of(sn, "m31")
    assert sn.client.get(f"/sn/object.jpg?key={key}").status_code == 404
    target = sn.client.post("/sn/target", json={"key": key}).get_json()["target"]
    assert target["image"] is False
    for bad in ("p:JUPITER", "o:notanumber", "o:999999999", "", "x"):
        assert sn.client.get(f"/sn/object.jpg?key={bad}").status_code == 404


@pytest.mark.unit
def test_photograph_lookup_only_ever_opens_plain_file_names(sn, tmp_path):
    file_picture(tmp_path, "M31")
    outside = tmp_path / "secret_POSS.jpg"
    Image.new("L", (8, 8)).save(outside)
    sn.web.finder.image_names = lambda object_id: ["../../secret", "a/../M31", "M31"]
    path = sn.web._image_path(1)
    assert path is not None and path.endswith("M31_POSS.jpg")
    sn.web.finder.image_names = lambda object_id: ["../../secret", "..", "/etc/passwd"]
    assert sn.web._image_path(1) is None


# --------------------------------------------------------------------------- #
# Focus when the lens is a long way out
# --------------------------------------------------------------------------- #


def disc_frame(discs, specks=(), level=70, seed=1):
    """A noisy dark frame with flat-topped discs (x, y, diameter): what a
    badly defocused star or lamp looks like. ``specks`` are tiny sharp dots."""
    rng = np.random.default_rng(seed)
    ys, xs = np.mgrid[0:512, 0:512]
    frame = 10.0 + rng.normal(0.0, 1.5, (512, 512))
    for x, y, diameter in discs:
        frame[(xs - x) ** 2 + (ys - y) ** 2 <= (diameter / 2.0) ** 2] += level
    for x, y in specks:
        frame[y : y + 2, x : x + 2] += 150
    return Image.fromarray(np.clip(frame, 0, 255).astype(np.uint8), mode="L").convert(
        "RGB"
    )


@pytest.mark.unit
def test_a_defocused_disc_is_reported_by_its_width_not_as_a_star(sn):
    sn.server.camera_image = FakeCamera(disc_frame([(256, 256, 120)]))
    reading = sn.client.get("/sn/focus").get_json()
    assert reading["hfd"] is None and reading["stars"] == 0
    assert reading["too_defocused"] is True
    assert reading["blob"] == pytest.approx(120, abs=6)
    assert reading["blob_pct"] == pytest.approx(23, abs=2)


@pytest.mark.unit
def test_the_disc_width_shrinks_as_focus_improves(sn):
    widths = []
    for diameter in (300, 200, 120, 70):
        sn.server.camera_image = FakeCamera(disc_frame([(256, 256, diameter)]))
        widths.append(sn.client.get("/sn/focus").get_json()["blob"])
    assert widths == sorted(widths, reverse=True)
    assert widths[0] == pytest.approx(300, abs=8) and widths[-1] == pytest.approx(
        70, abs=6
    )


@pytest.mark.unit
def test_a_row_of_lamps_is_sized_by_one_disc_not_the_whole_row(sn):
    # Three overlapping discs side by side, as a string of lights gives
    sn.server.camera_image = FakeCamera(
        disc_frame([(180, 256, 100), (250, 256, 100), (320, 256, 100)])
    )
    reading = sn.client.get("/sn/focus").get_json()
    assert reading["blob"] == pytest.approx(100, abs=6)


@pytest.mark.unit
def test_specks_beside_a_big_disc_are_not_passed_off_as_a_focus_number(sn):
    # First light, 7 Dec 2026: a frame-filling disc read "12.9 from 4 stars"
    sn.server.camera_image = FakeCamera(
        disc_frame(
            [(300, 260, 330)], specks=[(40, 40), (60, 470), (480, 30), (30, 250)]
        )
    )
    reading = sn.client.get("/sn/focus").get_json()
    assert reading["hfd"] is None and reading["stars"] == 0
    assert reading["too_defocused"] is True and reading["blob"] > 300


@pytest.mark.unit
def test_a_sharp_star_still_gets_a_focus_number_and_no_disc(sn):
    sn.server.camera_image = FakeCamera(star_frame(256.0, 256.0))
    reading = sn.client.get("/sn/focus").get_json()
    assert reading["hfd"] is not None and reading["blob"] is None
    assert reading["too_defocused"] is False


@pytest.mark.unit
def test_an_empty_sky_has_neither_star_nor_disc(sn):
    sn.server.camera_image = FakeCamera(disc_frame([]))
    reading = sn.client.get("/sn/focus").get_json()
    assert reading["hfd"] is None and reading["blob"] is None
    assert reading["too_defocused"] is False


# --------------------------------------------------------------------------- #
# Motion sensor
# --------------------------------------------------------------------------- #
@pytest.fixture
def sensor_kit(sn, monkeypatch, tmp_path):
    """The web kit with the sensor's status files and the restart captured."""
    from PiFinder import starnudge_imu

    monkeypatch.setattr(starnudge_imu, "SENSOR_STATUS_PATH", tmp_path / "sensor.json")
    monkeypatch.setattr(starnudge_imu, "MOUNT_STATUS_PATH", tmp_path / "mount.json")
    sn.restarts = []

    class SysUtils:
        @staticmethod
        def restart_pifinder():
            sn.restarts.append("software")

        @staticmethod
        def restart_system():
            sn.restarts.append("device")

    class Now:
        """Run the delayed restart straight away."""

        def __init__(self, delay, func):
            self.func = func

        def start(self):
            self.func()

    monkeypatch.setattr(starnudge_web.utils, "get_sys_utils", lambda: SysUtils)
    monkeypatch.setattr(starnudge_web.threading, "Timer", Now)
    sn.imu_files = starnudge_imu
    return sn


def sensor_state(kit):
    kit.web._options = (0.0, {})  # do not wait out the settings cache
    return kit.client.get("/sn/sensor").get_json()


@pytest.mark.unit
def test_the_motion_sensor_is_off_until_asked_for(sensor_kit):
    report = sensor_state(sensor_kit)
    assert report["on"] is False and report["state"] == "off"
    assert sensor_kit.restarts == []


@pytest.mark.unit
def test_switching_the_sensor_on_saves_the_setting_and_restarts_the_software(
    sensor_kit,
):
    answer = sensor_kit.client.post("/sn/sensor", json={"on": True})
    assert answer.status_code == 200 and answer.get_json() == {
        "on": True,
        "restarting": True,
    }
    assert config.Config().get_option("imu_type") == "pi"
    assert sensor_kit.restarts == [
        "software"
    ], "the software restarts, not the whole device"
    assert sensor_state(sensor_kit)["on"] is True

    sensor_kit.client.post("/sn/sensor", json={"on": False})
    assert config.Config().get_option("imu_type") == "none"
    assert sensor_kit.restarts == ["software", "software"]
    assert sensor_state(sensor_kit)["state"] == "off"


@pytest.mark.unit
@pytest.mark.parametrize("body", [{}, {"on": "yes"}, {"on": 1}, {"off": True}])
def test_a_malformed_sensor_request_changes_nothing(sensor_kit, body):
    assert sensor_kit.client.post("/sn/sensor", json=body).status_code == 400
    assert config.Config().get_option("imu_type") == "none"
    assert sensor_kit.restarts == []


@pytest.mark.unit
def test_the_sensor_status_follows_what_the_device_reports(sensor_kit):
    files = sensor_kit.imu_files
    sensor_kit.client.post("/sn/sensor", json={"on": True})
    # Switched on, nothing published yet
    assert sensor_state(sensor_kit)["state"] == "settling"
    # The sensor never answered
    files.report_sensor_missing("No I2C device at address: 0x28")
    assert sensor_state(sensor_kit)["state"] == "missing"
    # It answers and readings arrive, but the mounting is not known yet
    files.write_json(
        files.SENSOR_STATUS_PATH,
        {
            "found": True,
            "reads": 1000,
            "repaired": 230,
            "dropped": 0,
            "time": time.time(),
        },
    )
    sensor_kit.state.imu = lambda: object()
    report = sensor_state(sensor_kit)
    assert report["state"] == "learning" and report["mount"] is None
    assert report["read_checks"]["repaired_pct"] == 23.0
    # Two moves later it has been learned
    files.write_json(
        files.MOUNT_STATUS_PATH,
        {"state": "ready", "mount": "-y+z-x", "moves": 3, "time": time.time()},
    )
    report = sensor_state(sensor_kit)
    assert (
        report["state"] == "ready"
        and report["mount"] == "-y+z-x"
        and report["moves"] == 3
    )
    assert report["uptime"] >= 0


@pytest.mark.unit
def test_the_page_has_the_sensor_switch(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    assert 'id="imu-on"' in page and "Motion sensor" in page


# --------------------------------------------------------------------------- #
# Star chart
# --------------------------------------------------------------------------- #
@pytest.mark.unit
def test_the_sky_data_is_served_compressed_and_cacheable(sn):
    import gzip
    import json

    answer = sn.client.get("/sn/chart/sky?v=1")
    assert answer.status_code == 200
    assert answer.headers["Content-Encoding"] == "gzip"
    assert answer.headers["Content-Type"].startswith("application/json")
    assert "max-age" in answer.headers["Cache-Control"]
    sky = json.loads(gzip.decompress(answer.data).decode("utf-8"))
    assert len(sky["stars"]) // 3 > 15000 and len(sky["figures"]) == 88


@pytest.mark.unit
def test_a_missing_sky_file_is_reported_not_crashed_on(sn, monkeypatch):
    monkeypatch.setattr(starnudge_web.starnudge_chart, "sky_bytes", lambda: None)
    assert sn.client.get("/sn/chart/sky").status_code == 404


@pytest.mark.unit
def test_chart_objects_are_the_showpieces_without_the_stars(sn):
    listing = sn.client.get("/sn/chart/objects").get_json()
    titles = {obj["title"] for obj in listing["objects"]}
    assert {"M 31", "M 13", "M 57", "M 42"} <= titles
    assert any(not title.startswith("M ") for title in titles), "Caldwell objects too"
    assert (
        "Vega" not in titles and "Sirius" not in titles
    ), "the chart names stars itself"
    assert 150 < len(listing["objects"]) < 260
    m57 = next(obj for obj in listing["objects"] if obj["title"] == "M 57")
    assert (
        m57["key"].startswith("o:")
        and m57["type"]
        and m57["mag"] == pytest.approx(8.8, abs=0.3)
    )
    assert (m57["ra"], m57["dec"]) == (
        pytest.approx(283.4, abs=0.1),
        pytest.approx(33.03, abs=0.1),
    )
    # Without the time there are no planets to place and no Sun to warn of
    assert listing["planets"] == [] and listing["sun"] is None


@pytest.mark.unit
def test_chart_shows_planets_at_night_and_the_sun_by_day(sn):
    located(sn, NIGHT)
    night = sn.client.get("/sn/chart/objects").get_json()
    names = {planet["title"] for planet in night["planets"]}
    assert {"Jupiter", "Saturn", "Moon"} <= names
    assert all(planet["key"].startswith("p:") for planet in night["planets"])
    assert night["sun"] is None

    sn.web._planet_cache = (0.0, None, {})
    located(sn, NIGHT.replace(hour=18))  # local midday at the test site
    day = sn.client.get("/sn/chart/objects").get_json()
    assert (
        day["sun"] is not None
        and day["sun"]["keep_out"] == starnudge_web._SUN_KEEP_OUT_DEG
    )
    assert 0 <= day["sun"]["ra"] < 360 and -24 < day["sun"]["dec"] < 24


def camera_solved(ra, dec, roll, fov, source="CAM", fix_age=0.3):
    from PiFinder.types.positioning import Pointing, PointingAxis, SolveDiagnostics

    estimate = pointing_at(ra, dec, source, fix_age=fix_age)
    seen = Pointing(
        RA=ra + 1.0, Dec=dec - 0.5, Roll=roll
    )  # the camera is not the eyepiece
    estimate.pointing.camera = PointingAxis(solve=seen, estimate=seen)
    estimate.diagnostics = SolveDiagnostics(Matches=20, FOV=fov)
    return estimate


def camera_pose(sn, estimate):
    sn.state.solution = lambda: estimate
    sn.state.solve_state = lambda: True
    return sn.client.get("/sn/state").get_json()["solve"]["cam"]


@pytest.mark.unit
def test_state_carries_where_the_camera_picture_is_looking(sn):
    located(sn)
    pose = camera_pose(sn, camera_solved(279.2, 38.8, 312.18, 10.202))
    # The camera's own solve, not the eyepiece (aligned) position
    assert pose == {"ra": 280.2, "dec": 38.3, "roll": 312.18, "fov": 10.202}


@pytest.mark.unit
def test_no_camera_pose_unless_the_picture_itself_just_solved(sn):
    located(sn)
    # A motion-sensor estimate says where the scope is, not what is in the picture
    assert camera_pose(sn, camera_solved(279.2, 38.8, 10.0, 10.2, source="IMU")) is None
    # The newest frame did not solve
    assert (
        camera_pose(sn, camera_solved(279.2, 38.8, 10.0, 10.2, source="CAM_FAILED"))
        is None
    )
    # The last solve is old
    assert camera_pose(sn, camera_solved(279.2, 38.8, 10.0, 10.2, fix_age=30.0)) is None
    # No field width, or a nonsense one: nothing to scale the drawing by
    assert camera_pose(sn, camera_solved(279.2, 38.8, 10.0, None)) is None
    assert camera_pose(sn, camera_solved(279.2, 38.8, 10.0, float("nan"))) is None
    assert camera_pose(sn, camera_solved(279.2, 38.8, 10.0, 0.0)) is None
    # Nothing solved yet
    sn.state.solution = lambda: None
    assert sn.client.get("/sn/state").get_json()["solve"]["cam"] is None


@pytest.mark.unit
def test_the_page_has_the_chart_tab_and_the_align_overlay(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    assert 'data-tab="chart"' in page and 'id="chart"' in page
    assert 'id="align-sky"' in page and 'id="sky-lines"' in page


# --------------------------------------------------------------------------- #
# Batch 1 after the independent audit
# --------------------------------------------------------------------------- #
@pytest.mark.unit
@pytest.mark.parametrize(
    "age, status",
    [
        (0.4, "locked"),
        (1.8, "locked"),
        (2.2, "checking"),
        (4.8, "checking"),
        (5.2, "lost"),
    ],
)
def test_failed_frames_are_locked_briefly_then_checking_then_lost(sn, age, status):
    """F-05. Two seconds covers a bad frame or two while sitting on an
    object; after that the telescope may be moving, so it is not "locked"."""
    estimate = pointing_at(M31_RA, M31_DEC, "CAM_FAILED", fix_age=age, matches=0)
    state = aim_at_m31(sn, estimate)
    assert state["solve"]["status"] == status
    assert state["solve"]["solved"] is (status == "locked")
    assert state["target"]["on_target"] is (status == "locked")
    # The numbers are still there in every case
    assert state["solve"]["ra"] == pytest.approx(M31_RA, abs=0.01)
    assert state["target"]["sep"] == pytest.approx(0, abs=0.05)
    assert state["solve"]["cam"] is None, "no sky overlay on a frame that did not solve"


@pytest.mark.unit
def test_a_good_frame_and_a_sensor_estimate_are_never_checking(sn):
    for source, expected in (("CAM", "locked"), ("IMU", "tracking")):
        state = aim_at_m31(sn, pointing_at(M31_RA, M31_DEC, source, fix_age=3.5))
        assert state["solve"]["status"] == expected


@pytest.mark.unit
def test_near_here_keeps_its_list_while_checking(sn):
    located(sn)
    checking = pointing_at(M31_RA, M31_DEC, "CAM_FAILED", fix_age=3.5, matches=0)
    listing = near(sn, checking)
    assert listing["status"] == "checking" and listing["fixed"] is True
    assert "M 31" in [obj["title"] for obj in listing["objects"]]
    lost = pointing_at(M31_RA, M31_DEC, "CAM_FAILED", fix_age=9.0, matches=0)
    assert near(sn, lost)["fixed"] is False


@pytest.mark.unit
def test_restart_restarts_the_software_and_the_second_choice_reboots(sensor_kit):
    """F-03. A stopped camera or solver is cured by restarting the program,
    which takes a minute, not by rebooting the Pi, which takes three."""
    answer = sensor_kit.client.post("/sn/power", json={"action": "restart_software"})
    assert answer.status_code == 200 and sensor_kit.restarts == ["software"]
    answer = sensor_kit.client.post("/sn/power", json={"action": "restart"})
    assert answer.status_code == 200 and sensor_kit.restarts == ["software", "device"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "route, form",
    [
        ("/sn/power", {"action": "shutdown"}),
        ("/sn/power", {"action": "restart"}),
        ("/sn/sensor", {"on": "true"}),
        ("/sn/align", {"x": "10", "y": "10"}),
        ("/sn/site/delete", {"index": "0"}),
        ("/sn/target/clear", {}),
        ("/sn/time", {"epoch_ms": "1796000000000"}),
    ],
)
def test_only_json_requests_can_change_anything(sensor_kit, route, form):
    """F-06. A form or plain-text post is all another website can make a
    phone's browser send here; those are refused before they reach a route."""
    assert sensor_kit.client.post(route, data=form).status_code == 415
    assert (
        sensor_kit.client.post(route, data="x", content_type="text/plain").status_code
        == 415
    )
    assert sensor_kit.client.post(route).status_code == 415
    assert sensor_kit.restarts == []
    assert config.Config().get_option("imu_type") == "none"


@pytest.mark.unit
def test_reads_are_not_affected_by_the_json_rule(sn):
    for route in ("/sn/state", "/sn/sensor", "/sn/sites", "/sn/chart/objects", "/go"):
        assert sn.client.get(route).status_code == 200, route


@pytest.mark.unit
def test_the_page_offers_both_restarts_and_knows_the_checking_state(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    assert 'id="restart"' in page and 'id="reboot"' in page
    assert '"restart_software"' in page
    assert 'status === "checking"' in page and "Checking…" in page
    # ON TARGET needs a current position on the page too, whatever it is sent
    assert '(status === "locked" || status === "tracking")' in page
    # The pending alignment marker is red like everything else on the page
    assert ".mark.new { border-color: #fff" not in page


# --------------------------------------------------------------------------- #
# Wi-Fi mode on the Setup tab (audit F-02)
# --------------------------------------------------------------------------- #
@pytest.fixture
def wifi_kit(sn, monkeypatch, tmp_path):
    """The web kit on a stand-in Pi: a mode file the switch rewrites, a list
    of saved networks, and the reboot captured."""
    from PiFinder import starnudge_wifi

    mode_file = tmp_path / "wifi_status.txt"
    mode_file.write_text("Client")
    marker_file = tmp_path / "wifi_marker.json"
    sn.did = []
    sn.networks = [{"ssid": "Observatory"}]

    class Network:
        def get_wifi_networks(self):
            return sn.networks

        def get_connected_ssid(self):
            return "Observatory"

        def get_ap_name(self):
            return "StarNudgeAP"

    class SysUtils:
        @staticmethod
        def go_wifi_ap():
            sn.did.append("ap")
            mode_file.write_text("AP")

        @staticmethod
        def go_wifi_cli():
            sn.did.append("client")
            mode_file.write_text("Client")

        @staticmethod
        def restart_system():
            sn.did.append("reboot")

        @staticmethod
        def restart_pifinder():
            sn.did.append("software")

        @staticmethod
        def shutdown():
            sn.did.append("shutdown")

    SysUtils.Network = Network

    class Now:
        def __init__(self, delay, func):
            self.func = func

        def start(self):
            self.func()

    monkeypatch.setattr(starnudge_wifi, "SAVED_MODE_FILE", str(mode_file))
    monkeypatch.setattr(starnudge_wifi, "LIVE_FILE", str(tmp_path / "wifi_live.json"))
    monkeypatch.setattr(starnudge_wifi, "MARKER_FILE", str(marker_file))
    monkeypatch.setattr(starnudge_wifi, "network_address", lambda: "192.168.1.50")
    monkeypatch.setattr(starnudge_web.utils, "get_sys_utils", lambda: SysUtils)
    monkeypatch.setattr(starnudge_web.threading, "Timer", Now)
    sn.mode_file, sn.marker_file = mode_file, marker_file
    return sn


@pytest.mark.unit
def test_the_page_can_ask_where_the_wifi_stands(wifi_kit):
    report = wifi_kit.client.get("/sn/wifi").get_json()
    assert report["available"] is True and report["mode"] == "Client"
    assert report["ssid"] == "Observatory" and report["fallback"] is False
    assert report["ap_name"] == "StarNudgeAP" and report["saved"] == 1
    assert report["host"]
    assert wifi_kit.did == [], "asking changes nothing"


@pytest.mark.unit
def test_switching_mode_from_the_page_saves_it_then_reboots(wifi_kit):
    answer = wifi_kit.client.post("/sn/wifi", json={"mode": "AP"})
    assert answer.status_code == 200
    assert answer.get_json() == {"mode": "AP", "changed": True, "restart": True}
    assert wifi_kit.did == ["ap", "reboot"], "saved first, then the reboot"

    answer = wifi_kit.client.post("/sn/wifi", json={"mode": "Client"})
    assert answer.get_json()["restart"] is True
    assert wifi_kit.did == ["ap", "reboot", "client", "reboot"]


@pytest.mark.unit
def test_choosing_the_mode_it_is_already_in_does_nothing(wifi_kit):
    answer = wifi_kit.client.post("/sn/wifi", json={"mode": "Client"})
    assert answer.get_json() == {"mode": "Client", "changed": False, "restart": False}
    assert wifi_kit.did == []


@pytest.mark.unit
def test_client_mode_with_no_saved_network_is_refused_with_the_reason(wifi_kit):
    wifi_kit.mode_file.write_text("AP")
    wifi_kit.networks = []
    answer = wifi_kit.client.post("/sn/wifi", json={"mode": "Client"})
    assert answer.status_code == 400
    assert "No Wi-Fi network is saved" in answer.get_json()["error"]
    assert wifi_kit.did == [] and wifi_kit.mode_file.read_text() == "AP"


@pytest.mark.unit
@pytest.mark.parametrize("body", [{}, {"mode": "Home"}, {"mode": None}, {"mode": 1}])
def test_a_wifi_request_that_names_no_mode_changes_nothing(wifi_kit, body):
    answer = wifi_kit.client.post("/sn/wifi", json=body)
    assert answer.status_code == 400 and wifi_kit.did == []


@pytest.mark.unit
def test_the_wifi_switch_needs_json_like_every_other_change(wifi_kit):
    assert wifi_kit.client.post("/sn/wifi", data={"mode": "AP"}).status_code == 415
    assert wifi_kit.client.post("/sn/wifi").status_code == 415
    assert wifi_kit.did == []


def _fallen_back(kit):
    kit.mode_file.write_text("AP")
    kit.marker_file.write_text('{"state": "fallback"}')


@pytest.mark.unit
def test_after_a_fallback_the_page_is_told_and_both_ways_out_work(wifi_kit):
    _fallen_back(wifi_kit)
    report = wifi_kit.client.get("/sn/wifi").get_json()
    assert report["fallback"] is True and report["mode"] == "AP"

    # Stay an access point: nothing to run, nothing restarts
    answer = wifi_kit.client.post("/sn/wifi", json={"mode": "AP"})
    assert answer.get_json() == {"mode": "AP", "changed": True, "restart": False}
    assert wifi_kit.did == []
    assert wifi_kit.client.get("/sn/wifi").get_json()["fallback"] is False

    # Or look again: Client is saved, then the reboot
    _fallen_back(wifi_kit)
    answer = wifi_kit.client.post("/sn/wifi", json={"mode": "Client"})
    assert answer.get_json()["restart"] is True
    assert wifi_kit.did == ["client", "reboot"]
    assert not wifi_kit.marker_file.exists()


@pytest.mark.unit
def test_shutting_down_after_a_fallback_saves_client_mode_first(wifi_kit):
    _fallen_back(wifi_kit)
    answer = wifi_kit.client.post("/sn/power", json={"action": "shutdown"})
    assert answer.status_code == 200
    assert wifi_kit.did == ["client", "shutdown"], "saved before the power goes"
    assert wifi_kit.mode_file.read_text() == "Client"
    assert not wifi_kit.marker_file.exists()


@pytest.mark.unit
@pytest.mark.parametrize("action", ["restart", "restart_software"])
def test_restarting_after_a_fallback_keeps_the_access_point(wifi_kit, action):
    """Only a shutdown ends the session. A restart comes back the same way."""
    _fallen_back(wifi_kit)
    answer = wifi_kit.client.post("/sn/power", json={"action": action})
    assert answer.status_code == 200
    assert wifi_kit.did == ["reboot" if action == "restart" else "software"]
    assert wifi_kit.mode_file.read_text() == "AP" and wifi_kit.marker_file.exists()


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["AP", "Client"])
def test_an_ordinary_shutdown_leaves_the_wifi_mode_alone(wifi_kit, mode):
    wifi_kit.mode_file.write_text(mode)
    wifi_kit.client.post("/sn/power", json={"action": "shutdown"})
    assert wifi_kit.did == ["shutdown"] and wifi_kit.mode_file.read_text() == mode


@pytest.mark.unit
def test_on_a_development_machine_the_wifi_section_has_nothing_to_show(
    sn, monkeypatch, tmp_path
):
    from PiFinder import starnudge_wifi

    # No wifi_status.txt: nothing has ever set a Wi-Fi mode here
    monkeypatch.setattr(starnudge_wifi, "SAVED_MODE_FILE", str(tmp_path / "none.txt"))
    report = sn.client.get("/sn/wifi").get_json()
    assert report["available"] is False
    answer = sn.client.post("/sn/wifi", json={"mode": "AP"})
    assert answer.status_code == 400


@pytest.mark.unit
def test_the_setup_tab_has_the_wifi_switch_in_its_own_words(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    assert 'id="wifi-ap"' in page and 'id="wifi-client"' in page
    assert ">Access Point</button>" in page and ">Client</button>" in page
    # It is used at an observatory and a dark site, not only at home
    assert "home wi" not in page.lower()
    # Networks and their passwords stay behind PiFinder's password
    assert '<a href="/network">Add or remove Wi-Fi networks</a>' in page
    assert "loadWifi()" in page


@pytest.mark.unit
def test_the_push_to_numbers_use_the_pifinders_decimals(sn):
    """One decimal, two within a degree, as PiFinder's own push-to screen.
    Far from the target a whole degree is a long push: with only whole
    degrees the number sat still and looked dead (field test, 10 Dec 2026)."""
    page = sn.client.get("/go").get_data(as_text=True)
    assert 'return a.toFixed(a < 1 ? 2 : 1) + "°";' in page
    assert "a >= 10 ? a.toFixed(0)" not in page
    # The same rule as the stock screen
    from PiFinder.ui import ui_utils

    assert "decimals = 2 if value < 1 else 1" in open(ui_utils.__file__).read()
    # The device sends hundredths, so a hundredth shown is one it measured
    assert 'out["d_az"] = round(float(d_az), 2)' in open(starnudge_web.__file__).read()


# --------------------------------------------------------------------------- #
# Software update (the logic itself is tested in test_starnudge_update.py)
# --------------------------------------------------------------------------- #


@pytest.fixture
def update_kit(wifi_kit, monkeypatch, tmp_path):
    """The web kit with the update's git work replaced by stand-ins."""
    from PiFinder import starnudge_update

    installed = {
        "commit": "0123abcd",
        "date": "2026-12-11",
        "branch": "starnudge",
        "base": "2.6.4",
    }
    monkeypatch.setattr(starnudge_update, "installed", lambda repo=None: installed)
    monkeypatch.setattr(starnudge_update, "MARKER_FILE", str(tmp_path / "update.json"))
    monkeypatch.setattr(starnudge_update, "_updater", None)
    wifi_kit.update = starnudge_update
    return wifi_kit


@pytest.mark.unit
def test_update_status_reports_the_installed_version(update_kit):
    report = update_kit.client.get("/sn/update").get_json()
    assert report["installed"]["commit"] == "0123abcd"
    assert report["installed"]["base"] == "2.6.4"
    assert report["progress"] == {"running": False, "step": "", "error": ""}
    assert report["last"]["text"] == ""


@pytest.mark.unit
def test_update_check_passes_on_what_was_found(update_kit, monkeypatch):
    found = {
        "available": True,
        "behind": 1,
        "blocked": "",
        "changes": ["a fix"],
        "latest": {"commit": "89abcdef", "date": "2026-12-12"},
        "target": "89abcdef" * 5,
    }
    monkeypatch.setattr(update_kit.update, "check", lambda: dict(found))
    answer = update_kit.client.post("/sn/update", json={"action": "check"})
    assert answer.status_code == 200
    body = answer.get_json()
    assert body["available"] is True and body["changes"] == ["a fix"]
    assert "target" not in body


@pytest.mark.unit
def test_update_check_failure_reaches_the_page_in_words(update_kit, monkeypatch):
    def no_internet():
        raise update_kit.update.UpdateError("Could not reach GitHub.")

    monkeypatch.setattr(update_kit.update, "check", no_internet)
    answer = update_kit.client.post("/sn/update", json={"action": "check"})
    assert answer.status_code == 400
    assert answer.get_json()["error"] == "Could not reach GitHub."


@pytest.mark.unit
def test_update_apply_runs_in_the_background_and_restarts_the_software(
    update_kit, monkeypatch
):
    ran = []

    class Stub:
        def begin(self, restart):
            ran.append("begin")
            restart()
            return True

    monkeypatch.setattr(update_kit.update, "updater", lambda: Stub())
    answer = update_kit.client.post("/sn/update", json={"action": "apply"})
    assert answer.status_code == 200 and answer.get_json() == {"started": True}
    assert ran == ["begin"]
    # The software restarts, not the whole device
    assert update_kit.did == ["software"]


@pytest.mark.unit
def test_update_apply_is_refused_while_one_is_running(update_kit, monkeypatch):
    class Busy:
        def begin(self, restart):
            return False

    monkeypatch.setattr(update_kit.update, "updater", lambda: Busy())
    answer = update_kit.client.post("/sn/update", json={"action": "apply"})
    assert answer.status_code == 400
    assert "already running" in answer.get_json()["error"]
    assert update_kit.did == []


@pytest.mark.unit
@pytest.mark.parametrize("body", [{}, {"action": "downgrade"}, {"action": None}])
def test_update_rejects_unknown_actions(update_kit, body):
    answer = update_kit.client.post("/sn/update", json=body)
    assert answer.status_code == 400
    assert update_kit.did == []


@pytest.mark.unit
def test_update_changes_must_be_json(update_kit):
    assert (
        update_kit.client.post("/sn/update", data={"action": "apply"}).status_code
        == 415
    )
    assert update_kit.did == []


@pytest.mark.unit
def test_update_status_says_when_the_last_update_was_undone(update_kit, tmp_path):
    (tmp_path / "update.json").write_text(
        json.dumps({"state": "rolled-back", "from": "a" * 40, "to": "b" * 40})
    )
    last = update_kit.client.get("/sn/update").get_json()["last"]
    assert last["state"] == "rolled-back" and "was undone" in last["text"]


@pytest.mark.unit
def test_the_setup_tab_has_the_software_section(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    for piece in ('id="update-version"', 'id="update-check"', 'id="update-apply"'):
        assert piece in page
    assert "Check for updates" in page


# --------------------------------------------------------------------------- #
# Sync: re-align on the target once it is centred in the eyepiece
#
# The solver itself (which works out where a sky position falls in the camera
# frame) is a stand-in here: these tests pin what the page asks it, when it
# refuses to ask, and what is saved and can be undone.
# --------------------------------------------------------------------------- #


class FakeSolver:
    """Stands in for the solver's alignment queues. Each request it is sent
    is answered with ``pixel`` as (Y, X), unless ``answers`` is False."""

    def __init__(self, pixel=(240.0, 270.0), answers=True):
        import queue as _queue

        self.pixel = pixel
        self.answers = answers
        self.sent = []
        self.replies = _queue.Queue()

    def put(self, command):
        from PiFinder.types.positioning import AlignedResult, AlignOnRaDec

        self.sent.append(command)
        if self.answers and isinstance(command, AlignOnRaDec):
            self.replies.put(
                AlignedResult(y_target=self.pixel[0], x_target=self.pixel[1])
            )


@pytest.fixture
def sync_kit(sn, monkeypatch):
    solver = FakeSolver()
    sn.server.align_command_queue = solver
    sn.server.align_response_queue = solver.replies
    monkeypatch.setattr(starnudge_web, "_SYNC_WAIT_SECONDS", 0.2)
    sn.solver = solver
    return sn


def near_m31(offset_deg=0.3, source="CAM", fix_age=0.5):
    """A pointing ``offset_deg`` north of M31."""
    return pointing_at(M31_RA, M31_DEC + offset_deg, source, fix_age=fix_age)


def requests_sent(kit):
    from PiFinder.types.positioning import AlignOnRaDec

    return [c for c in kit.solver.sent if isinstance(c, AlignOnRaDec)]


@pytest.mark.unit
def test_sync_is_offered_only_when_the_solver_can_be_asked(sn, sync_kit):
    state = aim_at_m31(sync_kit, near_m31())
    assert state["sync"] == {"available": True, "within": 1.0, "can_undo": False}
    sync_kit.server.align_command_queue = None
    assert sync_kit.client.get("/sn/state").get_json()["sync"]["available"] is False
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 400 and "not available" in answer.get_json()["error"]


@pytest.mark.unit
def test_sync_saves_where_the_target_falls_in_the_frame(sync_kit):
    aim_at_m31(sync_kit, near_m31(0.3))
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 200
    body = answer.get_json()
    assert body["synced"] is True and body["can_undo"] is True
    assert body["shift"] == pytest.approx(0.3, abs=0.01)
    assert (body["x"], body["y"]) == (270.0, 240.0)
    # The solver was asked about the target itself, once
    (request,) = requests_sent(sync_kit)
    assert request.ra == pytest.approx(M31_RA, abs=0.05)
    assert request.dec == pytest.approx(M31_DEC, abs=0.05)
    # Saved the way a manual alignment is: (Y, X), to the card and live
    assert sync_kit.state.pixel == (240.0, 270.0)
    assert config.Config().active_target_pixel() == (240.0, 270.0)
    assert "reload_config" in sync_kit.ui.messages
    assert sync_kit.client.get("/sn/state").get_json()["sync"]["can_undo"] is True


@pytest.mark.unit
def test_sync_can_be_undone_once(sync_kit):
    sync_kit.client.post("/sn/align", json={"x": 250, "y": 262, "snap": False})
    aim_at_m31(sync_kit, near_m31(0.3))
    sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert sync_kit.state.pixel == (240.0, 270.0)

    answer = sync_kit.client.post("/sn/sync", json={"action": "undo"})
    assert answer.status_code == 200
    assert answer.get_json() == {"undone": True, "x": 250.0, "y": 262.0}
    assert sync_kit.state.pixel == (262.0, 250.0)
    assert config.Config().active_target_pixel() == (262.0, 250.0)
    assert sync_kit.client.get("/sn/state").get_json()["sync"]["can_undo"] is False

    again = sync_kit.client.post("/sn/sync", json={"action": "undo"})
    assert again.status_code == 400 and "no sync to undo" in again.get_json()["error"]
    assert sync_kit.state.pixel == (262.0, 250.0)


@pytest.mark.unit
def test_a_manual_alignment_clears_the_undo(sync_kit):
    aim_at_m31(sync_kit, near_m31(0.3))
    sync_kit.client.post("/sn/sync", json={"action": "sync"})
    sync_kit.client.post("/sn/align", json={"x": 300, "y": 200, "snap": False})
    assert sync_kit.client.get("/sn/state").get_json()["sync"]["can_undo"] is False
    assert sync_kit.client.post("/sn/sync", json={"action": "undo"}).status_code == 400
    assert sync_kit.state.pixel == (200.0, 300.0)


@pytest.mark.unit
def test_sync_needs_a_target(sync_kit):
    sync_kit.state.solution = lambda: near_m31()
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 400 and "target" in answer.get_json()["error"]
    assert requests_sent(sync_kit) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "estimate, words",
    [
        (None, "not found the stars"),
        (near_m31(source="IMU"), "Hold the telescope still"),  # being pushed
        (near_m31(source="CAM_FAILED", fix_age=3.0), "Hold the telescope still"),
        (near_m31(fix_age=30.0), "Hold the telescope still"),  # lost the stars
    ],
)
def test_sync_only_from_a_current_camera_lock(sync_kit, estimate, words):
    aim_at_m31(sync_kit, near_m31())
    sync_kit.state.solution = lambda: estimate
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 400 and words in answer.get_json()["error"]
    assert requests_sent(sync_kit) == []
    assert sync_kit.state.pixel == (256.0, 256.0)


@pytest.mark.unit
def test_a_sync_that_moves_the_alignment_far_must_be_asked_for_twice(sync_kit):
    aim_at_m31(sync_kit, near_m31(3.0))
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 200
    body = answer.get_json()
    assert body["confirm"] is True and body["shift"] == pytest.approx(3.0, abs=0.01)
    assert "M 31" in body["message"] and "3.0" in body["message"]
    assert "\u2014" not in body["message"]
    # Nothing was asked of the solver and nothing changed
    assert requests_sent(sync_kit) == []
    assert sync_kit.state.pixel == (256.0, 256.0)

    forced = sync_kit.client.post("/sn/sync", json={"action": "sync", "force": True})
    assert forced.get_json()["synced"] is True
    assert sync_kit.state.pixel == (240.0, 270.0)


@pytest.mark.unit
@pytest.mark.parametrize("pixel", [(-1.0, -1.0), (600.0, 256.0), (256.0, -3.0)])
def test_a_target_outside_the_camera_frame_is_refused(sync_kit, pixel):
    sync_kit.solver.pixel = pixel
    aim_at_m31(sync_kit, near_m31())
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 400
    assert "not in the camera's view" in answer.get_json()["error"]
    assert sync_kit.state.pixel == (256.0, 256.0)
    assert sync_kit.client.get("/sn/state").get_json()["sync"]["can_undo"] is False


@pytest.mark.unit
def test_sync_gives_up_when_no_solve_comes(sync_kit):
    from PiFinder.types.positioning import AlignCancel

    sync_kit.solver.answers = False
    aim_at_m31(sync_kit, near_m31())
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 400 and "try again" in answer.get_json()["error"]
    # The request is withdrawn so a later solve does not answer it
    assert isinstance(sync_kit.solver.sent[-1], AlignCancel)
    assert sync_kit.state.pixel == (256.0, 256.0)


@pytest.mark.unit
def test_a_solve_with_no_answer_means_the_target_is_outside_the_frame(sync_kit):
    """The solver sends nothing back when the target is not in the frame it
    solved, so silence after a fresh solve is reported as that."""
    sync_kit.solver.answers = False
    aim_at_m31(sync_kit, near_m31())
    later = near_m31()
    later.last_solve_success = time.time() + 60  # a frame solved after asking
    real_put = sync_kit.solver.put

    def put(command):
        real_put(command)
        sync_kit.state.solution = lambda: later

    sync_kit.solver.put = put
    answer = sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert answer.status_code == 400
    assert "not in the camera's view" in answer.get_json()["error"]
    assert sync_kit.state.pixel == (256.0, 256.0)


@pytest.mark.unit
def test_sync_ignores_an_answer_left_over_from_before(sync_kit):
    from PiFinder.types.positioning import AlignedResult

    sync_kit.solver.replies.put(AlignedResult(y_target=10.0, x_target=20.0))
    aim_at_m31(sync_kit, near_m31())
    sync_kit.client.post("/sn/sync", json={"action": "sync"})
    assert sync_kit.state.pixel == (240.0, 270.0)


@pytest.mark.unit
def test_sync_never_sends_the_solver_a_zero_coordinate(sync_kit):
    """The solver reads RA or Dec of exactly 0 as "no request"."""
    sync_kit.web._ask_solver_for_pixel(0.0, 0.0)
    (request,) = requests_sent(sync_kit)
    assert request.ra != 0 and request.dec != 0
    assert abs(request.ra) < 1e-3 and abs(request.dec) < 1e-3


@pytest.mark.unit
def test_sync_changes_must_be_json(sync_kit):
    aim_at_m31(sync_kit, near_m31())
    assert sync_kit.client.post("/sn/sync", data={"action": "sync"}).status_code == 415
    assert sync_kit.state.pixel == (256.0, 256.0)


@pytest.mark.unit
def test_the_web_server_is_handed_the_alignment_queues():
    commands, replies = RecordingQueue(), RecordingQueue()
    server = server_module.Server(
        shared_state=FakeState(),
        align_command_queue=commands,
        align_response_queue=replies,
    )
    assert server.align_command_queue is commands
    assert server.align_response_queue is replies
    assert server_module.Server(shared_state=FakeState()).align_command_queue is None


@pytest.mark.unit
def test_the_go_tab_has_the_sync_controls(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    for piece in (
        'id="sync"',
        'id="sync-undo"',
        'id="sync-msg"',
        "Sync on this target",
    ):
        assert piece in page
    # Offered by the turn and tilt numbers the page shows, not the sky distance
    assert "Math.abs(t.d_az) <= lim && Math.abs(t.d_alt) <= lim" in page
    # Only a telescope sitting still can be synced
    assert '$("sync").disabled = sync.busy || status !== "locked"' in page


# --------------------------------------------------------------------------- #
# Home screen: a phone can keep the page as an icon and open it full screen
# --------------------------------------------------------------------------- #


@pytest.mark.unit
def test_the_page_tells_a_phone_how_to_keep_it_on_the_home_screen(sn):
    page = sn.client.get("/go").get_data(as_text=True)
    head = page.split("</head>")[0]
    for piece in (
        '<link rel="manifest" href="/sn/manifest.webmanifest">',
        '<link rel="apple-touch-icon" href="/images/starnudge-icon-180.png">',
        '<meta name="apple-mobile-web-app-capable" content="yes">',
        '<meta name="mobile-web-app-capable" content="yes">',
        '<meta name="apple-mobile-web-app-title" content="StarNudge">',
        '<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">',
    ):
        assert piece in head
    # Under a translucent status bar the header has to start below it
    assert "viewport-fit=cover" in head
    assert "calc(10px + env(safe-area-inset-top))" in head
    # Setup says how, and the line hides itself once opened from the home screen
    assert 'id="install-tip"' in page and "Add to Home Screen" in page
    assert '$("install-tip").style.display = "none"' in page


@pytest.mark.unit
def test_the_manifest_describes_a_full_screen_app(sn):
    answer = sn.client.get("/sn/manifest.webmanifest")
    assert answer.status_code == 200
    assert answer.content_type.startswith("application/manifest+json")
    manifest = json.loads(answer.get_data(as_text=True))
    assert manifest["name"] == manifest["short_name"] == "StarNudge"
    assert manifest["display"] == "standalone"
    # Relative, so the icon opens whichever address the page was added from
    assert manifest["start_url"] == "/go" and manifest["scope"] == "/"
    assert manifest["background_color"] == manifest["theme_color"] == "#000000"
    sizes = {(i["sizes"], i["purpose"]) for i in manifest["icons"]}
    assert sizes == {
        ("192x192", "any"),
        ("192x192", "maskable"),
        ("512x512", "any"),
        ("512x512", "maskable"),
    }


@pytest.mark.unit
def test_every_icon_the_page_names_is_served_at_its_stated_size(sn):
    from PIL import Image

    manifest = json.loads(
        sn.client.get("/sn/manifest.webmanifest").get_data(as_text=True)
    )
    wanted = {(i["src"], i["sizes"]) for i in manifest["icons"]}
    wanted.add(("/images/starnudge-icon-180.png", "180x180"))
    for src, size in wanted:
        answer = sn.client.get(src)
        assert answer.status_code == 200, src
        assert answer.content_type == "image/png"
        icon = Image.open(io.BytesIO(answer.data))
        assert "%dx%d" % icon.size == size
        # No transparency: iPhones paint see-through icon corners black or white
        assert icon.mode == "RGB"
