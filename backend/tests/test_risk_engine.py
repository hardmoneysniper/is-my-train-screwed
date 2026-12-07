import json
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import risk_engine
from app.models.transit import Itinerary, Leg
from app.route_index import RouteIndex
from app.risk_engine import get_risk
from db import get_connection

LOCAL_TZ = ZoneInfo("America/New_York")


@pytest.fixture
def conn(tmp_path):
    connection = get_connection(str(tmp_path / "risk.sqlite3"))
    yield connection
    connection.close()


def _routes_zip(tmp_path, name: str, rows: list[tuple[str, str]]):
    """A minimal synthetic GTFS zip containing just routes.txt, so the
    route index doesn't depend on the real ~150MB static GTFS files
    (task-6-brief.md's Tests section)."""
    path = tmp_path / name
    lines = ["route_id,route_short_name,route_long_name,route_type"]
    for route_id, short_name in rows:
        lines.append(f"{route_id},{short_name},,1")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("routes.txt", "\n".join(lines))
    return path


@pytest.fixture
def route_index(tmp_path):
    subway_zip = _routes_zip(
        tmp_path,
        "subway.zip",
        [
            ("F", "F"),
            ("Q", "Q"),
            # The three real subway shuttles: a genuine 3-way ambiguity on
            # short_name "S" (task-6-brief.md Gap 2), not a typo.
            ("GS", "S"),
            ("FS", "S"),
            ("H", "S"),
        ],
    )
    bus_zip = _routes_zip(
        tmp_path,
        "bus.zip",
        [
            ("Q102", "Q102"),
            ("Q70+", "Q70-SBS"),
        ],
    )
    return RouteIndex.from_gtfs([subway_zip, bus_zip])


def _local_ms(y, mo, d, h, mi=0, s=0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=LOCAL_TZ).timestamp() * 1000)


def _insert_bucket(conn, **overrides):
    fields = dict(
        agency="subway",
        route_id="F",
        stop_id="127N",
        direction="0",
        day_type="weekday",
        hour_bucket=8,
        stat_type="prediction_error",
        histogram=json.dumps({"bin_width_s": 30, "min_s": -600, "counts": [0.0] * 101}),
        n_observations=250,
        n_ambiguous=0,
        window_start="2026-07-01",
        last_updated=datetime(2026, 8, 1).isoformat(),
    )
    fields.update(overrides)
    conn.execute(
        """
        INSERT INTO reliability_buckets (
            agency, route_id, stop_id, direction, day_type, hour_bucket,
            stat_type, histogram, n_observations, n_ambiguous, window_start,
            last_updated
        ) VALUES (
            :agency, :route_id, :stop_id, :direction, :day_type, :hour_bucket,
            :stat_type, :histogram, :n_observations, :n_ambiguous, :window_start,
            :last_updated
        )
        """,
        fields,
    )
    conn.commit()


# --- zero-transfer itineraries -----------------------------------------


def test_single_leg_itinerary_returns_empty_list(conn, route_index):
    itinerary = Itinerary(
        duration_seconds=600,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:B08N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            )
        ],
    )
    assert get_risk(itinerary, conn=conn, route_index=route_index) == []


def test_all_walk_itinerary_returns_empty_list(conn, route_index):
    itinerary = Itinerary(
        duration_seconds=300,
        legs=[
            Leg(
                mode="WALK",
                from_stop_name="A",
                to_stop_name="B",
                start_time_ms=0,
                end_time_ms=300000,
            )
        ],
    )
    assert get_risk(itinerary, conn=conn, route_index=route_index) == []


# --- happy path: one transfer, both buckets sufficient ------------------


