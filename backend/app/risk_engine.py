"""backend/app/risk_engine.py

`get_risk(itinerary, conn=None) -> list[TransferRisk]` -- the core
deliverable of Phase 2 (see `.superpowers/sdd/task-6-brief.md`). Pure
function, no LLM calls: finds every transfer point in an `Itinerary`,
pulls the incoming-arrival and outgoing-headway distributions from
`reliability_buckets`, and computes a miss probability exactly from the
real observed data (see _p_miss_from_incoming's docstring for the
2026-10-12 redesign). Never fabricates a number -- CLAUDE.md's "LLM
agents never compute numbers" rule extends here too: a bucket that's
missing, or whose confidence interval is too wide (see
P_MISS_CI_HALF_WIDTH_MAX/WAIT_MEAN_CI_FRACTION_MAX, 2026-10-15), gets
`quality="insufficient"` and `p_miss=None`, computed from nothing.

Gap resolutions (see the brief for full rationale -- these are binding
decisions, not arbitrary choices made while coding):

- Gap 1 (stop_id feed prefix): `Leg.from_stop_id`/`to_stop_id` come from
  OTP as `"{feedId}:{entity_id}"`; `reliability_buckets.stop_id` is the
  bare id. Stripped via `_strip_feed_prefix` before every bucket lookup.

- Gap 2 (route_short_name != route_id): resolved via `RouteIndex`
  (`app/route_index.py`), built from the real static GTFS zips. A
  short_name matched by >1 route_id (e.g. subway's three "S" shuttles)
  is unmatchable -> `quality="insufficient"` for any transfer touching
  that leg, never a guess.

- Gap 3 (bus direction): `Leg` has no direction field. This session could
  not verify OTP's live GraphQL schema to check for a `directionId`
  field on `leg`/`leg.trip`, because Docker itself is not installed in
  this execution environment (`docker`/`docker compose` both resolve to
  "command not found" -- confirmed by trying, not assumed) -- there was
  no local OTP stack to introspect, so guessing the field from training
  data would have violated this project's "verify live, don't guess"
  discipline. Per the brief's own documented fallback: bus bucket
  lookups are direction-agnostic. `_fetch_bus_bucket` matches
  `(agency='bus', route_id, stop_id, day_type, hour_bucket, stat_type)`
  across BOTH direction rows stored in `reliability_buckets` and
  combines them by summing histograms/n_observations/n_ambiguous --
  more honest than guessing a direction. Subway is unaffected: its
  platform-level stop_ids already disambiguate direction (verified live
  in an earlier Phase 1 session), so subway lookups also skip the
  direction filter, but for the opposite reason -- see
  `_fetch_subway_bucket`'s docstring.
"""
import json
import math
import sqlite3
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from app import bus_schedule_periods, gtfs_paths, tram_schedule
from app.day_type import day_type_for
from app.models.risk import TransferRisk
from app.models.transit import Itinerary, Leg
from app.route_index import RouteIndex
from db import get_connection

LOCAL_TZ = ZoneInfo("America/New_York")

MIN_N_OBSERVATIONS = 50

