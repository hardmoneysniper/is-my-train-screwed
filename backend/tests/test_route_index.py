import zipfile

from app.route_index import RouteIndex


def _write_routes_zip(path, header: str, rows: list[str]):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("routes.txt", "\n".join([header] + rows))


def test_from_gtfs_handles_a_feed_with_no_route_short_name_column(tmp_path):
    # Real crash, found live (2026-12-08): LIRR's real routes.txt has no
    # route_short_name column at all (only route_long_name) -- plain
    # row["route_short_name"] raised KeyError the moment LIRR was added
    # to the combined RouteIndex, crashing every /chat request. A missing
    # column must be treated the same as an existing-but-empty one.
    lirr_zip = tmp_path / "lirr.zip"
    _write_routes_zip(
        lirr_zip,
        "route_id,route_long_name,route_type",
        ["1,Babylon Branch,2", "2,Hempstead Branch,2"],
    )

    index = RouteIndex.from_gtfs([lirr_zip])

    # Never crashes, and an empty short_name is ambiguous across the two
    # real routes (both resolve to "") -- resolve() correctly refuses to
    # guess between them, same as the tram feeds' empty short_name case.
    assert index.resolve("") is None
    assert index.resolve("1") is None


def test_from_gtfs_still_resolves_a_feed_with_a_real_short_name_column(tmp_path):
    subway_zip = tmp_path / "subway.zip"
    _write_routes_zip(
        subway_zip,
        "route_id,route_short_name,route_type",
        ["F,F,1", "Q,Q,1"],
    )

    index = RouteIndex.from_gtfs([subway_zip])

    assert index.resolve("F") == "F"
    assert index.resolve("Q") == "Q"