def test_one_transfer_with_sufficient_data_returns_ok_quality(conn, route_index):
    # Feed-prefix-stripped stop_ids ("MTA_NYCT_Subway:127N" -> "127N",
    # task-6-brief.md Gap 1) must match the bare stop_id buckets are keyed by.
    # Incoming leg's agency is subway -> stat_type is "delay", not
    # "prediction_error" (final whole-branch review Critical fix: subway
    # never populates prediction_error, only delay -- see
    # risk_engine._incoming_stat_type). This is the previously-impossible
    # scenario: before the fix, a subway-incoming transfer could never
    # reach quality="ok" no matter what data existed, because the lookup
    # always asked for "prediction_error".
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": 0, "counts": [200.0 if i == 4 else 0.0 for i in range(81)]}
        ),
        n_observations=200,
        window_start="2026-07-01",
    )

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            # Walk leg between the two transit legs -- its duration is
            # already embedded in the buffer, so it must be skipped when
            # finding transfer points (not treated as its own transfer).
            Leg(
                mode="WALK",
                from_stop_name="Lexington Av/63 St",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 12, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.from_route == "F"
    assert r.to_route == "Q"
    assert r.transfer_stop_name == "Lexington Av/63 St"
    assert r.quality == "ok"
    assert r.p_miss is not None
    assert 0.0 <= r.p_miss <= 1.0
    assert r.n == 200
    assert r.window_days == 20  # window_start is far enough in the past to hit the 20-day cap
    # Outgoing headway histogram's one weighted bin has midpoint 135s
    # (min_s=0, bin_width=30, i=4 -> 0+30*4.5=135).
    assert r.typical_wait_seconds == 135.0


def test_subway_incoming_leg_with_only_prediction_error_bucket_stays_insufficient(conn, route_index):
    """Directionality check for the Critical fix: proves the lookup
    genuinely changed, not just that a "delay" bucket happens to also be
    picked up. If only a "prediction_error" bucket exists for the subway
    incoming leg (the pre-fix expectation, and the one real bus-incoming
    transfers still use), the transfer must stay "insufficient" -- a
    regression back to always reading "prediction_error" would make this
    test start passing "ok" with a fabricated-looking histogram."""
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="prediction_error",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [500.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=500,
    )
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": 0, "counts": [200.0 if i == 4 else 0.0 for i in range(81)]}
        ),
        n_observations=200,
    )

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None
    # 2026-10-12 redesign: the outgoing bucket (real, sufficient data) is
    # independently gated from the incoming one -- typical_wait_seconds
    # must still populate even though the miss percentage can't.
    assert r.typical_wait_seconds == 135.0


def test_bus_incoming_leg_with_only_delay_bucket_stays_insufficient(conn, route_index):
    """Confirms the Critical fix left bus behavior unchanged in the other
    direction: bus's incoming leg must still read "prediction_error", not
    "delay". Real bus data can never actually populate a "delay" bucket
    (Task 4 leaves delay_seconds NULL for every bus event), but this test
    plants one anyway to prove it is NOT picked up -- if it were, that
    would mean the agency check in `_incoming_stat_type` is backwards."""
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q102",
        stop_id="450154",
        direction="0",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",  # bus never actually has this -- must be ignored
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [500.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=500,
    )
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": 0, "counts": [200.0 if i == 4 else 0.0 for i in range(81)]}
        ),
        n_observations=200,
    )

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="BUS",
                route_short_name="Q102",
                from_stop_id="MTABC:400000",
                from_stop_name="Start",
                to_stop_id="MTABC:450154",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None
    # Same independent-gating point as the subway test above, mirrored for
    # the bus-incoming case.
    assert r.typical_wait_seconds == 135.0


def test_incoming_stat_type_is_agency_dependent():
    """Direct unit coverage of the Critical fix's selection function."""
    assert risk_engine._incoming_stat_type("subway") == "delay"
    assert risk_engine._incoming_stat_type("bus") == "prediction_error"


# --- insufficient data: missing bucket, or n < 200 -----------------------


def test_missing_buckets_returns_insufficient(conn, route_index):
    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )
    # No buckets inserted at all -> both incoming and outgoing are missing.
    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None
    assert r.n == 0
    assert r.window_days == 0
    assert r.typical_wait_seconds is None


def test_low_n_bucket_returns_insufficient(conn, route_index):
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",  # subway incoming leg reads "delay", not "prediction_error"
        n_observations=10,  # below the n=50 threshold
    )
    # n=300 clears the threshold, but an all-zero histogram is just as "no
    # real signal" -- must still degrade typical_wait_seconds to None, not
    # divide by zero in _typical_wait_seconds.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [0.0] * 81}),
        n_observations=300,
    )

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )
    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None
    assert r.n == 10  # incoming bucket's own n_observations
    assert r.typical_wait_seconds is None  # outgoing bucket's histogram is all-zero despite n=300


# --- Wilson CI gate for p_miss (2026-10-15) -------------------------------


def _two_leg_wilson_itinerary():
    return Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),  # 300s buffer after leg 1 ends
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )


def test_low_n_but_confidently_extreme_p_miss_is_now_citable(conn, route_index):
    # n=20, far below MIN_N_OBSERVATIONS=50 -- but 19/20 (p=0.95) is a real
    # Wilson half-width of ~0.114, inside the +-0.15 gate. Bin i=20
    # (midpoint 15s) is "caught" (under the 300s buffer); bin i=35
    # (midpoint 465s) is "missed" (over it).
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps({
            "bin_width_s": 30, "min_s": -600,
            "counts": [1.0 if i == 20 else (19.0 if i == 35 else 0.0) for i in range(101)],
        }),
        n_observations=20,
    )
    results = get_risk(_two_leg_wilson_itinerary(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"
    assert r.p_miss == 0.95
    assert r.n == 20


def test_low_n_and_genuinely_uncertain_p_miss_stays_insufficient(conn, route_index):
    # n=20, same as above, but an even 10/10 split (p=0.5) -- the real
    # Wilson half-width here is ~0.201, wider than the +-0.15 gate. A
    # genuinely uncertain bucket still needs more data, same as before.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps({
            "bin_width_s": 30, "min_s": -600,
            "counts": [10.0 if i == 20 else (10.0 if i == 35 else 0.0) for i in range(101)],
        }),
        n_observations=20,
    )
    results = get_risk(_two_leg_wilson_itinerary(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None


# --- mean-CI gate for typical_wait_seconds (2026-10-15) ------------------


def test_low_n_but_tight_spread_wait_time_is_now_citable(conn, route_index):
    # n=20, far below MIN_N_OBSERVATIONS=50 -- but a tight spread (18 at
    # midpoint 105s, 2 at midpoint 135s) gives a real mean-CI half-width
    # that's only ~3.7% of the mean, well inside the +-20% gate.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({
            "bin_width_s": 30, "min_s": 0,
            "counts": [18.0 if i == 3 else (2.0 if i == 4 else 0.0) for i in range(81)],
        }),
        n_observations=20,
    )
    results = get_risk(_two_leg_wilson_itinerary(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.typical_wait_seconds == 108.0


def test_low_n_and_wide_spread_wait_time_stays_insufficient(conn, route_index):
    # n=20, same as above, but the weight is split far apart (10 at
    # midpoint 75s, 10 at midpoint 315s) -- the real mean-CI half-width
    # here is ~27% of the mean, wider than the +-20% gate.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({
            "bin_width_s": 30, "min_s": 0,
            "counts": [10.0 if i == 2 else (10.0 if i == 10 else 0.0) for i in range(81)],
        }),
        n_observations=20,
    )
    results = get_risk(_two_leg_wilson_itinerary(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.typical_wait_seconds is None


def test_high_p_miss_still_citable_with_no_outgoing_data_at_all(conn, route_index):
    # p_miss=0.95, no outgoing bucket at all -- p_miss stays independently
    # citable, and typical_wait_seconds stays honestly null (never
    # guessed) rather than either one blocking the other.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps({
            "bin_width_s": 30, "min_s": -600,
            "counts": [1.0 if i == 20 else (19.0 if i == 35 else 0.0) for i in range(101)],
        }),
        n_observations=20,
    )
    results = get_risk(_two_leg_wilson_itinerary(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.p_miss == 0.95
    assert r.typical_wait_seconds is None


def test_low_p_miss_still_citable_with_no_outgoing_data_at_all(conn, route_index):
    # Same as above, mirrored for a low (not high) citable p_miss.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps({
            "bin_width_s": 30, "min_s": -600,
            "counts": [19.0 if i == 20 else (1.0 if i == 35 else 0.0) for i in range(101)],
        }),
        n_observations=20,
    )
    results = get_risk(_two_leg_wilson_itinerary(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.p_miss == 0.05
    assert r.typical_wait_seconds is None


def _two_leg_itinerary_for_reroute_test():
    return Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )


def _insert_reroute_test_buckets(conn):
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps({"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}),
        n_observations=200,
    )
    # Headway bin i=20 (min_s=0, bin_width=30) -> midpoint 615s (10.25 min).
    _insert_bucket(
        conn,
        agency="subway",
        route_id="Q",
        stop_id="127S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [200.0 if i == 20 else 0.0 for i in range(81)]}),
        n_observations=200,
    )


def test_typical_wait_seconds_citable_regardless_of_magnitude(conn, route_index):
    # 2026-10-12 (user): "avoid the gate at all" -- no minute threshold,
    # no rush/non-rush distinction on the wait time's own value.
    _insert_reroute_test_buckets(conn)
    results = get_risk(_two_leg_itinerary_for_reroute_test(), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.typical_wait_seconds == 615.0


# --- late-night bus citation suppression (2026-10-12) --------------------


def _late_night_bus_itinerary(incoming_mode: str, outgoing_mode: str):
    return Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode=incoming_mode,
                route_short_name="Q102" if incoming_mode == "BUS" else "F",
                from_stop_id="MTABC:400000" if incoming_mode == "BUS" else "MTA_NYCT_Subway:B06N",
                from_stop_name="Start",
                to_stop_id="MTABC:450154" if incoming_mode == "BUS" else "MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 1, 50, 0),
                end_time_ms=_local_ms(2026, 8, 24, 2, 0, 0),
            ),
            Leg(
                mode=outgoing_mode,
                route_short_name="Q70-SBS" if outgoing_mode == "BUS" else "Q",
                from_stop_id="MTABC:450154" if outgoing_mode == "BUS" else "MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTABC:460000" if outgoing_mode == "BUS" else "MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 2, 5, 0),  # 2am local, weekday
                end_time_ms=_local_ms(2026, 8, 24, 2, 15, 0),
            ),
        ],
    )