# 2026-10-12 (user): "almost nobody rides a bus at 2am thus almost nobody
# is using our service" for it -- bus citations are disabled for a
# narrow 2:00am-3:59am window specifically (NOT bus_schedule_periods'
# wider ANCHOR_HOUR=5 boundary, which is about where that module's own
# hour-CLUSTERING walk starts, a different concept). Deliberately
# excludes 4am (user, same day): "people start riding buses/subways at
# 4am to catch early flights and go to work" -- a real, separate rider
# population this product must not silently stop serving. Collection
# keeps running through this window regardless (the collector has no
# time-of-day filter, and keeping the data is free) -- this only
# suppresses CITING it, so a 2-4am bus leg always reads as
# quality="insufficient"/typical_wait_seconds=None, same shape as any
# other no-data case, never a fabricated low-confidence number. Subway
# is unaffected: it runs a real, if reduced, overnight service with real
# riders, unlike a 2am bus.
LATE_NIGHT_SUPPRESSED_HOURS = frozenset({2, 3})
# 2026-10-12 (user): lowered from 200. With p_miss now a single-
# distribution exact calculation (not a compound two-distribution Monte
# Carlo estimate), 200 real observations isn't needed for a defensible
# percentage -- n=50 still reliably surfaces a 5%+ true miss rate (~92%
# chance of seeing at least one such event in 50 real trials:
# 1 - 0.95**50 ≈ 0.92), while being achievable in weeks rather than
# months for lower-frequency routes/hours. The underlying histograms are
# still built entirely from real observed incoming/outgoing trips --
# lowering the threshold doesn't change what's real about the data, only
# how much of it is required before citing a number from it.
# 2026-10-15 (user): MIN_N_OBSERVATIONS no longer gates either citation
# directly -- both p_miss and typical_wait_seconds now use a confidence-
# interval gate instead (below). It's kept as a constant because
# scripts/hourly_bus_sync.py's real_bucket_coverage() still imports it as
# a deliberately simple progress-tracking proxy ("roughly how much data
# per bucket is 'enough'"), not because any citation logic in this file
# still checks against it. For p_miss specifically, the flat floor is
# replaced below by a Wilson score confidence interval on the SAME
# histogram weights --
# real data confirmed this unlocks citation for 38% of buckets that
# would otherwise sit at n<50 forever: a route whose true miss rate is
# confidently near 0% or 100% needs far fewer real samples to pin down
# than a genuinely uncertain ~50/50 case (required sample size for a
# target CI width scales with p(1-p), which is maximized at p=0.5 and
# shrinks toward the extremes) -- the same style of reasoning that
# originally justified n=50 itself, just applied per-bucket instead of
# as one flat number for every case. Wilson (not a naive normal-
# approximation interval) specifically because it stays well-behaved at
# small n and extreme p -- it never produces a degenerate zero-width
# interval and never strays outside [0, 1].
WILSON_Z = 1.96  # ~95% confidence
P_MISS_CI_HALF_WIDTH_MAX = 0.15  # policy choice, not derived -- citable
# once the interval is no wider than +-15 percentage points.

# 2026-10-15 (user): the direct analog of the Wilson gate above, for a
# MEAN rather than a proportion -- typical_wait_seconds' citation gate
# replaces the flat `n >= MIN_N_OBSERVATIONS` floor with a confidence
# interval on the mean, computed from the same outgoing histogram's
# weighted variance (standard-error-of-the-mean: SE = sqrt(variance/n)).
# Expressed as a FRACTION of the mean itself (not an absolute second
# count) since a 2-minute route's wait needs a tighter absolute margin
# than a 20-minute one for the same relative confidence. Real data
# verified before the user picked this value: a +-25%-of-mean gate would
# unlock 72.7% of currently-insufficient (n<50) headway buckets; the
# user chose +-20% specifically (tighter than what was tested).
WAIT_MEAN_CI_FRACTION_MAX = 0.20


def _wilson_half_width(successes: float, n: float, z: float = WILSON_Z) -> float:
    """Half-width of the Wilson score confidence interval for a binomial
    proportion estimated from `successes` out of `n` real weighted
    observations. Returns 1.0 (maximally uncertain) for n<=0 rather than
    dividing by zero -- callers never reach this with real n=0 data
    anyway (see the all-zero-histogram guard in _compute_transfer_risk),
    but a safe degenerate return is cheap insurance."""
    if n <= 0:
        return 1.0
    p = successes / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    lo = (centre - half) / denom
    hi = (centre + half) / denom
    return (hi - lo) / 2


# Freshness cap for citations (task-6-brief.md step 6): a transfer-risk
# citation never claims to reflect more than this many days of history,
# even once real collection has run far longer -- transit patterns and
# schedules can shift, so capping claimed recency is a deliberate
# honesty choice, independent of how n_observations itself is computed.
# (Originally derived from the aggregator's now-removed decay formula's
# memory horizon, 1 / (1 - 0.95) = 20 -- that formula is gone (2026-10-11,
# see aggregate_reliability_buckets.py's module docstring), but 20 days
# remains a reasonable freshness cap on its own terms, so the value is
# kept, just no longer tied to decay math.)
MAX_WINDOW_DAYS = 20

