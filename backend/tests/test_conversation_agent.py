# backend/tests/test_conversation_agent.py
import asyncio
from datetime import datetime, timezone
from unittest.mock import patch, AsyncMock, MagicMock
import pytest
import cost_guard
from app.agents.conversation_agent import ConversationAgent, SYSTEM_PROMPT
from app.models.monitoring import MonitoredTrip
from app.models.transit import Itinerary, Leg, WalkStep
from app.models.risk import TransferRisk


@pytest.fixture(autouse=True)
def _otp_always_awake():
    # 2026-10-11: plan_route dispatch now gates on ensure_otp_awake()
    # first (otp_lifecycle.py's on-demand wake/sleep). Every existing
    # test in this file exercises the "otp already up" path -- without
    # this, each would instead make a real network call (first to a
    # nonexistent localhost OTP, then to Railway's real API with an
    # empty token). The one test that needs the "still starting up"
    # path overrides this patch itself.
    with patch("app.agents.conversation_agent.ensure_otp_awake", new_callable=AsyncMock, return_value=True):
        yield


def _fake_itinerary():
    return Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(mode="SUBWAY", route_short_name="F", from_stop_name="Roosevelt Island",
                to_stop_name="Lex/63", from_stop_id="mtasbwy:R01", to_stop_id="mtasbwy:R02",
                start_time_ms=0, end_time_ms=1000),
        ],
    )


# _render_itinerary_steps's real output for _fake_itinerary() above -- every
# respond() call this file mocks a successful plan_route for now has this
# deterministically prepended to its reply (see the itinerary_text
# enforcement in conversation_agent.py), so tests asserting an exact final
# reply need the real prefix, not just the mocked final LLM text.
_FAKE_ITINERARY_TEXT = "1. Board the **F**.\n2. Arrive at Lex/63."


def _tool_use(name, id, input):
    # MagicMock(name=...) is a constructor-only special case (it sets the
    # mock's repr name, not a readable .name attribute) -- assign .name as
    # a plain attribute after construction so tool_use.name actually reads
    # back the tool name string, which conversation_agent.py's dispatch
    # now depends on.
    block = MagicMock(type="tool_use", id=id, input=input)
    block.name = name
    return block


def _fake_usage(input_tokens=100, output_tokens=20, cache_creation=0, cache_read=0):
    return MagicMock(model_dump=MagicMock(return_value={
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_creation_input_tokens": cache_creation,
        "cache_read_input_tokens": cache_read,
    }))


def _tool_use_response(tool_name, tool_input):
    block = MagicMock(type="tool_use", input=tool_input, id="tu_1")
    block.name = tool_name  # see _tool_use's comment on why .name is set post-construction
    return MagicMock(stop_reason="tool_use", content=[block])


def _text_response(text):
    block = MagicMock(type="text", text=text)
    return MagicMock(stop_reason="end_turn", content=[block])


@pytest.fixture(autouse=True)
def isolated_cost_log(tmp_path, monkeypatch):
    # Every ConversationAgent call now logs to cost_guard -- redirect its
    # log file so these tests never touch the real local spend log, and
    # reset the spend cap to a value nothing in this file's small fixture
    # usage would ever hit.
    monkeypatch.setattr(cost_guard, "LOG_PATH", tmp_path / "cost_log.ndjson")
    monkeypatch.setenv("ANTHROPIC_MONTHLY_SPEND_CAP_USD", "5")


@pytest.fixture(autouse=True)
def no_pending_notifications_by_default(monkeypatch):
    # Task 8: every respond() call now ends with a claim_pending_notifications
    # step against the real sqlite database. Default that to a harmless
    # no-op (a closed-over dummy connection + an empty claim result) so the
    # many tests in this file that aren't exercising notification behavior
    # don't accidentally open/write the real on-disk db (settings.db_path)
    # during an unrelated test. Tests that DO test notification surfacing
    # override this within their own `with patch(...)` block, which
    # temporarily shadows this monkeypatch and restores it on exit.
    monkeypatch.setattr(
        "app.agents.conversation_agent.get_connection",
        MagicMock(return_value=MagicMock()),
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.claim_pending_notifications",
        MagicMock(return_value=[]),
    )
    # Feedback Triage Agent (2026-11-06): respond() now ALSO calls
    # feedback.claim_awaiting_feedback_response at the top and
    # feedback.claim_unasked_feedback_prompt at the bottom, against that
    # same dummy connection -- default both to "nothing pending" (None),
    # same reasoning as claim_pending_notifications above. Tests that DO
    # exercise feedback capture/asking override these the same way.
    monkeypatch.setattr(
        "app.agents.conversation_agent.feedback.claim_awaiting_feedback_response",
        MagicMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.feedback.claim_unasked_feedback_prompt",
        MagicMock(return_value=None),
    )


@pytest.mark.asyncio
async def test_wakes_otp_on_first_message_of_a_new_conversation():
    # 2026-10-15 (user): wake OTP the moment a NEW conversation starts
    # (empty history), fire-and-forget, so the cold start happens while
    # the user reads the reply and types their next message -- same
    # overrides the autouse _otp_always_awake fixture to assert the call
    # actually happened, not just that it resolved true.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Hi, where are you headed?")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.ensure_otp_awake", new_callable=AsyncMock) as mock_wake, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(return_value=final_response)

        agent = ConversationAgent()
        await agent.respond("hi", conversation_history=[], anonymous_id="anon-1")
        await asyncio.sleep(0)  # let the fire-and-forget task actually run

    mock_wake.assert_called_once()


@pytest.mark.asyncio
async def test_does_not_wake_otp_again_for_a_returning_user():
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="ok")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.ensure_otp_awake", new_callable=AsyncMock) as mock_wake, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(return_value=final_response)

        agent = ConversationAgent()
        await agent.respond(
            "ok", conversation_history=[{"role": "user", "content": "earlier"}], anonymous_id="anon-1"
        )
        await asyncio.sleep(0)

    mock_wake.assert_not_called()


@pytest.mark.asyncio
async def test_respond_calls_plan_route_tool_and_narrates_result():
    fake_tool_use_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    fake_final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Take the F train — about 30 minutes.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = []
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[fake_tool_use_response, fake_final_response])

        agent = ConversationAgent()
        reply = await agent.respond("How do I get from Roosevelt Island to Lex/63?", conversation_history=[], anonymous_id="anon-1")

    assert reply == "Take the F train — about 30 minutes."
    mock_plan.assert_called_once()

    # system + tools are cached as one prefix: the breakpoint must sit on
    # the last (only) system block, not on the tool -- see the comment in
    # conversation_agent.py for why the ordering matters.
    call_kwargs = mock_client.messages.create.call_args_list[0].kwargs
    assert call_kwargs["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in call_kwargs["tools"][0]


@pytest.mark.asyncio
async def test_plan_route_tells_user_otp_is_still_starting_when_not_awake():
    # ensure_otp_awake() returning False (still cold-starting, see
    # otp_lifecycle.py) must never fall through to a real plan_route
    # call or fabricate an itinerary -- the tool result itself carries
    # an honest "still starting" error for the model to narrate.
    fake_tool_use_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    fake_final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="The routing engine is starting up — try again shortly.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.ensure_otp_awake", new_callable=AsyncMock, return_value=False), \
         patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[fake_tool_use_response, fake_final_response])

        agent = ConversationAgent()
        await agent.respond("How do I get from Roosevelt Island to Lex/63?", conversation_history=[], anonymous_id="anon-1")

    mock_plan.assert_not_called()  # never calls the real OTP client when not awake
    tool_result_content = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]["content"][0]["content"]
    assert "starting up" in tool_result_content


@pytest.mark.asyncio
async def test_respond_propagates_cost_cap_exceeded():
    # If the local spend cap is already exhausted, the very next call's
    # cost_guard.log_call() must raise -- and that must propagate out of
    # respond() rather than being swallowed into a normal reply, since a
    # silently-caught cap breach would let the agent keep spending past
    # its budget.
    fake_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="irrelevant")],
        usage=_fake_usage(input_tokens=10_000_000),  # $10 of input alone, over the $5 cap
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(return_value=fake_response)

        agent = ConversationAgent()
        with pytest.raises(cost_guard.CostCapExceeded):
            await agent.respond("How do I get from Roosevelt Island to Lex/63?", conversation_history=[], anonymous_id="anon-1")


@pytest.mark.asyncio
async def test_respond_calls_get_risk_with_real_itinerary_from_plan_route():
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.12, n=500, window_days=14, quality="ok",
    )

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="12% chance of missing your transfer.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        reply = await agent.respond("How do I get from Roosevelt Island to Lex/63?", conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\n12% chance of missing your transfer."
    mock_get_risk.assert_called_once()
    # Must be the exact Itinerary object plan_route returned, not a
    # re-parsed copy and not anything the LLM supplied in its tool_use input.
    (called_itinerary,), _ = mock_get_risk.call_args
    assert called_itinerary is itinerary


@pytest.mark.asyncio
async def test_get_risk_itinerary_index_omitted_defaults_to_zero():
    itinerary_0 = _fake_itinerary()
    itinerary_1 = _fake_itinerary()

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="ok")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary_0, itinerary_1]
        mock_get_risk.return_value = []
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        await agent.respond("plan a trip", conversation_history=[], anonymous_id="anon-1")

    (called_itinerary,), _ = mock_get_risk.call_args
    assert called_itinerary is itinerary_0


@pytest.mark.asyncio
async def test_get_risk_called_with_just_the_itinerary_no_rush_flag():
    itinerary_0 = _fake_itinerary()

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="ok")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary_0]
        mock_get_risk.return_value = []
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        await agent.respond("plan a trip", conversation_history=[], anonymous_id="anon-1")

    # 2026-10-12 (user): "avoid the gate at all" -- get_risk no longer takes
    # a rush/urgency flag at all.
    mock_get_risk.assert_called_once_with(itinerary_0)


@pytest.mark.asyncio
async def test_get_risk_with_no_prior_plan_route_returns_honest_error():
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_1", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="I need to plan a route first.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[get_risk_response, final_response])

        agent = ConversationAgent()
        await agent.respond("what's the risk?", conversation_history=[], anonymous_id="anon-1")

    mock_get_risk.assert_not_called()
    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    assert "no itinerary available" in tool_result_content


@pytest.mark.asyncio
async def test_get_risk_with_out_of_range_index_returns_honest_error():
    itinerary = _fake_itinerary()

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {"itinerary_index": 5})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="That option doesn't exist.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        await agent.respond("check option 5", conversation_history=[], anonymous_id="anon-1")

    mock_get_risk.assert_not_called()
    tool_result_message = mock_client.messages.create.call_args_list[2].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    assert "no itinerary available" in tool_result_content


@pytest.mark.asyncio
async def test_get_risk_tool_result_is_json_serialized_transfer_risk_list():
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.12, n=500, window_days=14, quality="ok",
    )

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="12% chance of missing your transfer.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        await agent.respond("plan and check risk", conversation_history=[], anonymous_id="anon-1")

    tool_result_message = mock_client.messages.create.call_args_list[2].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    assert json.loads(tool_result_content) == [fake_transfer_risk.model_dump()]


