import pathlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from google.transit import gtfs_realtime_pb2

from app.realtime_proxy import TripIndex, _mnr_key, app

SUBWAY_ZIP = pathlib.Path(__file__).parent.parent / "data" / "gtfs" / "subway.zip"
MNR_ZIP = pathlib.Path(__file__).parent.parent / "data" / "gtfs" / "mnr.zip"


@pytest.fixture(scope="module")
def trip_index():
    return TripIndex(SUBWAY_ZIP)


@pytest.fixture(scope="module")
def mnr_trip_index():
    return TripIndex(MNR_ZIP, key_fn=_mnr_key)


def test_resolves_unambiguous_suffix(trip_index):
    # Use a real trip_id from the actual downloaded static feed rather than
    # a fabricated one -- read one directly to keep this test honest about
    # what real data looks like.
    import csv, io, zipfile
    with zipfile.ZipFile(SUBWAY_ZIP) as z:
        with z.open("trips.txt") as f:
            rows = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")))
    # find a trip_id whose suffix is unique across the whole static feed
    from collections import Counter
    suffixes = Counter(r["trip_id"].split("_", 1)[1] for r in rows if "_" in r["trip_id"])
    unique_row = next(r for r in rows if "_" in r["trip_id"] and suffixes[r["trip_id"].split("_", 1)[1]] == 1)
    rt_style_id = unique_row["trip_id"].split("_", 1)[1]

    resolved = trip_index.resolve(rt_style_id, start_date="20260101")
    assert resolved == unique_row["trip_id"]


def test_returns_none_for_unmatched_suffix(trip_index):
    assert trip_index.resolve("999999_ZZ..X99R", start_date="20260101") is None


def test_returns_none_for_ambiguous_suffix_with_no_active_service(trip_index):
    # A suffix shared by multiple trips, queried on a date where neither
    # candidate's service is active, must not guess.
    import csv, io, zipfile
    from collections import Counter
    with zipfile.ZipFile(SUBWAY_ZIP) as z:
        with z.open("trips.txt") as f:
            rows = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")))
    suffixes = Counter(r["trip_id"].split("_", 1)[1] for r in rows if "_" in r["trip_id"])
    shared = [s for s, count in suffixes.items() if count > 1]
    if not shared:
        pytest.skip("no shared suffixes in this static feed snapshot to test ambiguity with")
    resolved = trip_index.resolve(shared[0], start_date="19000101")  # date far outside any real service window
    assert resolved is None


# MNR (2026-12-10): same TripIndex, keyed by trip_short_name instead of
# subway's suffix-after-underscore -- see realtime_proxy.py's module
# docstring for why MNR's real-time trip_id ("1299") matches that column,
# never trip_id itself.


def test_mnr_resolves_an_unambiguous_trip_short_name(mnr_trip_index):
    # Same technique as subway's unambiguous-suffix test above -- use a
    # real trip_short_name that's unique across the whole static feed, so
    # the result doesn't depend on calendar disambiguation at all.
    import csv, io, zipfile
    from collections import Counter
    with zipfile.ZipFile(MNR_ZIP) as z:
        with z.open("trips.txt") as f:
            rows = list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")))
    names = Counter(r["trip_short_name"] for r in rows if r.get("trip_short_name"))
    unique_row = next(r for r in rows if r.get("trip_short_name") and names[r["trip_short_name"]] == 1)

    resolved = mnr_trip_index.resolve(unique_row["trip_short_name"], start_date="20261209")
    assert resolved == unique_row["trip_id"]


def test_mnr_returns_none_for_unmatched_short_name(mnr_trip_index):
    assert mnr_trip_index.resolve("999999", start_date="20261209") is None


def test_mnr_key_skips_rows_with_no_trip_short_name():
    assert _mnr_key({"trip_short_name": ""}) is None
    assert _mnr_key({"trip_short_name": "1299"}) == "1299"


def _fake_feed_bytes() -> bytes:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    return feed.SerializeToString()


def test_rt_mnr_route_is_reachable_not_shadowed_by_the_generic_feed_group_route():
    # Real bug, caught live (2026-12-10): /rt/{feed_group} was registered
    # BEFORE /rt/mnr -- FastAPI/Starlette match routes in registration
    # order, so that parameterized path matched "mnr" first and 404'd
    # (feed_group="mnr" isn't a key in FEED_GROUPS) before the dedicated
    # /rt/mnr handler below it ever got a chance to run. OTP's MNR updater
    # silently never applied a single real-time update as a result.
    mock_response = MagicMock(content=_fake_feed_bytes(), raise_for_status=lambda: None)
    with patch("app.realtime_proxy.httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response):
        with TestClient(app) as client:
            response = client.get("/rt/mnr")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-protobuf"


def test_rt_generic_feed_group_route_still_works():
    mock_response = MagicMock(content=_fake_feed_bytes(), raise_for_status=lambda: None)
    with patch("app.realtime_proxy.httpx.AsyncClient.get", new_callable=AsyncMock, return_value=mock_response):
        with TestClient(app) as client:
            response = client.get("/rt/ace")

    assert response.status_code == 200


def test_rt_unknown_feed_group_still_404s():
    with TestClient(app) as client:
        response = client.get("/rt/not-a-real-feed")

    assert response.status_code == 404