_MODE_TO_AGENCY = {
    "SUBWAY": "subway",
    "BUS": "bus",
    "FERRY": "ferry",
    # 2 of NYC Ferry's 9 real GTFS routes (RES "Rockaway East", RWS
    # "Rockaway West") are route_type=3 (bus) in the source feed, not
    # route_type=4 (ferry) -- a real shuttle-bus segment bundled into the
    # ferry feed, not a data error. OTP tags those legs mode="BUS", so
    # they resolve via the "BUS" entry above, not this one -- correct
    # given the source data, not a gap to special-case.
    # 2026-11-24 (user): AirTrain JFK and the Roosevelt Island Tramway are
    # both GTFS route_type=0 in their real static feeds (confirmed against
    # each -- not assumed), so OTP reports both as mode="TRAM". Neither
    # has (or ever will have) GTFS-RT collection, so there's no
    # reliability_buckets row for this agency ever -- see
    # _compute_transfer_risk's tram branch and app/tram_schedule.py for
    # how each of the two citable numbers is derived instead.
    "TRAM": "tram",
}

# feedId string from otp_config/build-config.json's transitFeeds entry --
# the one thing that tells AirTrain's leg apart from the Roosevelt Island
# Tramway's once both resolve to the generic "tram" agency above. Can't
# use route_short_name (Gap 2's usual disambiguator) for this: every
# route in both real feeds has an empty short_name, which makes
# RouteIndex.resolve() permanently ambiguous for them.
_AIRTRAIN_FEED_ID = "JFKAirtrain"

_default_route_index_cache: RouteIndex | None = None


def _default_route_index() -> RouteIndex:
    """Lazily built, cached module-level RouteIndex from the real static
    GTFS zips (matches `realtime_proxy.py`'s TripIndex convention of
    loading a GTFS-derived index once and reusing it, not rebuilding it
    per call). Tests inject their own small `RouteIndex` instead of
    touching this."""
    global _default_route_index_cache
    if _default_route_index_cache is None:
        _default_route_index_cache = RouteIndex.from_gtfs(gtfs_paths.GTFS_DIR / name for name in gtfs_paths.ALL_ZIP_NAMES)
    return _default_route_index_cache


def _strip_feed_prefix(stop_id: str) -> str:
    """OTP formats stop_id as "{feedId}:{entity_id}" (Gap 1). Buckets are
    keyed by the bare entity_id -- strip everything up to and including
    the first ':'. A stop_id with no ':' is returned unchanged (shouldn't
    happen for a real OTP leg, but never crash on it)."""
    _, sep, bare = stop_id.partition(":")
    return bare if sep else stop_id


def _feed_id(stop_id: str | None) -> str | None:
    """The feedId portion of an OTP-formatted stop_id ("{feedId}:
    {entity_id}"), or None if absent -- used only to tell AirTrain's leg
    apart from the Roosevelt Island Tramway's (see _AIRTRAIN_FEED_ID),
    since both resolve to the same generic "tram" agency."""
    if stop_id is None:
        return None
    feed, sep, _ = stop_id.partition(":")
    return feed if sep else None


_ROOSEVELT_TRAM_FEED_ID = "RIOCTram"


def _tram_label(stop_id: str | None) -> str:
    """A real, human-readable stand-in for a tram leg's always-empty
    route_short_name (2026-11-24 fix) -- live-testing found the model
    silently dropping the AirTrain->subway transfer's narration entirely,
    and the leading theory is the bare "" this produced for from_route
    read as a placeholder/malformed row rather than a real transfer
    participant. route_short_name itself can't be used (see
    _AIRTRAIN_FEED_ID's docstring -- both real tram feeds give every
    route an empty short name), so this reads the feedId instead."""
    feed = _feed_id(stop_id)
    if feed == _AIRTRAIN_FEED_ID:
        return "AirTrain"
    if feed == _ROOSEVELT_TRAM_FEED_ID:
        return "Roosevelt Island Tram"
    return "Tram"


def _local_day_type_and_hour(epoch_ms: int) -> tuple[str, int]:
    dt_utc = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
    dt_local = dt_utc.astimezone(LOCAL_TZ)
    return day_type_for(dt_local.date()), dt_local.hour


def _window_days(window_start_str: str) -> int:
    window_start = date.fromisoformat(window_start_str)
    elapsed = (date.today() - window_start).days
    return max(0, min(elapsed, MAX_WINDOW_DAYS))