@pytest.mark.asyncio
async def test_respond_calls_find_stop_tool_with_llm_query_and_narrates_result():
    fake_stop_matches = [
        {"stop_id": "R01", "stop_name": "Roosevelt Island", "lat": 40.7597, "lon": -73.9532},
    ]

    find_stop_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("find_stop", "tool_1", {"query": "Roosevelt Island"})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Roosevelt Island is at 40.7597, -73.9532.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_stop_index") as mock_get_stop_index, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_get_stop_index.return_value.find_by_name.return_value = fake_stop_matches
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[find_stop_response, final_response])

        agent = ConversationAgent()
        reply = await agent.respond("Where is Roosevelt Island?", conversation_history=[], anonymous_id="anon-1")

    assert reply == "Roosevelt Island is at 40.7597, -73.9532."
    mock_get_stop_index.return_value.find_by_name.assert_called_once_with("Roosevelt Island")

    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    assert json.loads(tool_result_content) == fake_stop_matches


@pytest.mark.asyncio
async def test_system_prompt_carries_citation_format_and_get_risk_data_flows_through():
    # This tests that the SYSTEM_PROMPT (as actually sent to messages.create)
    # carries the '%*' + footer citation format instructions, and that a
    # mocked 'quality: ok' get_risk result flows through respond() unmodified
    # -- it does NOT prove Haiku follows the format (that needs a live call,
    # see task-11-report.md), only that the prompt content and tool-result
    # plumbing are correct.
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.12, n=500, window_days=14, quality="ok",
    )

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(
            type="text",
            text="There's about a 12%* chance of missing that transfer.\n"
                 "*Based on 500 observed patterns in the last 14 days.*",
        )],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        reply = await agent.respond("plan and check risk", conversation_history=[], anonymous_id="anon-1")

    assert reply == (
        f"{_FAKE_ITINERARY_TEXT}\n\n"
        "There's about a 12%* chance of missing that transfer.\n"
        "*Based on 500 observed patterns in the last 14 days.*"
    )

    # Every messages.create call carries the same cached system prompt, and
    # it contains the citation-format rule and its trailing-'*' example --
    # a regression here (e.g. reverting to Task 7's prompt) would silently
    # drop the format instruction Haiku is supposed to follow.
    for call in mock_client.messages.create.call_args_list:
        system_text = call.kwargs["system"][-1]["text"]
        assert "%*" in system_text
        assert "Based on {n} observed patterns in the last {window_days} days." in system_text


@pytest.mark.asyncio
async def test_find_stop_zero_matches_returns_honest_empty_list():
    find_stop_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("find_stop", "tool_1", {"query": "Nonexistent Place"})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="I couldn't find that stop.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_stop_index") as mock_get_stop_index, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_get_stop_index.return_value.find_by_name.return_value = []
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[find_stop_response, final_response])

        agent = ConversationAgent()
        await agent.respond("Where is Nonexistent Place?", conversation_history=[], anonymous_id="anon-1")

    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    assert json.loads(tool_result_content) == []


# --- create_monitored_trip / cancel_monitored_trip dispatch -----------------
#
# Note on coverage honesty (per task-5-brief.md): the first test below
# confirms the create_monitored_trip tool is *available* on every call but
# not forced -- it cannot prove "the LLM chooses not to offer monitoring,"
# since that judgment lives in SYSTEM_PROMPT wording, not in dispatch code a
# mocked-response unit test can exercise. These tests only verify the
# dispatch plumbing: when a scripted response *does* call one of these
# tools, the right module function gets called with the right arguments and
# its result is relayed back to the LLM unmodified.


@pytest.mark.asyncio
async def test_zero_transfer_trip_with_no_deadline_never_calls_create_monitored_trip():
    itinerary = _fake_itinerary()

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="No transfer needed for this trip.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.monitoring.create_monitored_trip") as mock_create, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = []  # empty list -- no transfer to discuss
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )

        agent = ConversationAgent()
        reply = await agent.respond("How do I get from Roosevelt Island to Lex/63?",
                                     conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nNo transfer needed for this trip."
    mock_create.assert_not_called()


@pytest.mark.asyncio
async def test_create_monitored_trip_called_with_exact_itinerary_from_plan_route():
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.12, n=500, window_days=14, quality="ok",
    )

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    create_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("create_monitored_trip", "tool_3", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="I'm monitoring your trip now.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.monitoring.create_monitored_trip") as mock_create, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_create.return_value = 42
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, create_response, final_response]
        )

        agent = ConversationAgent()
        reply = await agent.respond("Monitor this trip please.",
                                     conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nI'm monitoring your trip now."
    mock_create.assert_called_once()
    # Must be the exact Itinerary object plan_route returned, not a
    # re-parsed copy and not anything the LLM supplied in its tool_use input
    # (same identity-assertion pattern as
    # test_respond_calls_get_risk_with_real_itinerary_from_plan_route).
    (called_itinerary, called_anonymous_id, called_deadline_ts), _ = mock_create.call_args
    assert called_itinerary is itinerary
    assert called_anonymous_id == "anon-1"
    assert called_deadline_ts is None


@pytest.mark.asyncio
async def test_create_monitored_trip_with_deadline_dispatches_without_prior_get_risk():
    itinerary = _fake_itinerary()
    deadline_ts = 1_700_010_000_000

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    create_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("create_monitored_trip", "tool_2", {"deadline_ts": deadline_ts})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Monitoring your trip for that deadline.")],
        usage=_fake_usage(),
    )

    # A real future timestamp relative to wall-clock "now" -- this is the
    # feasible-deadline branch, not the deadline_missed one below.
    future_depart_by_ts = round(datetime.now(timezone.utc).timestamp() * 1000) + 3_600_000

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.monitoring.create_monitored_trip") as mock_create, \
         patch("app.agents.conversation_agent.deadline.compute_deadline_threshold") as mock_deadline, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_create.return_value = 7
        mock_deadline.return_value = future_depart_by_ts
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, create_response, final_response]
        )

        agent = ConversationAgent()
        reply = await agent.respond("I need to be there by a deadline, monitor it.",
                                     conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nMonitoring your trip for that deadline."
    mock_get_risk.assert_not_called()  # confirms the deadline-alone path doesn't require a risk check first
    mock_create.assert_called_once_with(itinerary, "anon-1", deadline_ts)
    mock_deadline.assert_called_once_with(itinerary, deadline_ts)

    tool_result_message = mock_client.messages.create.call_args_list[2].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    assert json.loads(tool_result_content) == {
        "trip_id": 7, "depart_by_ts": future_depart_by_ts,
        "deadline_missed": False, "earliest_arrival_ts": None,
    }


@pytest.mark.asyncio
async def test_create_monitored_trip_with_an_already_unreachable_deadline():
    # Real bug report (2026-11-16): compute_deadline_threshold returning a
    # depart_by_ts at or before right now means the deadline is already
    # unreachable -- the agent must not narrate that past timestamp as a
    # "leave by" time. Instead it re-plans from the itinerary's own
    # origin/destination to get a real earliest-arrival-if-leaving-now time.
    itinerary = _fake_itinerary()
    deadline_ts = 1_700_010_000_000
    past_depart_by_ts = round(datetime.now(timezone.utc).timestamp() * 1000) - 3_600_000
    fresh_itinerary = _fake_itinerary()
    fresh_itinerary.legs[-1].end_time_ms = 9_999_999_999_999

    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    create_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("create_monitored_trip", "tool_2", {"deadline_ts": deadline_ts})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="You can't make that deadline.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.monitoring.create_monitored_trip") as mock_create, \
         patch("app.agents.conversation_agent.deadline.compute_deadline_threshold") as mock_deadline, \
         patch("app.agents.conversation_agent.ensure_otp_awake", new_callable=AsyncMock) as mock_otp_awake, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.side_effect = [[itinerary], [fresh_itinerary]]
        mock_create.return_value = 7
        mock_deadline.return_value = past_depart_by_ts
        mock_otp_awake.return_value = True
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[plan_route_response, create_response, final_response]
        )

        agent = ConversationAgent()
        reply = await agent.respond("I need to be there by a deadline, monitor it.",
                                     conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nYou can't make that deadline."
    tool_result_message = mock_client.messages.create.call_args_list[2].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    assert json.loads(tool_result_content) == {
        "trip_id": 7, "depart_by_ts": None,
        "deadline_missed": True, "earliest_arrival_ts": 9_999_999_999_999,
    }


@pytest.mark.asyncio
async def test_cancel_monitored_trip_with_no_trip_id_and_multiple_active_trips_is_ambiguous():
    itinerary = _fake_itinerary()
    trip_a = MonitoredTrip(
        id=1, anonymous_id="anon-1", itinerary_snapshot=itinerary, status="active",
        created_at=datetime(2026, 8, 30, 8, 0, 0, tzinfo=timezone.utc),
        ttl_expires_at=datetime(2026, 8, 30, 9, 0, 0, tzinfo=timezone.utc),
    )
    trip_b = MonitoredTrip(
        id=2, anonymous_id="anon-1", itinerary_snapshot=itinerary, status="active",
        created_at=datetime(2026, 8, 30, 10, 0, 0, tzinfo=timezone.utc),
        ttl_expires_at=datetime(2026, 8, 30, 11, 0, 0, tzinfo=timezone.utc),
    )

    cancel_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("cancel_monitored_trip", "tool_1", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Which trip do you mean?")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_connection") as mock_get_connection, \
         patch("app.agents.conversation_agent.monitoring.list_active_trips") as mock_list_active, \
         patch("app.agents.conversation_agent.monitoring.cancel_monitored_trip") as mock_cancel, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_list_active.return_value = [trip_a, trip_b]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[cancel_response, final_response])

        agent = ConversationAgent()
        await agent.respond("cancel my trip", conversation_history=[], anonymous_id="anon-1")

    mock_cancel.assert_not_called()
    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    parsed = json.loads(tool_result_content)
    assert parsed["error"] == "ambiguous"
    assert {t["trip_id"] for t in parsed["active_trips"]} == {1, 2}
    # Real, server-computed summaries only -- never LLM-invented text.
    assert all("summary" in t for t in parsed["active_trips"])


@pytest.mark.asyncio
async def test_cancel_monitored_trip_mismatched_ownership_relays_false_not_success():
    cancel_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("cancel_monitored_trip", "tool_1", {"trip_id": 99})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="I couldn't cancel that trip.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_connection"), \
         patch("app.agents.conversation_agent.monitoring.list_active_trips", return_value=[]), \
         patch("app.agents.conversation_agent.monitoring.cancel_monitored_trip") as mock_cancel, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_cancel.return_value = False
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[cancel_response, final_response])

        agent = ConversationAgent()
        await agent.respond("cancel trip 99", conversation_history=[], anonymous_id="anon-1")

    mock_cancel.assert_called_once_with(99, "anon-1")
    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    assert json.loads(tool_result_content) == {"cancelled": False, "trip_id": 99}


