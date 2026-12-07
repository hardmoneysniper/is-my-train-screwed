import pathlib
import shutil

ROOT = pathlib.Path(__file__).parent.parent
OTP_CONFIG_DIR = ROOT / "otp_config"
OTP_DATA_DIR = ROOT / "data" / "otp"
GTFS_DIR = ROOT / "data" / "gtfs"

# Bus GTFS was filtered down to just the collected corridors from Task 10
# through 2026-12-07 -- that first deployment attempt found the full
# 6-borough bus GTFS made OTP's graph too large for Railway's then-1GB/
# service RAM cap. The plan was since upgraded (8GB/service) specifically
# over that same OOM, but this filtering was never reverted for OTP's own
# routing graph -- only the Bronx/Staten Island boroughs are still
# excluded (trim_osm_extract's own street-layer scope, a separate,
# deliberate decision, not this one).
#
# 2026-12-07 real bug, found live: a rider's actual fastest route needed
# Q58 (serves Fresh Pond Rd/Ridgewood), which doesn't exist ANYWHERE in
# the graph because it isn't one of the collected corridors -- OTP was
# structurally incapable of finding it, forced into a real but far
# worse alternative (a full M-train loop through Brooklyn/Manhattan)
# that was 2-3x Google's real-world travel time for the same trip.
# bus.zip/bus_manhattan.zip/bus_queens.zip/bus_brooklyn.zip are now
# copied through unfiltered, same as subway.zip/ferry.zip always were
# -- the backend's own StopIndex/RouteIndex (app/gtfs_paths.py) already
# used these full files all along; only OTP's routing graph was out of
# sync with them.
GTFS_FILES = {
    "subway.zip": GTFS_DIR / "subway.zip",
    "ferry.zip": GTFS_DIR / "ferry.zip",
    "bus.zip": GTFS_DIR / "bus.zip",
    "bus_manhattan.zip": GTFS_DIR / "bus_manhattan.zip",
    "bus_queens.zip": GTFS_DIR / "bus_queens.zip",
    "bus_brooklyn.zip": GTFS_DIR / "bus_brooklyn.zip",
    "bus_bronx.zip": GTFS_DIR / "bus_bronx.zip",
    "bus_staten_island.zip": GTFS_DIR / "bus_staten_island.zip",
    # LIRR/MNR (2026-12-07, user: "not only bus, public transportation,
    # including the mta lirr and mnr within nyc boundaries") -- real,
    # verified feeds from https://www.mta.info/developers (checked live,
    # not guessed): https://rrgtfsfeeds.s3.amazonaws.com/gtfslirr.zip and
    # .../gtfsmnr.zip. Added unfiltered, same as every other non-subway/
    # bus mode this product has added (ferry, AirTrain, Roosevelt Island
    # Tram) -- routing-only, no reliability collector, matching that
    # established scope precedent.
    "lirr.zip": GTFS_DIR / "lirr.zip",
    "mnr.zip": GTFS_DIR / "mnr.zip",
}


def main():
    OTP_DATA_DIR.mkdir(parents=True, exist_ok=True)

    missing = [name for name, src in GTFS_FILES.items() if not src.exists()]
    if missing:
        raise SystemExit(
            f"Missing static GTFS source file(s): {missing}. "
            f"Run `python scripts/load_static_gtfs.py` first."
        )
    for name, src in GTFS_FILES.items():
        shutil.copyfile(src, OTP_DATA_DIR / name)

    # 2026-12-07 (user: "the entire bus network of nyc should be
    # included"): build-config.json now points OTP straight at the full
    # extract, not the Bronx/Staten-Island-trimmed one -- trim_osm_extract
    # stays in the codebase (still real, tested code) but is no longer
    # part of this pipeline.
    osm_src = OTP_DATA_DIR / "NewYork.osm.pbf"
    if not osm_src.exists():
        raise SystemExit(
            f"Missing {osm_src} -- download it from "
            "https://download.bbbike.org/osm/bbbike/NewYork/NewYork.osm.pbf "
            "(~150MB) before running this script."
        )

    shutil.copyfile(OTP_CONFIG_DIR / "build-config.json", OTP_DATA_DIR / "build-config.json")
    # router-config.json's ${MTA_BUSTIME_API_KEY} is OTP's own env-var
    # interpolation syntax, substituted by OTP itself at startup -- copied
    # verbatim, no rendering needed here. docker-compose.yml passes the
    # real value into the container's environment (auto-loaded from
    # backend/.env by Compose's own interpolation).
    shutil.copyfile(OTP_CONFIG_DIR / "router-config.json", OTP_DATA_DIR / "router-config.json")

    print(f"[prepare_otp_data] OTP data directory ready at {OTP_DATA_DIR}")


if __name__ == "__main__":
    main()
