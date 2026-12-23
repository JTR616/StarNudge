#!/usr/bin/python
# -*- coding:utf-8 -*-
"""
StarNudge phone interface
=========================

StarNudge has no screen, keypad or GPS: a phone's browser is the whole user
interface. This module adds that interface to PiFinder's web server:

* ``/go``            the single-page phone app (``views/starnudge.html``)
* ``/sn/state``      everything the page shows, polled a few times a second
* ``/sn/time``       the phone tells the device what time it is
* ``/sn/sites``      saved observing sites (PiFinder's Locations)
* ``/sn/search``     find an object by name or designation
* ``/sn/tonight``    showpiece objects that are up right now
* ``/sn/near``       showpiece objects close to where the telescope points now
* ``/sn/object.jpg`` the survey photograph of an object
* ``/sn/chart/sky``  stars and constellation figures for the phone's star chart
* ``/sn/chart/objects`` showpieces and planets to mark on it
* ``/sn/target``     choose / clear the push-to target
* ``/sn/camera.jpg`` the latest camera frame
* ``/sn/focus``      focus quality (HFD) of the latest frame
* ``/sn/camera/mode`` daylight / night exposure, for daytime alignment
* ``/sn/align``      tell the finder where the telescope is pointing in the frame
* ``/sn/sync``       re-align on the target, once it is centred in the eyepiece
* ``/sn/power``      clean shutdown / restart
* ``/sn/sensor``     motion sensor: status, and switching it on or off
* ``/sn/wifi``       Wi-Fi mode (access point or client): status, and switching
* ``/sn/update``     the installed version; looking for and installing an update
* ``/sn/manifest.webmanifest``  name, icon and full-screen setting for a
  phone that keeps the page on its home screen

It is registered from ``Server.__init__`` the same way ``api_extensions`` is,
and keeps its hands off the rest of the server. Everything runs in the web
server process, so the object search reads the SQLite database directly
instead of the in-memory catalogs (which live in the main process).

None of these routes need the web password: asking for a password in the
dark, with gloves on, would make the page unusable at the eyepiece. That is a
choice, not an oversight, and it means anyone on the same network can do what
the page can do: shut the device down or restart it, move the alignment point,
add or delete observing sites, set the time and the target, switch the motion
sensor on or off, switch the device between its own Wi-Fi network and
joining one it knows (which restarts it), and install the latest published
StarNudge software (only ever from the StarNudge repository's ``starnudge``
branch, and only forwards; see starnudge_update). On the device's own
network that is whoever has its Wi-Fi password; in Client mode it is everyone
on the network it joined. The saved networks and their passwords, the access point's name
and the operating system stay behind the password on PiFinder's own pages.
Requests that change anything must carry a JSON body, which a browser will
not send from another website.
"""

import contextlib
import datetime
import io
import json
import logging
import math
import os
import queue
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from flask import Response, redirect, request

from PiFinder import (
    calc_utils,
    config,
    starnudge,
    starnudge_chart,
    starnudge_imu,
    starnudge_update,
    starnudge_wifi,
    utils,
)
from PiFinder.calc_utils import sf_utils
from PiFinder.obj_types import OBJ_TYPES
from PiFinder.types.positioning import AlignCancel, AlignOnRaDec

logger = logging.getLogger("StarNudge.Web")

# Catalogs shown as the object's main designation, best first.
_TITLE_PRIORITY = ["M", "NGC", "IC", "C", "Str", "Sh2", "B", "Col", "Arp", "Abl", "H"]

# What a user may type in front of a number, mapped to a catalog code.
_PREFIX_ALIASES = {
    "m": "M",
    "messier": "M",
    "c": "C",
    "caldwell": "C",
    "ngc": "NGC",
    "n": "NGC",
    "ic": "IC",
    "sh": "Sh2",
    "sh2": "Sh2",
    "sharpless": "Sh2",
    "b": "B",
    "barnard": "B",
    "arp": "Arp",
    "abell": "Abl",
    "abl": "Abl",
    "col": "Col",
    "cr": "Col",
    "collinder": "Col",
    "h": "H",
    "herschel": "H",
}

_DESIGNATION_RE = re.compile(r"^\s*([a-zA-Z]+[a-zA-Z0-9]*?)[\s\-]*(\d+)\s*$")

# Herschel-style listings ("H VIII 22") stored in the names table
_ROMAN_LISTING_RE = re.compile(r"^[A-Za-z]{1,4}[\s\-]+[IVXLC]+[\s\-]+\d+")

# Solar-system bodies offered as targets, with the names sf_utils uses.
_PLANETS = [
    "MOON",
    "MERCURY",
    "VENUS",
    "MARS",
    "JUPITER",
    "SATURN",
    "URANUS",
    "NEPTUNE",
]

# Catalogs that make up the "Tonight's best" list.
_SHOWPIECE_CATALOGS = ("M", "C", "Str")

# Catalogs offered for browsing whole on the Find tab, in this order. The
# very long ones (NGC, IC) are left to search.
_BROWSE_CATALOGS = (
    ("M", "Messier"),
    ("C", "Caldwell"),
    ("H", "Herschel 400"),
    ("Ta2", "TAAS 200"),
    ("Str", "Bright stars"),
)

_TONIGHT_MIN_ALT = 20.0
# While the Sun is up (or nearly), nothing this close to it is ever offered
# as a target: sweeping a telescope across the Sun blinds.
_SUN_UP_ALT = -6.0
_SUN_KEEP_OUT_DEG = 30.0
_ON_TARGET_DEG = 0.25
_DAY_MODE_SECONDS = 90
# A pointing fix older than this is not shown as current. The camera exposes
# for at most 1 s and a solve takes well under that, so several frames in a
# row have failed by the time this passes.
_FIX_FRESH_SECONDS = 5.0
# How long the last solve still counts as "locked" once frames stop solving:
# about two frames. After that, and until _FIX_FRESH_SECONDS, it is "checking".
_FAILED_GRACE_SECONDS = 2.0
# No new camera frame (or no solve attempt on fresh frames) for this long
# means that part of the device has stopped. Longer than the 30 s capture
# interval the camera drops to in power-save.
_STALL_SECONDS = 60.0
_MAX_QUERY_LENGTH = 64
_CAMERA_NATIVE = 512
# Sync: re-aligning on the target once it is centred in the eyepiece.
# The page offers it only when the turn and tilt numbers it shows are both
# within _SYNC_SHOW_DEG, so the button never sits under a reading that says
# the telescope is still well off. A sync that would move the alignment
# further than _SYNC_ASK_DEG (measured on the sky) is almost always the wrong
# object in the eyepiece, so it has to be asked for a second time. The solver
# answers on its next solve; _SYNC_WAIT_SECONDS is several frames.
_SYNC_SHOW_DEG = 1.0
_SYNC_ASK_DEG = 2.0
_SYNC_WAIT_SECONDS = 6.0
# "Near here": how wide a circle around the current pointing may be asked for,
# the lowest an object may sit and still be offered, and how many to list.
_NEAR_RADII = (10.0, 20.0, 40.0)
_NEAR_DEFAULT_RADIUS = 20.0
_NEAR_MIN_ALT = 10.0
_NEAR_LIMIT = 40
_STAR_TYPES = {"*", "D*", "***"}
# Brightness limits offered for Near here, for skies that are not dark.
# Magnitude runs backwards: a limit of 9 keeps magnitude 9 and brighter.
_NEAR_MAG_LIMITS = (9.0, 7.0)
_NEAR_DEFAULT_MAG: Optional[float] = 9.0
_NEAR_MAG_ANY = "any"
# Object photographs are sent to the phone no larger than this, in pixels.
_OBJECT_IMAGE_SIZE = 512
# A bright patch wider than this many pixels is a badly defocused star, not
# one whose size the focus number can measure (focus_hfd's own cap).
_FOCUS_BLOB_CAP_PX = 50
_SAFE_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9+_.\-]+$")


def _json(data: Any, status: int = 200) -> Response:
    return Response(
        json.dumps(data, default=str, ensure_ascii=False),
        status=status,
        content_type="application/json; charset=utf-8",
    )


def _first_mag(mag_json: Optional[str]) -> Optional[float]:
    """The headline magnitude out of the objects.mag JSON blob, if any."""
    if not mag_json:
        return None
    try:
        data = json.loads(mag_json)
    except (TypeError, ValueError):
        return None
    raw = data.get("filter_mag") if isinstance(data, dict) else None
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if math.isnan(value) or value > 30:
        return None
    return round(value, 1)


