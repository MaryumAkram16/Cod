"""Regression tests: a case only closes as delivered on clear, positive evidence."""
import pytest

import agent


@pytest.mark.parametrize("text", [
    "Delivered",
    "Parcel delivered to buyer at 3pm",
    "Delivered on second attempt",
    "Buyer received the parcel",
    "Handed over to customer",
    "POD uploaded",
    "Parcel mil gaya, shukriya",
    "deliver ho gaya",
    "پارسل مل گیا",
])
def test_positive_delivery(text):
    assert agent.delivery_status(text) == "delivered"


@pytest.mark.parametrize("text", [
    "Not delivered",
    "not delivered - customer unavailable",
    "Parcel NOT delivered",
    "Shipment was not delivered",
    "has not been delivered yet",
    "Couldn't deliver, no answer",
    "Failed to deliver",
    "Delivery failed",
    "Undelivered",
    "Re-attempt unsuccessful",
    "Customer refused again",
    "Returned to origin",
    "I haven't received it",
    "parcel nahi mila",
    "received nahi hua",
    "Never received the parcel",
])
def test_negated_or_failed(text):
    assert agent.delivery_status(text) == "not_delivered"


@pytest.mark.parametrize("text", [
    "",
    "Rider will deliver tomorrow",
    "Out for delivery",
    "Delivery scheduled for Friday",
    "Received at hub",
    "Parcel received at warehouse",
    "Was it delivered?",
    "Please confirm delivered",
    "Rider says maybe delivered",
    "Delivered after a failed first attempt",
    "Rider called",
    "ok",
])
def test_ambiguous(text):
    assert agent.delivery_status(text) == "unclear"


def ctx(stage, events, attempts=1, follow_up_due=False):
    return {"id": 1, "tracking_ref": "T-1", "courier_status": "Customer unavailable", "seller_note": "",
            "stage": stage, "follow_up_at": None, "follow_up_due": follow_up_due, "attempts": attempts,
            "reminders": 0, "new_reply": any(e["kind"] in ("buyer_reply", "courier_update") for e in events),
            "events": events, "now": "2026-12-01 10:00:00"}


def ev(i, kind, text):
    return {"id": i, "kind": kind, "text": text, "at": "2026-12-01 09:00:00"}


ACTION = ev(1, "action", "Approved: Book a re-attempt → Re-attempt requested")


@pytest.fixture(autouse=True)
def no_gemini(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)


def plan(c):
    return agent.analyze(c)["next_step"]


def test_rules_close_on_clear_delivery():
    assert plan(ctx("reattempt_requested", [ACTION, ev(2, "courier_update", "Delivered to buyer")])) == "close_resolved"


@pytest.mark.parametrize("text", ["Not delivered", "not delivered, customer unavailable", "Couldn't deliver"])
def test_rules_never_close_on_negated_update(text):
    step = plan(ctx("reattempt_requested", [ACTION, ev(2, "courier_update", text)]))
    assert step == "ask_buyer"


def test_rules_negated_update_at_limit_returns():
    step = plan(ctx("reattempt_requested", [ACTION, ev(2, "courier_update", "not delivered")], attempts=2))
    assert step == "recommend_return"


@pytest.mark.parametrize("text", ["Out for delivery", "Received at hub", "Delivered?"])
def test_rules_query_courier_on_ambiguous_update(text):
    assert plan(ctx("reattempt_requested", [ACTION, ev(2, "courier_update", text)])) == "query_courier"


def test_rules_close_from_awaiting_courier():
    c = ctx("awaiting_courier", [ev(1, "action", "Approved: Query the courier"), ev(2, "courier_update", "Delivered")])
    assert plan(c) == "close_resolved"


def test_rules_buyer_confirms_receipt():
    c = ctx("awaiting_buyer", [ev(1, "action", "Approved: Ask the buyer"), ev(2, "buyer_reply", "parcel mil gaya, thanks")])
    assert plan(c) == "close_resolved"


def test_rules_old_delivery_claim_superseded():
    events = [ev(1, "courier_update", "Delivered"), ACTION, ev(3, "courier_update", "not delivered")]
    assert plan(ctx("reattempt_requested", events)) == "ask_buyer"


@pytest.mark.parametrize("reply", ["Please don't deliver", "nahi, kal bhej do", "no, send it friday"])
def test_rules_mixed_buyer_reply_is_not_a_reattempt(reply):
    c = ctx("awaiting_buyer", [ev(1, "action", "Approved: Ask the buyer"), ev(2, "buyer_reply", reply)], attempts=0)
    assert plan(c) == "ask_buyer"


GEMINI_CLOSE = {"next_step": "close_resolved", "priority": "low", "reasoning": "Courier says delivered.",
                "known_facts": [], "uncertain": [], "contradiction": "", "buyer_intent": "none",
                "buyer_message_en": "", "buyer_message_ur": "", "courier_message": "", "follow_up_hours": 0}


@pytest.mark.parametrize("text", ["Not delivered", "Out for delivery", "Received at hub", "Delivered?"])
def test_guard_blocks_close_without_positive_evidence(text):
    with pytest.raises(agent.AgentError, match="does not confirm delivery"):
        agent.guard(GEMINI_CLOSE, ctx("reattempt_requested", [ACTION, ev(2, "courier_update", text)]), "gemini")


def test_guard_blocks_close_with_no_evidence():
    with pytest.raises(agent.AgentError, match="confirming delivery"):
        agent.guard(GEMINI_CLOSE, ctx("reattempt_requested", [ACTION]), "gemini")


def test_guard_uses_latest_evidence():
    events = [ACTION, ev(2, "courier_update", "Delivered"), ev(3, "buyer_reply", "I have not received anything")]
    with pytest.raises(agent.AgentError):
        agent.guard(GEMINI_CLOSE, ctx("reattempt_requested", events), "gemini")


def test_guard_allows_close_on_clear_delivery():
    plan_, checks = agent.guard(GEMINI_CLOSE, ctx("reattempt_requested", [ACTION, ev(2, "courier_update", "Delivered to buyer")]), "gemini")
    assert plan_["stage_after"] == "resolved"
    assert "The latest update clearly confirms delivery" in checks
