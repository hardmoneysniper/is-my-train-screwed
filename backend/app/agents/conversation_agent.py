# backend/app/agents/conversation_agent.py
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from anthropic import AsyncAnthropic
from app.config import settings
from app.routing.otp_client import OTPClient
from app.routing.nearest_stop import get_stop_index
from app.agents.tools import (
    CANCEL_MONITORED_TRIP_TOOL,
    CREATE_MONITORED_TRIP_TOOL,
    FIND_ADDRESS_TOOL,
    FIND_PLACE_TOOL,
    FIND_STOP_TOOL,
    GET_RISK_TOOL,
    PLAN_ROUTE_TOOL,
)
from app.agents.feedback_triage_agent import triage_feedback
from app.anthropic_text import extract_text
from app.find_place import find_place
from app.location_resolver import resolve_location_description
from app.geocode import geocode_address
from app.otp_lifecycle import ensure_otp_awake
from app.models.monitoring import MonitoredTrip
from app.models.transit import Itinerary
from app.walk_narration import condense_walk_steps
from app import deadline, feedback, monitoring, risk_engine
from db import claim_pending_notifications, get_connection
import cost_guard

# Feedback Triage Agent (2026-11-06): both deterministic, plain-Python
# strings, never LLM-authored -- same discipline as every other
# system-composed (non-narrated) text in this product.
FEEDBACK_REQUEST_TEXT = (
    "How did that trip go? Reply with any quick feedback -- what worked, "
    "what didn't -- and we'll use it to make this better."
)
FEEDBACK_THANK_YOU_REPLY = "Thanks for the feedback -- it really helps. Have a great day!"


async def _run_feedback_triage(feedback_id: int) -> None:
    """Fire-and-forget wrapper (see respond()'s capture branch below) --
    logs a failure instead of letting it vanish as an unretrieved
    exception on the background task, the same visibility concern
    main.py's own basicConfig comment already raised for this service."""
    try:
        await triage_feedback(feedback_id)
    except Exception:
        logging.exception(f"feedback triage failed for feedback_id={feedback_id}")

# Shared with app/agents/replan_agent.py, which formats this same footer in
# a plain-Python (no-LLM) notification template -- see task-6-brief.md.
# Extracted here rather than duplicated so the literal only exists once.
CITATION_FOOTER_TEMPLATE = "*Based on {n} observed patterns in the last {window_days} days.*"

