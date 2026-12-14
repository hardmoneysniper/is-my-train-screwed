import csv
import io
import pathlib
import re
import zipfile
from rtree import index as rtree_index
from shapely.geometry import Point
from shapely.ops import transform
import pyproj

from app import gtfs_paths


# UTM zone 18N covers NYC and is equidistant (unlike Web Mercator/EPSG:3857,
# whose scale factor is sec(latitude) -- ~1.32x at NYC's ~40.7N, which was
# silently inflating every distance_m by ~32%). Ranking was unaffected since
# all NYC stops sit at similar latitude, but the reported distances were
# wrong. Not agency-agnostic beyond the NYC area; revisit if stops.txt ever
# covers a wider region than the MTA network.
_TO_METERS = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:32618", always_xy=True).transform

# find_by_name gap (2026-10-12, user): a literal substring check rejects
# "Lexington Av 63" against the real GTFS name "Lexington Av/63 St" purely
# because "/" breaks character-for-character contiguity -- the rider typed
# the same three real words. Collapsing every run of non-alphanumeric
# characters (punctuation, slashes, extra spaces) to a single space before
# comparing fixes exactly that, with no edit-distance/probabilistic fuzzy
# matching involved -- still a deterministic, never-guess substring check,
# just one that ignores punctuation differences that carry no real meaning.
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _normalize_for_search(s: str) -> str:
    return _NON_ALNUM.sub(" ", s.lower()).strip()


class StopIndex:
    def __init__(self, stops: list[dict]):
        self._stops = stops
        self._idx = rtree_index.Index()
        self._points_m = []
        for i, stop in enumerate(stops):
            point_m = transform(_TO_METERS, Point(stop["lon"], stop["lat"]))
            self._points_m.append(point_m)
            self._idx.insert(i, point_m.bounds)

    @classmethod
    def from_gtfs(cls, stops_txt_path: pathlib.Path) -> "StopIndex":
        stops = []
        with open(stops_txt_path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                stops.append({
                    "stop_id": row["stop_id"],
                    "stop_name": row["stop_name"],
                    "lat": float(row["stop_lat"]),
                    "lon": float(row["stop_lon"]),
                })
        return cls(stops)

    @classmethod
    def from_gtfs_zips(cls, zip_paths: list[pathlib.Path]) -> "StopIndex":
        """Build a combined index from stops.txt inside each of several
        GTFS zip files (e.g. subway.zip + the 6 bus borough zips), merging
        all stops into one list. Mirrors realtime_proxy.py's TripIndex
        zip-reading pattern; parses rows the same way from_gtfs does.

        2026-12-14 real bug, found live: the MTA's bus GTFS repeats a
        stop that sits on a border route (e.g. a LaGuardia Airport stop
        served by both Manhattan- and Queens-routed buses) verbatim --
        same stop_id, name, and coordinates -- in more than one borough
        zip. Without deduping, find_by_name returned the same real stop
        twice, which conversation_agent.py's confirmation gate then
        treated as a genuine two-way ambiguity forever (even after the
        user confirmed it), forcing it to re-ask for confirmation on
        every turn instead of ever calling plan_route. Deduping on the
        full (stop_id, stop_name, lat, lon) tuple only merges rows that
        are byte-for-byte the same real stop -- an accidental stop_id
        collision between two unrelated agencies with different names/
        coordinates is still kept as two distinct stops."""
        seen: set[tuple[str, str, float, float]] = set()
        stops = []
        for zip_path in zip_paths:
            with zipfile.ZipFile(zip_path) as z:
                with z.open("stops.txt") as f:
                    for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                        lat, lon = float(row["stop_lat"]), float(row["stop_lon"])
                        key = (row["stop_id"], row["stop_name"], lat, lon)
                        if key in seen:
                            continue
                        seen.add(key)
                        stops.append({
                            "stop_id": row["stop_id"],
                            "stop_name": row["stop_name"],
                            "lat": lat,
                            "lon": lon,
                        })
        return cls(stops)

    def find_by_id(self, stop_id: str) -> dict | None:
        """Exact match on the bare (non-feed-prefixed) GTFS stop_id -- same
        linear-scan style as find_by_name, since self._stops has no separate
        id index and this is not a hot path (called once per re-plan, not
        per-request)."""
        return next((s for s in self._stops if s["stop_id"] == stop_id), None)

    def find_by_name(self, query: str, limit: int = 20) -> list[dict]:
        """Case-insensitive substring match of query against stop_name,
        ignoring punctuation/spacing differences (see _normalize_for_search
        -- e.g. "Lexington Av 63" matches "Lexington Av/63 St"), sorted
        alphabetically by stop_name, capped at limit. Still a plain
        substring check, not edit-distance/probabilistic fuzzy matching.

        2026-12-07 real bug, found live: a plain `in` check matches
        anywhere, including mid-word -- "lga" (a common LaGuardia
        shorthand) matched "EINSTEIN LOOP/ELGAR PL" purely because "lga"
        happens to appear inside "elgar", nowhere near LaGuardia. Anchored
        with a leading \\b so the match must start at a real word
        boundary -- "lga" no longer matches mid-word inside "elgar" (no
        boundary between "e" and "l"), while still matching "LGA/Marine
        Air Terminal" (a real word start) and the Lexington Av/63 St case
        above (also a real word start). Deliberately only anchors the
        START, not the end, so a query can still match a word's prefix
        (unneeded for any case tested so far, but no reason to disallow
        it) -- still deterministic, not fuzzy."""
        query_norm = _normalize_for_search(query)
        pattern = re.compile(r"\b" + re.escape(query_norm))
        matches = [s for s in self._stops if pattern.search(_normalize_for_search(s["stop_name"]))]
        matches.sort(key=lambda s: s["stop_name"])
        return matches[:limit]

    def nearest(self, lat: float, lon: float, k: int = 1) -> list[dict]:
        query_point_m = transform(_TO_METERS, Point(lon, lat))
        results = []
        for i in self._idx.nearest(query_point_m.bounds, k):
            stop = self._stops[i]
            distance_m = query_point_m.distance(self._points_m[i])
            results.append({**stop, "distance_m": distance_m})
        results.sort(key=lambda s: s["distance_m"])
        return results


_stop_index: StopIndex | None = None


def get_stop_index() -> StopIndex:
    """Lazily builds and caches the combined 7-feed StopIndex at module
    level. ConversationAgent is instantiated fresh per HTTP request (Task
    8), so this must NOT be rebuilt per-request -- built once on first call,
    reused on every call after."""
    global _stop_index
    if _stop_index is None:
        zip_paths = [gtfs_paths.GTFS_DIR / name for name in gtfs_paths.ALL_ZIP_NAMES]
        _stop_index = StopIndex.from_gtfs_zips(zip_paths)
    return _stop_index