def _fetch_subway_bucket(conn, route_id: str, stop_id: str, day_type: str, hour_bucket: int, stat_type: str) -> dict | None:
    """Subway bucket lookup: no direction filter (Gap 3) since a subway
    leg's platform-level stop_id already disambiguates direction. If more
    than one row matches this key -- meaning that assumption doesn't hold
    for this stop -- treat as unmatchable rather than silently picking
    one (task-6-brief.md Gap 3's explicit contingency)."""
    rows = conn.execute(
        """
        SELECT * FROM reliability_buckets
        WHERE agency = 'subway' AND route_id = ? AND stop_id = ?
          AND day_type = ? AND hour_bucket = ? AND stat_type = ?
        """,
        (route_id, stop_id, day_type, hour_bucket, stat_type),
    ).fetchall()
    if len(rows) != 1:
        return None
    return dict(rows[0])


def _combine_bus_rows(rows: list[dict]) -> dict:
    histograms = [json.loads(r["histogram"]) for r in rows]
    combined_counts = [sum(vals) for vals in zip(*(h["counts"] for h in histograms))]
    return {
        "histogram": json.dumps(
            {
                "bin_width_s": histograms[0]["bin_width_s"],
                "min_s": histograms[0]["min_s"],
                "counts": combined_counts,
            }
        ),
        "n_observations": sum(r["n_observations"] for r in rows),
        "n_ambiguous": sum(r["n_ambiguous"] for r in rows),
        # Conservative choice: the more-recently-started of the combined
        # direction buckets caps how far back the combined statistic can
        # honestly claim to reflect -- using the older one would overstate
        # confidence in data that (for the newer direction) doesn't exist.
        "window_start": max(r["window_start"] for r in rows),
    }


def _fetch_bus_bucket(conn, route_id: str, stop_id: str, day_type: str, hour_bucket: int, stat_type: str) -> dict | None:
    """Bus bucket lookup: direction-agnostic fallback (Gap 3 -- see module
    docstring). Combines both direction rows (if both exist) by summing
    their histograms/n_observations/n_ambiguous, rather than guessing
    which direction a leg is."""
    rows = conn.execute(
        """
        SELECT * FROM reliability_buckets
        WHERE agency = 'bus' AND route_id = ? AND stop_id = ?
          AND day_type = ? AND hour_bucket = ? AND stat_type = ?
        """,
        (route_id, stop_id, day_type, hour_bucket, stat_type),
    ).fetchall()
    if not rows:
        return None
    rows = [dict(r) for r in rows]
    if len(rows) == 1:
        return rows[0]
    return _combine_bus_rows(rows)


def _fetch_bucket(conn, agency: str, route_id: str, stop_id: str, day_type: str, hour_bucket: int, stat_type: str) -> dict | None:
    if agency == "subway":
        return _fetch_subway_bucket(conn, route_id, stop_id, day_type, hour_bucket, stat_type)
    if agency == "bus":
        return _fetch_bus_bucket(conn, route_id, stop_id, day_type, hour_bucket, stat_type)
    return None


def _bin_midpoints_and_weights(histogram: dict) -> tuple[list[float], list[float]]:
    counts = histogram["counts"]
    bin_width_s = histogram["bin_width_s"]
    min_s = histogram["min_s"]
    midpoints = [min_s + bin_width_s * (i + 0.5) for i in range(len(counts))]
    return midpoints, counts


def _p_miss_from_incoming(incoming_histogram: dict, buffer_seconds: float) -> float:
    """2026-10-12 redesign (user-directed): a miss is now defined purely as
    "did the incoming leg run late enough that you arrived after your
    planned connection already departed" -- i.e. incoming_offset >
    buffer_seconds, nothing more. The previous version also required the
    overrun to exceed the outgoing route's typical headway (reasoning:
    missing one bus barely matters if the next one comes in 3 minutes) --
    but that silently baked a judgment call ("does missing it matter?")
    into the cited number itself, and coupled the citation to TWO
    independent buckets instead of one. Splitting them: this function
    answers the narrow, honest question ("did you catch the one OTP
    planned for you") from the incoming bucket alone; _typical_wait_seconds
    below answers the separate, independently-gated question ("how long do
    you wait if you didn't"), which the Conversation Agent is instructed to
    always state alongside this percentage, never in place of it.

    Computed exactly over the full histogram (sum of bin weight past the
    buffer, divided by total weight) rather than Monte Carlo sampled --
    a single-distribution threshold probability has a closed form, no
    need to introduce sampling noise into a cited number."""
    midpoints, weights = _bin_midpoints_and_weights(incoming_histogram)
    total = sum(weights)
    miss_weight = sum(w for m, w in zip(midpoints, weights) if m > buffer_seconds)
    return miss_weight / total