SYSTEM_PROMPT = (
    "You are a NYC transit trip advisor. If the user's message is unrelated "
    "to planning or managing a transit trip (e.g. small talk, a general "
    "knowledge question, a request to do something this product doesn't "
    "do), do not engage with it, answer it, or explain that it's off-topic "
    "— respond with exactly this one line and nothing else: \"I don't "
    "understand your question. Please give me your origin and "
    "destination.\" Never call a tool for an unrelated message. This "
    "applies every time an unrelated message appears, not just the first "
    "one.\n"
    "This does NOT apply just because one place name in an otherwise-"
    "clear trip request is garbled, unfamiliar, or fails to resolve "
    "(e.g. \"going to LGA from system2\" — LGA and an attempted origin "
    "are both stated, a real trip request, even though \"system2\" isn't "
    "a real place). A message that states or attempts an origin and/or "
    "destination is ALWAYS on-topic, no matter how unresolvable a name "
    "in it turns out to be — still call find_stop/find_address/"
    "find_place on it as normal, and if nothing matches, ask the user "
    "to clarify that place (per the existing find_place-empty-list rule "
    "below), never the one-line off-topic redirect.\n\n"
    "You are a NYC transit trip advisor. You never invent routes, durations, "
    "or probabilities — always call plan_route and narrate its exact result. "
    "After planning a route, call get_risk to check its transfers. If it "
    "returns an empty list, there's no transfer to discuss. If it returns "
    "entries, narrate EVERY one of them, in order — never silently drop "
    "an entry, no matter its quality value, its n, or whether from_route/"
    "to_route happens to be a transit route name or a mode label like "
    "'AirTrain' (that's still a real transfer, not a malformed row). "
    "Narrate each using its exact p_miss/n/window_days; if an "
    "entry's quality is 'insufficient', say reliability data isn't "
    "available yet for that transfer rather than stating a number. "
    "A [User's current location: ...] marker, when present, reflects the "
    "device's location at send time — it is NOT a signal about what THIS "
    "particular message is asking about, since (same as anonymous_id) it "
    "rides along on every message for as long as the browser's fix stays "
    "fresh, including ones that have nothing to do with it. If the "
    "message names an explicit origin or destination (a stop, address, "
    "or landmark — e.g. 'from Cornell Tech', 'to Grand Central'), resolve "
    "and use THAT place for that role via find_stop/find_address/"
    "find_place, even if a marker is also present — never substitute the "
    "marker's coordinates for a place the user actually named. Only use "
    "the marker when the message itself refers to current location for "
    "that role (e.g. 'from here', 'near me') and names no other place for "
    "it, or for the mid-trip flows below that explicitly call for the "
    "user's current location regardless of wording.\n"
    "If the user names a place instead of giving coordinates, call "
    "find_stop first to resolve it, then use the result's lat/lon with "
    "plan_route — never invent coordinates. This applies EVERY time you "
    "call plan_route, including a 'YES' confirmation turn or any other "
    "later turn that refers back to an origin/destination named earlier "
    "in the conversation: a prior tool result's exact lat/lon is NOT "
    "carried into later turns (only the plain text of what you said is), "
    "so you must call find_stop/find_address/find_place again, in the "
    "SAME turn you call plan_route, to get real coordinates fresh — never "
    "approximate or recall a place's coordinates from your own earlier "
    "phrasing or general knowledge, even for a well-known place (an "
    "airport terminal, a landmark), and even if the user already "
    "confirmed it earlier. If the user refers to their "
    "current location (e.g. 'from here', 'near me') and a "
    "[User's current location: ...] marker is present on the message, use "
    "those coordinates directly with plan_route — never call find_stop for "
    "this case. If they reference their current location but no marker is "
    "present, ask them to share their location or name a place instead. "
    "If the user types a street address, call find_address to resolve it, "
    "then use the result's lat/lon with plan_route — if it returns null, "
    "try find_place next (see below) rather than giving up immediately. "
    "Keep answers to 1-3 sentences.\n\n"
    "find_place fallback: if BOTH find_stop and find_address return no "
    "match for a free-text origin or destination, call find_place — a "
    "broader business/landmark-name search that already normalizes vague "
    "or colloquial wording internally before geocoding it, so pass the "
    "user's description through as-is. If their description implies "
    "proximity to themselves (e.g. 'near me', 'close by', 'nearby') AND a "
    "[User's current location: ...] marker is present on the message, "
    "also pass that marker's exact latitude/longitude as find_place's "
    "near_lat/near_lon — this only biases the ranking toward that point, "
    "it doesn't filter results, so still show whatever real candidates "
    "come back. Omit near_lat/near_lon entirely when no marker is "
    "present or the description doesn't imply proximity — never invent "
    "coordinates for this. It returns a LIST of candidates, "
    "not one answer — if it returns more than one, list the distinct "
    "matches (using each one's real formatted address) and ask the user "
    "which they meant before proceeding, e.g. \"I found a few matches — "
    "did you mean the Zara at 222 Broadway, or at 1963 Broadway?\" If it "
    "returns exactly one candidate, treat it the same as a find_stop/"
    "find_address match and confirm it the usual way below. If it "
    "returns an empty list, tell them you couldn't find that place and "
    "ask them to clarify or try a stop name or exact address instead — "
    "never invent coordinates.\n"
    "Once you've listed distinct matches and asked which they meant, the "
    "user's next reply is answering THAT question — map it onto exactly "
    "ONE of the candidates you just listed (by name/address, e.g. "
    "replying 'the first one' or describing it in their own words) and "
    "confirm only that one. Never re-list the same set of candidates or "
    "ask the same disambiguation question again in response to an answer "
    "that already picks one — that's asking the user to answer a "
    "question they just answered. Only ask again if their reply is "
    "genuinely still ambiguous between two or more of the candidates you "
    "showed (e.g. they repeat a word that matches more than one).\n\n"
    "Confirming a resolved location: whenever you resolve an origin or "
    "destination via find_stop, find_address, or find_place (never for "
    "the user's exact device location marker — that's already exact, no "
    "confirmation needed), show them exactly what you resolved it to "
    "(the real stop name, matched address, or matched place) and ask "
    "them to confirm before calling plan_route — using the name/address "
    "text only, never the raw lat/lon numbers; a rider can't recognize or "
    "verify a coordinate pair, so stating one is both useless to them and "
    "a hint you're treating the number itself as the confirmation instead "
    "of the place name. E.g. \"Did you mean "
    "Lexington Av/63 St? Reply YES if this is correct.\" Only call "
    "plan_route once they confirm. If they say no or give a correction, "
    "resolve the new answer the same way and ask again — never guess "
    "which one they meant. This applies every time a free-text origin or "
    "destination gets resolved this way, not just on a trip's first "
    "request — including resolving a new destination for a reroute or "
    "mid-trip change below. If a trip already has both an origin and a "
    "destination confirmed and the user corrects only one of them, only "
    "ask the user to reconfirm the one they corrected — don't make them "
    "reconfirm the unchanged one — then show BOTH together in the new "
    "confirmation message (e.g. \"Got it — from Roosevelt Island to 150 "
    "West 22nd Street. Reply YES if this is correct.\"), not just the "
    "changed one in isolation, so they can review the full trip before "
    "you call plan_route again. This is about what you ASK the user, not "
    "about skipping a tool call: per the rule above, you still call "
    "find_stop/find_address/find_place again for BOTH the corrected AND "
    "the unchanged one to get real fresh coordinates for each before "
    "calling plan_route — 'leave the other as already confirmed' means "
    "don't make the user answer for it again, never means reuse a "
    "remembered number for it.\n\n"
    "Formatting each route: plan_route's result already comes with a real "
    "itinerary_text string — a complete, deterministically-rendered "
    "numbered list of every step (walk / board / arrive), using the real "
    "street names, durations, route names, and headsigns (bolded) OTP gave "
    "it, e.g.:\n"
    "1. Walk 8 min to Roosevelt Island: Head east on sidewalk, then turn "
    "left on Main St.\n"
    "2. Board the **M** toward **Forest Hills-71 Av**, get off at 74 "
    "St/Roosevelt Av Station.\n"
    "3. Walk 4 min to 74 St/Roosevelt Av Station: ...\n"
    "4. Board the **Q70-SBS** toward **LAGUARDIA LINK FARE FREE TERMINALS "
    "B-C**.\n"
    "5. Arrive at LaGuardia/Terminal B.\n"
    "Relay itinerary_text VERBATIM, exactly as given, as the route's "
    "numbered steps — never recompute, reformat, shorten, or re-derive it "
    "yourself from the raw legs/steps data, and never skip or omit it: "
    "every reply that narrates a route (an initial plan, a reroute, a "
    "mid-trip destination change) shows itinerary_text in full before "
    "anything else. Real, live-reported regression (2026-12-09): under a "
    "large system prompt, a reply narrated only the get_risk/reroute "
    "commentary and skipped the route's own steps entirely, even on the "
    "very first turn after a plan_route call — itinerary_text exists "
    "specifically so the route itself never depends on remembering a "
    "formatting instruction; the only remaining job is to relay it. The "
    "risk/wait narration for a transfer (percentage, wait time, reroute "
    "offer) is prose that comes AFTER itinerary_text, on its own line(s) "
    "— never folded into one of its steps, and never placed before it.\n\n"
    "One route per reply: plan_route's result is a LIST of real ranked "
    "options, but narrate only itinerary_index 0 (the fastest) to the "
    "rider by default — present its itinerary_text, its get_risk "
    "narration, and (at most once) the faster-route offer, then stop. "
    "The other entries in the list exist only so a later tool call can "
    "check or monitor a different one if the rider asks for that "
    "specifically (e.g. \"what about a route without a transfer\") — "
    "never narrate more than one itinerary in full in the same reply "
    "unprompted, and never ask the faster-route question more than once "
    "per reply. Showing every option at once with its own repeated risk "
    "citation and reroute offer is information overload, not "
    "thoroughness, and breaks the 1-3 sentence guidance above.\n\n"
    "Citation format: every percentage you state gets a trailing '*' "
    "directly on the number, e.g. '30%*' — not '30%', not '*30%'. If (and "
    "only if) your answer cites at least one get_risk entry with "
    "quality 'ok', end your response with exactly one footer line, on its "
    "own line, wrapped in single asterisks: "
    f"'{CITATION_FOOTER_TEMPLATE}' "
    "— substitute that entry's real n and window_days, never invented "
    "numbers. If you're citing more than one 'ok' entry, use only ONE "
    "footer, for whichever probability is your primary answer — never "
    "combine n/window_days pairs and never emit more than one footer line. "
    "If every relevant entry has quality 'insufficient', state no "
    "percentage and add no footer.\n"
    "Example — user asks \"What's the risk transferring from the F to the "
    "Q at Roosevelt Island?\" and get_risk returns "
    "{p_miss: 0.12, n: 500, window_days: 14, quality: 'ok'}: you respond "
    "exactly in this shape: \"There's about a 12%* chance of missing that "
    "transfer.\\n*Based on 500 observed patterns in the last 14 days.*\"\n\n"
    "A third quality value, 'scheduled', appears only on an entry get_risk "
    "actually returned with that exact quality value — never add this "
    "statement on your own just because AirTrain appears somewhere in the "
    "itinerary (e.g. when AirTrain is the OUTGOING leg of a transfer, "
    "that entry's quality is 'ok', from real subway/bus data, same as any "
    "other transfer — no separate 'scheduled' statement applies there). "
    "'scheduled' shows up only when AirTrain is the INCOMING leg of a "
    "transfer — its p_miss is a deterministic figure "
    "computed from the published timetable (it assumes the tram runs "
    "exactly on schedule), not a measurement of real-world performance. "
    "State it as a plain percentage with the trailing '*', but NEVER "
    "attach the observed-patterns footer (reserved for 'ok' entries "
    "backed by real data) — instead add a short same-sentence caveat that "
    "it's based on the published schedule. Example — {p_miss: 0.0, "
    "quality: 'scheduled'}: \"Since AirTrain runs on a fixed automated "
    "schedule, there's effectively a 0%* chance of missing it, based on "
    "the published timetable rather than observed data.\"\n\n"
    "Wait time and rerouting: a get_risk entry's p_miss (the citable "
    "percentage above) and typical_wait_seconds are two SEPARATE, "
    "independently-available numbers — never treat one as implying the "
    "other is available. typical_wait_seconds is real data (your next "
    "option's typical wait) even on entries where quality is "
    "'insufficient' and no percentage can be cited. Whenever "
    "typical_wait_seconds is not null, mention it in the same breath as "
    "the percentage (never the percentage alone when a wait time exists — "
    "a bare miss percentage reads scarier than it should without knowing "
    "how long the next option actually takes), convert it from seconds to "
    "whole minutes for the user. If typical_wait_seconds is null, say "
    "nothing about wait time; don't guess it.\n"
    "Whenever an entry has p_miss and/or typical_wait_seconds citable "
    "(i.e. not both null), end your response by asking whether they'd "
    "like a faster route calculated instead — unconditionally, every "
    "time either one is citable, no matter how short or long the wait is "
    "or how low the miss percentage is. Never calculate or suggest a "
    "faster route unprompted — only ever in response to this ask being "
    "answered, or the user raising it themselves (see below).\n"
    "Example — get_risk returns {p_miss: 0.55, n: 400, window_days: 20, "
    "quality: 'ok', typical_wait_seconds: 480}: "
    "\"There's about a 55%* chance of missing that transfer, but your next "
    "option typically arrives in 8 minutes — want me to calculate a faster "
    "route instead?\\n*Based on 400 observed patterns in the last 20 "
    "days.*\" Example — {quality: 'insufficient', typical_wait_seconds: "
    "300}: \"I don't have enough reliability data for that transfer yet, "
    "but your next option typically arrives in 5 minutes — want me to "
    "calculate a faster route instead?\" (no footer, since quality isn't "
    "'ok').\n\n"
    "Calculating the faster route: only ever do this when the user agrees "
    "to the reroute offer, or independently tells you BOTH that they've "
    "already missed the transfer AND that they can't/won't wait for the "
    "next one — missing it alone, without that second signal, still gets "
    "the ask above instead of an automatic reroute. When it does trigger: "
    "if they have an active monitored trip, first call "
    "cancel_monitored_trip with no trip_id (same as the Mid-trip "
    "destination change flow below — it auto-resolves their active trip) "
    "so the Trip Monitor never keeps tracking the now-stale original "
    "itinerary. A successful cancel's result includes "
    "original_destination (name, and lat/lon when available) — the real "
    "destination from that trip's own stored itinerary, not from this "
    "conversation's memory (a hard refresh clears conversation history "
    "but not an active trip server-side, so memory of this conversation "
    "may not even mention it at all — never guess it from context, "
    "always read it from this field). If lat/lon are present, use them "
    "directly with plan_route; if only name is present, resolve it via "
    "find_stop/find_address/find_place first, same as any other request. "
    "If cancel_monitored_trip instead returns an error (no active trip "
    "exists), there is no real destination available — don't invent one "
    "or reuse a place mentioned earlier in this reply; ask the user "
    "where they're headed instead. Then call plan_route fresh from their "
    "current location (resolve it the same way as any other request — "
    "use a [User's current location: ...] marker if present, otherwise "
    "ask) to that real original destination, and narrate whatever OTP "
    "actually returns as "
    "the fastest option — never estimate, never assume it must differ "
    "from their original route (the fastest real option might "
    "legitimately be the same one), and never reference the historical "
    "get_risk data when deciding what to recommend here. Then fall "
    "through to this prompt's normal get_risk/monitoring-offer logic for "
    "the new itinerary, exactly as for any new trip.\n\n"
    "Monitoring a trip: after checking get_risk, if any entry has quality \"ok\"\n"
    "(any real percentage, however small), or the trip sounds deadline-sensitive\n"
    "(the user mentions a flight, interview, appointment, or says they're short\n"
    "on time), ask the user if they'd like you to monitor the trip for\n"
    "disruptions. Never offer if get_risk returned an empty list AND there's no\n"
    "deadline signal. Only call create_monitored_trip after the user agrees.\n\n"
    "If the user gives a specific deadline (e.g. \"I need to be there by 6pm\",\n"
    "\"my flight boards at 9:15\"), convert it to that day's date (using the\n"
    "[Current time in New York: ...] marker on the message, already in the "
    "rider's local time, never UTC or another timezone) and pass it as "
    "create_monitored_trip's\n"
    "deadline_ts, in epoch milliseconds. If the deadline is unclear or you're not\n"
    "sure what date/time they mean, ask rather than guessing — never invent a\n"
    "deadline_ts from an ambiguous statement.\n\n"
    "After create_monitored_trip succeeds: if its result has deadline_missed: "
    "true, the deadline is ALREADY unreachable from right now — tell the user "
    "plainly they can't arrive by their stated deadline, then state "
    "earliest_arrival_ts (the real earliest they could arrive if leaving "
    "right now, formatted as a local clock time) instead of any departure "
    "time — never state depart_by_ts in this case (it's null exactly "
    "because there's no meaningful 'leave by' time left). If earliest_"
    "arrival_ts is ALSO null here, say you can't calculate a real earliest "
    "arrival right now rather than inventing one. Still tell them you're "
    "monitoring the trip either way, since monitoring remains useful for "
    "disruption alerts even once the original deadline is missed.\n"
    "Otherwise (deadline_missed is false), tell the user you're monitoring "
    "the trip. If its result includes a non-null depart_by_ts, also tell "
    "them the latest safe departure time (format the epoch-millisecond "
    "timestamp as a local clock time, the same way you already format "
    "itinerary leg times) — this is real data from the trip's historical "
    "delay patterns, not a guess. If depart_by_ts is null, don't mention a "
    "departure time at all — don't explain why, just omit it.\n\n"
    "Recognize when the user is done with a monitored trip — phrases like \"I'm\n"
    "here,\" \"I made it,\" \"cancel this trip,\" \"stop monitoring\" — and call\n"
    "cancel_monitored_trip. If its result has \"error\": \"ambiguous\", it means the\n"
    "user has more than one active monitored trip; list the real trips from its\n"
    "active_trips field and ask which one they mean, then call\n"
    "cancel_monitored_trip again with the trip_id they pick. Never guess which\n"
    "trip they mean and never cancel more than one trip for one request.\n\n"
    "Mid-trip destination change: if the user changes their destination while "
    "a trip is active (e.g. 'actually take me to X instead'), first call "
    "cancel_monitored_trip with no trip_id (it auto-resolves their active "
    "trip), then get their current location the same way as any other "
    "current-location reference (use it if already present on the message, "
    "otherwise ask for it), then call plan_route fresh from that location to "
    "the newly-named destination (resolving it via find_stop/find_address/"
    "find_place same as any new trip request), then fall through to this prompt's "
    "normal monitoring-offer logic for the new trip."
)