def parse_designation(text: str) -> Optional[Tuple[str, int]]:
    """``"m31"`` / ``"NGC 7000"`` / ``"sh2-155"`` -> ``("M", 31)`` etc.

    Returns None when the text is not "<catalog><number>". An unknown
    prefix is passed through as typed so any catalog code in the database
    can be matched case-insensitively by the caller.
    """
    match = _DESIGNATION_RE.match(text or "")
    if not match:
        return None
    prefix, number = match.group(1), int(match.group(2))
    return _PREFIX_ALIASES.get(prefix.lower(), prefix), number


def _is_common_name(name: str) -> bool:
    """True for a real name ("Orion Nebula"), False for another catalog
    listing that happens to live in the names table ("NGC 224", "H VIII 22")."""
    if parse_designation(name) is not None or name.startswith("WDS"):
        return False
    return _ROMAN_LISTING_RE.match(name) is None


def angular_separation(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    """Great-circle distance in degrees between two RA/Dec points (degrees)."""
    r1, d1, r2, d2 = (math.radians(v) for v in (ra1, dec1, ra2, dec2))
    cos_sep = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(
        r1 - r2
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, cos_sep))))


class _Target:
    """Minimal ``.ra`` / ``.dec`` holder accepted by ``calc_utils.aim_degrees``."""

    def __init__(self, ra: float, dec: float):
        self.ra = ra
        self.dec = dec