def _typical_wait_seconds(outgoing_histogram: dict) -> float:
    """Weighted mean of the outgoing route's headway histogram -- "if you
    miss the planned vehicle, how long do you typically wait for the next
    one." Gated on a confidence interval on this mean (see
    WAIT_MEAN_CI_FRACTION_MAX and _mean_ci_half_width), independent of
    whether the incoming bucket is sufficient for a miss percentage."""
    midpoints, weights = _bin_midpoints_and_weights(outgoing_histogram)
    return sum(m * w for m, w in zip(midpoints, weights)) / sum(weights)


def _mean_ci_half_width(histogram: dict, mean: float, n: float, z: float = WILSON_Z) -> float:
    """Half-width (in seconds) of a confidence interval on `mean`, the
    weighted mean already computed from `histogram` -- the standard-
    error-of-the-mean approach: weighted variance over the same bin
    midpoints/weights, then SE = sqrt(variance / n), half-width = z * SE.
    This is the continuous-quantity analog of _wilson_half_width above: a
    tight, predictable headway distribution (low variance) needs far
    fewer real samples to pin down a reliable mean than a highly
    variable one, same underlying logic just for a mean instead of a
    proportion. Returns a large sentinel for n<=0 rather than dividing
    by zero -- callers never reach this with real n=0 data anyway (same
    all-zero-histogram guard _typical_wait_seconds' caller already has)."""
    if n <= 0:
        return float("inf")
    midpoints, weights = _bin_midpoints_and_weights(histogram)
    variance = sum(w * (m - mean) ** 2 for m, w in zip(midpoints, weights)) / n
    se = math.sqrt(variance / n)
    return z * se


def citable_p_miss(incoming_histogram: dict, buffer_seconds: float) -> float | None:
    """The single real definition of "is a miss percentage citable from
    this incoming bucket" -- `_compute_transfer_risk` (the real per-query
    path) and `scripts/hourly_bus_sync.py`'s `real_bucket_coverage`
    progress tracker (2026-11-11 fix) both call this directly rather than
    each re-implementing the Wilson-gate check, so there is exactly one
    place this product's "what counts as citable" standard lives.
    Returns the real p_miss (2026-10-12's definition: incoming_offset >
    buffer_seconds, see _p_miss_from_incoming) if its Wilson CI is narrow
    enough (P_MISS_CI_HALF_WIDTH_MAX), else `None` -- never a number
    computed from an all-zero histogram."""
    total_w = sum(incoming_histogram["counts"])
    if total_w <= 0:
        return None
    candidate = _p_miss_from_incoming(incoming_histogram, buffer_seconds)
    if _wilson_half_width(candidate * total_w, total_w) <= P_MISS_CI_HALF_WIDTH_MAX:
        return candidate
    return None


def citable_typical_wait_seconds(outgoing_histogram: dict) -> float | None:
    """The single real definition of "is a typical-wait figure citable
    from this outgoing bucket" -- same sharing rationale as
    citable_p_miss above. Returns the real typical wait (weighted mean of
    the headway histogram) if its mean-CI is narrow enough relative to
    its own size (WAIT_MEAN_CI_FRACTION_MAX), else `None`."""
    total_w = sum(outgoing_histogram["counts"])
    if total_w <= 0:
        return None
    candidate = _typical_wait_seconds(outgoing_histogram)
    if candidate <= 0:
        return None
    half_width = _mean_ci_half_width(outgoing_histogram, candidate, total_w)
    if half_width <= WAIT_MEAN_CI_FRACTION_MAX * candidate:
        return candidate
    return None