@pytest.mark.asyncio
async def test_successful_cancel_exposes_original_destination_lat_lon_when_present():
    # Real bug, live-reported (2026-12-07): the "calculate a faster
    # route" flow cancels the active trip, then tells the model to
    # plan_route fresh "to their original destination" -- but after a
    # hard refresh wipes conversation_history, the model has no memory
    # of what that destination even was, and this result used to tell
    # it nothing either (just {"cancelled": true, "trip_id": N}). It
    # degraded unpredictably instead of using the trip's own real,
    # stored destination.
    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(mode="SUBWAY", route_short_name="F", from_stop_name="Union Square",
                to_stop_name="Coney Island-Stillwell Av", from_stop_id="mtasbwy:R01",
                to_stop_id="mtasbwy:R02", to_lat=40.5771, to_lon=-73.9813,
                start_time_ms=0, end_time_ms=1000),
        ],
    )
    trip = MonitoredTrip(
        id=7, anonymous_id="anon-1", itinerary_snapshot=itinerary, status="active",
        created_at=datetime(2026, 12, 7, 8, 0, 0, tzinfo=timezone.utc),
        ttl_expires_at=datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc),
    )
    cancel_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("cancel_monitored_trip", "tool_1", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Here's your faster route.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_connection"), \
         patch("app.agents.conversation_agent.monitoring.list_active_trips", return_value=[trip]), \
         patch("app.agents.conversation_agent.monitoring.cancel_monitored_trip", return_value=True), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[cancel_response, final_response])

        agent = ConversationAgent()
        await agent.respond(
            "I missed my transfer, give me a faster route", conversation_history=[], anonymous_id="anon-1",
        )

    import json
    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    parsed = json.loads(tool_result_message["content"][0]["content"])
    assert parsed["original_destination"] == {
        "name": "Coney Island-Stillwell Av", "lat": 40.5771, "lon": -73.9813,
    }


@pytest.mark.asyncio
async def test_successful_cancel_exposes_destination_name_only_when_lat_lon_absent():
    itinerary = _fake_itinerary()  # to_lat/to_lon both default to None
    trip = MonitoredTrip(
        id=8, anonymous_id="anon-1", itinerary_snapshot=itinerary, status="active",
        created_at=datetime(2026, 12, 7, 8, 0, 0, tzinfo=timezone.utc),
        ttl_expires_at=datetime(2026, 12, 7, 9, 0, 0, tzinfo=timezone.utc),
    )
    cancel_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("cancel_monitored_trip", "tool_1", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Here's your faster route.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_connection"), \
         patch("app.agents.conversation_agent.monitoring.list_active_trips", return_value=[trip]), \
         patch("app.agents.conversation_agent.monitoring.cancel_monitored_trip", return_value=True), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[cancel_response, final_response])

        agent = ConversationAgent()
        await agent.respond(
            "I missed my transfer, give me a faster route", conversation_history=[], anonymous_id="anon-1",
        )

    import json
    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    parsed = json.loads(tool_result_message["content"][0]["content"])
    assert parsed["original_destination"] == {"name": "Lex/63", "lat": None, "lon": None}


# --- Groundedness check: hallucinated tool-use completion claims (2026-12-07) ---
# Live-reproduced, repeatedly: the model sometimes narrates "I'm monitoring
# your trip... you're all set!" having never actually called
# create_monitored_trip this turn (confirmed via [tool-trace] logs: zero
# tool calls at all, a plain-text response claiming a completed action).
# User's explicit ask: "add harnesses... to call the right tool at the
# right time and never fabricate anything" -- researched the failure class
# (hallucinated tool-use completion claims) before building this; the
# converging pattern is to treat the tool-call log as ground truth and
# check final text against it, never trust narration alone.


@pytest.mark.asyncio
async def test_monitoring_claim_with_no_create_call_is_replaced_with_honest_error():
    # Exact fabricated text from this session's live incident.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(
            type="text",
            text="I'm monitoring your trip from Grand Central-42 St to 161 St-Yankee Stadium. You're all set to go!",
        )],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("yes please monitor it", conversation_history=[], anonymous_id="anon-1")

    assert "NOT actually created" in reply
    assert "monitoring your trip" not in reply.lower()


@pytest.mark.asyncio
async def test_monitoring_claim_after_a_real_create_call_passes_through():
    import json
    create_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("create_monitored_trip", "tool_1", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="I'm monitoring your trip. You're all set!")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch.object(ConversationAgent, "_handle_create_monitored_trip",
                      new_callable=AsyncMock, return_value=json.dumps({"trip_id": 1, "depart_by_ts": None, "deadline_missed": False, "earliest_arrival_ts": None})), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_anthropic_cls.return_value.messages.create = AsyncMock(side_effect=[create_response, final_response])
        agent = ConversationAgent()
        reply = await agent.respond("yes please monitor it", conversation_history=[], anonymous_id="anon-1")

    assert reply == "I'm monitoring your trip. You're all set!"


@pytest.mark.asyncio
async def test_monitoring_offer_question_is_never_flagged_as_a_false_claim():
    # A question/offer must never trigger the groundedness check -- only
    # a positive completion statement should.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Would you like me to monitor this trip for disruptions?")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert reply == "Would you like me to monitor this trip for disruptions?"


@pytest.mark.asyncio
async def test_monitoring_decline_explanation_is_never_flagged_as_a_false_claim():
    # A legitimate decline/explanation mentioning "monitor" must pass
    # through unmodified -- only a real "it's done" statement is a claim.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(
            type="text",
            text="I can't monitor this trip yet since the destination hasn't been confirmed.",
        )],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("monitor it", conversation_history=[], anonymous_id="anon-1")

    assert "can't monitor" in reply


@pytest.mark.asyncio
async def test_cancellation_claim_with_no_cancel_call_is_replaced_with_honest_error():
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="I've cancelled your trip. Have a great day!")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("cancel my trip", conversation_history=[], anonymous_id="anon-1")

    assert "may still be active" in reply
    assert "cancelled your trip" not in reply.lower()


# --- Groundedness check: never state an uncited transfer-miss percentage --
# 2026-12-09 (user: "check for similar llm skips in toolcalling"). The
# model's own citation format (SYSTEM_PROMPT's "every percentage you
# state gets a trailing '*' directly on the number") is exactly what
# makes a stated number checkable against get_risk's real p_miss
# values from this turn -- this is this product's #1 hard rule
# ("LLM agents never compute numbers... or probabilities"), so a
# number with no real backing is the single most dangerous instance
# of this whole bug class.

@pytest.mark.asyncio
async def test_uncited_percentage_claim_with_no_get_risk_call_is_replaced_with_honest_message():
    itinerary = _fake_itinerary()
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="There's about a 45%* chance you miss your transfer.")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_anthropic_cls.return_value.messages.create = AsyncMock(
            side_effect=[plan_route_response, final_response]
        )
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert "can't give you a reliable percentage" in reply
    assert "45%" not in reply


@pytest.mark.asyncio
async def test_uncited_percentage_claim_diverging_from_real_get_risk_value_is_replaced():
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.07, n=500, window_days=14, quality="ok",
    )
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    # A real get_risk call happened, but the model's final text states a
    # completely different number than the real one it was given.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="There's about a 45%* chance you miss your transfer.")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_anthropic_cls.return_value.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert "can't give you a reliable percentage" in reply
    assert "45%" not in reply


@pytest.mark.asyncio
async def test_percentage_claim_matching_a_real_get_risk_value_passes_through():
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.07, n=500, window_days=14, quality="ok",
    )
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="There's about a 7%* chance you miss your transfer.")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_anthropic_cls.return_value.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nThere's about a 7%* chance you miss your transfer."


@pytest.mark.asyncio
async def test_percentage_claim_within_rounding_tolerance_of_real_value_passes_through():
    # Live-observed (2026-12-07 session): the model sometimes states the
    # raw p_miss*100 decimal ("6.9%*") rather than the server's own
    # round()-to-int convention -- a real, legitimate phrasing
    # difference, not a fabrication, and must not be flagged.
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.069344, n=500, window_days=14, quality="ok",
    )
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="There's about a 6.9%* chance you miss your transfer.")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_anthropic_cls.return_value.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nThere's about a 6.9%* chance you miss your transfer."


@pytest.mark.asyncio
async def test_reply_that_skips_the_routes_own_steps_gets_them_prepended():
    # Real, live-reported regression (2026-12-09), reproduced AGAIN even
    # after itinerary_text was introduced and SYSTEM_PROMPT told the model
    # to relay it verbatim: a real deployed reply jumped straight to the
    # get_risk/reroute commentary and skipped the route's own numbered
    # steps entirely. Same lesson as this file's created_trip_this_turn/
    # cancelled_trip_this_turn checks -- a prompt instruction alone isn't
    # reliable enough here, so this is enforced in code: whenever a route
    # was actually planned this turn, its real itinerary_text must appear
    # verbatim in the reply, or it gets prepended.
    itinerary = _fake_itinerary()
    fake_transfer_risk = TransferRisk(
        from_route="F", to_route="Q", transfer_stop_name="Roosevelt Island",
        p_miss=0.11, n=500, window_days=14, quality="ok", typical_wait_seconds=1140,
    )
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    # The model's reply never mentions the route itself at all -- the
    # exact live-reported failure shape.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(
            type="text",
            text="There's about a 11%* chance of missing that transfer, but your next "
                 "option typically arrives in 19 minutes -- want a faster route instead?",
        )],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = [fake_transfer_risk]
        mock_anthropic_cls.return_value.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert reply.startswith(_FAKE_ITINERARY_TEXT)
    assert "11%*" in reply
    assert "faster route" in reply


@pytest.mark.asyncio
async def test_reply_that_already_includes_the_routes_steps_is_not_duplicated():
    itinerary = _fake_itinerary()
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    get_risk_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("get_risk", "tool_2", {})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text=f"{_FAKE_ITINERARY_TEXT}\n\nNo transfer needed.")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.risk_engine.get_risk") as mock_get_risk, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary]
        mock_get_risk.return_value = []
        mock_anthropic_cls.return_value.messages.create = AsyncMock(
            side_effect=[plan_route_response, get_risk_response, final_response]
        )
        agent = ConversationAgent()
        reply = await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    assert reply == f"{_FAKE_ITINERARY_TEXT}\n\nNo transfer needed."
    assert reply.count("Board the **F**") == 1


def test_plain_unstarred_percentage_mention_is_never_flagged():
    from app.agents.conversation_agent import _uncited_percentage_claims
    # No trailing "*" -- not the citation format this rule governs, so
    # it must never be treated as a claim needing backing (e.g. general
    # knowledge, or any number that isn't a get_risk citation).
    assert _uncited_percentage_claims("About 95% of trains run on time.", []) == []


def test_tool_descriptions_mention_ferry():
    from app.agents.tools import FIND_STOP_TOOL, PLAN_ROUTE_TOOL
    assert "ferry" in PLAN_ROUTE_TOOL["description"].lower()
    assert "ferry" in FIND_STOP_TOOL["description"].lower()


# --- Task 8: surfacing pending notifications on /chat -----------------------


