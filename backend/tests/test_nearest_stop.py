import csv
import pathlib
import zipfile
import pytest
from app.routing.nearest_stop import StopIndex

@pytest.fixture
def sample_stops_txt(tmp_path):
    path = tmp_path / "stops.txt"
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["stop_id", "stop_name", "stop_lat", "stop_lon"])
        # Roosevelt Island station, actual coords
        writer.writerow(["R01", "Roosevelt Island", "40.7597", "-73.9532"])
        # Grand Central, actual coords — far from Roosevelt Island
        writer.writerow(["631", "Grand Central-42 St", "40.7527", "-73.9772"])
    return path

def test_nearest_returns_closest_stop_first(sample_stops_txt):
    index = StopIndex.from_gtfs(sample_stops_txt)
    result = index.nearest(lat=40.7599, lon=-73.9530, k=1)
    assert result[0]["stop_id"] == "R01"

def test_nearest_k_returns_requested_count(sample_stops_txt):
    index = StopIndex.from_gtfs(sample_stops_txt)
    result = index.nearest(lat=40.7599, lon=-73.9530, k=2)
    assert len(result) == 2
    assert result[0]["distance_m"] < result[1]["distance_m"]


def _make_index(*names):
    return StopIndex([
        {"stop_id": f"S{i}", "stop_name": name, "lat": 40.75, "lon": -73.95}
        for i, name in enumerate(names)
    ])


def test_find_by_name_case_insensitive():
    index = _make_index("Roosevelt Island", "Grand Central-42 St")
    result = index.find_by_name("roosevelt island")
    assert [s["stop_name"] for s in result] == ["Roosevelt Island"]


def test_find_by_name_substring_not_just_prefix():
    index = _make_index("Grand Central-42 St", "86 St", "125 St")
    result = index.find_by_name("St")
    assert {s["stop_name"] for s in result} == {"Grand Central-42 St", "86 St", "125 St"}


def test_find_by_name_sorted_alphabetically():
    index = _make_index("Roosevelt Island", "86 St", "Grand Central-42 St")
    result = index.find_by_name("t")
    names = [s["stop_name"] for s in result]
    assert names == sorted(names)


def test_find_by_name_respects_limit():
    index = _make_index("1 St", "2 St", "3 St", "4 St")
    result = index.find_by_name("St", limit=2)
    assert len(result) == 2


def test_find_by_name_zero_matches_returns_empty_list():
    index = _make_index("Roosevelt Island", "Grand Central-42 St")
    result = index.find_by_name("Nonexistent Place")
    assert result == []


def test_find_by_name_ignores_punctuation_differences():
    # Real gap (2026-10-12): a plain substring check rejects this purely
    # because "/" breaks character-for-character contiguity, even though
    # the rider typed the same three real words as the GTFS name.
    index = _make_index("Lexington Av/63 St", "Roosevelt Island")
    result = index.find_by_name("Lexington Av 63")
    assert [s["stop_name"] for s in result] == ["Lexington Av/63 St"]


def test_find_by_name_still_requires_the_words_to_actually_appear():
    index = _make_index("Lexington Av/63 St", "Roosevelt Island")
    result = index.find_by_name("Lexington Av 64")
    assert result == []


def test_find_by_name_does_not_match_mid_word():
    # Real bug found live (2026-12-07): "lga" (a common LaGuardia
    # shorthand) matched "EINSTEIN LOOP/ELGAR PL" purely because "lga" is
    # a character substring of "elgar" -- nowhere near LaGuardia. The
    # match must start at a real word boundary.
    index = _make_index("EINSTEIN LOOP/ELGAR PL", "LGA/MARINE AIR TERMINAL")
    result = index.find_by_name("lga")
    assert [s["stop_name"] for s in result] == ["LGA/MARINE AIR TERMINAL"]


def _write_stops_zip(zip_path, rows):
    csv_lines = ["stop_id,stop_name,stop_lat,stop_lon"]
    for stop_id, stop_name, lat, lon in rows:
        csv_lines.append(f"{stop_id},{stop_name},{lat},{lon}")
    with zipfile.ZipFile(zip_path, "w") as z:
        z.writestr("stops.txt", "\n".join(csv_lines))


def test_from_gtfs_zips_merges_stops_from_all_zips(tmp_path):
    zip1 = tmp_path / "subway.zip"
    zip2 = tmp_path / "bus_queens.zip"
    zip3 = tmp_path / "bus_bronx.zip"
    _write_stops_zip(zip1, [("R01", "Roosevelt Island", "40.7597", "-73.9532")])
    _write_stops_zip(zip2, [("Q001", "Main St / Kissena Blvd", "40.7590", "-73.8300")])
    _write_stops_zip(zip3, [("BX001", "Fordham Rd", "40.8610", "-73.8990")])

    index = StopIndex.from_gtfs_zips([zip1, zip2, zip3])

    names = {s["stop_name"] for s in index.find_by_name("")}
    assert names == {"Roosevelt Island", "Main St / Kissena Blvd", "Fordham Rd"}


def test_from_gtfs_zips_dedupes_an_identical_stop_repeated_across_overlapping_zips(tmp_path):
    # Real, live-reported regression (2026-12-14): the MTA's bus GTFS
    # repeats a border stop (e.g. LaGuardia Airport/Terminal B, served by
    # both Manhattan- and Queens-routed buses) verbatim -- same stop_id,
    # name, and coordinates -- in more than one borough zip. Without
    # dedup, find_by_name returned the same real stop twice, which
    # conversation_agent.py's confirmation gate treated as a permanent
    # two-way ambiguity (see test_conversation_agent.py's
    # test_plan_route_allowed_once_a_cross_feed_duplicate_stop_is_confirmed),
    # forcing it to re-ask for confirmation forever instead of ever
    # calling plan_route.
    zip_manhattan = tmp_path / "bus_manhattan.zip"
    zip_queens = tmp_path / "bus_queens.zip"
    _write_stops_zip(zip_manhattan, [("904417", "LAGUARDIA AIRPORT/TERMINAL B", "40.773042", "-73.872651")])
    _write_stops_zip(zip_queens, [("904417", "LAGUARDIA AIRPORT/TERMINAL B", "40.773042", "-73.872651")])

    index = StopIndex.from_gtfs_zips([zip_manhattan, zip_queens])

    assert len(index.find_by_name("LaGuardia Airport Terminal B")) == 1


def test_from_gtfs_zips_keeps_an_accidental_stop_id_collision_between_different_stops(tmp_path):
    # A dedup key must require the full (stop_id, stop_name, lat, lon)
    # tuple to match -- two unrelated stops that happen to share a raw
    # stop_id across different feeds (no cross-feed uniqueness guarantee
    # in GTFS) must NOT be merged just because the id collides.
    zip1 = tmp_path / "subway.zip"
    zip2 = tmp_path / "bus_queens.zip"
    _write_stops_zip(zip1, [("127", "Times Sq-42 St", "40.7556", "-73.9870")])
    _write_stops_zip(zip2, [("127", "Main St / Kissena Blvd", "40.7590", "-73.8300")])

    index = StopIndex.from_gtfs_zips([zip1, zip2])

    names = {s["stop_name"] for s in index.find_by_name("")}
    assert names == {"Times Sq-42 St", "Main St / Kissena Blvd"}


def test_ferry_zip_is_in_the_loaded_gtfs_list():
    from app.gtfs_paths import ALL_ZIP_NAMES
    assert "ferry.zip" in ALL_ZIP_NAMES