def _tram_p_miss(is_airtrain: bool, buffer_seconds: float) -> float | None:
    """A tram's p_miss is never read from reliability_buckets (neither
    operator has, or ever will have, GTFS-RT collection -- see
    app/tram_schedule.py's docstring). AirTrain JFK is unmanned and fully
    automated (user, 2026-11-24) -- assumed to always depart exactly on
    schedule, so you miss the planned connection only if the buffer OTP
    planned was already negative (shouldn't happen -- OTP only plans
    feasible connections -- but answered honestly if it ever does). This
    is a declared ASSUMPTION, not a measurement, which is exactly why it
    gets its own "scheduled" quality rather than "ok" (see
    _compute_transfer_risk and models/risk.py's TransferRisk docstring).

    The Roosevelt Island Tramway has an onboard operator and no such
    guarantee, and there's no real-time data for it either -- stays None
    (insufficient), the same honest default as any other agency with no
    evidence at all."""
    if not is_airtrain:
        return None
    return 0.0 if buffer_seconds >= 0 else 1.0


def _incoming_stat_type(agency_i: str) -> str:
    """Which stat_type the incoming leg's bucket is fetched from -- this is
    the fix for a real cross-task gap (final whole-branch review, Critical
    finding): Task 3 (subway ingestion) hardcodes
    `predicted_arrival_ts_at_T_minus_5 = None` for every subway event
    (correct -- subwaydata.nyc has no such field, and there's no live
    subway GTFS-RT collector), which means the aggregator (Task 5) never
    creates a `prediction_error` bucket for `agency='subway'`, ever. Task 6
    originally hardcoded `"prediction_error"` for the incoming leg
    regardless of agency -- individually reasonable, but the two decisions
    don't compose: every subway-incoming transfer was permanently stuck at
    `quality="insufficient"`, including this product's own beachhead
    Roosevelt Island F->Q transfer.

    Subway *does* have real, populated data for a different stat --
    `delay_seconds` (observed vs. static schedule), folded into `delay`
    buckets -- so subway's incoming leg reads `"delay"` instead. Bus is
    unaffected: Task 4 deliberately leaves `delay_seconds` NULL for every
    bus event (no static-schedule matching was in scope), so bus has no
    `delay` buckets at all -- `"prediction_error"` remains bus's only real
    incoming-spread source and stays the primary (and only) choice for it.
    Both stats share the identical histogram shape (30s bins, -10min to
    +40min, task-5-brief.md), so no change to the Monte Carlo sampling
    itself is needed -- only which bucket gets fetched."""
    return "delay" if agency_i == "subway" else "prediction_error"


def _is_late_night_bus(agency: str, hour: int) -> bool:
    return agency == "bus" and hour in LATE_NIGHT_SUPPRESSED_HOURS