def test_late_night_bus_incoming_leg_is_never_cited_even_with_abundant_data(conn, route_index):
    # A 2am transfer -- inside LATE_NIGHT_SUPPRESSED_HOURS ({2, 3}) --
    # with a real, abundant (n=200) incoming bucket present. Must still
    # read insufficient: "almost nobody rides a bus at 2am" (user), so
    # this is never cited regardless of how much data piles up.
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q102",
        stop_id="450154",
        day_type="weekday",
        hour_bucket=2,
        stat_type="prediction_error",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )
    results = get_risk(_late_night_bus_itinerary("BUS", "SUBWAY"), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None
    assert r.n == 0


def test_late_night_bus_outgoing_leg_has_no_wait_time_even_with_abundant_data(conn, route_index):
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q70-SBS",
        stop_id="450154",
        day_type="weekday",
        hour_bucket=2,
        stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [200.0 if i == 4 else 0.0 for i in range(81)]}),
        n_observations=200,
    )
    results = get_risk(_late_night_bus_itinerary("SUBWAY", "BUS"), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.typical_wait_seconds is None


def test_late_night_subway_is_unaffected(conn, route_index):
    # Subway runs a real, if reduced, overnight service -- only bus is
    # suppressed at this hour.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=2,
        stat_type="delay",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )
    results = get_risk(_late_night_bus_itinerary("SUBWAY", "SUBWAY"), conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"
    assert r.p_miss is not None


def test_4am_bus_leg_is_not_suppressed(conn, route_index):
    # 2026-10-12 (user): "people start riding buses/subways at 4am to
    # catch early flights and go to work" -- the suppression window is
    # 2:00am-3:59am specifically, NOT the wider ANCHOR_HOUR=5 boundary.
    # 4am must cite normally.
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q102",
        stop_id="450154",
        day_type="weekday",
        hour_bucket=4,
        stat_type="prediction_error",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )
    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="BUS",
                route_short_name="Q102",
                from_stop_id="MTABC:400000",
                from_stop_name="Start",
                to_stop_id="MTABC:450154",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 3, 50, 0),
                end_time_ms=_local_ms(2026, 8, 24, 4, 0, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 4, 5, 0),  # 4am local, weekday
                end_time_ms=_local_ms(2026, 8, 24, 4, 15, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"
    assert r.p_miss is not None


# --- bus weekend/weekday bucket merge (2026-10-12) -----------------------


def test_bus_weekend_transfer_reads_the_merged_weekday_bucket(conn, route_index, monkeypatch):
    # 2026-10-12 (user): when a bus route's real schedule doesn't
    # distinguish weekday from weekend at this hour, aggregation folds
    # both into ONE bucket keyed "weekday" (see
    # test_aggregate_reliability_buckets.py's merge test). A lookup for a
    # transfer that actually happened on a real Saturday must still find
    # that merged bucket -- proving get_risk's read path maps through the
    # same effective_day_type_and_hour, not just the write path.
    monkeypatch.setattr(
        risk_engine.bus_schedule_periods, "effective_day_type_and_hour",
        lambda route_id, day_type, hour: ("weekday", hour),
    )
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q102",
        stop_id="450154",
        direction="0",
        day_type="weekday",  # the merged key -- never a "weekend" row
        hour_bucket=8,
        stat_type="prediction_error",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="BUS",
                route_short_name="Q102",
                from_stop_id="MTABC:400000",
                from_stop_name="Start",
                to_stop_id="MTABC:450154",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 29, 8, 0, 0),  # a real Saturday
                end_time_ms=_local_ms(2026, 8, 29, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="MTA_NYCT_Subway:127S",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="MTA_NYCT_Subway:201N",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 29, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 29, 8, 25, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"
    assert r.p_miss is not None
    assert r.n == 200


# --- ambiguous route_short_name (Gap 2) ----------------------------------


def test_ambiguous_route_short_name_is_insufficient(conn, route_index):
    # "S" matches all three real subway shuttles (GS/FS/H) -- unmatchable,
    # never a guess, even though a real bucket exists for one candidate.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="GS",
        stop_id="A02N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="prediction_error",
        n_observations=500,
    )
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="A03S",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [0.0] * 81}),
        n_observations=500,
    )

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="S",
                from_stop_id="MTA_NYCT_Subway:A01N",
                from_stop_name="A",
                to_stop_id="MTA_NYCT_Subway:A02N",
                to_stop_name="B",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 5, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:A03S",
                from_stop_name="B",
                to_stop_id="MTA_NYCT_Subway:A04N",
                to_stop_name="C",
                start_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
            ),
        ],
    )
    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    assert results[0].quality == "insufficient"
    assert results[0].p_miss is None


