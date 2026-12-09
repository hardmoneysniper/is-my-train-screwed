"""backend/app/walk_narration.py

condense_walk_steps(steps) -- deterministic, template-only condenser
over OTP's real WalkStep enum values (relative_direction, street_name,
absolute_direction). Originally built only for the Re-plan Agent's
notification text (template-first by design, spec Sec9.1's cost
envelope); extracted here 2026-12-09 after a real, live-reported
regression: the live chat path was asking the model to do this exact
condensing itself from raw `steps` data on every turn, and as
SYSTEM_PROMPT grew across this session's many fixes, that narration
degraded to generic "walk X min to Y" phrasing instead of real turn-
by-turn directions -- a classic instruction-dilution failure, not a
data bug (OTP's own steps data was confirmed intact). The fix is the
same principle as every other "LLM agents never compute X" rule in
this codebase: condensing raw steps into a sentence is itself a
computation, not narration of a result, so it's done once, here,
deterministically, and the model's only job is to relay the real
string it's given -- never recompute it.

Lives in its own module (not inside either agent file) specifically to
avoid a circular import: replan_agent.py already imports from
conversation_agent.py (CITATION_FOOTER_TEMPLATE), so conversation_agent
importing this function back out of replan_agent would have been
circular.

2026-12-09 (user, live-reported): a real in-station transfer step
narrated as "Head northeast on path, then make a U-turn on path, then
bear right on Elevator, then take the elevator on 2, then bear left on
path" -- not an LLM hallucination (this whole module exists so the
model can't invent this text; it's a verbatim relay of real
OTP WalkStep data), but not backed by a verified dataset either.
Checked directly: none of this project's GTFS feeds (subway, bus, LIRR,
MNR, ferry, AirTrain, tram) include pathways.txt/levels.txt, the GTFS
extension that would give OTP a real, agency-published indoor station
map -- confirmed by inspecting every zip in backend/data/gtfs/. (MTA
did publish a draft GTFS-Pathways feed for 106 stations/complexes, but
it's a separate, standalone dataset this project's OTP graph was never
built against -- a real future improvement, not something to silently
assume is already wired in.) Lacking that, OTP's indoor routing (an
elevator/corridor/platform appearing as a WalkStep at all) comes from
OpenStreetMap's crowd-sourced indoor tagging (`highway=elevator`,
`indoor=corridor`), whose own community documentation flags stair/
elevator connector geometry as a known weak point -- real pedestrian
infrastructure, genuinely routed through, but not a verified map a
rider should be told to trust turn-by-turn. `_has_unreliable_indoor_step`
below is the line this draws: an OTP-semantic indoor direction
(ENTER_STATION/EXIT_STATION/ELEVATOR/FOLLOW_SIGNS) or a street_name
that's itself one of OSM's generic indoor-infrastructure labels, on ANY
step in the leg, downgrades the WHOLE leg to a generic "follow the
signs" instruction -- not because any single label is necessarily
wrong, but because the connectors joining it to the rest of the path
are the documented weak point, not just the one suspicious-looking
step. A plain, ordinary outdoor generic term ("sidewalk", "path",
"steps" as a real street-level staircase) stays exactly as before --
this is specifically about indoor/station infrastructure, not every
unnamed way.
"""
from app.models.transit import WalkStep

_DIRECTION_PHRASES = {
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
}


# OTP's own semantic signal that a step is indoor/station pedestrian
# movement, independent of whatever street_name happens to be attached.
_INDOOR_DIRECTIONS = frozenset({"ENTER_STATION", "EXIT_STATION", "ELEVATOR", "FOLLOW_SIGNS"})

# OSM's generic indoor-infrastructure labels (not a real, rider-usable
# street name) -- deliberately NOT including ordinary outdoor generics
# like "sidewalk"/"path"/"steps" (a real staircase down to a station
# entrance from street level is legitimate, verifiable, and common
# outdoors too; see this module's docstring for why the line is drawn
# here and not at "any generic label").
_INDOOR_INFRASTRUCTURE_TERMS = frozenset({
    "platform", "corridor", "concourse", "mezzanine", "elevator", "escalator", "walkway", "passage",
})


def _is_indoor_infrastructure_label(street_name: str | None) -> bool:
    if not street_name:
        return False
    lowered = street_name.lower()
    return any(lowered == term or lowered.startswith(f"{term} ") for term in _INDOOR_INFRASTRUCTURE_TERMS)


def _has_unreliable_indoor_step(steps: list[WalkStep]) -> bool:
    return any(
        step.relative_direction in _INDOOR_DIRECTIONS or _is_indoor_infrastructure_label(step.street_name)
        for step in steps
    )


def _phrase_for_step(step: WalkStep) -> str:
    if step.relative_direction == "DEPART":
        direction = (step.absolute_direction or "").lower() or "the route"
        phrase = f"head {direction}"
    else:
        phrase = _DIRECTION_PHRASES.get(step.relative_direction or "", "continue")
    if step.street_name:
        return f"{phrase} on {step.street_name}"
    return phrase


def condense_walk_steps(steps: list[WalkStep]) -> str | None:
    """Condense a WALK leg's raw steps into one natural-language
    sentence using the real street names/directions it contains --
    never invents a street name the steps didn't give it (a generic
    value like "sidewalk" stays generic, e.g. "head east on the
    sidewalk").

    Returns "" for an empty step list (nothing to say), or None when
    the leg involves indoor/station pedestrian infrastructure with no
    verified dataset behind it (see this module's docstring) -- the
    caller is responsible for a generic "follow the signs" fallback in
    that case, since only the caller knows how to name the leg's real
    destination/next-leg in its own narration style."""
    if not steps:
        return ""
    if _has_unreliable_indoor_step(steps):
        return None
    merged: list[str] = []
    prev_direction = None
    for step in steps:
        if step.relative_direction == prev_direction and merged:
            continue  # consecutive same-direction steps collapse into the first phrase
        merged.append(_phrase_for_step(step))
        prev_direction = step.relative_direction
    sentence = ", then ".join(merged)
    return sentence[0].upper() + sentence[1:] + "."
