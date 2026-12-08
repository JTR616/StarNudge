#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge sky chart data
========================

The phone page draws its own star chart (a canvas in the browser), so that
dragging and zooming stay smooth and the device does no drawing. All it needs
from the device is the sky itself, once: stars, their names, and the
constellation figures. That is this module.

The data is built ahead of time into ``astro_data/starnudge_sky.json.gz``
(about 15,500 stars to magnitude 7) and shipped with the software. Building
it means parsing the 53 MB Hipparcos catalogue, which is not something the web
server process of a 1 GB Pi should do at the eyepiece; serving a small file is.

Rebuild after changing anything here::

    cd python && python -m PiFinder.starnudge_chart

Sources, all already in ``astro_data``: ``hip_main.dat`` (Hipparcos),
``constellationship.fab`` (Stellarium's western figures) and
``iau_wgsn/iau_csn.tsv`` (IAU star names).
"""

import csv
import gzip
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PiFinder import utils

FORMAT_VERSION = 1
MAG_LIMIT = 7.0
SKY_FILE = "starnudge_sky.json.gz"

# Only stars this bright get their IAU name sent (there are 600-odd names,
# most of them on stars nobody would look for by name)
NAME_MAG_LIMIT = 4.6

CONSTELLATION_NAMES = {
    "And": "Andromeda", "Ant": "Antlia", "Aps": "Apus", "Aqr": "Aquarius",
    "Aql": "Aquila", "Ara": "Ara", "Ari": "Aries", "Aur": "Auriga",
    "Boo": "Boötes", "Cae": "Caelum", "Cam": "Camelopardalis", "Cnc": "Cancer",
    "CVn": "Canes Venatici", "CMa": "Canis Major", "CMi": "Canis Minor",
    "Cap": "Capricornus", "Car": "Carina", "Cas": "Cassiopeia", "Cen": "Centaurus",
    "Cep": "Cepheus", "Cet": "Cetus", "Cha": "Chamaeleon", "Cir": "Circinus",
    "Col": "Columba", "Com": "Coma Berenices", "CrA": "Corona Australis",
    "CrB": "Corona Borealis", "Crv": "Corvus", "Crt": "Crater", "Cru": "Crux",
    "Cyg": "Cygnus", "Del": "Delphinus", "Dor": "Dorado", "Dra": "Draco",
    "Equ": "Equuleus", "Eri": "Eridanus", "For": "Fornax", "Gem": "Gemini",
    "Gru": "Grus", "Her": "Hercules", "Hor": "Horologium", "Hya": "Hydra",
    "Hyi": "Hydrus", "Ind": "Indus", "Lac": "Lacerta", "Leo": "Leo",
    "LMi": "Leo Minor", "Lep": "Lepus", "Lib": "Libra", "Lup": "Lupus",
    "Lyn": "Lynx", "Lyr": "Lyra", "Men": "Mensa", "Mic": "Microscopium",
    "Mon": "Monoceros", "Mus": "Musca", "Nor": "Norma", "Oct": "Octans",
    "Oph": "Ophiuchus", "Ori": "Orion", "Pav": "Pavo", "Peg": "Pegasus",
    "Per": "Perseus", "Phe": "Phoenix", "Pic": "Pictor", "Psc": "Pisces",
    "PsA": "Piscis Austrinus", "Pup": "Puppis", "Pyx": "Pyxis", "Ret": "Reticulum",
    "Sge": "Sagitta", "Sgr": "Sagittarius", "Sco": "Scorpius", "Scl": "Sculptor",
    "Sct": "Scutum", "Ser": "Serpens", "Sex": "Sextans", "Tau": "Taurus",
    "Tel": "Telescopium", "Tri": "Triangulum", "TrA": "Triangulum Australe",
    "Tuc": "Tucana", "UMa": "Ursa Major", "UMi": "Ursa Minor", "Vel": "Vela",
    "Vir": "Virgo", "Vol": "Volans", "Vul": "Vulpecula",
}  # fmt: skip


def sky_path() -> Path:
    return Path(utils.astro_data_dir, SKY_FILE)


def _mdeg(value: float) -> int:
    """Degrees as whole thousandths (3.6 arc seconds: finer than a pixel at
    the chart's closest zoom)."""
    return int(round(float(value) * 1000))


def _load_hipparcos():
    """The Hipparcos catalogue as a DataFrame indexed by HIP number."""
    from skyfield.api import load
    from skyfield.data import hipparcos

    with load.open(str(Path(utils.astro_data_dir, "hip_main.dat"))) as source:
        return hipparcos.load_dataframe(source)


def _read_figures(path: Path) -> List[Tuple[str, List[Tuple[int, int]]]]:
    """Stellarium's constellationship.fab: an abbreviation, a count, then
    that many pairs of HIP numbers, one line per constellation."""
    figures = []
    for line in path.read_text().splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        code, count = parts[0], int(parts[1])
        numbers = [int(p) for p in parts[2 : 2 + 2 * count]]
        figures.append((code, list(zip(numbers[0::2], numbers[1::2]))))
    return figures


def _read_star_names(path: Path) -> Dict[int, str]:
    names: Dict[int, str] = {}
    with open(path, newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source, delimiter="\t"):
            try:
                names[int(row["hip"])] = row["name"].strip()
            except (KeyError, ValueError, TypeError):
                continue
    return names


def build() -> Dict[str, Any]:
    """Everything the chart needs, as plain JSON-ready data.

    ``stars`` is a flat list, three whole numbers a star (RA and Dec in
    thousandths of a degree, magnitude in tenths), brightest first: the page
    draws "everything down to magnitude m" by stopping part-way through.
    """
    import numpy as np

    frame = _load_hipparcos()
    good = frame[
        np.isfinite(frame.ra_degrees)
        & np.isfinite(frame.dec_degrees)
        & np.isfinite(frame.magnitude)
    ]
    shown = good[good.magnitude <= MAG_LIMIT].sort_values(
        ["magnitude", "ra_degrees"], kind="mergesort"
    )

    stars: List[int] = []
    position: Dict[int, int] = {}
    for index, (hip, row) in enumerate(shown.iterrows()):
        position[int(hip)] = index
        stars += [
            _mdeg(row.ra_degrees) % 360000,
            _mdeg(row.dec_degrees),
            int(round(float(row.magnitude) * 10)),
        ]

    all_names = _read_star_names(Path(utils.astro_data_dir, "iau_wgsn", "iau_csn.tsv"))
    names = sorted(
        [position[hip], name]
        for hip, name in all_names.items()
        if hip in position and float(shown.loc[hip].magnitude) <= NAME_MAG_LIMIT
    )

    figures = []
    for code, pairs in _read_figures(
        Path(utils.astro_data_dir, "constellationship.fab")
    ):
        segments: List[int] = []
        vectors = []
        for a, b in pairs:
            if a not in good.index or b not in good.index:
                continue
            for hip in (a, b):
                ra, dec = (
                    float(good.loc[hip].ra_degrees),
                    float(good.loc[hip].dec_degrees),
                )
                segments += [_mdeg(ra) % 360000, _mdeg(dec)]
                r, d = np.deg2rad(ra), np.deg2rad(dec)
                vectors.append(
                    [np.cos(d) * np.cos(r), np.cos(d) * np.sin(r), np.sin(d)]
                )
        if not segments:
            continue
        # The name sits at the middle of the figure's stars
        mean = np.mean(np.array(vectors), axis=0)
        mean /= np.linalg.norm(mean)
        label = [
            _mdeg(np.rad2deg(np.arctan2(mean[1], mean[0])) % 360) % 360000,
            _mdeg(np.rad2deg(np.arcsin(mean[2]))),
        ]
        figures.append(
            {
                "c": code,
                "n": CONSTELLATION_NAMES.get(code, code),
                "at": label,
                "seg": segments,
            }
        )

    return {
        "v": FORMAT_VERSION,
        "mag_limit": MAG_LIMIT,
        "stars": stars,
        "names": names,
        "figures": figures,
    }


def encode(data: Dict[str, Any]) -> bytes:
    """The gzipped bytes that are shipped and served. ``mtime=0`` and sorted,
    tight JSON make the same data always give the same file."""
    text = json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
    return gzip.compress(text.encode("utf-8"), compresslevel=9, mtime=0)


def sky_bytes() -> Optional[bytes]:
    """The shipped chart data, still gzipped, or None if it is missing."""
    try:
        return sky_path().read_bytes()
    except OSError:
        return None


def load() -> Dict[str, Any]:
    """The shipped chart data, decoded (for tests and tools)."""
    return json.loads(gzip.decompress(sky_path().read_bytes()).decode("utf-8"))


if __name__ == "__main__":
    payload = encode(build())
    sky_path().write_bytes(payload)
    built = load()
    print(
        f"{sky_path()}: {len(payload) / 1024:.0f} KB, "
        f"{len(built['stars']) // 3} stars, {len(built['names'])} names, "
        f"{len(built['figures'])} figures"
    )