def _compute_transfer_risk(
    conn: sqlite3.Connection,
    agency_i: str,
    route_id_i: str,
    stop_id_i: str,
    agency_j: str,
    route_id_j: str,
    stop_id_j: str,
    day_type: str,
    hour_bucket: int,
    buffer_seconds: float,
    is_airtrain_incoming: bool,
) -> tuple[float | None, float, int, str, float | None]:
    # Precompute lookup slot (deferred -- see docs/superpowers/plans/2026-08-27-phase-2-risk-engine-plan.md
    # Task 6 and README.md's "Known deferrals"). Not built yet: no 30+ days of real
    # data exist to run it against. When built, check a small (route_pair, day_type)
    # -> precomputed TransferRisk lookup here, before falling through to the live
    # path below.

    # 2026-10-12 (user): bus buckets are keyed by real scheduled-headway
    # period, not literal hour-of-day, AND weekend is folded into weekday
    # wherever a route's real schedule doesn't distinguish them (see
    # app/bus_schedule_periods.py and aggregate_reliability_buckets.py's
    # _effective_day_type_and_hour, which wrote them this way) -- a
    # bus-side lookup must map through the SAME function per route (each
    # route's equivalence pattern is its own) or it will miss real
    # buckets. Subway is unaffected, same literal day_type/hour_bucket as
    # always.
    day_type_i, hour_bucket_i = (
        bus_schedule_periods.effective_day_type_and_hour(route_id_i, day_type, hour_bucket)
        if agency_i == "bus" else (day_type, hour_bucket)
    )
    day_type_j, hour_bucket_j = (
        bus_schedule_periods.effective_day_type_and_hour(route_id_j, day_type, hour_bucket)
        if agency_j == "bus" else (day_type, hour_bucket)
    )

    # 2026-10-12 (user): never cite a bus leg this late at night -- see
    # MIN_N_OBSERVATIONS's neighboring comment. Checked against the real
    # literal hour (not the period-mapped one), since this is about real
    # clock time, not which schedule-period cluster the hour falls into.
    # Collection itself is untouched; only fetching/citing is skipped.
    incoming = (
        None if _is_late_night_bus(agency_i, hour_bucket)
        else _fetch_bucket(conn, agency_i, route_id_i, stop_id_i, day_type_i, hour_bucket_i, _incoming_stat_type(agency_i))
    )
    outgoing = (
        None if _is_late_night_bus(agency_j, hour_bucket)
        else _fetch_bucket(conn, agency_j, route_id_j, stop_id_j, day_type_j, hour_bucket_j, "headway")
    )

    # 2026-10-12 redesign: the miss percentage (quality/p_miss/n/window_days)
    # and the wait-time/reroute-offer signal are independently gated, each
    # on its own single bucket -- a citable percentage no longer requires
    # the outgoing bucket too, and vice versa (see _p_miss_from_incoming's
    # docstring for why).
    incoming_n = incoming["n_observations"] if incoming else 0.0
    n = incoming_n
    window_days = _window_days(incoming["window_start"]) if incoming else 0

    # Both citations go through the one shared definition of "citable"
    # (citable_p_miss/citable_typical_wait_seconds, above) -- the same
    # functions scripts/hourly_bus_sync.py's progress tracker calls, so
    # there's exactly one place this product's Wilson/mean-CI standard
    # lives, not a second copy here that could drift from it.
    #
    # 2026-11-24 (user): a tram incoming/outgoing leg never has a bucket
    # (incoming/outgoing above are already None for it -- _fetch_bucket
    # only knows subway/bus), so it's handled as its own branch rather
    # than folded into the citable_*/bucket path above: p_miss comes from
    # a declared schedule ASSUMPTION (_tram_p_miss, AirTrain JFK only --
    # see its docstring), never the "ok" quality a real measurement would
    # get; typical_wait_seconds comes from the real published timetable
    # (app/tram_schedule.py), not a histogram.
    if agency_i == "tram":
        p_miss = _tram_p_miss(is_airtrain_incoming, buffer_seconds)
        quality = "scheduled" if p_miss is not None else "insufficient"
    else:
        p_miss = citable_p_miss(json.loads(incoming["histogram"]), buffer_seconds) if incoming is not None else None
        quality = "ok" if p_miss is not None else "insufficient"

    if agency_j == "tram":
        typical_wait_seconds = tram_schedule.typical_wait_seconds(stop_id_j, day_type_j, hour_bucket_j)
    else:
        typical_wait_seconds = (
            citable_typical_wait_seconds(json.loads(outgoing["histogram"])) if outgoing is not None else None
        )

    return p_miss, n, window_days, quality, typical_wait_seconds