@pytest.mark.asyncio
async def test_pending_notification_is_prepended_to_unrelated_reply():
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Take the F train — about 30 minutes.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_connection") as mock_get_connection, \
         patch("app.agents.conversation_agent.claim_pending_notifications") as mock_claim, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_claim.return_value = [{"id": 1, "pending_notification": "Your F train is delayed."}]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(return_value=final_response)

        agent = ConversationAgent()
        reply = await agent.respond(
            "How do I get from Roosevelt Island to Lex/63?",
            conversation_history=[], anonymous_id="anon-1",
        )

    # Notification first (framed, since it's about a different trip --
    # 2026-12-07 real bug, live-reported: unframed concatenation read as
    # if the leftover notification were part of, or the start of, the
    # current answer), then a separator, then the LLM's own text.
    assert reply == (
        "A quick note about a different trip, unrelated to what you just asked:\n\n"
        "Your F train is delayed.\n\n---\n\nTake the F train — about 30 minutes."
    )
    mock_claim.assert_called_once_with(mock_get_connection.return_value, "anon-1")


@pytest.mark.asyncio
async def test_no_pending_notifications_reply_is_byte_identical_to_llm_text():
    # Exact regression check: with claim_pending_notifications returning []
    # (the common case), the reply must equal *exactly* the LLM's own text,
    # matching Phase 2's pre-existing behavior with zero difference -- same
    # assertion shape as test_respond_calls_plan_route_tool_and_narrates_result.
    fake_tool_use_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    fake_final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Take the F train — about 30 minutes.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.claim_pending_notifications") as mock_claim, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = []
        mock_claim.return_value = []
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[fake_tool_use_response, fake_final_response])

        agent = ConversationAgent()
        reply = await agent.respond("How do I get from Roosevelt Island to Lex/63?", conversation_history=[], anonymous_id="anon-1")

    assert reply == "Take the F train — about 30 minutes."


@pytest.mark.asyncio
async def test_two_pending_notifications_both_appear_in_reply():
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Sure, here's your answer.")],
        usage=_fake_usage(),
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.get_connection"), \
         patch("app.agents.conversation_agent.claim_pending_notifications") as mock_claim, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_claim.return_value = [
            {"id": 1, "pending_notification": "Your F train is delayed."},
            {"id": 2, "pending_notification": "Your Q70 bus was rerouted."},
        ]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(return_value=final_response)

        agent = ConversationAgent()
        reply = await agent.respond("anything", conversation_history=[], anonymous_id="anon-1")

    # Both notification texts must appear; relative order between the two
    # notifications is unconstrained (claim_pending_notifications makes no
    # ordering guarantee), but the LLM's own text must come last.
    assert "Your F train is delayed." in reply
    assert "Your Q70 bus was rerouted." in reply
    assert reply.endswith("Sure, here's your answer.")


@pytest.mark.asyncio
async def test_claim_pending_notifications_called_exactly_once_after_llm_turns():
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 40.7597, "from_lon": -73.9532,
                                   "to_lat": 40.7644, "to_lon": -73.9656})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Here you go.")],
        usage=_fake_usage(),
    )

    # A shared list records call order across both mocks (the file's usual
    # AsyncMock(side_effect=[...]) pattern doesn't by itself let us compare
    # ordering *across two different mocked functions* -- messages.create
    # and claim_pending_notifications -- so a small recorder is the simplest
    # way to assert relative ordering here, in the spirit of this file's
    # existing conventions rather than adding a new mocking dependency).
    call_order = []

    async def fake_create(**kwargs):
        call_order.append("messages.create")
        return plan_route_response if len(call_order) == 1 else final_response

    def fake_claim(conn, anonymous_id):
        call_order.append("claim")
        return []

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.get_connection"), \
         patch("app.agents.conversation_agent.claim_pending_notifications", side_effect=fake_claim) as mock_claim, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = []
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=fake_create)

        agent = ConversationAgent()
        await agent.respond("plan a trip", conversation_history=[], anonymous_id="anon-1")

    mock_claim.assert_called_once()
    # The important behavioral property is single-claim-per-request; this
    # also confirms the claim's single call happened after both
    # messages.create calls resolved, not interleaved before them.
    assert call_order == ["messages.create", "messages.create", "claim"]


@pytest.mark.asyncio
async def test_cost_cap_exceeded_never_claims_a_notification():
    # Regression test for the "claim only after the LLM turn(s) succeed"
    # design decision: if a future edit moved the claim back to the top of
    # respond(), this is the test that would catch it.
    fake_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="irrelevant")],
        usage=_fake_usage(input_tokens=10_000_000),  # $10 of input alone, over the $5 cap
    )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.claim_pending_notifications") as mock_claim, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(return_value=fake_response)

        agent = ConversationAgent()
        with pytest.raises(cost_guard.CostCapExceeded):
            await agent.respond("How do I get from Roosevelt Island to Lex/63?", conversation_history=[], anonymous_id="anon-1")

    mock_claim.assert_not_called()