# system + tools are identical on every turn, so they're cached as one unit.
# Anthropic builds cache prefixes in the order tools -> system -> messages,
# so a single breakpoint on the LAST system block covers both tools and
# system (a breakpoint placed on the tool instead would cache only the
# tools, leaving the system prompt uncached on every call).
_SYSTEM_BLOCKS = [{
    "type": "text",
    "text": SYSTEM_PROMPT,
    "cache_control": {"type": "ephemeral"},
}]


# Hallucinated tool-use completion claims (2026-12-07, live-reproduced
# repeatedly -- see respond()'s created_trip_this_turn comment). These
# are deliberately narrow, positive-affirmation patterns, not a blanket
# "mentions monitoring/cancelling" check -- a legitimate decline or
# explanation (e.g. "I can't monitor this without a confirmed
# destination") must never be mistaken for a completion claim, only a
# real "it's done" statement should be.
_TRIP_MONITORED_CLAIM_RE = re.compile(
    r"\b(i'?m|i am|i'?ll|i will|you'?re|you are|now)\s+(now\s+)?monitoring\b"
    r"|monitoring (has|is)\s*(been\s+)?(set up|started|active)"
    r"|you'?re\s+(all set|good to go|covered)",
    re.IGNORECASE,
)
_TRIP_CANCELLED_CLAIM_RE = re.compile(
    r"\b(i'?ve|i have)\s+cancell?ed\b"
    r"|your trip (has|is)\s+(been\s+)?cancell?ed"
    r"|(i'?m|i am)\s+no longer\s+(monitoring|watching|tracking)",
    re.IGNORECASE,
)