def _transfer_risk_for_pair(conn: sqlite3.Connection, leg_i: Leg, leg_j: Leg, route_index: RouteIndex) -> TransferRisk:
    transfer_stop_name = leg_j.from_stop_name

    agency_i = _MODE_TO_AGENCY.get(leg_i.mode)
    agency_j = _MODE_TO_AGENCY.get(leg_j.mode)
    # A tram leg's route_short_name is always empty (see _AIRTRAIN_FEED_ID's
    # docstring) -- narrating it as "" read, in live testing, like a
    # malformed/placeholder row rather than a real transfer participant,
    # and the model silently dropped that whole entry's narration as a
    # result. _tram_label gives it a real, human-readable stand-in
    # instead (never affects routing/risk math, narration-only, same as
    # from_route/to_route always were).
    from_route = leg_i.route_short_name or (_tram_label(leg_i.to_stop_id) if agency_i == "tram" else "")
    to_route = leg_j.route_short_name or (_tram_label(leg_j.from_stop_id) if agency_j == "tram" else "")
    route_id_i = route_index.resolve(leg_i.route_short_name)
    route_id_j = route_index.resolve(leg_j.route_short_name)
    stop_id_i = _strip_feed_prefix(leg_i.to_stop_id) if leg_i.to_stop_id else None
    stop_id_j = _strip_feed_prefix(leg_j.from_stop_id) if leg_j.from_stop_id else None

    # 2026-12-07 (user: "missing rates should be displayed when
    # available" -- in context, after routing was opened up to modes
    # this product never collects reliability data for, e.g. LIRR/MNR,
    # added for routing only, same scope precedent as ferry/AirTrain/the
    # Roosevelt Island Tram): a mode on ONE side of a transfer having no
    # lookup key at all (an unmapped agency, no stop_id, or -- for a
    # non-tram agency -- no resolvable route_id) must not blank out the
    # OTHER side's real, available number. Each side is checked
    # independently; an unusable side is passed through as agency=None,
    # which _fetch_bucket already treats as a clean "no match" rather
    # than erroring -- route_id is never resolvable for a tram leg
    # either (both real tram feeds give every route an empty
    # route_short_name, which RouteIndex always treats as ambiguous --
    # see _AIRTRAIN_FEED_ID's docstring), which is why "tram" is exempt
    # from the route_id check the same way it already was.
    incoming_unusable = agency_i is None or stop_id_i is None or (agency_i != "tram" and route_id_i is None)
    outgoing_unusable = agency_j is None or stop_id_j is None or (agency_j != "tram" and route_id_j is None)
    if incoming_unusable and outgoing_unusable:
        return TransferRisk(
            from_route=from_route,
            to_route=to_route,
            transfer_stop_name=transfer_stop_name,
            p_miss=None,
            n=0,
            window_days=0,
            quality="insufficient",
        )

    day_type, hour_bucket = _local_day_type_and_hour(leg_j.start_time_ms)
    buffer_seconds = (leg_j.start_time_ms - leg_i.end_time_ms) / 1000
    is_airtrain_incoming = agency_i == "tram" and _feed_id(leg_i.to_stop_id) == _AIRTRAIN_FEED_ID

    p_miss, n, window_days, quality, typical_wait_seconds = _compute_transfer_risk(
        conn,
        None if incoming_unusable else agency_i, route_id_i, stop_id_i,
        None if outgoing_unusable else agency_j, route_id_j, stop_id_j,
        day_type, hour_bucket, buffer_seconds, is_airtrain_incoming,
    )
    return TransferRisk(
        from_route=from_route,
        to_route=to_route,
        transfer_stop_name=transfer_stop_name,
        p_miss=p_miss,
        n=n,
        window_days=window_days,
        typical_wait_seconds=typical_wait_seconds,
        quality=quality,
    )


def get_risk(
    itinerary: Itinerary,
    conn: sqlite3.Connection | None = None,
    route_index: RouteIndex | None = None,
) -> list[TransferRisk]:
    """Pure function, no LLM calls. Returns one `TransferRisk` per transfer
    point in `itinerary`, in itinerary order -- `[]` for a single-leg or
    all-walk itinerary. `conn` defaults to `db.get_connection()` (closed
    here if we opened it); `route_index` defaults to a cached index built
    from the real static GTFS zips. Both are overridable so tests can
    inject a `tmp_path` DB and a small synthetic `RouteIndex` instead of
    the real ~150MB GTFS files (matches Tasks 1/3/4/5's testing
    convention). No should_offer_reroute field (2026-10-15, user: delete
    that feature entirely) -- the agent always asks whether the rider
    wants a faster route whenever either p_miss or typical_wait_seconds
    is citable, with no separate gating computation here; see
    ConversationAgent.SYSTEM_PROMPT for the actual ask-every-time
    instruction."""
    owns_conn = conn is None
    if owns_conn:
        conn = get_connection()
    if route_index is None:
        route_index = _default_route_index()
    try:
        transit_legs = [leg for leg in itinerary.legs if leg.mode != "WALK"]
        return [
            _transfer_risk_for_pair(conn, leg_i, leg_j, route_index)
            for leg_i, leg_j in zip(transit_legs, transit_legs[1:])
        ]
    finally:
        if owns_conn:
            conn.close()