# --- p_miss / wait-time, hand-computed bounds (2026-10-12 redesign) ------


def test_p_miss_from_incoming_zero_when_buffer_never_blown():
    # All incoming offsets are exactly 0 (bin 0 midpoint of min_s=-15,
    # bin_width=30 -> -15 + 15 = 0); buffer is positive -> never blown.
    incoming_histogram = {"bin_width_s": 30, "min_s": -15, "counts": [1000.0] + [0.0] * 9}
    p_miss = risk_engine._p_miss_from_incoming(incoming_histogram, buffer_seconds=60)
    assert p_miss == 0.0


def test_p_miss_from_incoming_one_when_incoming_always_exceeds_buffer():
    # Incoming offset always 2000s (a single bin, midpoint 1985+15=2000);
    # buffer=0 -> every real offset blows it -> p_miss is exactly 1.0,
    # with no headway/outgoing data involved at all (the redesign's whole
    # point: this is a pure function of the incoming distribution).
    incoming_histogram = {"bin_width_s": 30, "min_s": 1985, "counts": [1000.0]}
    p_miss = risk_engine._p_miss_from_incoming(incoming_histogram, buffer_seconds=0)
    assert p_miss == 1.0


def test_p_miss_from_incoming_is_exact_fraction_past_buffer():
    # Real HIST_CONFIG["delay"] shape (bin_width_s=30, min_s=-600, 101
    # bins). Bin i's midpoint is -600 + 30*(i+0.5). i=20 -> 15s (under a
    # 60s buffer, not a miss); i=100 (the clip bucket) -> 2415s (over the
    # buffer, a miss). 400 observations under, 600 over -> exact fraction
    # past the buffer, no Monte Carlo noise -- must be exactly 0.6.
    counts = [0.0] * 101
    counts[20] = 400.0
    counts[100] = 600.0
    incoming_histogram = {"bin_width_s": 30, "min_s": -600, "counts": counts}
    p_miss = risk_engine._p_miss_from_incoming(incoming_histogram, buffer_seconds=60)
    assert p_miss == 0.6


def test_typical_wait_seconds_is_weighted_mean_of_headway_histogram():
    # All weight on one bin (midpoint 135s, see min_s=0/bin_width=30/i=4)
    # -> typical wait is exactly that midpoint.
    outgoing_histogram = {"bin_width_s": 30, "min_s": 0, "counts": [0.0, 0.0, 0.0, 0.0, 200.0]}
    assert risk_engine._typical_wait_seconds(outgoing_histogram) == 135.0


def test_wilson_half_width_narrows_for_extreme_p_even_at_low_n():
    assert risk_engine._wilson_half_width(19, 20) < risk_engine.P_MISS_CI_HALF_WIDTH_MAX
    assert risk_engine._wilson_half_width(12, 12) < risk_engine.P_MISS_CI_HALF_WIDTH_MAX


def test_wilson_half_width_stays_wide_for_uncertain_p_at_the_same_low_n():
    assert risk_engine._wilson_half_width(10, 20) > risk_engine.P_MISS_CI_HALF_WIDTH_MAX


def test_wilson_half_width_returns_max_uncertainty_for_zero_n():
    assert risk_engine._wilson_half_width(0, 0) == 1.0


def test_mean_ci_half_width_narrows_for_a_tight_spread_even_at_low_n():
    histogram = {"bin_width_s": 30, "min_s": 0, "counts": [18.0 if i == 3 else (2.0 if i == 4 else 0.0) for i in range(81)]}
    half_width = risk_engine._mean_ci_half_width(histogram, mean=108.0, n=20)
    assert half_width <= risk_engine.WAIT_MEAN_CI_FRACTION_MAX * 108.0


def test_mean_ci_half_width_stays_wide_for_a_wide_spread_at_the_same_low_n():
    histogram = {"bin_width_s": 30, "min_s": 0, "counts": [10.0 if i == 2 else (10.0 if i == 10 else 0.0) for i in range(81)]}
    half_width = risk_engine._mean_ci_half_width(histogram, mean=195.0, n=20)
    assert half_width > risk_engine.WAIT_MEAN_CI_FRACTION_MAX * 195.0


def test_mean_ci_half_width_returns_sentinel_for_zero_n():
    histogram = {"bin_width_s": 30, "min_s": 0, "counts": [0.0] * 81}
    assert risk_engine._mean_ci_half_width(histogram, mean=0.0, n=0) == float("inf")


# --- Gap 3 (bus direction) fallback: direction-agnostic combination ------


