from app.models.transit import WalkStep
from app.walk_narration import condense_walk_steps


def test_condense_walk_steps_merges_consecutive_same_direction():
    steps = [
        WalkStep(street_name="Main St", distance_meters=50, relative_direction="LEFT"),
        WalkStep(street_name="Main St", distance_meters=30, relative_direction="LEFT"),
    ]
    assert condense_walk_steps(steps) == "Turn left on Main St."


def test_condense_walk_steps_covers_every_real_enum_value():
    for enum_value, phrase in {
        "CIRCLE_CLOCKWISE": "circle around",
        "CIRCLE_COUNTERCLOCKWISE": "circle around",
        "CONTINUE": "continue straight",
        "ELEVATOR": "take the elevator",
        "ENTER_STATION": "enter the station",
        "EXIT_STATION": "exit the station",
        "FOLLOW_SIGNS": "follow the signs",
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
