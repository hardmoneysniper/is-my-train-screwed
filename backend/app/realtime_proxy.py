# backend/app/realtime_proxy.py
"""
Rewrites MTA GTFS-RT trip_ids to match the static schedule's trip_id format
before OTP consumes them -- subway and (2026-12-10) Metro-North (MNR) both
need this; LIRR does not (see below).

Subway: MTA's real-time trip_id (e.g. "052250_6..N03R") is the static
trip_id with everything up to and including the first underscore stripped
off (the static form is "{schedule_prefix}_052250_6..N03R"). OTP's built-in
stop-time-updater does exact/fuzzy matching that can't bridge this on its
own -- verified live this session: 90% of real RT trip_ids exact-suffix-
match a real static trip_id, with correct direction/headsign/service
recovered from the match, so this is a real, simple format difference, not
a deeper data problem.

MNR: a DIFFERENT mismatch, found live 2026-12-10 while investigating why
LIRR/MNR narration never reflected real delays. MNR's real-time trip_id
(e.g. "1299") is a short train number that matches the static feed's
`trip_short_name` column, never `trip_id` itself (whose format,
"246137524613751+2518457+0", looks nothing alike) -- and, same as
subway's suffix, one trip_short_name can be shared by several static
trips differing only by which day's service they belong to, so this needs
the identical calendar-based disambiguation. MNR's static feed has no
calendar.txt at all (calendar_dates.txt-only, every service_id listed via
explicit "added" exception rows) -- `_service_active` already handles
this correctly as written, since it checks calendar_dates.txt first and
only falls back to calendar.txt if that lookup misses.

LIRR does NOT need this proxy: confirmed live 2026-12-10 that its
real-time trip_id matches its static trip_id EXACTLY for 113 of 114
currently active trips (99.1%) -- OTP's own fuzzyTripMatching covers the
rest, same low-but-nonzero miss rate every other feed here has. Point
OTP's router-config.json at the raw LIRR URL directly; only subway and MNR
go through this proxy.

This is a thin pass-through: fetch the real feed, rewrite each trip_id to
its matched static trip_id (leaving unmatched ones as-is -- never guess),
re-serve the protobuf.
"""
import csv
import datetime
import io
import pathlib
from collections.abc import Callable
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from google.transit import gtfs_realtime_pb2

SUBWAY_ZIP = pathlib.Path(__file__).parent.parent / "data" / "gtfs" / "subway.zip"
MNR_ZIP = pathlib.Path(__file__).parent.parent / "data" / "gtfs" / "mnr.zip"

FEED_GROUPS = {
    "ace": "nyct%2Fgtfs-ace",
    "bdfm": "nyct%2Fgtfs-bdfm",
    "g": "nyct%2Fgtfs-g",
    "jz": "nyct%2Fgtfs-jz",
    "nqrw": "nyct%2Fgtfs-nqrw",
    "l": "nyct%2Fgtfs-l",
    "numbered": "nyct%2Fgtfs",
    "si": "nyct%2Fgtfs-si",
}
MTA_BASE_URL = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds"
MNR_URL = f"{MTA_BASE_URL}/mnr%2Fgtfs-mnr"


def _subway_key(row: dict) -> str | None:
    """Subway's real-time trip_id is the static trip_id with everything up
    to and including the first underscore stripped off."""
    trip_id = row["trip_id"]
    if "_" not in trip_id:
        return None
    return trip_id.split("_", 1)[1]


def _mnr_key(row: dict) -> str | None:
    """MNR's real-time trip_id is the static trip_short_name (see module
    docstring) -- an empty/missing value never matches anything real, so
    it's treated the same as "no key" rather than an accidental empty-
    string bucket every unrelated row could fall into."""
    return row.get("trip_short_name") or None