def test_bus_bucket_lookup_combines_both_directions(conn):
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q102",
        stop_id="450154",
        direction="0",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [100.0] + [0.0] * 80}),
        n_observations=100,
        n_ambiguous=1,
        window_start="2026-07-01",
    )
    _insert_bucket(
        conn,
        agency="bus",
        route_id="Q102",
        stop_id="450154",
        direction="1",
        day_type="weekday",
        hour_bucket=8,
        stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [150.0] + [0.0] * 80}),
        n_observations=150,
        n_ambiguous=2,
        window_start="2026-07-10",
    )

    combined = risk_engine._fetch_bus_bucket(conn, "Q102", "450154", "weekday", 8, "headway")

    assert combined["n_observations"] == 250
    assert combined["n_ambiguous"] == 3
    assert combined["window_start"] == "2026-07-10"  # the more recently-started of the two (conservative)
    histogram = json.loads(combined["histogram"])
    assert histogram["counts"][0] == 250.0


# --- multi-transfer itinerary ---------------------------------------------


def test_multi_transfer_itinerary_returns_one_result_per_transfer_in_order(conn, route_index):
    itinerary = Itinerary(
        duration_seconds=2700,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="X:1",
                from_stop_name="Roosevelt Island",
                to_stop_id="X:2",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="Q",
                from_stop_id="X:2",
                from_stop_name="Lexington Av/63 St",
                to_stop_id="X:3",
                to_stop_name="Union Sq",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
            Leg(
                mode="BUS",
                route_short_name="Q102",
                from_stop_id="X:3",
                from_stop_name="Union Sq",
                to_stop_id="X:4",
                to_stop_name="Destination",
                start_time_ms=_local_ms(2026, 8, 24, 8, 30, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 45, 0),
            ),
        ],
    )
    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 2
    assert results[0].from_route == "F"
    assert results[0].to_route == "Q"
    assert results[0].transfer_stop_name == "Lexington Av/63 St"
    assert results[1].from_route == "Q"
    assert results[1].to_route == "Q102"
    assert results[1].transfer_stop_name == "Union Sq"


# --- Gap 1 unit coverage ----------------------------------------------------


def test_strip_feed_prefix_removes_feed_id():
    assert risk_engine._strip_feed_prefix("MTA_NYCT_Subway:127N") == "127N"


def test_strip_feed_prefix_leaves_bare_id_unchanged():
    assert risk_engine._strip_feed_prefix("127N") == "127N"


def test_ferry_transfer_degrades_to_insufficient_not_crash(conn, tmp_path):
    ferry_zip = _routes_zip(tmp_path, "ferry.zip", [("AS", "AS")])
    subway_zip = _routes_zip(tmp_path, "subway.zip", [("F", "F")])
    route_index_with_ferry = RouteIndex.from_gtfs([subway_zip, ferry_zip])

    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="FERRY",
                route_short_name="AS",
                from_stop_id="NYCFerry:4",
                from_stop_name="Hunters Point South",
                to_stop_id="NYCFerry:17",
                to_stop_name="East 34th Street",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 30, 0),
            ),
        ],
    )
    # No reliability_buckets rows for agency='ferry' exist -- none ever
    # will, in this scope (no ferry collector). This must degrade
    # honestly, not crash and not fabricate a number.
    results = get_risk(itinerary, conn=conn, route_index=route_index_with_ferry)

    assert len(results) == 1
    assert results[0].quality == "insufficient"
    assert results[0].p_miss is None


# --- trams (AirTrain JFK, Roosevelt Island Tramway) -- 2026-11-24 -------
#
# Both real feeds give every route an empty route_short_name, so
# route_index never resolves one for a tram leg -- the fixture `conn`/
# `route_index` (subway+bus only) already can't resolve "" either,
# exercising the exact same unresolvable-route_id path for free.


def test_tram_p_miss_is_zero_for_airtrain_with_nonnegative_buffer():
    assert risk_engine._tram_p_miss(True, 300.0) == 0.0


def test_tram_p_miss_is_one_for_airtrain_with_negative_buffer():
    # Shouldn't happen -- OTP only plans feasible connections -- but a
    # deterministic assumption must still answer this honestly.
    assert risk_engine._tram_p_miss(True, -5.0) == 1.0


def test_tram_p_miss_is_none_when_not_airtrain():
    # The Roosevelt Island Tramway has no such assumption.
    assert risk_engine._tram_p_miss(False, 300.0) is None


def test_feed_id_extracts_the_feed_prefix():
    assert risk_engine._feed_id("JFKAirtrain:160559") == "JFKAirtrain"


def test_feed_id_returns_none_for_a_bare_id():
    assert risk_engine._feed_id("160559") is None


def test_feed_id_returns_none_for_none():
    assert risk_engine._feed_id(None) is None


def test_tram_label_distinguishes_airtrain_from_roosevelt_island_tram():
    assert risk_engine._tram_label("JFKAirtrain:160559") == "AirTrain"
    assert risk_engine._tram_label("RIOCTram:2436149") == "Roosevelt Island Tram"