@pytest.mark.asyncio
async def test_sequential_respond_calls_only_surface_seeded_notification_once(tmp_path, monkeypatch):
    # Real, integration-style test with an actual on-disk sqlite database
    # (not mocked) -- proves respond() is wired to the real atomic
    # claim_pending_notifications primitive, not a non-clearing read or some
    # other broken wiring. Task 1 already fully proved the primitive itself
    # is atomic under real concurrent racers (test_monitoring_db.py); this
    # test doesn't re-litigate that, it only proves this task's own wiring
    # uses it correctly end-to-end via two sequential calls.
    import db as db_module
    from app.models.transit import Itinerary, Leg

    db_path = str(tmp_path / "risk.sqlite3")
    monkeypatch.setattr("app.config.settings.db_path", db_path)
    # This test needs the REAL get_connection/claim_pending_notifications,
    # not the no-op mocks the autouse no_pending_notifications_by_default
    # fixture installs for every other test in this file -- restore the
    # real functions for this test only.
    monkeypatch.setattr("app.agents.conversation_agent.get_connection", db_module.get_connection)
    monkeypatch.setattr(
        "app.agents.conversation_agent.claim_pending_notifications",
        db_module.claim_pending_notifications,
    )

    conn = db_module.get_connection(db_path)
    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[Leg(mode="SUBWAY", route_short_name="F", from_stop_name="Roosevelt Island",
                  to_stop_name="Lex/63", from_stop_id="mtasbwy:R01", to_stop_id="mtasbwy:R02",
                  start_time_ms=0, end_time_ms=1000)],
    )
    conn.execute(
        """
        INSERT INTO monitored_trips (
            anonymous_id, itinerary_snapshot, deadline_ts, status,
            created_at, ttl_expires_at, last_checked_at, pending_notification
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "anon-real", itinerary.model_dump_json(), None, "active",
            "2026-08-30T08:00:00+00:00", "2026-08-30T09:00:00+00:00", None,
            "Your F train is delayed.",
        ),
    )
    conn.commit()
    conn.close()

    def text_only_response():
        return MagicMock(
            stop_reason="end_turn",
            content=[MagicMock(type="text", text="Sure, here's your answer.")],
            usage=_fake_usage(),
        )

    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock), \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(
            side_effect=[text_only_response(), text_only_response()]
        )

        agent = ConversationAgent()
        first_reply = await agent.respond("anything", conversation_history=[], anonymous_id="anon-real")
        second_reply = await agent.respond("anything else", conversation_history=[], anonymous_id="anon-real")

    assert first_reply == (
        "A quick note about a different trip, unrelated to what you just asked:\n\n"
        "Your F train is delayed.\n\n---\n\nSure, here's your answer."
    )
    assert second_reply == "Sure, here's your answer."


@pytest.mark.asyncio
async def test_plan_route_tool_result_carries_real_headsign_and_steps(monkeypatch):
    # Mirrors this file's existing plan_route-dispatch test pattern: can't
    # test LLM prose quality, CAN test the data reaching the LLM is real
    # and present -- same honesty caveat as every other prompt-driven test
    # in this codebase.
    agent = ConversationAgent()
    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="WALK", from_stop_name="2 West Loop Rd", to_stop_name="Roosevelt Island",
                start_time_ms=0, end_time_ms=300000,
                steps=[WalkStep(street_name="Main St", distance_meters=120.5, relative_direction="LEFT")],
            ),
            Leg(
                mode="SUBWAY", route_short_name="F", from_stop_name="Roosevelt Island", to_stop_name="Lex/63 St",
                start_time_ms=300000, end_time_ms=900000, headsign="96 St",
            ),
        ],
    )
    monkeypatch.setattr(agent._otp, "plan_route", AsyncMock(return_value=[itinerary]))

    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("plan_route", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})
        return _text_response("Walk down Main St, then board the F toward 96 St.")

    monkeypatch.setattr(agent, "_create", fake_create)

    await agent.respond("how do I get to Lex/63", [], "anon-1")

    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert "Main St" in tool_result_content
    assert "96 St" in tool_result_content


def test_plan_route_tool_result_includes_a_real_rendered_itinerary_text():
    # Real, live-reported regression (2026-12-09): under this session's
    # now-much-larger SYSTEM_PROMPT, a live reply narrated only the
    # get_risk/reroute commentary and skipped the route's own steps
    # entirely, even though plan_route's real legs were right there in
    # its own tool result. Fix: render the whole itinerary's numbered
    # steps once, deterministically, server-side (_render_itinerary_steps,
    # reusing the same condense_walk_steps the Re-plan Agent's
    # notifications already use for each WALK leg) and give the model a
    # real itinerary_text string instead of raw legs/steps to recompute
    # formatting from. This tests the data reaching the model is real and
    # present -- same honesty caveat as every other prompt-driven test in
    # this codebase; can't unit-test the model's own prose compliance.
    from app.agents.conversation_agent import _itinerary_payload

    itinerary = Itinerary(
        duration_seconds=900,
        legs=[
            Leg(
                mode="WALK", from_stop_name="Origin", to_stop_name="Fresh Pond Rd",
                start_time_ms=0, end_time_ms=300000,
                steps=[
                    WalkStep(street_name="sidewalk", distance_meters=12.8, relative_direction="DEPART", absolute_direction="EAST"),
                    WalkStep(street_name="Fresh Pond Road", distance_meters=78.8, relative_direction="LEFT", absolute_direction="NORTH"),
                ],
            ),
            Leg(mode="BUS", route_short_name="Q58", from_stop_id="MTA_NYCT_Bus_Queens:450150",
                from_stop_name="Fresh Pond Rd", to_stop_id="MTA_NYCT_Bus_Queens:450200",
                to_stop_name="Corona Av", start_time_ms=300000, end_time_ms=900000, headsign="Flushing"),
        ],
    )

    payload = _itinerary_payload(itinerary)
    text = payload["itinerary_text"]

    assert "Fresh Pond Road" in text
    assert "turn left" in text.lower()
    assert "**Q58**" in text
    assert "**Flushing**" in text
    # The arrival step names the real final stop, not a placeholder.
    assert "Arrive at Corona Av" in text


def test_render_itinerary_steps_uses_your_destination_for_a_raw_coordinate_endpoint():
    # Resilience fix: don't guess at OTP's exact placeholder display text
    # for an endpoint that isn't a real GTFS stop (e.g. a street address
    # resolved via find_address/find_place, or the rider's own device
    # location) -- key off to_stop_id being null, the real, guaranteed
    # signal the Leg model itself already carries for this, rather than
    # a fragile string match on whatever OTP happens to name it.
    from app.agents.conversation_agent import _render_itinerary_steps

    itinerary = Itinerary(
        duration_seconds=400,
        legs=[
            Leg(
                mode="WALK", from_stop_id="MTA_NYCT_Subway:D17N", from_stop_name="34 St-Herald Sq",
                to_stop_id=None, to_stop_name="Whatever OTP happens to call this",
                start_time_ms=0, end_time_ms=240000,
                steps=[WalkStep(street_name="7th Ave", distance_meters=50, relative_direction="LEFT")],
            ),
        ],
    )

    text = _render_itinerary_steps(itinerary)

    assert "your destination" in text
    assert "Whatever OTP happens to call this" not in text


def test_render_itinerary_steps_falls_back_to_follow_the_signs_for_unreliable_indoor_steps():
    # Real, live-reported example (2026-12-09): "Head northeast on path,
    # then make a U-turn on path, then bear right on Elevator, then
    # take the elevator on 2, then bear left on path" -- not an LLM
    # hallucination (this whole render is deterministic, computed once
    # here, never by the model), but not backed by a verified dataset
    # either: none of this project's GTFS feeds carry pathways.txt/
    # levels.txt (checked directly), so an ELEVATOR-direction step like
    # this only ever comes from OSM's crowd-sourced indoor tagging,
    # whose own documentation flags connector geometry as a weak point.
    # Falls back to a generic, honest "follow the signs" instruction
    # instead of fake-sounding turn-by-turn specifics.
    from app.agents.conversation_agent import _render_itinerary_steps

    itinerary = Itinerary(
        duration_seconds=720,
        legs=[
            Leg(
                mode="WALK", from_stop_id="x:1", from_stop_name="74 St-Broadway",
                to_stop_id=None, to_stop_name="Destination",
                start_time_ms=0, end_time_ms=720000,
                steps=[
                    WalkStep(street_name="path", distance_meters=30, relative_direction="DEPART", absolute_direction="NORTHEAST"),
                    WalkStep(street_name="path", distance_meters=10, relative_direction="UTURN_RIGHT"),
                    WalkStep(street_name="Elevator", distance_meters=5, relative_direction="SLIGHTLY_RIGHT"),
                    WalkStep(street_name=None, distance_meters=5, relative_direction="ELEVATOR", exit="2"),
                    WalkStep(street_name="path", distance_meters=20, relative_direction="SLIGHTLY_LEFT"),
                ],
            ),
        ],
    )

    text = _render_itinerary_steps(itinerary)

    assert "follow the signs" in text.lower()
    assert "Elevator" not in text
    assert "U-turn" not in text


def test_render_itinerary_steps_labels_a_tram_leg_via_shared_tram_label():
    # A tram leg's route_short_name is always empty in the real GTFS
    # feeds (both AirTrain and the Roosevelt Island Tramway) -- the
    # board step must fall back to the same real feedId-based label
    # get_risk's own transfer-matching already uses (risk_engine.
    # tram_label), not a generic "TRAM" mode string.
    from app.agents.conversation_agent import _render_itinerary_steps

    itinerary = Itinerary(
        duration_seconds=300,
        legs=[
            Leg(
                mode="TRAM", route_short_name=None,
                from_stop_id="JFKAirtrain:S09", from_stop_name="Federal Circle",
                to_stop_id="JFKAirtrain:S01", to_stop_name="Terminal 4",
                start_time_ms=0, end_time_ms=300000, headsign="Terminal 4",
            ),
        ],
    )

    text = _render_itinerary_steps(itinerary)

    assert "**AirTrain**" in text
    assert "Arrive at Terminal 4" in text


def test_render_itinerary_steps_labels_a_rail_leg_via_its_real_branch_name():
    # Real, live-reported regression (2026-12-09): LIRR's routes.txt has
    # no route_short_name column at all, and MNR's has the column but
    # it's empty for every real route (checked directly against both
    # zips) -- so this previously fell through to the raw OTP GraphQL
    # mode enum value ("RAIL") instead of a real route name. Unlike
    # tram/airtrain (whose route_long_name is a per-branch-not-service
    # name), commuter rail's route_long_name IS the real, correct
    # per-leg name ("Long Beach Branch", "Hudson", ...) -- now fetched
    # from OTP and used as the fallback before the raw mode string.
    from app.agents.conversation_agent import _render_itinerary_steps

    itinerary = Itinerary(
        duration_seconds=2400,
        legs=[
            Leg(
                # "LIRR:" -- the real feedId configured in
                # otp_config/build-config.json's transitFeeds list for
                # lirr.zip, confirmed directly against that file.
                mode="RAIL", route_short_name=None, route_long_name="Long Beach Branch",
                from_stop_id="LIRR:237", from_stop_name="Penn Station",
                to_stop_id="LIRR:37", to_stop_name="Long Beach",
                start_time_ms=0, end_time_ms=2400000, headsign="Long Beach",
            ),
        ],
    )

    text = _render_itinerary_steps(itinerary)

    # 2026-12-10 (user): the agency name alone -- "LIRR"/"MNR" -- isn't
    # enough either; it has to be paired with the real branch name so a
    # rider knows both which system AND which branch to board.
    assert "**LIRR [Long Beach Branch]**" in text
    assert "**RAIL**" not in text


def test_render_itinerary_steps_labels_an_mnr_leg_with_the_mnr_prefix():
    # Same fix, the other real commuter rail feed -- "MNR:" is the real
    # feedId configured for mnr.zip in otp_config/build-config.json.
    from app.agents.conversation_agent import _render_itinerary_steps

    itinerary = Itinerary(
        duration_seconds=2400,
        legs=[
            Leg(
                mode="RAIL", route_short_name=None, route_long_name="New Haven",
                from_stop_id="MNR:1", from_stop_name="Grand Central",
                to_stop_id="MNR:40", to_stop_name="New Haven",
                start_time_ms=0, end_time_ms=2400000, headsign="New Haven",
            ),
        ],
    )

    text = _render_itinerary_steps(itinerary)

    assert "**MNR [New Haven]**" in text


def test_render_itinerary_steps_says_get_off_at_for_a_transfer_leg():
    # Real, live-reported gap (2026-12-10): a transit leg that isn't the
    # itinerary's last leg (i.e. every transfer) never said where to get
    # off at all -- the next line jumped straight to "Walk N min to
    # <destination>" with no explicit hand-off. Must hold for every
    # transit mode, not just one -- this itinerary deliberately mixes
    # SUBWAY and BUS legs with a WALK transfer between them.
    from app.agents.conversation_agent import _render_itinerary_steps

    itinerary = Itinerary(
        duration_seconds=1800,
        legs=[
            Leg(
                mode="SUBWAY", route_short_name="F", headsign="Jamaica-179 St",
                from_stop_id="x:1", from_stop_name="Roosevelt Island",
                to_stop_id="x:2", to_stop_name="74 St-Broadway",
                start_time_ms=0, end_time_ms=600000,
            ),
            Leg(
                mode="WALK", from_stop_id="x:2", from_stop_name="74 St-Broadway",
                to_stop_id="x:3", to_stop_name="74 St-Roosevelt Av",
                start_time_ms=600000, end_time_ms=720000,
            ),
            Leg(
                mode="BUS", route_short_name="Q70-SBS", headsign="LaGuardia Airport",
                from_stop_id="x:3", from_stop_name="74 St-Roosevelt Av",
                to_stop_id="x:4", to_stop_name="LaGuardia/Terminal B",
                start_time_ms=720000, end_time_ms=1800000,
            ),
        ],
    )

    text = _render_itinerary_steps(itinerary)

    assert "Board the **F** toward **Jamaica-179 St**, get off at 74 St-Broadway." in text
    # The itinerary's own LAST leg still only gets "Arrive at X" -- never
    # a redundant "get off at X" right before it.
    assert "get off at LaGuardia/Terminal B" not in text
    assert "Arrive at LaGuardia/Terminal B" in text


@pytest.mark.asyncio
async def test_only_the_primary_itinerary_gets_a_rendered_itinerary_text():
    # Real, live-reported regression (2026-12-09): once every itinerary
    # in plan_route's result got its own ready-to-narrate itinerary_text,
    # a reply narrated ALL of them in full ("Route 1"/"Route 2"/"Route
    # 3", each with its own repeated risk citation and reroute offer)
    # instead of the one primary option -- information overload, and a
    # real violation of the "keep answers to 1-3 sentences" guidance.
    # Fix: only itinerary_index 0 gets the pre-rendered text; the others
    # stay real (get_risk/create_monitored_trip can still target them if
    # the rider asks about a specific alternative) but aren't an
    # instant copy-paste to narrate in full. This tests the tool-result
    # data itself, not the model's prose choice -- same honesty caveat
    # as every other prompt-driven test in this file.
    itinerary_a = _fake_itinerary()
    itinerary_b = Itinerary(
        duration_seconds=2400,
        legs=[
            Leg(mode="BUS", route_short_name="Q102", from_stop_name="Roosevelt Island",
                to_stop_name="Jackson Hts", from_stop_id="x:1", to_stop_id="x:2",
                start_time_ms=0, end_time_ms=2400000, headsign="Jackson Heights"),
        ],
    )
    plan_route_response = MagicMock(
        stop_reason="tool_use",
        content=[_tool_use("plan_route", "tool_1", {"from_lat": 0, "from_lon": 0, "to_lat": 0, "to_lon": 0})],
        usage=_fake_usage(),
    )
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="placeholder")],
        usage=_fake_usage(),
    )
    with patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock) as mock_plan, \
         patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls:
        mock_plan.return_value = [itinerary_a, itinerary_b]
        mock_client = mock_anthropic_cls.return_value
        mock_client.messages.create = AsyncMock(side_effect=[plan_route_response, final_response])

        agent = ConversationAgent()
        await agent.respond("plan my trip", conversation_history=[], anonymous_id="anon-1")

    tool_result_message = mock_client.messages.create.call_args_list[1].kwargs["messages"][-1]
    tool_result_content = tool_result_message["content"][0]["content"]
    import json
    payloads = json.loads(tool_result_content)
    assert "itinerary_text" in payloads[0]
    assert "itinerary_text" not in payloads[1]
    # The alternative's real legs are still there for a later targeted
    # get_risk/create_monitored_trip call -- just not pre-formatted.
    assert payloads[1]["legs"][0]["route_short_name"] == "Q102"


# --- Task 3: user_location plumbing -----------------------------------------


@pytest.mark.asyncio
async def test_user_location_injected_into_user_message_not_system_prompt(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        return _text_response("You're near Roosevelt Island.")

    monkeypatch.setattr(agent, "_create", fake_create)

    await agent.respond("where am I", [], "anon-1", user_location={"lat": 40.7597, "lon": -73.9532})

    sent_user_message = captured_messages[0][-1]["content"]
    assert "40.7597" in sent_user_message
    assert "-73.9532" in sent_user_message
    # Never in the cached system block -- that must stay byte-identical
    # across calls regardless of user_location, or prompt caching breaks.
    assert "40.7597" not in SYSTEM_PROMPT


def test_system_prompt_gives_named_place_precedence_over_location_marker():
    # Real incident (2026-11-24 live testing): the frontend attaches a
    # cached device location to every message for its freshness window
    # (by design -- walking-nav design doc Sec2, needed for the mid-trip
    # flows below), not just ones that say "here"/"near me". A user asked
    # "from Cornell Tech to 145 E 57th St" while an earlier, unrelated
    # "near me"-style turn's marker was still fresh; without an explicit
    # precedence rule, nothing told the model the marker belongs to the
    # DEVICE, not to this message, so it used the marker's coordinates
    # instead of resolving "Cornell Tech" -- a real but wrong-origin route.
    # Can't unit-test LLM prose compliance itself (same caveat as every
    # other prompt-driven test in this codebase), only that the rule is
    # actually present in the prompt sent to the model.
    assert "NOT a signal about what THIS" in SYSTEM_PROMPT
    assert "never substitute the marker's coordinates for a place the user actually named" in SYSTEM_PROMPT


def test_system_prompt_redirects_unrelated_questions_to_one_line():
    # User's explicit ask (2026-12-07): an off-topic message should get
    # exactly one redirect line, never engagement with the off-topic
    # content. Can't unit-test LLM prose compliance itself -- only that
    # the instruction and its exact required wording are present.
    assert "I don't understand your question. Please give me your origin and destination." in SYSTEM_PROMPT
    assert "do not engage with it, answer it, or explain that it's off-topic" in SYSTEM_PROMPT


def test_system_prompt_does_not_treat_a_garbled_place_name_as_off_topic():
    # Real bug, live-reported (2026-12-08): "i am going to lga from
    # system2" got the generic off-topic redirect even though it clearly
    # states a destination (LGA) and an attempted origin -- a real trip
    # request, just with one unresolvable place name. The off-topic
    # redirect must never fire just because a NAMED place fails to
    # resolve; that's find_place's own empty-list path. Can't unit-test
    # LLM prose compliance itself -- only that the carve-out instruction
    # is present in the prompt sent to the model.
    assert "system2" in SYSTEM_PROMPT
    assert "ALWAYS on-topic, no matter how unresolvable a name" in SYSTEM_PROMPT


def test_system_prompt_tells_model_to_read_original_destination_from_cancel_result():
    # Real bug, live-reported (2026-12-07): after a hard refresh wiped
    # conversation_history, the model had no grounded way to know "their
    # original destination" for a reroute -- nothing in memory, and
    # cancel_monitored_trip's result didn't supply it either. Can't
    # unit-test LLM prose compliance itself -- only that the instruction
    # pointing at the real, now-present field is in the prompt.
    assert "original_destination" in SYSTEM_PROMPT
    assert "never guess it from context, always read it from this field" in SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_no_user_location_key_when_not_given(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        return _text_response("Sure, where are you headed from?")

    monkeypatch.setattr(agent, "_create", fake_create)

    await agent.respond("plan a trip", [], "anon-1")

    sent_user_message = captured_messages[0][-1]["content"]
    assert "location" not in sent_user_message.lower()


# --- Task 5: find_address tool dispatch -------------------------------------


@pytest.mark.asyncio
async def test_find_address_tool_dispatches_to_geocode_address(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_address", {"address": "2 west loop road manhattan"})
        return _text_response("Found it.")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.geocode_address",
        AsyncMock(return_value={"lat": 40.756552, "lon": -73.955881}),
    )

    await agent.respond("plan from 2 west loop road manhattan", [], "anon-1")

    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert "40.756552" in tool_result_content
    assert "-73.955881" in tool_result_content


@pytest.mark.asyncio
async def test_find_address_tool_passes_through_none_on_no_match(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_address", {"address": "roosevelt island"})
        return _text_response("Couldn't find that — try a stop name?")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr("app.agents.conversation_agent.geocode_address", AsyncMock(return_value=None))

    await agent.respond("plan from roosevelt island the neighborhood", [], "anon-1")

    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert tool_result_content == "null"


# --- find_place tool dispatch (2026-10-17) ----------------------------------


@pytest.mark.asyncio
async def test_find_place_tool_dispatches_to_find_place(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "the zara on 21st st"})
        return _text_response("Found it.")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="Zara, Manhattan"),
    )
    mock_find_place = AsyncMock(return_value=[{"lat": 40.7524053, "lon": -73.9700918, "formatted": "Zara Terrace, Manhattan"}])
    monkeypatch.setattr("app.agents.conversation_agent.find_place", mock_find_place)

    await agent.respond("plan from the zara on 21st st", [], "anon-1")

    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert "40.7524053" in tool_result_content
    assert "Zara Terrace" in tool_result_content
    # find_place's first arg (what's actually geocoded) must be the
    # RESOLVER's rewritten string, not the user's raw wording -- the whole
    # point of the resolver step. Its second arg (what the post-fetch
    # quality check compares candidates against) must be the user's own
    # original wording instead -- see find_place.py's docstring for why.
    mock_find_place.assert_awaited_once_with(
        "Zara, Manhattan", "the zara on 21st st", bias_lat=None, bias_lon=None
    )


@pytest.mark.asyncio
async def test_find_place_tool_forwards_near_lat_lon_when_the_model_supplies_them(monkeypatch):
    # Real gap fixed 2026-11-24: "a pharmacy near me" had no geographic
    # grounding at all -- this proves the model's near_lat/near_lon tool
    # input actually reaches find_place as a proximity bias.
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response(
                "find_place",
                {"query": "a pharmacy near me", "near_lat": 40.7597, "near_lon": -73.9532},
            )
        return _text_response("Found it.")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="pharmacy"),
    )
    mock_find_place = AsyncMock(return_value=[])
    monkeypatch.setattr("app.agents.conversation_agent.find_place", mock_find_place)

    await agent.respond(
        "find a pharmacy near me", [], "anon-1",
        user_location={"lat": 40.7597, "lon": -73.9532},
    )

    mock_find_place.assert_awaited_once_with(
        "pharmacy", "a pharmacy near me", bias_lat=40.7597, bias_lon=-73.9532
    )


@pytest.mark.asyncio
async def test_find_place_defers_to_a_real_gtfs_stop_match_instead_of_geocoding(monkeypatch):
    # Real, live-reported regression (2026-12-14): for "41 Mott Street to
    # LaGuardia Terminal B", turn 1 correctly called find_stop and got the
    # real curbside bus stop (904242, LAGUARDIA/TERMINAL B). On the 'yes'
    # confirmation turn, the model skipped find_stop entirely and called
    # find_place for the SAME exact text instead -- Geoapify's address
    # geocode landed ~780m away at a generic "Operations Building 30,
    # Marine Terminal Road" address, and OTP (correctly, given that input)
    # produced a route that got off a stop early and walked ~12 minutes
    # instead of arriving directly at the real stop. Live-reproduced via
    # repeated real /chat calls against production: this is genuine model
    # tool-choice inconsistency (3 repeat runs of the identical turns all
    # called find_stop correctly), not a deterministic every-time bug --
    # exactly the kind of "prompt wording alone isn't reliable enough"
    # case this file already has precedent for fixing with a code-level
    # gate (candidate_ambiguous, created_trip_this_turn, etc.), not a
    # better-worded prompt. Fix: whenever find_place is dispatched, check
    # the real GTFS stop index for the same query text first -- if it's
    # really a transit stop's name, that's strictly more authoritative
    # than a generic address geocode, and find_place's own Geoapify call
    # (and any error risk from it) is skipped entirely. Uses the real,
    # unmocked get_stop_index() against real GTFS data (same precedent as
    # test_plan_route_allowed_once_a_cross_feed_duplicate_stop_is_confirmed
    # in test_nearest_stop.py's sibling file) to prove this against the
    # real stop data, not a fixture that could drift from it.
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "LaGuardia Terminal B"})
        return _text_response("Found it.")

    monkeypatch.setattr(agent, "_create", fake_create)
    mock_find_place = AsyncMock(return_value=[
        {"lat": 40.7715947, "lon": -73.8850331, "formatted": "LaGuardia Airport Operations Building 30, Marine Terminal Road"},
    ])
    monkeypatch.setattr("app.agents.conversation_agent.find_place", mock_find_place)

    await agent.respond("plan to LaGuardia Terminal B", [], "anon-1")

    mock_find_place.assert_not_awaited()
    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert "904242" in tool_result_content
    assert "LAGUARDIA/TERMINAL B" in tool_result_content
    assert "Marine Terminal Road" not in tool_result_content


@pytest.mark.asyncio
async def test_plan_route_still_proceeds_with_the_confirmed_od_after_find_place_defers(monkeypatch):
    # Direct follow-up to the find_place-defers-to-find_stop fix above:
    # proves the turn doesn't just return the right tool_result for
    # find_place in isolation -- it still goes on to call plan_route with
    # the ORIGIN/DESTINATION THE USER ACTUALLY REQUESTED AND CONFIRMED
    # (41 Mott Street -> the real LAGUARDIA/TERMINAL B stop), unblocked by
    # the confirmation gate, on this exact 'yes' turn where the bug
    # originally fired. Uses the real, unmocked get_stop_index() (same
    # precedent as the test above and
    # test_plan_route_allowed_once_a_cross_feed_duplicate_stop_is_confirmed)
    # so the deferred coordinates are real, not a fixture's guess.
    agent = ConversationAgent()
    captured_messages = []
    history = [
        {"role": "user", "content": "from 41 Mott Street to LaGuardia Terminal B"},
        {"role": "assistant", "content": "Got it -- from 41 Mott Street to LaGuardia Terminal B. Reply YES if this is correct."},
    ]

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_address", {"address": "41 Mott Street, Manhattan"})
        if len(captured_messages) == 2:
            return _tool_use_response("find_place", {"query": "LaGuardia Terminal B"})
        if len(captured_messages) == 3:
            return _tool_use_response("plan_route", {
                "from_lat": 40.715156, "from_lon": -73.998784,
                "to_lat": 40.772845, "to_lon": -73.872477,
            })
        return _text_response("Here's your route.")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.geocode_address",
        AsyncMock(return_value={"lat": 40.715156, "lon": -73.998784}),
    )
    mock_find_place = AsyncMock(return_value=[
        {"lat": 40.7715947, "lon": -73.8850331, "formatted": "LaGuardia Airport Operations Building 30, Marine Terminal Road"},
    ])
    monkeypatch.setattr("app.agents.conversation_agent.find_place", mock_find_place)
    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

    await agent.respond("yes", history, "anon-1")

    mock_find_place.assert_not_awaited()
    mock_plan_route.assert_awaited_once_with(
        from_lat=40.715156, from_lon=-73.998784,
        to_lat=40.772845, to_lon=-73.872477,
    )


# --- Confirmation gate: force no skipping the ask-before-plan step (2026-12-07) ---
# Real bug, live-reproduced during testing: find_place/find_stop returning an
# ambiguous or never-before-shown resolution was sometimes fed straight into
# plan_route in the same turn, skipping the explicit confirm-first step
# SYSTEM_PROMPT already asks for. Prompt wording alone reproduced the skip
# live even with that instruction in place -- these tests exercise the hard,
# code-level gate added instead.


@pytest.mark.asyncio
async def test_plan_route_blocked_when_find_place_result_is_ambiguous(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "Koreatown"})
        if len(captured_messages) == 2:
            return _tool_use_response("plan_route", {
                "from_lat": 40.7476419, "from_lon": -73.9865157,
                "to_lat": 40.773008, "to_lon": -73.872411,
            })
        return _text_response("Which Koreatown location did you mean?")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="Koreatown"),
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.find_place",
        AsyncMock(return_value=[
            {"lat": 40.7476419, "lon": -73.9865157, "formatted": "Manhattan, Koreatown"},
            {"lat": 40.75061, "lon": -73.98768, "formatted": "Koreatown, Midtown West"},
        ]),
    )
    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

    await agent.respond("Koreatown to LaGuardia", [], "anon-1")

    mock_plan_route.assert_not_awaited()
    tool_result_content = captured_messages[2][-1]["content"][0]["content"]
    assert "error" in tool_result_content
    assert "confirm" in tool_result_content.lower()
    assert "origin" in tool_result_content  # the ambiguous side is named


@pytest.mark.asyncio
async def test_plan_route_blocked_on_first_message_even_with_a_single_candidate(monkeypatch):
    # Even an unambiguous single match must still get an explicit confirm
    # round on the very first message -- there's no way the user could
    # have already confirmed anything they've never been shown.
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_stop", {"query": "LaGuardia Terminal C"})
        if len(captured_messages) == 2:
            return _tool_use_response("plan_route", {
                "from_lat": 40.756552, "from_lon": -73.955881,
                "to_lat": 40.770292, "to_lon": -73.864519,
            })
        return _text_response("Did you mean LaGuardia/Terminal C?")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        agent, "_otp",
        MagicMock(plan_route=AsyncMock(return_value=[])),
    )
    with patch("app.routing.nearest_stop.StopIndex.find_by_name", return_value=[
        {"stop_id": "503848", "stop_name": "LAGUARDIA/TERMINAL C", "lat": 40.770292, "lon": -73.864519},
    ]):
        await agent.respond("Cornell Tech to LaGuardia Terminal C", [], "anon-1")

    agent._otp.plan_route.assert_not_awaited()
    tool_result_content = captured_messages[2][-1]["content"][0]["content"]
    assert "error" in tool_result_content
    assert "destination" in tool_result_content


@pytest.mark.asyncio
async def test_plan_route_allowed_for_a_single_candidate_on_a_later_turn(monkeypatch):
    # Same single-candidate resolution as above, but this time it's not
    # the first message -- conversation_history is non-empty, so the user
    # has already had a chance to see and confirm a prior turn's question.
    agent = ConversationAgent()
    captured_messages = []

    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)
    history = [
        {"role": "user", "content": "Cornell Tech to LaGuardia Terminal C"},
        {"role": "assistant", "content": "Did you mean LaGuardia/Terminal C? Reply YES if correct."},
    ]

    async def fake_create_v2(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_stop", {"query": "LaGuardia Terminal C"})
        if len(captured_messages) == 2:
            return _tool_use_response("plan_route", {
                "from_lat": 40.756552, "from_lon": -73.955881,
                "to_lat": 40.770292, "to_lon": -73.864519,
            })
        return _text_response("Here's your route.")

    monkeypatch.setattr(agent, "_create", fake_create_v2)
    with patch("app.routing.nearest_stop.StopIndex.find_by_name", return_value=[
        {"stop_id": "503848", "stop_name": "LAGUARDIA/TERMINAL C", "lat": 40.770292, "lon": -73.864519},
    ]):
        await agent.respond("yes", history, "anon-1")

    mock_plan_route.assert_awaited_once()


@pytest.mark.asyncio
async def test_plan_route_allowed_when_a_fresh_find_place_call_remakes_an_already_confirmed_candidate(monkeypatch):
    # Real, live-reported regression (2026-12-09): "I am going to jfk t4
    # from trader joes" -> "terminal 4 entrance" (narrowed to one
    # candidate, "Terminal 4, JFK Access Road") -> "yes" -- the required
    # fresh-coordinates find_place call on this 'YES' turn re-matched the
    # FULL original multi-candidate batch (main entrance + pickup areas),
    # and the model got re-blocked into asking the same disambiguation
    # question all over again, even after a SYSTEM_PROMPT-only fix asked
    # it to reuse the confirmed wording (live-reproduced the identical
    # loop immediately after that shipped). The assistant's own prior
    # message already named one specific candidate verbatim -- the fix
    # collapses the fresh ambiguous batch down to that one instead of
    # re-surfacing all of them, so plan_route proceeds rather than being
    # blocked again.
    agent = ConversationAgent()
    captured_messages = []
    history = [
        {"role": "user", "content": "I am going to jfk t4 from trader joes on 32nd st"},
        {"role": "assistant", "content": "Did you mean the main entrance or a pick-up area?"},
        {"role": "user", "content": "terminal 4 entrance"},
        {"role": "assistant", "content": "Got it -- to Terminal 4, JFK Access Road. Reply YES if this is correct."},
    ]

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "JFK Terminal 4"})
        if len(captured_messages) == 2:
            return _tool_use_response("plan_route", {
                "from_lat": 40.7447, "from_lon": -73.9826,
                "to_lat": 40.6519, "to_lon": -73.7842,
            })
        return _text_response("Here's your route.")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="JFK Terminal 4"),
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.find_place",
        AsyncMock(return_value=[
            # Real Geoapify formatted strings (2026-12-10 live incident) --
            # ALWAYS carry a trailing ", <city>, <state> <zip>, <country>"
            # that the model's own confirmation text never repeats. A first
            # version of this test used shortened fixtures without that
            # boilerplate, which happened to pass even with the real bug
            # still in place (the bug only ever manifested against the
            # genuine Geoapify response shape) -- these are the real strings
            # from the live incident's logs.
            {"lat": 40.6519, "lon": -73.7842, "formatted": "Terminal 4, JFK Access Road, New York, NY 11430, United States of America"},
            {"lat": 40.6498, "lon": -73.7881, "formatted": "Terminal 4 Pick-Up B, JFK Access Road, New York, NY 11430, United States of America"},
            {"lat": 40.6502, "lon": -73.7875, "formatted": "Terminal 4 Pick-Up C, JFK Access Road, New York, NY 11430, United States of America"},
        ]),
    )
    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

    await agent.respond("yes", history, "anon-1")

    mock_plan_route.assert_awaited_once()


@pytest.mark.asyncio
async def test_plan_route_allowed_repeatedly_across_many_yes_turns_with_real_geoapify_boilerplate(monkeypatch):
    # Real, live-reported incident (2026-12-10): this exact scenario (JFK
    # Terminal 4's real 4-candidate geocoder response, always suffixed
    # with ", New York, NY 11430, United States of America") caused a
    # genuine INFINITE loop in production -- plan_route was blocked on
    # every single turn, no matter how many times the user replied YES,
    # because the collapse fix shipped in 9aa756e matched on the FULL
    # formatted string (never found, since the model never echoes the
    # city/state/zip/country suffix). Fixed by matching on just the
    # leading comma-segment instead. This test calls respond() twice in a
    # row (simulating two consecutive YES replies) to prove it's not a
    # one-shot fluke.
    agent = ConversationAgent()
    history = [
        {"role": "user", "content": "im going to jfk t4 from cvs on 32nd st"},
        {"role": "assistant", "content": "Got one match for the CVS, but multiple options for JFK Terminal 4. Which terminal entrance did you mean?"},
        {"role": "user", "content": "main entrance"},
        {"role": "assistant", "content": "Got it -- from 49 West 32nd Street to Terminal 4, JFK Access Road. Reply YES if this is correct."},
    ]
    find_place_mock = AsyncMock(return_value=[
        {"lat": 40.6439222, "lon": -73.7824099, "formatted": "Terminal 4, JFK Access Road, New York, NY 11430, United States of America"},
        {"lat": 40.644705, "lon": -73.7824977, "formatted": "Terminal 4 Pick-Up C, JFK Access Road, New York, NY 11430, United States of America"},
        {"lat": 40.6448617, "lon": -73.7819157, "formatted": "Terminal 4 Pick-Up D, JFK Access Road, New York, NY 11430, United States of America"},
    ])
    monkeypatch.setattr("app.agents.conversation_agent.find_place", find_place_mock)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="Terminal 4, JFK Access Road"),
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.geocode_address",
        AsyncMock(return_value={"lat": 40.747738, "lon": -73.986849}),
    )

    for _ in range(2):
        captured_messages = []

        async def fake_create(messages, _captured=captured_messages):
            _captured.append(messages)
            if len(_captured) == 1:
                return _tool_use_response("find_address", {"address": "49 West 32nd Street, Manhattan"})
            if len(_captured) == 2:
                return _tool_use_response("find_place", {"query": "Terminal 4, JFK Access Road"})
            if len(_captured) == 3:
                return _tool_use_response("plan_route", {
                    "from_lat": 40.747738, "from_lon": -73.986849,
                    "to_lat": 40.6439222, "to_lon": -73.7824099,
                })
            return _text_response("Here's your route.")

        monkeypatch.setattr(agent, "_create", fake_create)
        mock_plan_route = AsyncMock(return_value=[])
        monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

        await agent.respond("yes", history, "anon-1")

        mock_plan_route.assert_awaited_once()


@pytest.mark.asyncio
async def test_plan_route_still_blocked_when_the_fresh_candidates_dont_match_anything_already_shown(monkeypatch):
    # The collapse above must never fire on a genuinely new ambiguity --
    # only when exactly one of the fresh candidates' real display text
    # was already shown verbatim in the assistant's own prior message.
    agent = ConversationAgent()
    captured_messages = []
    history = [
        {"role": "assistant", "content": "Did you mean the Zara at 222 Broadway?"},
    ]

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "Koreatown"})
        if len(captured_messages) == 2:
            return _tool_use_response("plan_route", {
                "from_lat": 40.7476419, "from_lon": -73.9865157,
                "to_lat": 40.773008, "to_lon": -73.872411,
            })
        return _text_response("Which Koreatown location did you mean?")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="Koreatown"),
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.find_place",
        AsyncMock(return_value=[
            {"lat": 40.7476419, "lon": -73.9865157, "formatted": "Manhattan, Koreatown"},
            {"lat": 40.75061, "lon": -73.98768, "formatted": "Koreatown, Midtown West"},
        ]),
    )
    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

    await agent.respond("Koreatown to LaGuardia", history, "anon-1")

    mock_plan_route.assert_not_awaited()


@pytest.mark.asyncio
async def test_plan_route_allowed_when_coordinates_match_the_user_location_marker(monkeypatch):
    # The device-location marker is already exact -- it must never be
    # blocked by this gate, even on the very first message.
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("plan_route", {
                "from_lat": 40.7597, "from_lon": -73.9532,
                "to_lat": 40.773008, "to_lon": -73.872411,
            })
        return _text_response("Here's your route.")

    monkeypatch.setattr(agent, "_create", fake_create)
    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

    await agent.respond(
        "plan a route from here", [], "anon-1",
        user_location={"lat": 40.7597, "lon": -73.9532},
    )

    mock_plan_route.assert_awaited_once()


@pytest.mark.asyncio
async def test_plan_route_allowed_once_a_cross_feed_duplicate_stop_is_confirmed(monkeypatch):
    # Real, live-reported regression (2026-12-14): "from 41 Mott Street to
    # LaGuardia Airport/Terminal B" -> user confirms with "yes" -> instead
    # of calling plan_route, the agent re-asked the SAME confirmation
    # ("Just to confirm -- ... Did you mean LAGUARDIA AIRPORT/TERMINAL B?")
    # forever. Root cause: the MTA's real bus GTFS repeats this exact
    # border stop (same stop_id, name, and coordinates) in both
    # bus_manhattan.zip and bus_queens.zip, so find_by_name's real,
    # unmocked result for this query was TWO identical entries, which the
    # candidate_ambiguous gate (len(points) > 1) treated as a permanent,
    # unresolvable ambiguity no "yes" could ever clear. Fixed by deduping
    # identical cross-feed stops in StopIndex.from_gtfs_zips (see
    # test_nearest_stop.py) -- this test exercises the real, unmocked
    # get_stop_index() against the real GTFS data to prove the fix holds
    # end to end, not just at the unit level.
    agent = ConversationAgent()
    captured_messages = []
    history = [
        {"role": "user", "content": "from 41 Mott Street to LaGuardia Airport/Terminal B"},
        {"role": "assistant", "content": "Got it -- from 41 Mott Street to LaGuardia Airport/Terminal B. Reply YES if this is correct."},
    ]

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_address", {"address": "41 Mott Street, Manhattan"})
        if len(captured_messages) == 2:
            return _tool_use_response("find_stop", {"query": "LaGuardia Airport Terminal B"})
        if len(captured_messages) == 3:
            return _tool_use_response("plan_route", {
                "from_lat": 40.7161, "from_lon": -73.9977,
                "to_lat": 40.773042, "to_lon": -73.872651,
            })
        return _text_response("Here's your route.")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.geocode_address",
        AsyncMock(return_value={"lat": 40.7161, "lon": -73.9977}),
    )
    mock_plan_route = AsyncMock(return_value=[])
    monkeypatch.setattr(agent._otp, "plan_route", mock_plan_route)

    await agent.respond("yes", history, "anon-1")

    mock_plan_route.assert_awaited_once()


@pytest.mark.asyncio
async def test_find_place_tool_passes_through_none_on_no_match(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "somewhere nonexistent"})
        return _text_response("Couldn't find that — try a stop name or address?")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description",
        AsyncMock(return_value="somewhere nonexistent"),
    )
    monkeypatch.setattr("app.agents.conversation_agent.find_place", AsyncMock(return_value=[]))

    await agent.respond("plan from somewhere nonexistent", [], "anon-1")

    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert tool_result_content == "[]"


@pytest.mark.asyncio
async def test_find_place_tool_surfaces_multiple_candidates(monkeypatch):
    agent = ConversationAgent()
    captured_messages = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("find_place", {"query": "zara"})
        return _text_response("Which one did you mean?")

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(
        "app.agents.conversation_agent.resolve_location_description", AsyncMock(return_value="Zara, Manhattan")
    )
    monkeypatch.setattr(
        "app.agents.conversation_agent.find_place",
        AsyncMock(return_value=[
            {"lat": 40.7110715, "lon": -74.0086261, "formatted": "Zara, 222 Broadway, Manhattan"},
            {"lat": 40.7743876, "lon": -73.9825127, "formatted": "Zara, 1963 Broadway, Manhattan"},
        ]),
    )

    await agent.respond("plan from zara", [], "anon-1")

    tool_result_content = captured_messages[1][-1]["content"][0]["content"]
    assert "222 Broadway" in tool_result_content
    assert "1963 Broadway" in tool_result_content


# --- Task 6: mid-trip destination change ------------------------------------


@pytest.mark.asyncio
async def test_destination_change_cancels_trip_before_replanning(monkeypatch):
    import json

    agent = ConversationAgent()
    captured_messages = []
    tool_call_order = []

    async def fake_create(messages):
        captured_messages.append(messages)
        if len(captured_messages) == 1:
            return _tool_use_response("cancel_monitored_trip", {})
        if len(captured_messages) == 2:
            return _tool_use_response("plan_route", {"from_lat": 40.76, "from_lon": -73.95, "to_lat": 40.77, "to_lon": -73.96})
        return _text_response("Okay, rerouting you.")

    def fake_cancel(tool_input, anonymous_id):
        tool_call_order.append("cancel_monitored_trip")
        return json.dumps({"cancelled": True, "trip_id": 1})

    monkeypatch.setattr(agent, "_create", fake_create)
    monkeypatch.setattr(agent, "_handle_cancel_monitored_trip", fake_cancel)
    monkeypatch.setattr(agent._otp, "plan_route", AsyncMock(return_value=[]))

    await agent.respond(
        "actually take me to Lex/63 instead", [], "anon-1",
        user_location={"lat": 40.76, "lon": -73.95},
    )

    assert tool_call_order == ["cancel_monitored_trip"]


# --- Feedback Triage Agent (2026-11-06) -------------------------------------


@pytest.mark.asyncio
async def test_captured_feedback_returns_thank_you_without_calling_the_llm():
    with (
        patch(
            "app.agents.conversation_agent.feedback.claim_awaiting_feedback_response",
            return_value={"id": 42, "raw_text": "the bus was late"},
        ),
        patch("app.agents.conversation_agent.triage_feedback", new_callable=AsyncMock),
        patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls,
        patch("app.agents.conversation_agent.ensure_otp_awake", new_callable=AsyncMock) as mock_wake,
    ):
        agent = ConversationAgent()
        reply = await agent.respond("the bus was late", conversation_history=[], anonymous_id="anon-1")
        await asyncio.sleep(0)  # let the fire-and-forget triage task run

    from app.agents.conversation_agent import FEEDBACK_THANK_YOU_REPLY
    assert reply == FEEDBACK_THANK_YOU_REPLY
    mock_anthropic_cls.return_value.messages.create.assert_not_called()
    mock_wake.assert_not_called()  # short-circuits before the OTP wake-trigger too


@pytest.mark.asyncio
async def test_captured_feedback_triggers_background_triage():
    with (
        patch(
            "app.agents.conversation_agent.feedback.claim_awaiting_feedback_response",
            return_value={"id": 42, "raw_text": "the bus was late"},
        ),
        patch("app.agents.conversation_agent.triage_feedback", new_callable=AsyncMock) as mock_triage,
    ):
        agent = ConversationAgent()
        await agent.respond("the bus was late", conversation_history=[], anonymous_id="anon-1")
        await asyncio.sleep(0)  # let the fire-and-forget task run

    mock_triage.assert_awaited_once_with(42)


@pytest.mark.asyncio
async def test_background_triage_failure_is_logged_not_raised(caplog):
    with (
        patch(
            "app.agents.conversation_agent.feedback.claim_awaiting_feedback_response",
            return_value={"id": 42, "raw_text": "the bus was late"},
        ),
        patch("app.agents.conversation_agent.triage_feedback", new_callable=AsyncMock, side_effect=RuntimeError("boom")),
    ):
        agent = ConversationAgent()
        reply = await agent.respond("the bus was late", conversation_history=[], anonymous_id="anon-1")
        await asyncio.sleep(0)  # let the fire-and-forget task run and raise internally

    from app.agents.conversation_agent import FEEDBACK_THANK_YOU_REPLY
    assert reply == FEEDBACK_THANK_YOU_REPLY  # the rider still gets their thank-you regardless
    assert "feedback triage failed" in caplog.text


@pytest.mark.asyncio
async def test_feedback_ask_is_appended_when_a_prompt_is_claimed():
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Sure, here's your answer.")],
        usage=_fake_usage(),
    )
    with (
        patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock),
        patch(
            "app.agents.conversation_agent.feedback.claim_unasked_feedback_prompt",
            return_value={"id": 1, "trip_id": 5},
        ),
        patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls,
    ):
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("anything", conversation_history=[], anonymous_id="anon-1")

    from app.agents.conversation_agent import FEEDBACK_REQUEST_TEXT
    assert FEEDBACK_REQUEST_TEXT in reply
    assert reply.endswith("Sure, here's your answer.")


@pytest.mark.asyncio
async def test_feedback_ask_is_framed_as_unrelated_to_the_current_answer():
    # Real bug, live-reported (2026-12-07): a feedback ask for a trip that
    # just ended was glued directly onto the front of the reply to a
    # completely unrelated new question ("plan a route to LaGuardia
    # Terminal C"), with nothing distinguishing the two -- it read as if
    # the feedback ask were the start of, or part of, the new answer.
    # Same root cause and same fix as the pending-notification framing
    # above -- just a different source of prepended text.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Here's your fastest route to LaGuardia Terminal C.")],
        usage=_fake_usage(),
    )
    with (
        patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock),
        patch(
            "app.agents.conversation_agent.feedback.claim_unasked_feedback_prompt",
            return_value={"id": 1, "trip_id": 5},
        ),
        patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls,
    ):
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("plan a route to LaGuardia Terminal C", conversation_history=[], anonymous_id="anon-1")

    from app.agents.conversation_agent import FEEDBACK_REQUEST_TEXT
    assert reply == (
        "A quick note about a different trip, unrelated to what you just asked:\n\n"
        f"{FEEDBACK_REQUEST_TEXT}\n\n---\n\nHere's your fastest route to LaGuardia Terminal C."
    )


@pytest.mark.asyncio
async def test_no_feedback_ask_appended_when_nothing_is_claimed():
    # The autouse no_pending_notifications_by_default fixture already
    # defaults claim_unasked_feedback_prompt to None -- this just makes
    # the "no ask" case an explicit, named regression check.
    final_response = MagicMock(
        stop_reason="end_turn",
        content=[MagicMock(type="text", text="Sure, here's your answer.")],
        usage=_fake_usage(),
    )
    with (
        patch("app.agents.conversation_agent.OTPClient.plan_route", new_callable=AsyncMock),
        patch("app.agents.conversation_agent.AsyncAnthropic") as mock_anthropic_cls,
    ):
        mock_anthropic_cls.return_value.messages.create = AsyncMock(return_value=final_response)
        agent = ConversationAgent()
        reply = await agent.respond("anything", conversation_history=[], anonymous_id="anon-1")

    assert reply == "Sure, here's your answer."