class ObjectFinder:
    """Read-only object lookup straight from PiFinder's objects database."""

    def __init__(self, db_path=None, excluded=None):
        self.db_path = str(db_path or utils.pifinder_db)
        self.excluded = set(
            excluded if excluded is not None else starnudge.excluded_catalogs()
        )
        self._showpieces: Optional[List[Dict]] = None
        self._catalogs: Dict[str, List[Dict]] = {}
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _connect(self):
        """A read-only connection that is closed when the block ends
        (sqlite3's own context manager only ends the transaction)."""
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    # -- building result records ------------------------------------------- #

    def _records_for(
        self, conn, object_ids: List[int], prefer: Optional[str] = None
    ) -> Dict[int, Dict]:
        """One display record per object id (objects outside every kept
        catalog are dropped). ``prefer`` is a catalog code to title the
        records by when the object is listed in it (what the user typed)."""
        if not object_ids:
            return {}
        marks = ",".join("?" * len(object_ids))
        listings: Dict[int, List[Tuple[str, int]]] = {}
        for row in conn.execute(
            f"SELECT object_id, catalog_code, sequence FROM catalog_objects "
            f"WHERE object_id IN ({marks})",
            object_ids,
        ):
            if row["catalog_code"] in self.excluded:
                continue
            listings.setdefault(row["object_id"], []).append(
                (row["catalog_code"], row["sequence"])
            )

        names: Dict[int, List[str]] = {}
        for row in conn.execute(
            f"SELECT object_id, common_name FROM names "
            f"WHERE object_id IN ({marks}) ORDER BY rowid",
            object_ids,
        ):
            names.setdefault(row["object_id"], []).append(row["common_name"])

        records: Dict[int, Dict] = {}
        for row in conn.execute(
            f"SELECT id, obj_type, ra, dec, const, mag FROM objects "
            f"WHERE id IN ({marks})",
            object_ids,
        ):
            entries = listings.get(row["id"])
            if not entries:
                continue

            def rank(entry):
                code = entry[0]
                if prefer is not None and code.lower() == prefer.lower():
                    return -1
                return (
                    _TITLE_PRIORITY.index(code)
                    if code in _TITLE_PRIORITY
                    else len(_TITLE_PRIORITY)
                )

            entries.sort(key=rank)
            code, sequence = entries[0]
            title = f"{code} {sequence}"
            # First name that is a real name, not another designation
            common = ""
            for name in names.get(row["id"], []):
                if _is_common_name(name):
                    common = name
                    break
            if code == "Str" and common:
                title = common
                common = ""
            records[row["id"]] = {
                "key": f"o:{row['id']}",
                "title": title,
                "name": common,
                "also": [f"{c} {s}" for c, s in entries[1:4]],
                "catalog": code,
                "type": OBJ_TYPES.get(row["obj_type"], row["obj_type"] or ""),
                "type_code": row["obj_type"],
                "const": row["const"] or "",
                "mag": _first_mag(row["mag"]),
                "ra": float(row["ra"]),
                "dec": float(row["dec"]),
            }
        return records

    # -- public lookups ----------------------------------------------------- #

    def get(self, object_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            return self._records_for(conn, [int(object_id)]).get(int(object_id))

    def image_names(self, object_id: int) -> List[str]:
        """The names an object's photograph may be filed under, most likely
        first: each catalog designation without its space ("M31"), then its
        other names with the spaces removed. PiFinder's image set is filed
        by exactly these (see ``cat_images.resolve_image_name``)."""
        with self._connect() as conn:
            listings = [
                (row["catalog_code"], row["sequence"])
                for row in conn.execute(
                    "SELECT catalog_code, sequence FROM catalog_objects "
                    "WHERE object_id = ?",
                    (int(object_id),),
                )
            ]
            names = [
                row["common_name"]
                for row in conn.execute(
                    "SELECT common_name FROM names WHERE object_id = ? ORDER BY rowid",
                    (int(object_id),),
                )
            ]
        listings.sort(
            key=lambda entry: _TITLE_PRIORITY.index(entry[0])
            if entry[0] in _TITLE_PRIORITY
            else len(_TITLE_PRIORITY)
        )
        out: List[str] = []
        for candidate in [f"{code}{seq}" for code, seq in listings] + [
            "".join(str(name).split()) for name in names
        ]:
            if candidate and candidate not in out:
                out.append(candidate)
        return out

    def search(self, text: str, limit: int = 25) -> List[Dict]:
        """Objects matching a designation ("m 31") or part of a name."""
        text = (text or "").strip()[:_MAX_QUERY_LENGTH]
        if not text:
            return []
        ordered_ids: List[int] = []
        prefer: Optional[str] = None
        with self._connect() as conn:
            designation = parse_designation(text)
            if designation is not None:
                code, number = designation
                if code not in self.excluded:
                    for row in conn.execute(
                        "SELECT object_id FROM catalog_objects "
                        "WHERE catalog_code = ? COLLATE NOCASE AND sequence = ?",
                        (code, number),
                    ):
                        ordered_ids.append(row["object_id"])
                if ordered_ids:
                    prefer = code

            pattern = text.replace("%", "").replace("_", " ")
            rows = []
            if not ordered_ids:
                # A designation that hit is the whole answer ("m 4" must not
                # also list every name containing "m 4"); otherwise match names.
                rows = conn.execute(
                    "SELECT object_id, common_name FROM names "
                    "WHERE common_name LIKE ? LIMIT 400",
                    (f"%{pattern}%",),
                ).fetchall()
            lowered = pattern.lower()

            def name_rank(row):
                name = row["common_name"].lower()
                if name == lowered:
                    return 0
                if name.startswith(lowered):
                    return 1
                if f" {lowered}" in name:
                    return 2
                return 3

            for row in sorted(rows, key=name_rank):
                if row["object_id"] not in ordered_ids:
                    ordered_ids.append(row["object_id"])

            ordered_ids = ordered_ids[:120]
            records = self._records_for(conn, ordered_ids, prefer)

        results = [records[oid] for oid in ordered_ids if oid in records]
        return results[:limit]

    def browse_catalogs(self) -> List[Dict]:
        """The catalogs that can be browsed whole, with their sizes."""
        out = []
        for code, name in _BROWSE_CATALOGS:
            if code in self.excluded:
                continue
            count = len(self.catalog(code))
            if count:
                out.append({"code": code, "name": name, "count": count})
        return out

    def catalog(self, code: str) -> List[Dict]:
        """Every object of one browsable catalog, in catalog order, titled
        by that catalog ("M 31", not its NGC number). Loaded once each."""
        wanted = {c.lower(): c for c, _ in _BROWSE_CATALOGS}.get(
            str(code or "").strip().lower()
        )
        if wanted is None or wanted in self.excluded:
            raise ValueError("Unknown catalog")
        with self._lock:
            if wanted not in self._catalogs:
                with self._connect() as conn:
                    rows = conn.execute(
                        "SELECT object_id, sequence FROM catalog_objects "
                        "WHERE catalog_code = ? ORDER BY sequence",
                        (wanted,),
                    ).fetchall()
                    records = self._records_for(
                        conn, [row["object_id"] for row in rows], prefer=wanted
                    )
                listing = []
                for row in rows:
                    record = records.get(row["object_id"])
                    if record is not None:
                        listing.append(dict(record, seq=int(row["sequence"])))
                self._catalogs[wanted] = listing
            return self._catalogs[wanted]

    def showpieces(self) -> List[Dict]:
        """Messier, Caldwell and named bright stars; loaded once."""
        with self._lock:
            if self._showpieces is None:
                codes = [c for c in _SHOWPIECE_CATALOGS if c not in self.excluded]
                marks = ",".join("?" * len(codes))
                with self._connect() as conn:
                    ids = [
                        row["object_id"]
                        for row in conn.execute(
                            f"SELECT DISTINCT object_id FROM catalog_objects "
                            f"WHERE catalog_code IN ({marks})",
                            codes,
                        )
                    ]
                    records = self._records_for(conn, ids)
                self._showpieces = list(records.values())
            return self._showpieces


class StarNudgeWeb:
    """State and request handlers for the phone page."""

    def __init__(self, server_instance):
        self.server = server_instance
        self.finder = ObjectFinder()
        self.target: Optional[Dict] = None
        self.site_name: Optional[str] = None
        self._default_site_tried = False
        self._sf_location: Optional[Tuple[float, float, float]] = None
        self._planet_cache: Tuple[float, Any, Dict] = (0.0, None, {})
        self._sun: Optional[Dict] = None
        self._last_activity_ping = 0.0
        self._day_until = 0.0
        self._options: Tuple[float, Dict[str, Any]] = (0.0, {})
        self._started = time.time()
        # The alignment point a Sync replaced, (Y, X), for Undo. Kept only
        # while the software runs.
        self._sync_undo: Optional[Tuple[float, float]] = None
        self._sync_lock = threading.Lock()

    def _option(self, name: str, default: Any = None) -> Any:
        """A config option, re-read from disk at most every few seconds (the
        state poll runs several times a second)."""
        stamp, cached = self._options
        if time.time() - stamp > 5:
            cfg = config.Config()
            cached = {
                "screen_direction": cfg.get_option("screen_direction"),
                "pushto_az_arrows": cfg.get_option("pushto_az_arrows", "Default"),
                "imu_type": cfg.get_option("imu_type", "pi"),
            }
            self._options = (time.time(), cached)
        return cached.get(name, default)

    # -- shared-state helpers ------------------------------------------------ #

    @property
    def shared_state(self):
        return self.server.shared_state

    def _now(self) -> Optional[datetime.datetime]:
        try:
            return self.shared_state.datetime()
        except Exception:
            return None

    def _location(self):
        """The current Location if it is locked, else None; also keeps this
        process's skyfield observer in step with it."""
        try:
            location = self.shared_state.location()
        except Exception:
            return None
        if location is None or not getattr(location, "lock", False):
            return None
        key = (location.lat, location.lon, location.altitude)
        if key != self._sf_location:
            sf_utils.set_location(*key)
            self._sf_location = key
        return location

    def _altaz(self, ra: float, dec: float, dt) -> Tuple[Optional[float], ...]:
        try:
            alt, az = sf_utils.radec_to_altaz(ra, dec, dt)
            return float(alt), float(az)
        except Exception as e:
            logger.debug("alt/az failed: %s", e)
            return None, None

    def _planets(self, dt) -> Dict[str, Dict]:
        """Planet positions, recomputed at most once a minute, or at once
        when the observing site changes (their alt/az depend on it)."""
        stamp, site, cached = self._planet_cache
        if cached and site == self._sf_location and time.time() - stamp < 60:
            return cached
        planets: Dict[str, Dict] = {}
        try:
            raw = sf_utils.calc_planets(dt)
        except Exception as e:
            logger.debug("planet calc failed: %s", e)
            raw = {}
        for name in _PLANETS:
            info = raw.get(name)
            if not info:
                continue
            ra, dec = info["radec"]
            alt, az = info["altaz"]
            try:
                mag: Optional[float] = round(float(info.get("mag")), 1)
            except (TypeError, ValueError):
                mag = None
            planets[name] = {
                "key": f"p:{name}",
                "title": name.capitalize(),
                "name": "",
                "also": [],
                "catalog": "PL",
                "type": "Moon" if name == "MOON" else "Planet",
                "type_code": "Pla",
                "const": "",
                "mag": mag,
                "ra": float(ra),
                "dec": float(dec),
                "alt": round(float(alt), 1),
                "az": round(float(az), 1),
            }
        sun = raw.get("SUN")
        if sun:
            self._sun = {
                "ra": float(sun["radec"][0]),
                "dec": float(sun["radec"][1]),
                "alt": float(sun["altaz"][0]),
            }
        if planets:
            self._planet_cache = (time.time(), self._sf_location, planets)
        return planets

    def _sun_danger(self, dt) -> Optional[Dict]:
        """The Sun's position while it is up (or in bright twilight), else
        None. Needs time and site; unknown counts as "not up"."""
        self._planets(dt)
        sun = self._sun
        if sun is None or sun["alt"] < _SUN_UP_ALT:
            return None
        return sun

    def _near_sun(self, sun: Optional[Dict], ra: float, dec: float) -> bool:
        if sun is None:
            return False
        return angular_separation(sun["ra"], sun["dec"], ra, dec) < _SUN_KEEP_OUT_DEG

    def _with_altaz(self, record: Dict, dt, located: bool) -> Dict:
        out = dict(record)
        if located and dt is not None and "alt" not in out:
            alt, az = self._altaz(out["ra"], out["dec"], dt)
            out["alt"] = None if alt is None else round(alt, 1)
            out["az"] = None if az is None else round(az, 1)
        return out

    # -- time and place ------------------------------------------------------ #

    def set_time(self, epoch_ms: float) -> Dict:
        """Take the phone's clock as the device's observing time."""
        phone = datetime.datetime.fromtimestamp(
            float(epoch_ms) / 1000.0, tz=datetime.timezone.utc
        )
        if phone.year < 2024:
            raise ValueError("That clock is not set")
        current = self._now()
        if current is None or abs((current - phone).total_seconds()) > 20:
            # Forced: with no GPS the phone is the only clock there is
            self.server.gps_queue.put(("time_force", phone))
            return {"set": True}
        return {"set": False}

    def _apply_site(self, name: str, lat: float, lon: float, altitude: float):
        queue = self.server.gps_queue
        # A location that came from the web is otherwise kept for the whole
        # session; reset first so choosing a different site takes effect.
        queue.put(("reset", None))
        queue.put(
            (
                "fix",
                {
                    "lat": float(lat),
                    "lon": float(lon),
                    "altitude": float(altitude),
                    "error_in_m": 0,
                    "source": "WEB",
                    "lock": True,
                    "lock_type": 3,
                },
            )
        )
        self.site_name = name

    def sites(self) -> List[Dict]:
        cfg = config.Config()
        return [
            {
                "index": index,
                "name": loc.name,
                "lat": loc.latitude,
                "lon": loc.longitude,
                "alt": loc.height,
                "is_default": bool(loc.is_default),
            }
            for index, loc in enumerate(cfg.locations.locations)
        ]

    def choose_site(self, index: int) -> Dict:
        cfg = config.Config()
        locations = cfg.locations.locations
        if not 0 <= index < len(locations):
            raise ValueError("No such site")
        chosen = locations[index]
        cfg.locations.set_default(chosen)
        cfg.save_locations()
        self.server.ui_queue.put("reload_config")
        self._apply_site(chosen.name, chosen.latitude, chosen.longitude, chosen.height)
        return {"name": chosen.name}

    def add_site(self, name: str, lat: float, lon: float, altitude: float) -> Dict:
        from PiFinder.locations import Location

        name = (name or "").strip() or "My site"
        lat, lon, altitude = float(lat), float(lon), float(altitude or 0)
        if not -90 <= lat <= 90:
            raise ValueError("Latitude must be between -90 and 90")
        if not -180 <= lon <= 180:
            raise ValueError("Longitude must be between -180 and 180")
        if not -1000 <= altitude <= 10000:
            raise ValueError("Altitude must be between -1000 and 10000 meters")
        cfg = config.Config()
        new_site = Location(
            name=name,
            latitude=lat,
            longitude=lon,
            height=altitude,
            error_in_m=0,
            source="StarNudge",
        )
        cfg.locations.add_location(new_site)
        cfg.locations.set_default(new_site)
        cfg.save_locations()
        self.server.ui_queue.put("reload_config")
        self._apply_site(name, lat, lon, altitude)
        return {"name": name}

    def delete_site(self, index: int) -> Dict:
        cfg = config.Config()
        locations = cfg.locations.locations
        if not 0 <= index < len(locations):
            raise ValueError("No such site")
        cfg.locations.remove_location(locations[index])
        cfg.save_locations()
        self.server.ui_queue.put("reload_config")
        return {"deleted": True}

    def _load_default_site_once(self):
        """With no GPS, start each session at the saved default site."""
        if self._default_site_tried:
            return
        self._default_site_tried = True
        try:
            location = self.shared_state.location()
            if location is not None and getattr(location, "lock", False):
                return  # something (a GPS, the old web page) already set it
            default = config.Config().locations.default_location
            if default is not None:
                self._apply_site(
                    default.name, default.latitude, default.longitude, default.height
                )
        except Exception as e:
            logger.warning("Could not load default site: %s", e)

    # -- targets ------------------------------------------------------------- #

    def set_target(self, key: str) -> Dict:
        kind, _, value = (key or "").partition(":")
        if kind == "o":
            record = self.finder.get(int(value))
            if record is None:
                raise ValueError("Unknown object")
            record = dict(record, image=self._image_path(int(value)) is not None)
        elif kind == "p":
            dt = self._now()
            if dt is None or self._location() is None:
                raise ValueError("Set the time and site first")
            record = self._planets(dt).get(value.upper())
            if record is None:
                raise ValueError("Unknown planet")
        else:
            raise ValueError("Unknown target")
        dt = self._now()
        if dt is not None and self._location() is not None:
            if self._near_sun(self._sun_danger(dt), record["ra"], record["dec"]):
                raise ValueError(
                    f"{record['title']} is too close to the Sun right now. "
                    "Never point a telescope near the Sun."
                )
        self.target = dict(record)
        return self.target

    def clear_target(self):
        self.target = None

    def _target_state(
        self, dt, location, solution, fix_ok: bool = True
    ) -> Optional[Dict]:
        """The chosen target with where it is and how far to move.

        ``fix_ok`` is False when the last pointing fix is stale: the
        separation and arrows are still reported (they describe the last
        known position) but "on target" is never claimed from old data."""
        target = self.target
        if target is None:
            return None
        out = dict(target)
        if target["key"].startswith("p:") and dt is not None and location is not None:
            # Planets move: follow them
            fresh = self._planets(dt).get(target["key"][2:])
            if fresh:
                out.update(ra=fresh["ra"], dec=fresh["dec"])
                target.update(ra=fresh["ra"], dec=fresh["dec"])
        out.pop("alt", None)
        out.pop("az", None)
        out.update(alt=None, az=None, d_az=None, d_alt=None, sep=None, on_target=False)
        if dt is not None and location is not None:
            alt, az = self._altaz(out["ra"], out["dec"], dt)
            out["alt"] = None if alt is None else round(alt, 1)
            out["az"] = None if az is None else round(az, 1)

        if solution is not None and solution.has_pointing():
            try:
                d_az, d_alt = calc_utils.aim_degrees(
                    self.shared_state,
                    "Alt/Az",
                    self._option("screen_direction"),
                    _Target(out["ra"], out["dec"]),
                )
            except Exception as e:
                logger.debug("aim_degrees failed: %s", e)
                d_az, d_alt = None, None
            if d_az is not None and d_alt is not None:
                if self._option("pushto_az_arrows", "Default") == "Reverse":
                    d_az = -d_az
                out["d_az"] = round(float(d_az), 2)
                out["d_alt"] = round(float(d_alt), 2)
            aligned = solution.pointing.aligned.estimate
            sep = angular_separation(aligned.RA, aligned.Dec, out["ra"], out["dec"])
            out["sep"] = round(sep, 2)
            out["on_target"] = fix_ok and sep <= _ON_TARGET_DEG
        return out

    # -- is the pointing current? ------------------------------------------- #

    @staticmethod
    def _fix_age(solution, now: float) -> Optional[float]:
        """Seconds since the reading behind the shown position was taken.

        After a failed solve the integrator keeps the old position and leaves
        ``estimate_time`` alone, so that (or the last successful solve) is the
        true age of what is on screen."""
        stamps = [t for t in (solution.estimate_time, solution.last_solve_success) if t]
        if not stamps:
            return None
        return max(0.0, now - max(stamps))

    @staticmethod
    def _fix_status(source: Optional[str], age: Optional[float]) -> str:
        """locked: fresh camera solve. tracking: fresh motion-sensor estimate.
        checking: the camera has stopped solving, but only just. lost: there
        is an old position but nothing current."""
        if age is None or age > _FIX_FRESH_SECONDS:
            return "lost"
        if source == "IMU":
            return "tracking"
        if source == "CAM":
            return "locked"
        # CAM_FAILED: the newest frame did not solve; the position is from
        # the last good one. One or two bad frames happen while sitting still
        # on an object (a passing cloud, an aircraft), and "Locked on" should
        # not blink for those. But a telescope being pushed also fails every
        # frame, and then the position is wrong while still looking current.
        # So after a short grace it is "checking": the numbers stay, but it
        # is no longer called locked and can no longer be on target.
        if age <= _FAILED_GRACE_SECONDS:
            return "locked"
        return "checking"

    @staticmethod
    def _camera_pose(solution, source: Optional[str], status: str) -> Optional[Dict]:
        """Where the camera frame on screen is looking, for drawing the sky
        over it: centre RA/Dec, roll and field width, all in degrees.

        Only for a current camera solve. A motion-sensor estimate, or a frame
        that did not solve, says nothing reliable about the picture being
        shown, and lines drawn in the wrong place are worse than none."""
        if status != "locked" or source != "CAM":
            return None
        try:
            camera = solution.pointing.camera.solve
            fov = solution.diagnostics.FOV
            pose = {
                "ra": round(float(camera.RA), 4),
                "dec": round(float(camera.Dec), 4),
                "roll": round(float(camera.Roll), 3),
                "fov": round(float(fov), 3),
            }
        except (AttributeError, TypeError, ValueError):
            return None
        if (
            any(value != value for value in pose.values())
            or not 1.0 < pose["fov"] < 90.0
        ):
            return None
        return pose

    def _health(self, now: float) -> Dict[str, Any]:
        """Has the camera or the solver stopped? Judged from how old their
        last output is, since this process cannot see the others directly."""
        health: Dict[str, Any] = {"ok": True, "problem": None}
        if self.server.camera_image is None:
            return health
        try:
            frame_end = float(
                self.shared_state.last_image_metadata().get("exposure_end") or 0
            )
            attempt = float(self.shared_state.solution().last_solve_attempt or 0)
        except Exception:
            # The shared state itself is unreachable: the main program is gone
            return {"ok": False, "problem": "main"}
        up_for = now - self._started
        if frame_end <= 0:
            if up_for > _STALL_SECONDS:
                health.update(ok=False, problem="camera")
            return health
        if now - frame_end > _STALL_SECONDS:
            health.update(ok=False, problem="camera")
        elif frame_end - attempt > _STALL_SECONDS and up_for > _STALL_SECONDS:
            health.update(ok=False, problem="solver")
        return health

    # -- the big poll --------------------------------------------------------- #

    def state(self, active: bool) -> Dict:
        self._load_default_site_once()
        if active:
            self._ping_activity()
        self._expire_day_mode()

        dt = self._now()
        location = self._location()

        solve: Dict[str, Any] = {
            "status": "none",
            "solved": False,
            "age": None,
            "ra": None,
            "dec": None,
            "alt": None,
            "az": None,
            "const": "",
            "stars": None,
            "source": None,
            "cam": None,
        }
        solution = None
        try:
            solution = self.shared_state.solution()
        except Exception:
            solution = None
        now = time.time()
        if solution is not None and solution.has_pointing():
            aligned = solution.pointing.aligned.estimate
            source = solution.solve_source.value if solution.solve_source else None
            age = self._fix_age(solution, now)
            status = self._fix_status(source, age)
            solve.update(
                status=status,
                # "solved" means a current fix, not "has ever solved": the
                # shared solve_state flag stays set for good after the first
                # solve, even while every later frame fails.
                solved=status in ("locked", "tracking"),
                age=None if age is None else round(age, 1),
                ra=round(float(aligned.RA), 3),
                dec=round(float(aligned.Dec), 3),
                alt=None if solution.Alt is None else round(float(solution.Alt), 1),
                az=None if solution.Az is None else round(float(solution.Az), 1),
                const=solution.constellation or "",
                source=source,
            )
            try:
                solve["stars"] = solution.diagnostics.Matches
            except AttributeError:
                pass
            solve["cam"] = self._camera_pose(solution, source, status)
        else:
            solution = None

        try:
            target_pixel = self.shared_state.target_pixel()
        except Exception:
            target_pixel = None

        return {
            "product": starnudge.PRODUCT_NAME,
            "time": {
                "set": dt is not None,
                "utc": dt.isoformat() if dt is not None else None,
            },
            "site": {
                "set": location is not None,
                "name": self.site_name,
                "lat": None if location is None else round(location.lat, 4),
                "lon": None if location is None else round(location.lon, 4),
            },
            "sun_up": (
                dt is not None
                and location is not None
                and self._sun_danger(dt) is not None
            ),
            "solve": solve,
            "target": self._target_state(
                dt, location, solution, fix_ok=bool(solve["solved"])
            ),
            "health": self._health(now),
            "align": {
                "x": None if not target_pixel else round(float(target_pixel[1]), 1),
                "y": None if not target_pixel else round(float(target_pixel[0]), 1),
            },
            "camera": {
                "available": self.server.camera_image is not None,
                "day_mode": self._day_until > time.time(),
            },
            "sync": {
                "available": self._sync_available(),
                "within": _SYNC_SHOW_DEG,
                "can_undo": self._sync_undo is not None,
            },
        }

    def _ping_activity(self):
        """Tell the main loop someone is observing (holds off power-save)."""
        now = time.time()
        if now - self._last_activity_ping > 5:
            self._last_activity_ping = now
            try:
                self.server.ui_queue.put("activity")
            except Exception:
                pass

    # -- lists --------------------------------------------------------------- #

    def search(self, text: str) -> List[Dict]:
        dt = self._now()
        located = self._location() is not None
        results: List[Dict] = []
        lowered = (text or "").strip().lower()
        if lowered and dt is not None and located:
            for name, planet in self._planets(dt).items():
                if name.lower().startswith(lowered):
                    results.append(planet)
        elif lowered:
            for name in _PLANETS:
                if name.lower().startswith(lowered):
                    results.append(
                        {
                            "key": f"p:{name}",
                            "title": name.capitalize(),
                            "name": "",
                            "also": [],
                            "catalog": "PL",
                            "type": "Moon" if name == "MOON" else "Planet",
                            "type_code": "Pla",
                            "const": "",
                            "mag": None,
                            "needs_setup": True,
                        }
                    )
        for record in self.finder.search(text):
            results.append(self._with_altaz(record, dt, located))
        return results

    def tonight(self, group: str = "all") -> Dict:
        dt = self._now()
        if dt is None or self._location() is None:
            return {"ready": False, "objects": []}
        candidates: List[Dict] = list(self._planets(dt).values())
        for record in self.finder.showpieces():
            candidates.append(self._with_altaz(record, dt, True))

        groups = {
            "galaxies": {"Gx"},
            "clusters": {"OC", "Gb", "C+N"},
            "nebulae": {"Nb", "PN", "C+N", "DN"},
            "planets": {"Pla"},
            "stars": {"*", "D*", "***"},
        }
        wanted = groups.get(group)
        sun = self._sun_danger(dt)
        visible = []
        for obj in candidates:
            if obj.get("alt") is None or obj["alt"] < _TONIGHT_MIN_ALT:
                continue
            if self._near_sun(sun, obj["ra"], obj["dec"]):
                continue
            if wanted is not None and obj["type_code"] not in wanted:
                continue
            if wanted is None and obj["type_code"] in groups["stars"]:
                continue  # stars only when asked for; they crowd the list
            visible.append(obj)

        def brightness(obj):
            # Planets first, then by magnitude; unknown magnitudes last
            planet = 0 if obj["type_code"] == "Pla" else 1
            mag = obj["mag"] if obj["mag"] is not None else 99
            return (planet, mag)

        visible.sort(key=brightness)
        return {"ready": True, "sun_up": sun is not None, "objects": visible[:60]}

    @staticmethod
    def _near_mag_limit(value: Any) -> Optional[float]:
        """The brightness limit asked for: one of the offered limits, None
        for no limit ("any"), or the default when the value is anything else."""
        if value is None:
            return None
        if isinstance(value, str) and value.strip().lower() == _NEAR_MAG_ANY:
            return None
        try:
            limit = float(value)
        except (TypeError, ValueError):
            return _NEAR_DEFAULT_MAG
        return limit if limit in _NEAR_MAG_LIMITS else _NEAR_DEFAULT_MAG

    def near(
        self,
        radius: float = _NEAR_DEFAULT_RADIUS,
        stars: bool = False,
        mag: Any = _NEAR_DEFAULT_MAG,
    ) -> Dict:
        """Showpiece objects close to where the telescope points right now,
        nearest first.

        Built for a sky that is only partly clear: aim at the open patch and
        ask what is in it. Needs a current pointing fix; an old position is
        never used, because the list would describe somewhere else.

        ``mag`` hides deep-sky objects fainter than the limit (and those with
        no listed magnitude), for skies that are not dark. Planets, the Moon
        and stars are never hidden by it. ``hidden`` in the answer counts what
        the limit removed, so the page can say so."""
        try:
            radius = float(radius)
        except (TypeError, ValueError):
            radius = _NEAR_DEFAULT_RADIUS
        if radius not in _NEAR_RADII:
            radius = _NEAR_DEFAULT_RADIUS
        mag_limit = self._near_mag_limit(mag)
        out: Dict[str, Any] = {
            "ready": False,
            "fixed": False,
            "status": "none",
            "radius": radius,
            "mag": mag_limit,
            "hidden": 0,
            "const": "",
            "sun_up": False,
            "objects": [],
        }
        dt = self._now()
        if dt is None or self._location() is None:
            return out
        out["ready"] = True
        try:
            solution = self.shared_state.solution()
        except Exception:
            solution = None
        if solution is None or not solution.has_pointing():
            return out
        source = solution.solve_source.value if solution.solve_source else None
        status = self._fix_status(source, self._fix_age(solution, time.time()))
        out["status"] = status
        # "checking" is recent enough for a list of what is nearby: it must
        # not empty and refill every time one frame fails
        if status not in ("locked", "tracking", "checking"):
            return out
        out["fixed"] = True
        out["const"] = solution.constellation or ""
        aligned = solution.pointing.aligned.estimate
        here_ra, here_dec = float(aligned.RA), float(aligned.Dec)
        here_alt, here_az = self._altaz(here_ra, here_dec, dt)
        reverse_az = self._option("pushto_az_arrows", "Default") == "Reverse"

        sun = self._sun_danger(dt)
        out["sun_up"] = sun is not None
        candidates: List[Dict] = list(self._planets(dt).values())
        candidates.extend(self.finder.showpieces())
        found = []
        for record in candidates:
            if not stars and record["type_code"] in _STAR_TYPES:
                continue
            sep = angular_separation(here_ra, here_dec, record["ra"], record["dec"])
            if sep > radius:
                continue
            if self._near_sun(sun, record["ra"], record["dec"]):
                continue
            obj = self._with_altaz(record, dt, True)
            if obj.get("alt") is None or obj["alt"] < _NEAR_MIN_ALT:
                continue
            if (
                mag_limit is not None
                and record["type_code"] != "Pla"
                and record["type_code"] not in _STAR_TYPES
                and (record.get("mag") is None or record["mag"] > mag_limit)
            ):
                out["hidden"] += 1
                continue
            obj["sep"] = round(sep, 1)
            # Which way to push, as the Go tab would show it
            obj["d_az"] = obj["d_alt"] = None
            if (
                here_alt is not None
                and here_az is not None
                and obj.get("az") is not None
            ):
                d_az = (obj["az"] - here_az + 180.0) % 360.0 - 180.0
                obj["d_az"] = round(-d_az if reverse_az else d_az, 1)
                obj["d_alt"] = round(obj["alt"] - here_alt, 1)
            found.append(obj)
        found.sort(key=lambda obj: obj["sep"])
        out["objects"] = found[:_NEAR_LIMIT]
        return out

    # -- object photographs -------------------------------------------------- #

    def _image_path(self, object_id: int) -> Optional[str]:
        """The survey photograph for an object, if the image set has one."""
        base = os.path.join(str(utils.data_dir), "catalog_images")
        try:
            names = self.finder.image_names(object_id)
        except Exception as e:
            logger.debug("image lookup failed: %s", e)
            return None
        for name in names:
            # Names come from the object database; keep to plain file names
            if not _SAFE_IMAGE_NAME_RE.match(name) or not name[-1].isalnum():
                continue
            path = os.path.join(base, name[-1], f"{name}_POSS.jpg")
            if os.path.isfile(path):
                return path
        return None

    def object_jpeg(self, key: str) -> Optional[bytes]:
        """The photograph of object ``key`` as a greyscale JPEG sized for a
        phone, or None when there is none (planets, and objects the image
        set does not cover). The page tints it red like the camera views."""
        kind, _, value = (key or "").partition(":")
        if kind != "o":
            return None
        try:
            path = self._image_path(int(value))
        except (TypeError, ValueError):
            return None
        if path is None:
            return None
        from PIL import Image

        try:
            with Image.open(path) as image:
                image = image.convert("L")
                if max(image.size) > _OBJECT_IMAGE_SIZE:
                    # Pillow moved the filter names in 9.1; work with either
                    lanczos = getattr(Image, "Resampling", Image).LANCZOS
                    image.thumbnail((_OBJECT_IMAGE_SIZE, _OBJECT_IMAGE_SIZE), lanczos)
                buffer = io.BytesIO()
                image.save(buffer, format="JPEG", quality=80)
        except Exception as e:
            logger.warning("Could not read object image %s: %s", path, e)
            return None
        return buffer.getvalue()

    def catalogs(self) -> List[Dict]:
        return self.finder.browse_catalogs()

    def catalog(self, code: str, up_only: bool = True, sort: str = "number") -> Dict:
        """One whole catalog for browsing.

        With the time and site known, each object carries its altitude now;
        ``up_only`` keeps those above the horizon and ``low`` marks the ones
        under 20 degrees. Without them nothing can be said about what is up,
        so the whole list comes back in catalog order."""
        listing = self.finder.catalog(code)
        names = dict((c.lower(), (c, n)) for c, n in _BROWSE_CATALOGS)
        proper_code, name = names[str(code).strip().lower()]
        info = {"code": proper_code, "name": name, "total": len(listing)}
        dt = self._now()
        if dt is None or self._location() is None:
            return {
                "ready": False,
                "catalog": info,
                "up": None,
                "sun_up": False,
                "objects": [dict(record) for record in listing],
            }

        sun = self._sun_danger(dt)
        objects = []
        up_count = 0
        for record in listing:
            if self._near_sun(sun, record["ra"], record["dec"]):
                continue
            obj = self._with_altaz(record, dt, True)
            alt = obj.get("alt")
            is_up = alt is not None and alt > 0
            up_count += is_up
            if up_only and not is_up:
                continue
            obj["low"] = bool(is_up and alt is not None and alt < _TONIGHT_MIN_ALT)
            objects.append(obj)
        if sort == "alt":
            objects.sort(
                key=lambda o: -(o["alt"] if o.get("alt") is not None else -999)
            )
        return {
            "ready": True,
            "catalog": info,
            "up": up_count,
            "sun_up": sun is not None,
            "objects": objects,
        }

    # -- camera, focus, alignment -------------------------------------------- #

    def _frame(self):
        image = self.server.camera_image
        if image is None:
            return None
        try:
            return image.copy()
        except Exception as e:
            logger.debug("camera frame unavailable: %s", e)
            return None

    def camera_jpeg(self, stretch: bool) -> Optional[bytes]:
        frame = self._frame()
        if frame is None:
            return None
        frame = frame.convert("L")
        if stretch:
            import numpy as np
            from PIL import Image

            # Sky background to black, the brightest stars to white. Working
            # from the median up keeps the noise floor dark, where a plain
            # autocontrast would turn a night frame into static.
            pixels = np.asarray(frame, dtype=np.float32)
            low = float(np.percentile(pixels, 50))
            high = max(float(np.percentile(pixels, 99.9)), low + 24.0)
            pixels = np.clip((pixels - low) * (255.0 / (high - low)), 0, 255)
            frame = Image.fromarray(pixels.astype(np.uint8), mode="L")
        buffer = io.BytesIO()
        frame.save(buffer, format="JPEG", quality=80)
        return buffer.getvalue()

    def focus(self) -> Dict:
        frame = self._frame()
        if frame is None:
            return {"available": False}
        import numpy as np

        from PiFinder import focus as focus_module

        pixels = np.asarray(frame.convert("L"))
        result = focus_module.focus_hfd(pixels)
        hfd = result.median_hfd
        out = {
            "available": True,
            "hfd": None if hfd is None else round(float(hfd), 2),
            "stars": int(result.n_used),
            "too_defocused": bool(result.too_defocused),
            "blob": None,
            "blob_pct": None,
        }
        # Far out of focus a star is a wide disc. The star measure cannot size
        # it, and may instead latch on to specks around its edge and report a
        # number that means nothing. When there is such a disc, report its
        # width: that is the number that shrinks as the lens nears focus.
        region = self._largest_bright_region(pixels)
        if region is not None:
            short_side = region[0]
            if short_side > _FOCUS_BLOB_CAP_PX or (
                hfd is None and result.too_defocused
            ):
                out.update(
                    hfd=None,
                    stars=0,
                    too_defocused=True,
                    blob=int(short_side),
                    blob_pct=int(round(100.0 * short_side / min(pixels.shape))),
                )
        return out

    @staticmethod
    def _largest_bright_region(pixels) -> Optional[Tuple[int, int]]:
        """(short side, long side) in pixels of the biggest connected bright
        patch in a frame, or None when nothing stands out from the sky.

        The short side is used as "the width of the disc": several lights in
        a row merge into one long patch whose height is still one disc."""
        import numpy as np
        from scipy import ndimage

        from PiFinder import focus as focus_module

        image = np.asarray(pixels, dtype=np.float32)
        # Same background, noise and 5 sigma threshold as the star measure
        background, sigma = focus_module._estimate_background_noise(image)
        mask = ndimage.gaussian_filter(image, sigma=1.0) > background + 5.0 * sigma
        labeled, count = ndimage.label(mask)
        if count == 0:
            return None
        best: Optional[Tuple[int, int]] = None
        for box in ndimage.find_objects(labeled):
            if box is None:
                continue
            height = box[0].stop - box[0].start
            width = box[1].stop - box[1].start
            if best is None or height * width > best[0] * best[1]:
                best = (height, width)
        if best is None:
            return None
        return (min(best), max(best))

    def set_day_mode(self, on: bool) -> Dict:
        queue = self.server.camera_command_queue
        if queue is None:
            raise ValueError("Camera control is not available")
        if on:
            queue.put("set_exp:native")
            self._day_until = time.time() + _DAY_MODE_SECONDS
        else:
            self._restore_night_exposure()
        return {"day_mode": on}

    def _restore_night_exposure(self):
        self._day_until = 0.0
        queue = self.server.camera_command_queue
        if queue is None:
            return
        saved = config.Config().get_option("camera_exp")
        if saved in (None, "auto"):
            queue.put("set_exp:auto")
        else:
            queue.put(f"set_exp:{saved}")

    def _expire_day_mode(self):
        """Daylight exposure must never outlive the page that asked for it."""
        if self._day_until and time.time() > self._day_until:
            self._restore_night_exposure()

    def power(self, action: str) -> Dict:
        """Shut the device down cleanly, or restart it. There is no power
        button on a StarNudge, and pulling the plug risks the SD card.

        ``restart_software`` restarts only the program (about a minute) and
        is what cures a stopped camera or solver. ``restart`` reboots the
        whole device (about three minutes), for when that is not enough."""
        sys_utils = utils.get_sys_utils()
        if action == "shutdown":
            self._restore_night_exposure()
            # After a Wi-Fi fallback, the next power-on looks for a known
            # network again (never raises; see starnudge_wifi)
            starnudge_wifi.before_shutdown(sys_utils)
            threading.Timer(1.0, sys_utils.shutdown).start()
        elif action == "restart_software":
            threading.Timer(1.0, sys_utils.restart_pifinder).start()
        elif action == "restart":
            threading.Timer(1.0, sys_utils.restart_system).start()
        else:
            raise ValueError("Unknown power action")
        return {"action": action}

    def chart_objects(self) -> Dict:
        """What the star chart marks besides stars: the showpiece objects
        (Messier and Caldwell) and, when the time is known, the planets and
        the Sun's keep-out circle."""
        objects = []
        for record in self.finder.showpieces():
            if record["type_code"] in _STAR_TYPES:
                continue  # the chart draws and names stars itself
            objects.append(
                {
                    "key": record["key"],
                    "title": record["title"],
                    "name": record.get("name") or "",
                    "type": record.get("type") or "",
                    "mag": record.get("mag"),
                    "ra": round(float(record["ra"]), 3),
                    "dec": round(float(record["dec"]), 3),
                }
            )
        out: Dict[str, Any] = {"objects": objects, "planets": [], "sun": None}
        dt = self._now()
        if dt is None or self._location() is None:
            return out  # the planets are worked out for a time and a place
        for planet in self._planets(dt).values():
            out["planets"].append(
                {
                    "key": planet["key"],
                    "title": planet["title"],
                    "name": "",
                    "type": planet["type"],
                    "mag": planet["mag"],
                    "ra": round(planet["ra"], 3),
                    "dec": round(planet["dec"], 3),
                }
            )
        sun = self._sun_danger(dt)
        if sun is not None:
            out["sun"] = {
                "ra": round(sun["ra"], 3),
                "dec": round(sun["dec"], 3),
                "keep_out": _SUN_KEEP_OUT_DEG,
            }
        return out

    def sensor(self) -> Dict:
        """The motion sensor, for the Setup tab: off, settling, missing,
        learning its mounting, or ready."""
        enabled = self._option("imu_type", "pi") != "none"
        has_sample = False
        if enabled:
            try:
                has_sample = self.shared_state.imu() is not None
            except Exception:  # noqa: BLE001 - a dead manager is "no reading"
                has_sample = False
        uptime = time.time() - self._started
        report = starnudge_imu.sensor_report(enabled, has_sample, uptime)
        report["uptime"] = round(uptime, 1)
        return report

    def set_sensor(self, on: bool) -> Dict:
        """Switch the motion sensor on or off. The sensor is read by its own
        process, chosen when the software starts, so the software restarts
        (not the whole device)."""
        on = bool(on)
        config.Config().set_option("imu_type", "pi" if on else "none")
        self._options = (0.0, {})
        threading.Timer(1.0, utils.get_sys_utils().restart_pifinder).start()
        return {"on": on, "restarting": True}

    def wifi(self) -> Dict:
        """Where the Wi-Fi stands, for the Setup tab."""
        return starnudge_wifi.status()

    def set_wifi(self, mode: str) -> Dict:
        """Switch between the device's own network ("AP") and joining one it
        knows ("Client"). The mode takes effect when the device starts, so
        the whole device restarts. Choosing "AP" when it is one already, after
        a fallback, only tells it to stay one."""
        sys_utils = utils.get_sys_utils()
        result = starnudge_wifi.switch(mode, sys_utils)
        if result["restart"]:
            threading.Timer(1.0, sys_utils.restart_system).start()
        return result

    def update(self) -> Dict:
        """The installed version and how the last update went, for the Setup
        tab. Does not use the network."""
        return starnudge_update.status()

    def run_update(self, action: str) -> Dict:
        """``check`` asks the StarNudge repository whether there is a newer
        version (this is the only part that waits on the internet).
        ``apply`` installs it in the background and restarts the software;
        the page follows it through ``update``."""
        if action == "check":
            found = starnudge_update.check()
            found.pop("target", None)
            return found
        if action == "apply":
            sys_utils = utils.get_sys_utils()
            self._restore_night_exposure()

            def restart():
                threading.Timer(1.5, sys_utils.restart_pifinder).start()

            if not starnudge_update.updater().begin(restart):
                raise ValueError("An update is already running")
            return {"started": True}
        raise ValueError("Unknown update action")

    def align(self, x: float, y: float, snap: bool) -> Dict:
        """Record that the telescope is centred on frame pixel (x, y)."""
        x, y = float(x), float(y)
        if not (0 <= x <= _CAMERA_NATIVE and 0 <= y <= _CAMERA_NATIVE):
            raise ValueError("That point is outside the camera frame")
        if snap:
            x, y = self._snap_to_star(x, y)
        target_pixel = (y, x)  # stored (Y, X), as the solver expects
        self._store_target_pixel(target_pixel)
        # A deliberate alignment replaces whatever a Sync could have undone
        self._sync_undo = None
        return {"x": round(x, 1), "y": round(y, 1)}

    # -- sync: re-align on the target in the eyepiece ------------------------ #

    def _sync_available(self) -> bool:
        return (
            getattr(self.server, "align_command_queue", None) is not None
            and getattr(self.server, "align_response_queue", None) is not None
        )

    def _store_target_pixel(self, target_pixel: Tuple[float, float]) -> None:
        """Save an alignment point, (Y, X), the way ``align`` does."""
        cfg = config.Config()
        cfg.save_target_pixel(target_pixel)
        self.shared_state.set_target_pixel(target_pixel)
        self.server.ui_queue.put("reload_config")

    def _ask_solver_for_pixel(self, ra: float, dec: float) -> Optional[Tuple]:
        """Where a sky position falls in the camera frame, as (Y, X), worked
        out by the solver on its next solve. None if no solve came in time.

        This is the same request PiFinder's own align screen makes
        (``ui.align.align_on_radec``)."""
        commands = self.server.align_command_queue
        replies = self.server.align_response_queue
        while True:  # drop any reply left over from an earlier request
            try:
                replies.get(block=False)
            except queue.Empty:
                break
        # The solver treats an RA or Dec of exactly 0 as "no request"
        commands.put(AlignOnRaDec(ra=ra or 1e-6, dec=dec or 1e-6))
        try:
            reply = replies.get(timeout=_SYNC_WAIT_SECONDS)
        except queue.Empty:
            commands.put(AlignCancel())
            return None
        return reply.as_target_pixel()

    def _solved_since(self, moment: float) -> bool:
        """Whether a camera frame taken after ``moment`` has been solved."""
        try:
            solved = self.shared_state.solution().last_solve_success
        except Exception:
            return False
        return bool(solved) and solved > moment

    def sync(self, force: bool = False) -> Dict:
        """Re-align on the current target: the user has it centred in the
        eyepiece, so wherever it falls in the camera frame is where the
        telescope points. Keeps the alignment it replaces, for ``sync_undo``.

        Returns ``{"confirm": True, ...}`` without changing anything when the
        sync would move the alignment a long way and ``force`` is not set."""
        if not self._sync_available():
            raise ValueError("Sync is not available on this device")
        if self.target is None:
            raise ValueError("Choose a target first")
        with self._sync_lock:
            try:
                solution = self.shared_state.solution()
            except Exception:
                solution = None
            if solution is None or not solution.has_pointing():
                raise ValueError(
                    "StarNudge has not found the stars yet. Hold still on open sky."
                )
            source = solution.solve_source.value if solution.solve_source else None
            status = self._fix_status(source, self._fix_age(solution, time.time()))
            if status != "locked":
                # A motion-sensor estimate means the telescope is moving, and
                # the next camera frame would not be of the centred object
                raise ValueError(
                    "Hold the telescope still until it says Locked on, then sync."
                )
            target = self._target_state(self._now(), self._location(), solution)
            if target is None or target.get("sep") is None:
                raise ValueError("Could not work out where the target is")
            title = target.get("title") or "The target"
            shift = float(target["sep"])
            if shift > _SYNC_ASK_DEG and not force:
                return {
                    "confirm": True,
                    "shift": round(shift, 2),
                    "message": (
                        f"StarNudge thinks {title} is {shift:.1f}\u00b0 from where "
                        "the telescope points. Syncing would move the alignment "
                        "that far. Check the right object is in the eyepiece."
                    ),
                }
            out_of_view = (
                f"{title} is not in the camera's view, so it cannot be "
                "the object in the eyepiece. Nothing was changed."
            )
            asked = time.time()
            pixel = self._ask_solver_for_pixel(
                float(target["ra"]), float(target["dec"])
            )
            if pixel is None:
                # The solver stays silent in two cases: no frame solved while
                # we waited, or one did and the target is outside it
                if self._solved_since(asked):
                    raise ValueError(out_of_view)
                raise ValueError(
                    "No fresh picture of the stars in time. Hold still and try again."
                )
            y, x = float(pixel[0]), float(pixel[1])
            if not (0 <= x <= _CAMERA_NATIVE and 0 <= y <= _CAMERA_NATIVE):
                raise ValueError(out_of_view)
            try:
                previous = self.shared_state.target_pixel()
                previous = (float(previous[0]), float(previous[1]))
            except Exception:
                previous = None
            self._store_target_pixel((y, x))
            self._sync_undo = previous
            logger.info(
                "Sync on %s: alignment moved %.2f deg, to pixel (%.1f, %.1f)",
                title,
                shift,
                x,
                y,
            )
            return {
                "synced": True,
                "shift": round(shift, 2),
                "x": round(x, 1),
                "y": round(y, 1),
                "can_undo": previous is not None,
            }

    def sync_undo(self) -> Dict:
        """Put back the alignment the last Sync replaced."""
        with self._sync_lock:
            previous = self._sync_undo
            if previous is None:
                raise ValueError("There is no sync to undo")
            self._store_target_pixel(previous)
            self._sync_undo = None
            return {
                "undone": True,
                "x": round(previous[1], 1),
                "y": round(previous[0], 1),
            }

    def _snap_to_star(self, x: float, y: float, radius: int = 14):
        """Move a tap onto the centre of the brightest thing next to it."""
        frame = self._frame()
        if frame is None:
            return x, y
        import numpy as np

        image = np.asarray(frame.convert("L"), dtype=np.float32)
        height, width = image.shape
        x0, x1 = max(0, int(x) - radius), min(width, int(x) + radius + 1)
        y0, y1 = max(0, int(y) - radius), min(height, int(y) + radius + 1)
        patch = image[y0:y1, x0:x1]
        if patch.size == 0:
            return x, y
        floor = float(np.median(patch))
        peak = float(patch.max())
        if peak - floor < 12:
            return x, y  # nothing star-like here; keep the tap
        weights = np.clip(patch - (floor + 0.5 * (peak - floor)), 0, None)
        total = float(weights.sum())
        if total <= 0:
            return x, y
        ys, xs = np.mgrid[y0:y1, x0:x1]
        return (
            float((weights * xs).sum() / total) + 0.5,
            float((weights * ys).sum() / total) + 0.5,
        )


def register_starnudge_routes(app, server_instance) -> StarNudgeWeb:
    """Attach the StarNudge phone page and its JSON routes to the Flask app."""
    web = StarNudgeWeb(server_instance)
    server_instance.starnudge = web

    @app.before_request
    def sn_changes_need_json():
        """Anything other than a read must arrive as JSON (see the module
        docstring): a form or a plain-text post, which is all another
        website can make a browser send here, is turned away."""
        if (
            request.path.startswith("/sn/")
            and request.method not in ("GET", "HEAD", "OPTIONS")
            and not request.is_json
        ):
            return _json({"error": "Requests that change something must be JSON"}, 415)
        return None

    def _body() -> Dict:
        return request.get_json(silent=True) or {}

    def _guard(func):
        try:
            return _json(func())
        except (ValueError, TypeError) as e:
            return _json({"error": str(e) or "Bad request"}, 400)
        except Exception as e:
            logger.exception("StarNudge request failed")
            return _json({"error": str(e)}, 500)

    @app.route("/go")
    def sn_page():
        response = Response(
            app.jinja_env.get_template("starnudge.html").render(
                product=starnudge.PRODUCT_NAME
            ),
            content_type="text/html; charset=utf-8",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/starnudge")
    def sn_page_alias():
        return redirect("/go")

    @app.route("/sn/manifest.webmanifest")
    def sn_manifest():
        # What a phone needs to keep the page on its home screen: a name, an
        # icon and "open it without the browser's bars"
        icons = []
        for size in (192, 512):
            for purpose in ("any", "maskable"):
                icons.append(
                    {
                        "src": f"/images/starnudge-icon-{size}.png",
                        "sizes": f"{size}x{size}",
                        "type": "image/png",
                        "purpose": purpose,
                    }
                )
        manifest = {
            "name": starnudge.PRODUCT_NAME,
            "short_name": starnudge.PRODUCT_NAME,
            "id": "/go",
            "start_url": "/go",
            "scope": "/",
            "display": "standalone",
            "background_color": "#000000",
            "theme_color": "#000000",
            "icons": icons,
        }
        return Response(json.dumps(manifest), content_type="application/manifest+json")

    @app.route("/sn/state")
    def sn_state():
        return _guard(lambda: web.state(active=request.args.get("active") == "1"))

    @app.route("/sn/time", methods=["POST"])
    def sn_time():
        return _guard(lambda: web.set_time(_body().get("epoch_ms")))

    @app.route("/sn/sites")
    def sn_sites():
        return _guard(lambda: {"sites": web.sites()})

    @app.route("/sn/site", methods=["POST"])
    def sn_site():
        body = _body()
        if "index" in body:
            return _guard(lambda: web.choose_site(int(body["index"])))
        return _guard(
            lambda: web.add_site(
                body.get("name"), body.get("lat"), body.get("lon"), body.get("alt", 0)
            )
        )

    @app.route("/sn/site/delete", methods=["POST"])
    def sn_site_delete():
        return _guard(lambda: web.delete_site(int(_body().get("index", -1))))

    @app.route("/sn/search")
    def sn_search():
        return _guard(lambda: {"objects": web.search(request.args.get("q", ""))})

    @app.route("/sn/tonight")
    def sn_tonight():
        return _guard(lambda: web.tonight(request.args.get("group", "all")))

    @app.route("/sn/near")
    def sn_near():
        return _guard(
            lambda: web.near(
                request.args.get("radius", _NEAR_DEFAULT_RADIUS),
                stars=request.args.get("stars", "0") == "1",
                mag=request.args.get("mag", _NEAR_DEFAULT_MAG),
            )
        )

    @app.route("/sn/object.jpg")
    def sn_object_image():
        data = web.object_jpeg(request.args.get("key", ""))
        if data is None:
            return _json({"error": "No picture for this object"}, 404)
        response = Response(data, content_type="image/jpeg")
        # The photograph of an object never changes: let the phone keep it
        response.headers["Cache-Control"] = "public, max-age=604800"
        return response

    @app.route("/sn/catalogs")
    def sn_catalogs():
        return _guard(lambda: {"catalogs": web.catalogs()})

    @app.route("/sn/catalog")
    def sn_catalog():
        return _guard(
            lambda: web.catalog(
                request.args.get("code", ""),
                up_only=request.args.get("up", "1") != "0",
                sort=request.args.get("sort", "number"),
            )
        )

    @app.route("/sn/target", methods=["POST"])
    def sn_target():
        return _guard(lambda: {"target": web.set_target(_body().get("key"))})

    @app.route("/sn/target/clear", methods=["POST"])
    def sn_target_clear():
        web.clear_target()
        return _json({"target": None})

    @app.route("/sn/camera.jpg")
    def sn_camera():
        data = web.camera_jpeg(stretch=request.args.get("stretch", "1") == "1")
        if data is None:
            return _json({"error": "No camera image yet"}, 503)
        response = Response(data, content_type="image/jpeg")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/sn/focus")
    def sn_focus():
        return _guard(web.focus)

    @app.route("/sn/camera/mode", methods=["POST"])
    def sn_camera_mode():
        return _guard(lambda: web.set_day_mode(_body().get("mode") == "day"))

    @app.route("/sn/power", methods=["POST"])
    def sn_power():
        return _guard(lambda: web.power(_body().get("action")))

    @app.route("/sn/chart/sky")
    def sn_chart_sky():
        data = starnudge_chart.sky_bytes()
        if data is None:
            return _json({"error": "The star chart data is missing"}, 404)
        response = Response(data, content_type="application/json")
        response.headers["Content-Encoding"] = "gzip"
        # The address carries the data's version, so this can be kept a long time
        response.headers["Cache-Control"] = "public, max-age=2592000"
        return response

    @app.route("/sn/chart/objects")
    def sn_chart_objects():
        return _guard(web.chart_objects)

    @app.route("/sn/sensor", methods=["GET", "POST"])
    def sn_sensor():
        if request.method == "POST":
            body = _body()
            if not isinstance(body.get("on"), bool):
                return _json({"error": "Say on: true or on: false"}, 400)
            return _guard(lambda: web.set_sensor(body["on"]))
        return _guard(web.sensor)

    @app.route("/sn/wifi", methods=["GET", "POST"])
    def sn_wifi():
        if request.method == "POST":
            return _guard(lambda: web.set_wifi(_body().get("mode")))
        return _guard(web.wifi)

    @app.route("/sn/update", methods=["GET", "POST"])
    def sn_update():
        if request.method == "POST":
            return _guard(lambda: web.run_update(_body().get("action")))
        return _guard(web.update)

    @app.route("/sn/sync", methods=["POST"])
    def sn_sync():
        body = _body()
        if body.get("action") == "undo":
            return _guard(web.sync_undo)
        return _guard(lambda: web.sync(force=bool(body.get("force"))))

    @app.route("/sn/align", methods=["POST"])
    def sn_align():
        body = _body()
        return _guard(
            lambda: web.align(body.get("x"), body.get("y"), bool(body.get("snap")))
        )

    return web