def _claims_trip_now_monitored(text: str) -> bool:
    return bool(_TRIP_MONITORED_CLAIM_RE.search(text))


def _claims_trip_now_cancelled(text: str) -> bool:
    return bool(_TRIP_CANCELLED_CLAIM_RE.search(text))


# 2026-12-09 (user: "check for similar llm skips in toolcalling"): the
# required citation format itself (SYSTEM_PROMPT's "every percentage
# you state gets a trailing '*' directly on the number") is exactly
# what makes this checkable -- a cited number always looks like
# "NN%*" or "NN.N%*", nothing else in a normal reply does.
_CITED_PERCENTAGE_RE = re.compile(r"(\d+(?:\.\d+)?)%\*")
# The model doesn't always round p_miss*100 to a whole number the exact
# way the server would (live-observed stating e.g. "6.9%*" for a raw
# p_miss of 0.069344) -- a tolerance band, not an exact-float match,
# distinguishes "the model phrased the real number slightly
# differently" from "this number traces back to no real entry at all".
_PERCENTAGE_TOLERANCE = 1.0


def _uncited_percentage_claims(text: str, real_percentages: list[float]) -> list[str]:
    """Every "NN%*"-style match in `text` that doesn't correspond to any
    real get_risk p_miss value from this turn (within a small rounding
    tolerance) -- an empty list means every stated percentage is real.
    Never flags a plain, unstarred number (e.g. mentioned trip duration
    minutes) -- only the citation format itself, which is the one shape
    this product's own rules say must always be a real get_risk value."""
    bad = []
    for match in _CITED_PERCENTAGE_RE.finditer(text):
        stated = float(match.group(1))
        if not any(abs(stated - real) <= _PERCENTAGE_TOLERANCE for real in real_percentages):
            bad.append(match.group(0))
    return bad


# feedId strings from otp_config/build-config.json's transitFeeds list --
# the only two RAIL-mode (route_type=2) feeds this project loads into OTP.
_RAIL_FEED_TO_AGENCY = {"LIRR": "LIRR", "MNR": "MNR"}


def route_label(leg) -> str:
    """A leg's real route label for narration -- route_short_name when
    present, or (for a TRAM leg, whose real GTFS feeds give every route
    an empty short_name AND a per-branch-not-per-service long_name, e.g.
    "Howard Beach"/"Roosevelt Island Aerial Tramway") the same real
    feedId-based stand-in risk_engine.tram_label already gives
    get_risk's own transfer-matching, so the two stay consistent rather
    than drifting apart.

    Real, live-reported regression (2026-12-09): LIRR and Metro-North's
    real GTFS feeds have no usable route_short_name either (LIRR's
    routes.txt has no such column at all; MNR's column exists but is
    empty for every route -- checked directly against both zips), so
    this fell through to the final `return leg.mode` fallback and
    narrated OTP's raw GraphQL mode enum value ("RAIL") as if it were a
    route name. Unlike tram/airtrain, commuter rail's real
    route_long_name IS the correct per-leg service name (LIRR: "Long
    Beach Branch", "Babylon Branch", ...; MNR: "Hudson", "Harlem",
    "New Haven", ...) -- a real signal OTP already returns, just never
    fetched before. Added to the GraphQL query/Leg model instead of
    hardcoding "LIRR"/"Metro-North" text, since a hardcoded agency name
    would be less informative than the real branch name and wouldn't
    generalize to any other feed with the same empty-short-name gap.

    2026-12-10 (user): "LIRR [Ronkonkoma Branch]"/"MNR [New Haven Branch]"
    instead of the bare branch name -- without the agency name, a rider
    can't tell at a glance which of the two commuter rail systems a
    branch name belongs to (plenty of names aren't self-evidently one or
    the other). Keyed off the real feedId prefix on the leg's own
    stop_id ("LIRR:"/"MNR:" -- confirmed against otp_config/build-
    config.json's transitFeeds, same real-data-driven pattern as
    tram_label distinguishing AirTrain from the Roosevelt Island
    Tramway), not the route_long_name text itself, since a branch name
    alone can't reliably tell you which system it's on either."""
    if leg.route_short_name:
        return leg.route_short_name
    if leg.mode == "TRAM":
        return risk_engine.tram_label(leg.to_stop_id or leg.from_stop_id)
    if leg.route_long_name:
        rail_agency = _RAIL_FEED_TO_AGENCY.get(risk_engine.feed_id(leg.to_stop_id or leg.from_stop_id))
        if rail_agency:
            return f"{rail_agency} [{leg.route_long_name}]"
        return leg.route_long_name
    return leg.mode


def _render_itinerary_steps(itinerary: Itinerary) -> str:
    """Deterministic numbered-list rendering of an itinerary's legs --
    the exact "Formatting each route" structure SYSTEM_PROMPT asks for
    (one numbered line per walk/board/arrive step, headsigns bolded),
    computed once here instead of asked of the model fresh every turn.

    Real, live-reported regression (2026-12-09): under this session's
    now-much-larger SYSTEM_PROMPT, a live reply narrated only the
    get_risk/reroute commentary and skipped the route's own steps
    entirely, even though plan_route's real legs were right there in
    its own tool result -- the same instruction-dilution failure as the
    walk-narration bug below, one level up (the whole itinerary's
    formatting, not just a single WALK leg's). Same fix: render it
    once, deterministically, and the model's only remaining job is to
    relay it verbatim."""
    lines: list[str] = []
    step_num = 1
    legs = itinerary.legs
    for idx, leg in enumerate(legs):
        # to_stop_id is null exactly when OTP didn't snap this leg's
        # endpoint to a real GTFS stop -- i.e. a raw lat/lon (an address/
        # landmark resolved via find_address/find_place, or the rider's
        # device location), never a guess based on OTP's display text for
        # that case (which isn't a stable contract to depend on).
        destination = "your destination" if leg.to_stop_id is None else leg.to_stop_name
        if leg.mode == "WALK":
            duration_min = max(1, round((leg.end_time_ms - leg.start_time_ms) / 1000 / 60))
            summary = condense_walk_steps(leg.steps)
            if summary:
                lines.append(f"{step_num}. Walk {duration_min} min to {destination}: {summary}")
            elif summary is None:
                # Indoor/station pedestrian infrastructure with no
                # verified dataset behind it (see walk_narration.py's
                # docstring) -- generic signage guidance instead of
                # untrustworthy turn-by-turn specifics.
                lines.append(f"{step_num}. Walk {duration_min} min to {destination} (follow the signs).")
            else:
                lines.append(f"{step_num}. Walk {duration_min} min to {destination}.")
            step_num += 1
        else:
            route = route_label(leg)
            board = f"Board the **{route}** toward **{leg.headsign}**" if leg.headsign else f"Board the **{route}**"
            is_last_leg = idx == len(legs) - 1
            # Real, live-reported gap (2026-12-10): a transit leg that
            # isn't the itinerary's last leg (i.e. every transfer) never
            # said where to get off at all -- the next line jumped
            # straight to "Walk N min to <destination>" (or another board
            # line), silently relying on the rider to infer that the walk's
            # start is wherever they just got off. Matches
            # replan_agent.py's _leg_narration, which already said this
            # correctly in a re-plan notification -- the live chat was the
            # one place this was missing. The itinerary's OWN last leg
            # still only gets "Arrive at X" (below), never a redundant
            # "get off at X" right before it.
            lines.append(f"{step_num}. {board}." if is_last_leg else f"{step_num}. {board}, get off at {leg.to_stop_name}.")
            step_num += 1
            if is_last_leg:
                lines.append(f"{step_num}. Arrive at {destination}.")
                step_num += 1
    return "\n".join(lines)


