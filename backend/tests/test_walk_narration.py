from app.models.transit import WalkStep
from app.walk_narration import condense_walk_steps


def test_condense_walk_steps_merges_consecutive_same_direction():
    steps = [
        WalkStep(street_name="Main St", distance_meters=50, relative_direction="LEFT"),
        WalkStep(street_name="Main St", distance_meters=30, relative_direction="LEFT"),
    ]
    assert condense_walk_steps(steps) == "Turn left on Main St."


def test_condense_walk_steps_covers_every_real_enum_value_with_verified_backing():
    # Excludes the 4 OTP-semantic indoor directions (ENTER_STATION/
    # EXIT_STATION/ELEVATOR/FOLLOW_SIGNS) -- see the dedicated
    # unreliable-indoor-step tests below for those.
    for enum_value, phrase in {
        "CIRCLE_CLOCKWISE": "circle around",
        "CIRCLE_COUNTERCLOCKWISE": "circle around",
        "CONTINUE": "continue straight",
        "HARD_LEFT": "turn sharply left",
        "HARD_RIGHT": "turn sharply right",
        "LEFT": "turn left",
        "RIGHT": "turn right",
        "SLIGHTLY_LEFT": "bear left",
        "SLIGHTLY_RIGHT": "bear right",
        "UTURN_LEFT": "make a U-turn",
        "UTURN_RIGHT": "make a U-turn",
    }.items():
        step = WalkStep(street_name=None, distance_meters=10, relative_direction=enum_value)
        assert phrase.lower() in condense_walk_steps([step]).lower()


def test_condense_walk_steps_returns_none_for_otp_semantic_indoor_directions():
    # Real, live-reported regression (2026-12-09): ENTER_STATION/
    # EXIT_STATION/ELEVATOR/FOLLOW_SIGNS are OTP's own signal that a step
    # is indoor/station pedestrian movement -- none of this project's
    # GTFS feeds carry pathways.txt/levels.txt (the real, agency-
    # published indoor-map extension; checked directly against every
    # zip in backend/data/gtfs/), so this only ever comes from OSM's
    # crowd-sourced indoor tagging, whose own documentation flags
    # connector geometry as a weak point. None signals "not reliable
    # enough to narrate turn-by-turn" -- the caller falls back to a
    # generic "follow the signs" instruction instead.
    for enum_value in ["ENTER_STATION", "EXIT_STATION", "ELEVATOR", "FOLLOW_SIGNS"]:
        step = WalkStep(street_name=None, distance_meters=10, relative_direction=enum_value)
        assert condense_walk_steps([step]) is None


def test_condense_walk_steps_returns_none_for_indoor_infrastructure_street_names():
    # Same signal as above, but keyed off the street_name itself rather
    # than relative_direction -- OSM's generic indoor-infrastructure
    # labels ("Platform F", "corridor", "concourse") aren't a real,
    # rider-usable street name even when the step's own direction is a
    # plain LEFT/RIGHT/DEPART.
    for street_name in ["Platform F", "corridor", "concourse", "mezzanine", "escalator", "walkway", "passage"]:
        step = WalkStep(street_name=street_name, distance_meters=10, relative_direction="LEFT")
        assert condense_walk_steps([step]) is None


def test_condense_walk_steps_keeps_ordinary_outdoor_generic_terms():
    # "sidewalk"/"path"/"steps" are common, legitimate OUTDOOR OSM way
    # labels too (an unnamed sidewalk, a real staircase down to a
    # station entrance from street level) -- not every generic label is
    # indoor-infrastructure-unreliable, only the ones on the dedicated
    # blocklist (see this module's docstring for where the line is drawn).
    for street_name in ["sidewalk", "path", "steps"]:
        step = WalkStep(street_name=street_name, distance_meters=10, relative_direction="LEFT")
        result = condense_walk_steps([step])
        assert result is not None
        assert street_name in result


def test_condense_walk_steps_one_unreliable_step_suppresses_the_whole_leg():
    # Real, live-reported example (2026-12-09): "Head east on Platform
    # F, then turn left on steps, then turn right on Sutphin Boulevard,
    # then turn left on corridor" -- a real named street (Sutphin
    # Boulevard) mixed in with indoor-infrastructure labels doesn't make
    # the connectors joining them any more trustworthy (the documented
    # weak point is the connector geometry, not just the suspicious
    # label) -- the whole leg is suppressed, not just the bad steps.
    steps = [
        WalkStep(street_name="Platform F", distance_meters=20, relative_direction="DEPART", absolute_direction="EAST"),
        WalkStep(street_name="steps", distance_meters=5, relative_direction="LEFT"),
        WalkStep(street_name="Sutphin Boulevard", distance_meters=80, relative_direction="RIGHT"),
        WalkStep(street_name="corridor", distance_meters=15, relative_direction="LEFT"),
    ]
    assert condense_walk_steps(steps) is None


def test_condense_walk_steps_handles_depart_with_absolute_direction():
    step = WalkStep(street_name="Fresh Pond Road", distance_meters=12.8, relative_direction="DEPART", absolute_direction="EAST")
    assert condense_walk_steps([step]) == "Head east on Fresh Pond Road."


def test_condense_walk_steps_never_invents_a_street_name():
    # A genuinely generic value ("sidewalk") stays generic -- never
    # upgraded to a real-looking but invented street name.
    step = WalkStep(street_name="sidewalk", distance_meters=10, relative_direction="DEPART", absolute_direction="NORTH")
    text = condense_walk_steps([step])
    assert "sidewalk" in text
    assert text == "Head north on sidewalk."


def test_condense_walk_steps_handles_null_street_name():
    step = WalkStep(street_name=None, distance_meters=10, relative_direction="LEFT")
    assert condense_walk_steps([step]) == "Turn left."


def test_condense_walk_steps_empty_list_returns_empty_string():
    assert condense_walk_steps([]) == ""


def test_condense_walk_steps_real_multi_step_route_reads_naturally():
    # Real steps captured live (2026-12-08, Fresh Pond Rd -> LaGuardia).
    steps = [
        WalkStep(street_name="sidewalk", distance_meters=12.8, relative_direction="DEPART", absolute_direction="EAST"),
        WalkStep(street_name="Fresh Pond Road", distance_meters=78.8, relative_direction="LEFT", absolute_direction="NORTH"),
    ]
    assert condense_walk_steps(steps) == "Head east on sidewalk, then turn left on Fresh Pond Road."
