"""The sky data shipped for the phone page's star chart."""

import gzip
import json
import math

import pytest

from PiFinder import starnudge_chart as chart


@pytest.fixture(scope="module")
def sky():
    return chart.load()


def star(sky, index):
    ra, dec, mag = sky["stars"][3 * index : 3 * index + 3]
    return ra / 1000, dec / 1000, mag / 10


def named(sky, name):
    index = {n: i for i, n in sky["names"]}[name]
    return star(sky, index)


def separation(ra1, dec1, ra2, dec2):
    a, b, c, d = map(math.radians, (ra1, dec1, ra2, dec2))
    cosine = math.sin(b) * math.sin(d) + math.cos(b) * math.cos(d) * math.cos(a - c)
    return math.degrees(math.acos(max(-1.0, min(1.0, cosine))))


@pytest.mark.unit
def test_the_shipped_file_is_what_the_builder_makes():
    """If the builder or its sources change, the file must be rebuilt
    (python -m PiFinder.starnudge_chart), or the page draws stale data."""
    assert chart.encode(chart.build()) == chart.sky_bytes()


@pytest.mark.unit
def test_the_file_is_small_enough_for_a_phone_over_the_device_wifi():
    assert len(chart.sky_bytes()) < 150_000


@pytest.mark.unit
def test_stars_run_brightest_first_down_to_the_limit(sky):
    assert sky["v"] == chart.FORMAT_VERSION and sky["mag_limit"] == chart.MAG_LIMIT
    assert len(sky["stars"]) % 3 == 0
    count = len(sky["stars"]) // 3
    assert 15000 < count < 16000
    mags = sky["stars"][2::3]
    assert mags == sorted(mags), "the page stops part-way through for the zoom it is at"
    assert mags[-1] <= chart.MAG_LIMIT * 10
    assert all(0 <= ra < 360000 for ra in sky["stars"][0::3])
    assert all(-90000 <= dec <= 90000 for dec in sky["stars"][1::3])


@pytest.mark.unit
@pytest.mark.parametrize(
    "name, ra, dec, mag",
    [
        ("Sirius", 101.287, -16.716, -1.4),
        ("Vega", 279.234, 38.783, 0.0),
        ("Capella", 79.172, 45.998, 0.1),
        ("Polaris", 37.95, 89.264, 2.0),
        ("Albireo", 292.68, 27.96, 3.1),
    ],
)
def test_named_stars_are_where_they_should_be(sky, name, ra, dec, mag):
    got_ra, got_dec, got_mag = named(sky, name)
    assert separation(got_ra, got_dec, ra, dec) < 0.05
    assert got_mag == pytest.approx(mag, abs=0.25)


@pytest.mark.unit
def test_only_reasonably_bright_stars_carry_a_name(sky):
    assert 300 < len(sky["names"]) < 450
    for index, name in sky["names"]:
        assert name and star(sky, index)[2] <= chart.NAME_MAG_LIMIT


@pytest.mark.unit
def test_all_88_constellations_have_a_figure_and_a_full_name(sky):
    figures = {f["c"]: f for f in sky["figures"]}
    assert len(figures) == 88 and set(figures) == set(chart.CONSTELLATION_NAMES)
    for figure in figures.values():
        assert figure["n"] == chart.CONSTELLATION_NAMES[figure["c"]]
        assert figure["seg"] and len(figure["seg"]) % 4 == 0


@pytest.mark.unit
def test_the_big_dipper_is_drawn_between_its_real_stars(sky):
    """Each line end must sit on a star of the chart."""
    positions = {
        (sky["stars"][i], sky["stars"][i + 1]) for i in range(0, len(sky["stars"]), 3)
    }
    segments = {f["c"]: f for f in sky["figures"]}["UMa"]["seg"]
    ends = {(segments[i], segments[i + 1]) for i in range(0, len(segments), 2)}
    assert ends <= positions
    dubhe, merak = named(sky, "Dubhe"), named(sky, "Merak")
    as_drawn = {
        (round(ra, 3), round(dec, 3))
        for ra, dec in ((r / 1000, d / 1000) for r, d in ends)
    }
    assert (round(dubhe[0], 3), round(dubhe[1], 3)) in as_drawn
    assert (round(merak[0], 3), round(merak[1], 3)) in as_drawn
    # and the pointers are joined to each other
    pairs = [tuple(segments[i : i + 4]) for i in range(0, len(segments), 4)]
    joined = [
        p
        for p in pairs
        if {(p[0] / 1000, p[1] / 1000), (p[2] / 1000, p[3] / 1000)}
        == {dubhe[:2], merak[:2]}
    ]
    assert len(joined) == 1


@pytest.mark.unit
def test_constellation_names_sit_inside_their_figures(sky):
    figures = {f["c"]: f for f in sky["figures"]}
    for code, near in (
        ("Ori", (83.8, -1.2)),
        ("UMa", (165.0, 55.0)),
        ("Cyg", (305.0, 42.0)),
        ("Lyr", (284.0, 36.0)),
    ):
        at = figures[code]["at"]
        assert separation(at[0] / 1000, at[1] / 1000, *near) < 12, code


@pytest.mark.unit
def test_the_bytes_decode_as_plain_json():
    data = json.loads(gzip.decompress(chart.sky_bytes()).decode("utf-8"))
    assert set(data) == {"v", "mag_limit", "stars", "names", "figures"}