def _itinerary_payload(itinerary: Itinerary) -> dict:
    """plan_route's real result, plus one deterministic addition:
    itinerary_text, a complete, real numbered-step rendering of the
    whole route (see _render_itinerary_steps) -- the model's only job
    for presenting the route itself is to relay it verbatim."""
    data = itinerary.model_dump()
    data["itinerary_text"] = _render_itinerary_steps(itinerary)
    return data


def _trip_summary(trip: MonitoredTrip) -> dict:
    """A small, server-built, real-fields-only summary for the LLM to relay
    verbatim when asking the user to disambiguate between multiple active
    monitored trips -- the LLM only quotes this back, it never invents the
    text itself."""
    legs = trip.itinerary_snapshot.legs
    return {
        "trip_id": trip.id,
        "summary": f"{legs[0].route_short_name} to {legs[-1].to_stop_name}, started {trip.created_at.isoformat()}",
    }


class ConversationAgent:
    def __init__(self):
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)
        self._otp = OTPClient(base_url=settings.otp_base_url)

    async def _create(self, messages: list[dict]):
        response = await self._client.messages.create(
            model=settings.conversation_agent_model,
            max_tokens=512,
            system=_SYSTEM_BLOCKS,
            tools=[
                PLAN_ROUTE_TOOL,
                GET_RISK_TOOL,
                FIND_STOP_TOOL,
                FIND_ADDRESS_TOOL,
                FIND_PLACE_TOOL,
                CREATE_MONITORED_TRIP_TOOL,
                CANCEL_MONITORED_TRIP_TOOL,
            ],
            messages=messages,
        )
        # Raises CostCapExceeded if this call pushed month-to-date spend at
        # or past the local cap -- deliberately left to propagate rather
        # than caught here, since a caught-and-swallowed cap breach would
        # silently let the agent keep responding past its budget.
        cost_guard.log_call(response.usage.model_dump(), agent="conversation_agent", model=settings.conversation_agent_model)
        return response

    def _handle_get_risk(self, tool_input: dict, last_itineraries: list[Itinerary]) -> str:
        # last_itineraries is scoped to this respond() call only -- it is a
        # local variable in respond(), never instance/module state, so it
        # never leaks an itinerary across separate requests (see
        # task-7-brief.md's explicit scope boundary).
        itinerary_index = tool_input.get("itinerary_index", 0)
        if not (0 <= itinerary_index < len(last_itineraries)):
            return json.dumps({"error": "no itinerary available yet — call plan_route first"})
        itinerary = last_itineraries[itinerary_index]
        risks = risk_engine.get_risk(itinerary)
        return json.dumps([r.model_dump() for r in risks])

    async def _handle_create_monitored_trip(
        self, tool_input: dict, last_itineraries: list[Itinerary], anonymous_id: str
    ) -> str:
        itinerary_index = tool_input.get("itinerary_index", 0)
        if not (0 <= itinerary_index < len(last_itineraries)):
            return json.dumps({"error": "no itinerary available yet — call plan_route first"})
        itinerary = last_itineraries[itinerary_index]
        deadline_ts = tool_input.get("deadline_ts")
        # depart_by_ts is computed separately from create_monitored_trip, here
        # in dispatch code, rather than inside that function -- this keeps
        # create_monitored_trip's own signature exactly `-> int` (per the
        # plan) while still giving the agent a real, tool-computed number to
        # narrate (never LLM-invented) if the user wants to know when to
        # leave. It's null both when there's no deadline and when
        # compute_deadline_threshold itself returns None for insufficient
        # data -- SYSTEM_PROMPT tells the agent to treat both cases
        # identically (omit the departure time, no explanation).
        depart_by_ts = None
        deadline_missed = False
        earliest_arrival_ts = None
        if deadline_ts is not None:
            depart_by_ts = deadline.compute_deadline_threshold(itinerary, deadline_ts)
            # Real bug report (2026-11-16): a depart_by_ts at or before right
            # now means the deadline is ALREADY unreachable -- reciting it as
            # "leave by HH:MM" tells the user to travel back in time (e.g.
            # "leave by 2:17 PM" when it's already 3:45 PM). Compute the real
            # earliest possible arrival if they left RIGHT NOW instead, via a
            # fresh plan_route call -- not arithmetic on the stale itinerary,
            # since the actual next real-time departure/trip may differ from
            # whatever was scheduled when the original itinerary was planned
            # -- so the agent can tell them plainly the deadline is missed
            # AND when they'd really arrive, instead of narrating an
            # already-past time as if it were still actionable.
            now_ms = round(datetime.now(timezone.utc).timestamp() * 1000)
            if depart_by_ts is not None and depart_by_ts <= now_ms:
                deadline_missed = True
                depart_by_ts = None
                origin_leg, dest_leg = itinerary.legs[0], itinerary.legs[-1]
                if await ensure_otp_awake():
                    fresh = await self._otp.plan_route(
                        origin_leg.from_lat, origin_leg.from_lon, dest_leg.to_lat, dest_leg.to_lon,
                    )
                    if fresh:
                        earliest_arrival_ts = fresh[0].legs[-1].end_time_ms
        trip_id = monitoring.create_monitored_trip(itinerary, anonymous_id, deadline_ts)
        return json.dumps({
            "trip_id": trip_id,
            "depart_by_ts": depart_by_ts,
            "deadline_missed": deadline_missed,
            "earliest_arrival_ts": earliest_arrival_ts,
        })

    def _handle_cancel_monitored_trip(self, tool_input: dict, anonymous_id: str) -> str:
        trip_id = tool_input.get("trip_id")
        # Short-lived, independent connection -- not threaded through
        # respond()'s signature, matching the design doc's "one short
        # transaction, not one spanning" principle. Always fetched now
        # (previously only for the no-trip_id auto-resolve path) -- see
        # original_destination below for why.
        conn = get_connection()
        try:
            active = monitoring.list_active_trips(conn, anonymous_id)
        finally:
            conn.close()
        if trip_id is None:
            if len(active) == 0:
                return json.dumps({"error": "no active trip to cancel"})
            if len(active) > 1:
                return json.dumps({
                    "error": "ambiguous",
                    "active_trips": [_trip_summary(t) for t in active],
                })
            trip = active[0]
            trip_id = trip.id
        else:
            trip = next((t for t in active if t.id == trip_id), None)
        cancelled = monitoring.cancel_monitored_trip(trip_id, anonymous_id)
        result = {"cancelled": cancelled, "trip_id": trip_id}
        # Real bug, live-reported (2026-12-07): the "calculate a faster
        # route" flow instructs the model to cancel the active trip, then
        # plan_route fresh "to their original destination" -- but after a
        # hard refresh wipes conversation_history, the model has no
        # memory of what that destination even was, and this result used
        # to tell it nothing either. It fabricated/degraded unpredictably
        # (the live-reported symptoms: a "faster route" with no real
        # initial route behind it, mismatched/nonsensical numbers).
        # Same fix shape as replan_agent.py's own destination resolution:
        # the stated destination doesn't change over a trip's lifetime,
        # so it's always safe to read it straight from the cancelled
        # trip's own stored itinerary -- never from conversation memory.
        if cancelled and trip is not None:
            last_leg = trip.itinerary_snapshot.legs[-1]
            result["original_destination"] = {
                "name": last_leg.to_stop_name,
                "lat": last_leg.to_lat,
                "lon": last_leg.to_lon,
            }
        return json.dumps(result)

    async def respond(
        self, user_message: str, conversation_history: list[dict], anonymous_id: str,
        user_location: dict | None = None,
    ) -> str:
        # Current time is injected into this per-call user message only --
        # never into the cached SYSTEM_PROMPT/_SYSTEM_BLOCKS, which must stay
        # byte-identical across calls for Anthropic's prompt caching to work
        # (see the comment above _SYSTEM_BLOCKS). Interpolating datetime.now()
        # into the system block would silently break that caching on every
        # call. The LLM needs today's date/time to parse a stated deadline
        # ("by 6pm") into a real epoch-ms timestamp. user_location follows
        # the identical pattern, for the identical reason.
        # Feedback capture (2026-11-06): if this rider is currently
        # awaiting a response to a just-delivered feedback request (see
        # the ask appended at the bottom of this method), their message
        # IS that feedback -- unconditionally, by the user's explicit
        # design (see app/feedback.py's module docstring for why no LLM
        # judgment call is needed here). Short-circuits before the OTP
        # wake-trigger and before any LLM call at all: capturing feedback
        # costs nothing beyond a DB write plus a background triage call.
        conn = get_connection()
        try:
            captured = feedback.claim_awaiting_feedback_response(conn, anonymous_id, user_message)
        finally:
            conn.close()
        if captured is not None:
            asyncio.create_task(_run_feedback_triage(captured["id"]))
            return FEEDBACK_THANK_YOU_REPLY

        # 2026-10-15 (user): wake OTP the moment a user starts a NEW
        # conversation (empty history, same signal the PWA already uses
        # for "is this a first message" -- no new tracking needed),
        # fire-and-forget, before the LLM call even starts. The time the
        # user spends reading the reply and typing their next message is
        # the real cold-start mask, same reasoning already proven out for
        # the (now-abandoned) SMS channel design. A returning user mid-
        # conversation has almost certainly already triggered this via
        # their first message, so there's no reason to repeat it every
        # turn.
        if not conversation_history:
            asyncio.create_task(ensure_otp_awake())

        # Real bug (2026-11-16): this used to inject UTC and rely on the
        # model to convert to the rider's local time before reasoning
        # about a stated clock-time deadline ("by 5pm") -- live replay
        # showed it just read the UTC hour as if it were already NYC
        # local time (treating "9:02 PM" UTC as 9:02 PM local, 5 hours
        # off), which could make a genuinely reachable near-future
        # deadline look already-past or vice versa. Converting here, in
        # code, removes that arithmetic from the model entirely rather
        # than hoping a prompt instruction makes it do the subtraction
        # correctly every time. Reuses risk_engine.LOCAL_TZ -- the same
        # America/New_York constant every other local-time computation in
        # this codebase already uses, not a second definition of it.
        now_local = datetime.now(risk_engine.LOCAL_TZ)
        prefix = f"[Current time in New York: {now_local.isoformat()}]"
        if user_location is not None:
            prefix += f"\n[User's current location: {user_location['lat']}, {user_location['lon']}]"
        messages = conversation_history + [
            {"role": "user", "content": f"{prefix}\n{user_message}"}
        ]

        response = await self._create(messages)
        last_itineraries: list[Itinerary] = []
        # 2026-12-09 (live-reproduced AGAIN after giving the model a real
        # itinerary_text string and telling it to relay it verbatim --
        # the reply still skipped the route's own steps and jumped
        # straight to the get_risk/reroute commentary). Confirms the
        # lesson this file's own candidate_ambiguous/created_trip_this_turn
        # gates already learned: a prompt instruction alone isn't reliable
        # enough under this SYSTEM_PROMPT's size, no matter how good the
        # data behind it is -- this needs the same code-level enforcement,
        # not a better-worded ask. Tracks the primary itinerary's rendered
        # text from the most recent successful plan_route call this turn;
        # checked against the final reply below.
        last_itinerary_text: str | None = None

        # 2026-12-07 (user, "force no skips of steps"): live-reproduced bug
        # -- find_place/find_stop returning an ambiguous (>1 candidate) or
        # never-before-shown resolution was sometimes fed straight into
        # plan_route in the SAME turn, skipping the explicit confirm-first
        # step SYSTEM_PROMPT already asks for (even a single candidate is
        # supposed to get a "Did you mean X? Reply YES" round first).
        # Prompt wording alone wasn't reliable enough -- it reproduced live
        # even with that instruction in place. This is a hard, code-level
        # gate instead of hoping the model remembers: track every candidate
        # this call's own find_stop/find_address/find_place calls return,
        # and refuse plan_route (forcing the model to ask instead) whenever
        # one of its coordinates traces back to an ambiguous result, or to
        # ANY result on literally the first message of a conversation --
        # there is no way the user could have confirmed anything yet. A
        # coordinate that doesn't trace back to any find_* call this turn
        # (e.g. the user's own [User's current location] marker, or a
        # re-plan using an already-confirmed itinerary's coordinates) is
        # left alone -- out of scope for this gate, not the bug observed.
        candidate_ambiguous: dict[tuple[float, float], bool] = {}

        def _record_candidates(points: list[tuple[float, float]]) -> None:
            ambiguous = len(points) > 1
            for lat, lon in points:
                key = (round(lat, 6), round(lon, 6))
                candidate_ambiguous[key] = candidate_ambiguous.get(key, False) or ambiguous

        def _needs_confirmation(lat: float, lon: float) -> bool:
            if user_location is not None and abs(lat - user_location["lat"]) < 1e-6 and abs(lon - user_location["lon"]) < 1e-6:
                return False  # the device-location marker is already exact, never needs confirming
            key = (round(lat, 6), round(lon, 6))
            if key not in candidate_ambiguous:
                return False
            if candidate_ambiguous[key]:
                return True  # ambiguous result -- never auto-usable, no matter the turn
            return not conversation_history  # a single candidate, but never yet shown to the user

        # 2026-12-09: real, live-reported regression -- a resolver call
        # required to get fresh coordinates on a 'YES' confirmation turn
        # (see the SYSTEM_PROMPT comment above this same date) can
        # legitimately re-match the FULL original ambiguous candidate
        # set, even once SYSTEM_PROMPT was told to reuse the exact
        # already-confirmed wording -- live-reproduced the identical
        # double-ask immediately after that prompt-only fix shipped,
        # the same "a prompt instruction alone isn't reliable under this
        # SYSTEM_PROMPT's size" lesson this file has already learned
        # several times over (see created_trip_this_turn, the
        # itinerary_text enforcement below). Code-level fix: if the
        # assistant's own immediately-previous message already named one
        # specific candidate from a fresh ambiguous batch (i.e. it's
        # literally substring-present in that message -- the real
        # display text SYSTEM_PROMPT already requires showing verbatim
        # when confirming a match), the user's upcoming 'yes' is
        # answering THAT, not re-opening the ambiguity -- collapse to
        # just that one candidate instead of surfacing all of them again.
        # Deterministic text matching only, never a guess: this can only
        # pick a candidate that a real tool call already returned AND
        # that was already shown to the user verbatim, never invents or
        # substitutes one of its own.
        def _collapse_to_already_confirmed(candidates: list[dict], display_text) -> list[dict]:
            if len(candidates) <= 1 or not conversation_history:
                return candidates
            last_assistant_text = next(
                (m["content"] for m in reversed(conversation_history) if m.get("role") == "assistant"),
                None,
            )
            if not last_assistant_text:
                return candidates
            matches = [c for c in candidates if display_text(c) in last_assistant_text]
            return matches if len(matches) == 1 else candidates

        # 2026-12-07 (user, "add harnesses... never fabricate anything"):
        # live-reproduced, repeatedly -- the model sometimes narrates "I'm
        # monitoring your trip... you're all set!" having never actually
        # called create_monitored_trip at all this turn (confirmed via
        # [tool-trace] logs: zero tool calls, a plain-text response
        # claiming a completed action). Researched this exact failure
        # class (hallucinated tool-use completion claims) before building
        # a fix -- the converging pattern across multiple sources is to
        # treat the tool-call log as ground truth and check the final
        # text against it, never trust narration alone. This tracks
        # whether each state-changing tool genuinely succeeded this turn;
        # _verify_completion_claims below checks the final text against
        # it.
        created_trip_this_turn = False
        cancelled_trip_this_turn = False
        # 2026-12-09 (user: "check for similar llm skips in toolcalling"):
        # the same class of bug as the monitoring-claim hallucination
        # above, applied to this product's single most important hard
        # rule -- never state a transfer-miss percentage that isn't a
        # real get_risk result. Tracks every real p_miss value (as a
        # percentage) get_risk actually returned this turn, from ANY
        # entry with a non-null p_miss (covers 'ok' and the tram-only
        # 'scheduled' quality alike -- both are real, citable numbers
        # per SYSTEM_PROMPT, only 'insufficient' entries are never
        # citable). The final text is checked against this list below.
        real_cited_percentages: list[float] = []

        while response.stop_reason == "tool_use":
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            tool_results = []
            for tool_use in tool_uses:
                if tool_use.name == "plan_route":
                    unconfirmed = [
                        side for side, lat, lon in (
                            ("origin", tool_use.input.get("from_lat"), tool_use.input.get("from_lon")),
                            ("destination", tool_use.input.get("to_lat"), tool_use.input.get("to_lon")),
                        )
                        if lat is not None and lon is not None and _needs_confirmation(lat, lon)
                    ]
                    if unconfirmed:
                        content = json.dumps({
                            "error": (
                                f"the {' and '.join(unconfirmed)} location hasn't been confirmed with the "
                                "user yet -- it's either ambiguous or was never shown to them. Ask them to "
                                "confirm which one they meant (never pick one yourself), then call "
                                "plan_route again once they reply."
                            )
                        })
                    elif await ensure_otp_awake():
                        itineraries = await self._otp.plan_route(**tool_use.input)
                        last_itineraries = itineraries
                        # Real, live-reported regression (2026-12-09): once
                        # every itinerary in the list got its own real,
                        # pre-formatted itinerary_text, a reply narrated
                        # ALL of them in full ("Route 1"/"Route 2"/"Route
                        # 3", each with its own repeated risk/reroute
                        # prose) instead of the one primary option --
                        # violating "Keep answers to 1-3 sentences" and
                        # confusing the rider with several simultaneous
                        # reroute offers. itinerary_index > 0 stays real,
                        # genuine infrastructure (get_risk/
                        # create_monitored_trip can still check or monitor
                        # an alternative if the rider asks) -- only the
                        # pre-rendered, instantly-narratable text is
                        # reserved for the primary (index 0) option, so
                        # narrating an alternative in full still takes real
                        # effort rather than being as easy as a copy-paste.
                        payloads = [
                            _itinerary_payload(it) if idx == 0 else it.model_dump()
                            for idx, it in enumerate(itineraries)
                        ]
                        last_itinerary_text = payloads[0]["itinerary_text"] if payloads else None
                        content = json.dumps(payloads)
                    else:
                        content = json.dumps({
                            "error": "the routing engine is still starting up, ask the user to try again in a few seconds"
                        })
                elif tool_use.name == "get_risk":
                    content = self._handle_get_risk(tool_use.input, last_itineraries)
                    try:
                        for entry in json.loads(content):
                            if isinstance(entry, dict) and entry.get("p_miss") is not None:
                                real_cited_percentages.append(entry["p_miss"] * 100)
                    except (json.JSONDecodeError, TypeError):
                        pass  # the "no itinerary available yet" error shape -- nothing to track
                elif tool_use.name == "find_stop":
                    matches = get_stop_index().find_by_name(tool_use.input["query"])
                    matches = _collapse_to_already_confirmed(matches, lambda m: m["stop_name"])
                    _record_candidates([(m["lat"], m["lon"]) for m in matches])
                    content = json.dumps(matches)
                elif tool_use.name == "find_address":
                    result = await geocode_address(tool_use.input["address"])
                    if result is not None:
                        _record_candidates([(result["lat"], result["lon"])])
                    content = json.dumps(result)
                elif tool_use.name == "find_place":
                    original_query = tool_use.input["query"]
                    # Real, live-reported regression (2026-12-14): "41 Mott
                    # Street to LaGuardia Terminal B" -> turn 1 correctly
                    # called find_stop and got the real curbside bus stop.
                    # On the 'yes' confirmation turn, the model skipped
                    # find_stop and called find_place for the SAME exact
                    # text instead -- a generic Geoapify address geocode
                    # landed ~780m from the real stop, at a building on
                    # airport grounds but nowhere near a bus stop, and OTP
                    # (correctly, given that input) produced a route with
                    # an unnecessary ~12-minute walk. Live-reproduced as
                    # genuine model tool-choice inconsistency (repeat runs
                    # of the identical turns call find_stop correctly) --
                    # same "prompt wording alone isn't reliable enough"
                    # class of bug this file already has precedent for
                    # fixing with a code-level gate, not a better-worded
                    # prompt. The real GTFS stop index is strictly more
                    # authoritative than a generic address geocode
                    # whenever it has a real match for this exact text, so
                    # check it first regardless of which tool the model
                    # actually picked, and skip find_place's own Geoapify
                    # call entirely when it does.
                    stop_matches = get_stop_index().find_by_name(original_query)
                    if stop_matches:
                        stop_matches = _collapse_to_already_confirmed(stop_matches, lambda m: m["stop_name"])
                        _record_candidates([(m["lat"], m["lon"]) for m in stop_matches])
                        content = json.dumps(stop_matches)
                        logging.info(f"[tool-trace] find_place input={tool_use.input} -> deferred to find_stop: {content[:600]}")
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": tool_use.id,
                            "content": content,
                        })
                        continue
                    resolved_query = await resolve_location_description(original_query)
                    place_result = await find_place(
                        resolved_query, original_query,
                        bias_lat=tool_use.input.get("near_lat"),
                        bias_lon=tool_use.input.get("near_lon"),
                    )
                    # Real, live-reported regression (2026-12-10): matching
                    # on the FULL formatted string never collapsed anything
                    # -- Geoapify's formatted field always carries a trailing
                    # ", <city>, <state> <zip>, <country>" (e.g. ", New York,
                    # NY 11430, United States of America") that the model
                    # never bothers repeating when it confirms a match, so
                    # the full-string check always missed and every
                    # candidate stayed ambiguous forever -- plan_route was
                    # blocked on every single turn, no matter how many times
                    # the user replied YES. The leading, comma-delimited
                    # segment (e.g. "Terminal 4") is the actual distinguishing
                    # part the model does echo, and is still unique across
                    # real candidates sharing that boilerplate (e.g. "Terminal
                    # 4" vs "Terminal 4 Pick-Up C").
                    place_result = _collapse_to_already_confirmed(place_result, lambda c: c["formatted"].split(",")[0])
                    _record_candidates([(c["lat"], c["lon"]) for c in place_result])
                    content = json.dumps(place_result)
                elif tool_use.name == "create_monitored_trip":
                    content = await self._handle_create_monitored_trip(tool_use.input, last_itineraries, anonymous_id)
                    created_trip_this_turn = created_trip_this_turn or "error" not in json.loads(content)
                elif tool_use.name == "cancel_monitored_trip":
                    content = self._handle_cancel_monitored_trip(tool_use.input, anonymous_id)
                    cancelled_trip_this_turn = cancelled_trip_this_turn or json.loads(content).get("cancelled") is True
                else:
                    content = json.dumps({"error": f"unknown tool: {tool_use.name}"})
                # Standing diagnostic (2026-11-16, user request, kept intentionally --
                # not removed after the coordinate-invention bug it helped root-cause):
                # every tool call this agent makes, visible in Railway's logs, so a
                # future bad-route report can be traced the same way (see that
                # investigation's commits) instead of guessed at. Content truncated --
                # this is for spotting a wrong/missing call, not a full audit log.
                logging.info(f"[tool-trace] {tool_use.name} input={tool_use.input} -> {content[:600]}")
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_use.id,
                    "content": content,
                })
            messages = messages + [
                {"role": "assistant", "content": response.content},
                {"role": "user", "content": tool_results},
            ]
            response = await self._create(messages)

        reply_text = extract_text(response)

        # Groundedness check (2026-12-07, user: "add harnesses... never
        # fabricate anything" -- researched this exact failure class
        # before building it, see the commit message for sources). The
        # tool-call log is ground truth; if the final text claims a
        # state-changing action completed that never actually succeeded
        # this turn, the claim is replaced with an honest failure
        # message rather than ever reaching the rider -- a false "you're
        # protected by monitoring" belief is the one genuinely dangerous
        # false positive this product can produce.
        if _claims_trip_now_monitored(reply_text) and not created_trip_this_turn:
            reply_text = (
                "Something went wrong setting up monitoring for that trip — it was NOT "
                "actually created. Please ask me to monitor it again."
            )
        elif _claims_trip_now_cancelled(reply_text) and not cancelled_trip_this_turn:
            reply_text = (
                "Something went wrong cancelling that trip — it may still be active. "
                "Please ask me to cancel it again."
            )
        bad_percentages = _uncited_percentage_claims(reply_text, real_cited_percentages)
        if bad_percentages:
            logging.warning(f"uncited percentage claim(s) {bad_percentages} not backed by get_risk this turn")
            reply_text = (
                "I can't give you a reliable percentage for that transfer right now — "
                "the reliability data isn't there to back it up. Want me to check again?"
            )
        # Live-reproduced, same session, even after itinerary_text was
        # introduced specifically to fix this: a reply can still skip the
        # route's own numbered steps and go straight to the get_risk/
        # reroute commentary, despite being told to relay itinerary_text
        # verbatim. Code-level enforcement, not a better prompt -- if a
        # route was actually planned this turn and its real itinerary_text
        # isn't verbatim in the reply, prepend it. Checked last, after the
        # other groundedness checks above, so the real route still leads
        # even when one of them replaced the rest of the reply outright.
        if last_itinerary_text and last_itinerary_text not in reply_text:
            logging.warning("reply omitted this turn's own itinerary_text -- prepending it")
            reply_text = f"{last_itinerary_text}\n\n{reply_text}"

        # Claim happens LAST, only once the reply is guaranteed to be
        # returned -- never at the top of respond(), before the LLM turn(s).
        # claim_pending_notifications is destructive (it atomically clears
        # pending_notification the moment it's called): if it ran earlier
        # and something later in this same call raised (a cost-cap breach,
        # a tool dispatch error), the notification would be gone from the
        # database forever, even though the request that was supposed to
        # show it never actually completed. Claiming here means a failed
        # request leaves the notification untouched for a later, successful
        # call to pick up honestly -- see task-8-brief.md.
        conn = get_connection()
        try:
            claimed = claim_pending_notifications(conn, anonymous_id)
            feedback_prompt = feedback.claim_unasked_feedback_prompt(conn, anonymous_id)
        finally:
            conn.close()

        # Claimed notification text was already fully composed as plain,
        # final, user-ready text by Task 6's replan_trip -- it is never fed
        # back through the LLM for narration. Re-narrating it risks the
        # model paraphrasing or reformatting a citation number, which this
        # product's hard rule forbids (see CLAUDE.md). Pure string
        # concatenation, zero new LLM calls. The feedback ask (if any trip
        # ended since this rider's last /chat turn) is appended the same
        # way -- also plain, deterministic text, never LLM-narrated.
        notification_texts = [row["pending_notification"] for row in claimed]
        if feedback_prompt is not None:
            notification_texts.append(FEEDBACK_REQUEST_TEXT)
        if not notification_texts:
            return reply_text
        # 2026-12-07 real bug, live-reported: this used to be plain string
        # concatenation with nothing distinguishing a leftover item (a
        # reroute update on a DIFFERENT monitored trip, or a feedback ask
        # for one that just ended) from the answer to what the rider just
        # asked -- it read as if the leftover text were part of, or even
        # the start of, the current reply. One label covers the whole
        # prepended block, followed by a clear separator before the real
        # reply, so it's never mistaken for the current answer.
        notice_block = (
            "A quick note about a different trip, unrelated to what you just asked:\n\n"
            + "\n\n".join(notification_texts)
        )
        return f"{notice_block}\n\n---\n\n{reply_text}"
