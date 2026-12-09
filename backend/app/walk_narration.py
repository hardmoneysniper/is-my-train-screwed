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


def _phrase_for_step(step: WalkStep) -> str:
    if step.relative_direction == "DEPART":
        direction = (step.absolute_direction or "").lower() or "the route"
        phrase = f"head {direction}"
    else:
        phrase = _DIRECTION_PHRASES.get(step.relative_direction or "", "continue")
    if step.street_name:
        return f"{phrase} on {step.street_name}"
    return phrase


def condense_walk_steps(steps: list[WalkStep]) -> str:
    """Condense a WALK leg's raw steps into one natural-language
    sentence using the real street names/directions it contains --
    never invents a street name the steps didn't give it (a generic
    value like "sidewalk" stays generic, e.g. "head east on the
    sidewalk")."""
    if not steps:
        return ""
    merged: list[str] = []
    prev_direction = None
    for step in steps:
        if step.relative_direction == prev_direction and merged:
            continue  # consecutive same-direction steps collapse into the first phrase
        merged.append(_phrase_for_step(step))
        prev_direction = step.relative_direction
    sentence = ", then ".join(merged)
    return sentence[0].upper() + sentence[1:] + "."