class TripIndex:
    """Key-based lookup from RT-style trip_id to the matching static
    trip_id, with calendar-based disambiguation for a key shared by more
    than one static trip (e.g. a holiday-shifted schedule variant). `key_fn`
    extracts the real-time-matching key from a trips.txt row -- subway's
    suffix-after-underscore by default, or MNR's trip_short_name."""

    def __init__(self, gtfs_zip_path: pathlib.Path, key_fn: Callable[[dict], str | None] = _subway_key):
        import zipfile

        self._by_key: dict[str, list[tuple[str, str]]] = {}  # key -> [(trip_id, service_id)]
        self._service_days: dict[str, dict] = {}  # service_id -> calendar.txt row
        self._service_exceptions: dict[tuple[str, str], str] = {}  # (service_id, date) -> exception_type

        with zipfile.ZipFile(gtfs_zip_path) as z:
            with z.open("trips.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                    key = key_fn(row)
                    if key is None:
                        continue
                    self._by_key.setdefault(key, []).append((row["trip_id"], row["service_id"]))

            if "calendar.txt" in z.namelist():
                with z.open("calendar.txt") as f:
                    for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                        self._service_days[row["service_id"]] = row

            if "calendar_dates.txt" in z.namelist():
                with z.open("calendar_dates.txt") as f:
                    for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                        self._service_exceptions[(row["service_id"], row["date"])] = row["exception_type"]

    def _service_active(self, service_id: str, date_str: str) -> bool:
        exception = self._service_exceptions.get((service_id, date_str))
        if exception == "1":
            return True
        if exception == "2":
            return False
        cal = self._service_days.get(service_id)
        if cal is None:
            return False
        if not (cal["start_date"] <= date_str <= cal["end_date"]):
            return False
        date = datetime.datetime.strptime(date_str, "%Y%m%d").date()
        weekday_field = date.strftime("%A").lower()
        return cal.get(weekday_field) == "1"

    def resolve(self, rt_trip_id: str, start_date: str) -> str | None:
        """Return the matching static trip_id, or None if no confident match.
        Never guesses: an ambiguous multi-candidate case with no single
        active-service match returns None (left unrewritten) rather than
        picking arbitrarily."""
        candidates = self._by_key.get(rt_trip_id)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0][0]
        if not start_date:
            return None
        active = [tid for tid, service_id in candidates if self._service_active(service_id, start_date)]
        if len(active) == 1:
            return active[0]
        return None


_trip_index: TripIndex | None = None
_mnr_trip_index: TripIndex | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _trip_index, _mnr_trip_index
    _trip_index = TripIndex(SUBWAY_ZIP)
    _mnr_trip_index = TripIndex(MNR_ZIP, key_fn=_mnr_key)
    yield


app = FastAPI(title="MTA GTFS-RT trip-id rewriting proxy", lifespan=lifespan)


def _rewrite(content: bytes, index: TripIndex) -> bytes:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(content)

    for entity in feed.entity:
        if entity.HasField("trip_update"):
            trip = entity.trip_update.trip
            matched = index.resolve(trip.trip_id, trip.start_date)
            if matched:
                trip.trip_id = matched

    return feed.SerializeToString()


@app.get("/rt/mnr")
async def rewritten_mnr_feed():
    async with httpx.AsyncClient() as client:
        response = await client.get(MNR_URL, timeout=15)
        response.raise_for_status()

    return Response(content=_rewrite(response.content, _mnr_trip_index), media_type="application/x-protobuf")


# Real bug, caught live (2026-12-10): registered AFTER /rt/mnr above --
# FastAPI/Starlette match routes in registration order, and this
# parameterized path matches ANY string including "mnr", so declaring it
# first silently 404'd every MNR poll (feed_group="mnr" isn't a key in
# FEED_GROUPS) before the dedicated handler above ever got a chance to run.
@app.get("/rt/{feed_group}")
async def rewritten_feed(feed_group: str):
    if feed_group not in FEED_GROUPS:
        raise HTTPException(404, f"Unknown feed group '{feed_group}'")

    url = f"{MTA_BASE_URL}/{FEED_GROUPS[feed_group]}"
    async with httpx.AsyncClient() as client:
        response = await client.get(url, timeout=15)
        response.raise_for_status()

    return Response(content=_rewrite(response.content, _trip_index), media_type="application/x-protobuf")