def test_tram_label_falls_back_to_generic_tram_for_an_unrecognized_feed():
    assert risk_engine._tram_label("SomeOtherFeed:1") == "Tram"
    assert risk_engine._tram_label(None) == "Tram"


def test_subway_incoming_to_airtrain_outgoing_combines_real_subway_data_with_schedule_wait(
    conn, route_index, monkeypatch,
):
    # Subway incoming leg has a real, sufficient reliability bucket --
    # p_miss/quality must come from that, completely unaffected by the
    # outgoing leg being a tram with no bucket at all. Before the
    # route_id-not-required-for-tram fix, this whole transfer would have
    # been unmatchable (route_id_j unresolvable for AirTrain) even though
    # the subway side had perfectly real, usable data.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )
    monkeypatch.setattr(risk_engine.tram_schedule, "typical_wait_seconds", lambda stop_id, day_type, hour: 600.0)

    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="TRAM",
                route_short_name="",
                from_stop_id="JFKAirtrain:160565",
                from_stop_name="Jamaica Station",
                to_stop_id="JFKAirtrain:160559",
                to_stop_name="Terminal 4",
                start_time_ms=_local_ms(2026, 8, 24, 8, 20, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 30, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"
    assert r.p_miss is not None
    assert r.n == 200
    assert r.typical_wait_seconds == 600.0
    # 2026-11-24 fix: a blank to_route for the AirTrain outgoing leg read,
    # in live testing, like a malformed row and got silently narrated as
    # an extra unwarranted "scheduled" statement -- a real label fixes it.
    assert r.to_route == "AirTrain"


def test_airtrain_incoming_leg_assumes_always_on_schedule(conn, route_index):
    # AirTrain JFK is unmanned/automated -- assumed to always depart on
    # schedule (user, 2026-11-24). No reliability_buckets row exists or
    # ever will for agency='tram'; this must still produce a real,
    # deterministic p_miss, not 'insufficient'.
    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(
                mode="TRAM",
                route_short_name="",
                from_stop_id="JFKAirtrain:160565",
                from_stop_name="Jamaica Station",
                to_stop_id="JFKAirtrain:160559",
                to_stop_name="Terminal 4",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06S",
                from_stop_name="Terminal 4",
                to_stop_id="MTA_NYCT_Subway:B08N",
                to_stop_name="Roosevelt Island",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "scheduled"
    assert r.p_miss == 0.0
    assert r.n == 0
    assert r.window_days == 0
    # 2026-11-24 fix: live-testing found the model silently dropping this
    # exact entry's narration -- the leading theory was a blank from_route
    # reading as a malformed/placeholder row rather than a real transfer.
    assert r.from_route == "AirTrain"


def test_roosevelt_island_tram_incoming_leg_has_no_schedule_assumption(conn, route_index):
    # Unlike AirTrain, the Roosevelt Island Tramway has an onboard
    # operator and no automated on-time guarantee -- and there's no
    # real-time collection for it either. Must stay honestly
    # 'insufficient', never borrow AirTrain's assumption.
    itinerary = Itinerary(
        duration_seconds=1200,
        legs=[
            Leg(
                mode="TRAM",
                route_short_name="",
                from_stop_id="RIOCTram:2436149",
                from_stop_name="Manhattan Tram Station",
                to_stop_id="RIOCTram:2437315",
                to_stop_name="Roosevelt Island Tram Station",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 5, 0),
            ),
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:B08N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 20, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    assert results[0].quality == "insufficient"
    assert results[0].p_miss is None
    assert results[0].from_route == "Roosevelt Island Tram"


def test_subway_incoming_to_roosevelt_island_tram_outgoing_gets_schedule_wait(conn, route_index, monkeypatch):
    # Same shape as the AirTrain version above -- the schedule-based wait
    # time isn't AirTrain-specific, it applies to any tram leg.
    _insert_bucket(
        conn,
        agency="subway",
        route_id="F",
        stop_id="127N",
        day_type="weekday",
        hour_bucket=8,
        stat_type="delay",
        histogram=json.dumps(
            {"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}
        ),
        n_observations=200,
    )
    monkeypatch.setattr(risk_engine.tram_schedule, "typical_wait_seconds", lambda stop_id, day_type, hour: 300.0)

    itinerary = Itinerary(
        duration_seconds=1200,
        legs=[
            Leg(
                mode="SUBWAY",
                route_short_name="F",
                from_stop_id="MTA_NYCT_Subway:B06N",
                from_stop_name="Roosevelt Island",
                to_stop_id="MTA_NYCT_Subway:127N",
                to_stop_name="Lexington Av/63 St",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 10, 0),
            ),
            Leg(
                mode="TRAM",
                route_short_name="",
                from_stop_id="RIOCTram:2436149",
                from_stop_name="Manhattan Tram Station",
                to_stop_id="RIOCTram:2437315",
                to_stop_name="Roosevelt Island Tram Station",
                start_time_ms=_local_ms(2026, 8, 24, 8, 20, 0),
                end_time_ms=_local_ms(2026, 8, 24, 8, 25, 0),
            ),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"
    assert r.typical_wait_seconds == 300.0


# --- Modes routed but never reliability-collected (LIRR/MNR, 2026-12-07) ---
# User: "not only bus... including the mta lirr and mnr within nyc
# boundaries" + "missing rates should be displayed when available (in this
# case, anything that transfers to these 9 routes)". LIRR/MNR were added to
# OTP's routing graph for routing only (no reliability collector, same scope
# precedent as ferry/AirTrain/the Roosevelt Island Tram) -- their OTP mode
# ("RAIL") has no _MODE_TO_AGENCY entry. A transfer touching one of them
# must not blank out the OTHER leg's real, available number.


def test_mixed_transfer_from_unmapped_mode_still_shows_outgoing_wait_time(conn, route_index):
    # Outgoing leg is subway, not bus -- deliberately avoids
    # bus_schedule_periods's real-GTFS-backed hour-to-period mapping,
    # which isn't what this test is about; the literal hour_bucket
    # inserted below is what subway buckets are keyed by directly.
    _insert_bucket(
        conn, agency="subway", route_id="Q", stop_id="X1", stat_type="headway",
        histogram=json.dumps({"bin_width_s": 30, "min_s": 0, "counts": [300.0 if i == 10 else 0.0 for i in range(81)]}),
        n_observations=300,
    )
    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(mode="RAIL", route_short_name=None, from_stop_name="Jamaica", to_stop_name="Transfer Stop",
                from_stop_id="lirr:1", to_stop_id="lirr:2",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0), end_time_ms=_local_ms(2026, 8, 24, 8, 20)),
            Leg(mode="SUBWAY", route_short_name="Q", from_stop_name="Transfer Stop", to_stop_name="Union Sq",
                from_stop_id="mtasbwy:X1", to_stop_id="mtasbwy:X2",
                start_time_ms=_local_ms(2026, 8, 24, 8, 25), end_time_ms=_local_ms(2026, 8, 24, 8, 40)),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"  # incoming leg (LIRR) has no reliability data
    assert r.p_miss is None
    assert r.typical_wait_seconds is not None  # the outgoing subway's real data still comes through


def test_mixed_transfer_to_unmapped_mode_still_shows_incoming_p_miss(conn, route_index):
    _insert_bucket(
        conn, agency="subway", route_id="F", stop_id="Y1", stat_type="delay",
        histogram=json.dumps({"bin_width_s": 30, "min_s": -600, "counts": [200.0 if i == 20 else 0.0 for i in range(101)]}),
        n_observations=200,
    )
    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(mode="SUBWAY", route_short_name="F", from_stop_name="Roosevelt Island", to_stop_name="Transfer Stop",
                from_stop_id="mtasbwy:A1", to_stop_id="mtasbwy:Y1",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0), end_time_ms=_local_ms(2026, 8, 24, 8, 10)),
            Leg(mode="RAIL", route_short_name=None, from_stop_name="Transfer Stop", to_stop_name="Jamaica",
                from_stop_id="lirr:2", to_stop_id="lirr:1",
                start_time_ms=_local_ms(2026, 8, 24, 8, 15), end_time_ms=_local_ms(2026, 8, 24, 8, 35)),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "ok"  # incoming leg (subway F) has real data
    assert r.p_miss is not None
    assert r.typical_wait_seconds is None  # the outgoing LIRR leg has no schedule data source


def test_transfer_between_two_unmapped_modes_is_fully_insufficient(conn, route_index):
    # Both sides unusable -- the one case that should still fully degrade.
    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(mode="RAIL", route_short_name=None, from_stop_name="Jamaica", to_stop_name="Transfer Stop",
                from_stop_id="lirr:1", to_stop_id="lirr:2",
                start_time_ms=_local_ms(2026, 8, 24, 8, 0), end_time_ms=_local_ms(2026, 8, 24, 8, 20)),
            Leg(mode="RAIL", route_short_name=None, from_stop_name="Transfer Stop", to_stop_name="Grand Central",
                from_stop_id="mnr:2", to_stop_id="mnr:1",
                start_time_ms=_local_ms(2026, 8, 24, 8, 25), end_time_ms=_local_ms(2026, 8, 24, 8, 45)),
        ],
    )

    results = get_risk(itinerary, conn=conn, route_index=route_index)

    assert len(results) == 1
    r = results[0]
    assert r.quality == "insufficient"
    assert r.p_miss is None
    assert r.typical_wait_seconds is None
