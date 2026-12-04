"""COD Resolve case agent.

A tool-using agent that works one failed-delivery case through its lifecycle:

    new -> awaiting_buyer / awaiting_courier -> reattempt_requested -> resolved | returned

Each run is a loop. Gemini decides which tools to call (read the case and its timeline,
look up what the courier status means, read the seller's policy, check follow-up timing),
reads the results, and finally calls `submit_plan` with one next step, the messages to
send and when to follow up. Deterministic guardrails then check the plan against the
current stage, the evidence in the timeline and the seller policy. The seller approves
every plan before the case moves. If Gemini is unavailable, a rule-based planner that
follows the same lifecycle takes over, so the workflow never stops.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE = "https://generativelanguage.googleapis.com/v1beta"
API = BASE + "/models/{}:generateContent"
PREFERRED = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")  # tested working; others are backups
FALLBACK_MODELS = ["gemini-flash-latest", "gemini-3-flash", "gemini-2.5-flash", "gemini-flash-lite-latest"]
MODEL = PREFERRED or "auto"
MAX_TURNS = 7
DEADLINE = 35  # seconds for one agent run, all attempts together
CALL_TIMEOUT = 20  # seconds for one Gemini request
COOLDOWN = 60  # seconds to skip Gemini after it reports the key's quota is used up (limits are per minute or per day)
_cooldown = {}
_working = {"model": None}
_cache = {"list": None}

# ---------------------------------------------------------------- domain rules

POLICY = {
    "max_reattempts": 2,
    "follow_up_hours": 24,
    "reminder_limit": 2,
    "tone": "Polite, short WhatsApp messages. Ask, never accuse. No links, prices or guaranteed dates.",
    "returns": "Recommend return to origin only if the buyer cancels or the re-attempt limit is reached.",
}

STATUS_RULES = {
    "customer refused": {
        "meaning": "Rider recorded that the buyer refused the parcel at the door or on the phone.",
        "evidence_from_courier": "Usually none attached to the scan. Call logs or rider remarks must be requested.",
        "verify": "Not confirmed yet. Ask the buyer what happened, and ask the courier for proof of the attempt (call log or rider remarks).",
    },
    "address incomplete": {
        "meaning": "Rider could not locate the address with the details given.",
        "evidence_from_courier": "Scan only; the missing part of the address is rarely specified.",
        "verify": "Get the full address and a nearby landmark from the buyer, then share it with the courier.",
    },
    "customer unavailable": {
        "meaning": "Rider says the buyer could not be reached or was not at the address.",
        "evidence_from_courier": "Scan only; whether the rider called is unknown.",
        "verify": "Ask the buyer when they will be available, and ask the courier whether the rider called.",
    },
}

STAGES = {
    "new": "New",
    "awaiting_buyer": "Waiting for buyer",
    "awaiting_courier": "Waiting for courier",
    "reattempt_requested": "Re-attempt requested",
    "resolved": "Resolved",
    "returned": "Returned to origin",
}

NEXT_STEPS = {
    "ask_buyer": ("Ask the buyer", "awaiting_buyer"),
    "confirm_address": ("Confirm the delivery address", "awaiting_buyer"),
    "query_courier": ("Query the courier", "awaiting_courier"),
    "ask_buyer_and_query_courier": ("Ask the buyer and query the courier", "awaiting_buyer"),
    "send_reminder": ("Send a follow-up reminder", None),  # stage unchanged
    "request_reattempt": ("Book a re-attempt with the courier", "reattempt_requested"),
    "close_resolved": ("Close the case as delivered", "resolved"),
    "recommend_return": ("Approve return to origin", "returned"),
    "wait": ("Wait for a reply", None),
}

ALLOWED = {
    "new": {"ask_buyer", "confirm_address", "query_courier", "ask_buyer_and_query_courier"},
    "awaiting_buyer": {"send_reminder", "request_reattempt", "recommend_return", "confirm_address", "ask_buyer", "query_courier", "close_resolved", "wait"},
    "awaiting_courier": {"send_reminder", "ask_buyer", "request_reattempt", "query_courier", "recommend_return", "close_resolved", "wait"},
    "reattempt_requested": {"close_resolved", "send_reminder", "query_courier", "ask_buyer", "recommend_return", "request_reattempt", "wait"},
}

# ---------------------------------------------------------------- delivery evidence
# A case may only close as delivered on positive evidence. Negated ("not delivered",
# "nahi mila"), failed, pending ("out for delivery", "will deliver") or otherwise
# ambiguous ("received at hub", questions) updates never count as delivery.

_DELIVERED = re.compile(
    r"\b(?:delivered|delivery\s+(?:was\s+|is\s+|has\s+been\s+)?(?:done|complete|completed|successful)"
    r"|received|handed\s+over|pod|proof\s+of\s+delivery|got\s+(?:it|the\s+parcel|my\s+parcel|the\s+order)"
    r"|mil\s+(?:gaya|gya|gayi|gai)|mila|deliver\s+(?:ho\s+gaya|hogaya|ho\s+gya|hua))\b"
    r"|موصول|وصول|مل\s+گیا|ڈیلیور\s+ہو\s+گیا", re.I)
_NEG_BEFORE = re.compile(
    r"\b(?:not|never|no|nahi|nahin|nhi|na|didn'?t|did\s+not|hasn'?t|has\s+not|haven'?t|have\s+not|hadn'?t"
    r"|wasn'?t|was\s+not|isn'?t|is\s+not|weren'?t|couldn'?t|could\s+not|can'?t|cannot|unable\s+to"
    r"|failed\s+to|yet\s+to)\b|نہیں", re.I)
_NEG_AFTER = re.compile(r"^\W*(?:nahi|nahin|nhi|na|not)\b|^\W*نہیں", re.I)
_FAILED = re.compile(
    r"\b(?:undelivered|undeliverable|failed|unsuccessful|unable|couldn'?t|could\s+not|refused|returned"
    r"|return\s+to\s+origin|rto|unavailable|not\s+available|no\s+answer|not\s+reachable|nahi\s+mila"
    r"|nahi\s+hua|cancel(?:led|ed)?)\b|نہیں", re.I)
_PENDING = re.compile(
    r"\?|\b(?:will|to\s+be|out\s+for\s+delivery|pending|scheduled|rescheduled|tomorrow|expected|in\s+transit"
    r"|on\s+the\s+way|dispatched|hub|warehouse|facility|branch|origin|maybe|probably|not\s+sure|confirm)\b", re.I)


def delivery_status(text):
    """Classify a buyer reply or courier update: 'delivered', 'not_delivered' or 'unclear'."""
    t = " ".join(str(text or "").lower().split())
    hits = list(_DELIVERED.finditer(t))
    for m in hits:
        if _NEG_BEFORE.search(t[max(0, m.start() - 25):m.start()]) or _NEG_AFTER.search(t[m.end():m.end() + 12]):
            return "not_delivered"
    if _FAILED.search(t):
        # "Delivered after a failed first attempt" mixes signals: ask, don't act on either.
        return "unclear" if hits else "not_delivered"
    if not hits or _PENDING.search(t):
        return "unclear"
    return "delivered"


def latest_evidence(ctx):
    """The newest buyer reply or courier update in the timeline, or None."""
    return next((e for e in reversed(ctx["events"]) if e["kind"] in ("buyer_reply", "courier_update")), None)


def new_since_last_action(ctx, kind):
    """The newest event of `kind` logged after the last approved action, or None."""
    for e in reversed(ctx["events"]):
        if e["kind"] == "action":
            return None
        if e["kind"] == kind:
            return e
    return None


NEEDS_BUYER_MSG = {"ask_buyer", "confirm_address", "ask_buyer_and_query_courier"}
NEEDS_COURIER_MSG = {"query_courier", "ask_buyer_and_query_courier", "request_reattempt", "recommend_return"}
PRIORITIES = ("high", "medium", "low")

# ---------------------------------------------------------------- tools


def tool_read_case(ctx, _args):
    return {
        "tracking_ref": ctx["tracking_ref"],
        "courier_status": ctx["courier_status"],
        "seller_note": ctx["seller_note"] or "(none)",
        "stage": ctx["stage"],
        "reattempts_requested": ctx["attempts"],
        "reminders_sent_in_this_stage": ctx["reminders"],
        "timeline": [{"when": e["at"], "type": e["kind"], "text": e["text"]} for e in ctx["events"][-12:]],
        "latest_delivery_signal": delivery_status(latest_evidence(ctx)["text"]) if latest_evidence(ctx) else "none",
    }


def tool_lookup_courier_status(ctx, args):
    asked = re.sub(r"[^a-z ]", "", str(args.get("status") or "").lower()).strip()
    for key in (asked, ctx["courier_status"].lower()):
        match = next((v for k, v in STATUS_RULES.items() if k == key or (key and k in key)), None)
        if match:
            return {"status": key, **match}
    return {"meaning": "Unknown status", "verify": "Ask the buyer."}


def tool_get_seller_policy(ctx, _args):
    return POLICY


def tool_check_follow_up(ctx, _args):
    return {
        "follow_up_due": ctx["follow_up_due"],
        "follow_up_at": ctx["follow_up_at"],
        "now": ctx["now"],
        "new_reply_since_last_action": ctx["new_reply"],
        "reminders_sent_in_this_stage": ctx["reminders"],
        "reminder_limit": POLICY["reminder_limit"],
    }


TOOLS = {
    "read_case": (tool_read_case, "Read the case: courier status, seller note, current stage, re-attempts so far and the timeline of actions, buyer replies and courier updates."),
    "lookup_courier_status": (tool_lookup_courier_status, "Look up what a courier status means, what evidence the courier usually provides, and how to verify it."),
    "get_seller_policy": (tool_get_seller_policy, "Read the seller's policy: re-attempt limit, follow-up timing, reminder limit, tone and return rules."),
    "check_follow_up": (tool_check_follow_up, "Check whether a follow-up is due now and whether a new reply arrived since the last approved action."),
}

PLAN_PARAMS = {
    "type": "OBJECT",
    "properties": {
        "next_step": {"type": "STRING", "enum": list(NEXT_STEPS)},
        "priority": {"type": "STRING", "enum": list(PRIORITIES)},
        "reasoning": {"type": "STRING", "description": "1-2 sentences tied to evidence from the tools."},
        "known_facts": {"type": "ARRAY", "items": {"type": "STRING"}},
        "uncertain": {"type": "ARRAY", "items": {"type": "STRING"}},
        "contradiction": {"type": "STRING", "description": "Conflict between sources in one sentence, or empty."},
        "buyer_intent": {"type": "STRING", "enum": ["none", "wants_delivery", "cancel", "unclear", "address_given"],
                         "description": "What the latest buyer reply means, or none if there is no reply."},
        "buyer_message_en": {"type": "STRING", "description": "Message to the buyer in English, or empty if none is needed."},
        "buyer_message_ur": {"type": "STRING", "description": "Same message in Urdu script, or empty."},
        "courier_message": {"type": "STRING", "description": "Message to the courier, or empty if none is needed."},
        "follow_up_hours": {"type": "INTEGER", "description": "Hours until the next follow-up check (1-72)."},
    },
    "required": ["next_step", "priority", "reasoning", "known_facts", "uncertain", "contradiction",
                 "buyer_intent", "buyer_message_en", "buyer_message_ur", "courier_message", "follow_up_hours"],
}


def declarations():
    decls = [{"name": n, "description": d, "parameters": {"type": "OBJECT", "properties": {}}} for n, (_, d) in TOOLS.items()]
    decls[1]["parameters"] = {"type": "OBJECT", "properties": {"status": {"type": "STRING", "description": "The exact courier_status from read_case, e.g. Customer refused."}}}
    decls.append({"name": "submit_plan", "description": "Submit the final plan for this case. Call this exactly once, last.", "parameters": PLAN_PARAMS})
    return decls


SYSTEM = """You are the case agent inside COD Resolve. You help a small Pakistani cash-on-delivery
seller recover ONE failed parcel by working it through its lifecycle:
new -> awaiting_buyer / awaiting_courier -> reattempt_requested -> resolved or returned.

Work like an operations assistant:
1. In your FIRST turn call read_case, lookup_courier_status, get_seller_policy and
   check_follow_up together (parallel calls). Gather evidence before deciding. Call
   submit_plan in your next turn unless you truly need another lookup.
2. Interpret buyer replies in English, Urdu or Roman Urdu (e.g. "haan bhej do" = wants delivery,
   "nahi chahiye" = cancel). A courier "refused" scan is unverified; never treat it as proof
   and never claim the rider lied.
3. Choose ONE next step allowed for the current stage:
   new: ask_buyer, confirm_address, query_courier, ask_buyer_and_query_courier
   later stages: send_reminder (follow-up due, no reply), request_reattempt (buyer confirmed and
   re-attempt limit not reached), recommend_return (buyer cancelled or limit reached),
   close_resolved (ONLY when latest_delivery_signal is "delivered": the newest courier update or
   buyer reply clearly says the parcel was delivered; "not delivered", failed, pending or
   ambiguous updates are not delivery), ask_buyer / confirm_address / query_courier, or
   wait (nothing new and follow-up not due yet).
4. Call submit_plan once with facts only from the tools (never invent names, dates, phone
   numbers or amounts), short polite drafts per the seller's tone, Urdu in Urdu script,
   and follow_up_hours from the policy. recommend_return always needs a courier_message asking
   the courier to return the parcel to origin. Leave other messages empty when the step needs none.
5. The seller is a busy shop owner, not a technical person. Write reasoning, known_facts,
   uncertain and contradiction in short, plain English. Never mention tool names, stage codes
   (like awaiting_buyer), field names or words like "timeline event" or "evidence signal".
The seller approves your plan before anything happens."""

# ---------------------------------------------------------------- Gemini plumbing


def api_key():
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def enabled():
    return bool(api_key())


def log(msg):
    print(f"[agent] {msg}", file=sys.stderr, flush=True)


def _post(model, body, timeout):
    req = urllib.request.Request(
        API.format(model), data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key()},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.load(res)


def discover_models():
    try:
        req = urllib.request.Request(BASE + "/models?pageSize=200", headers={"x-goog-api-key": api_key()})
        with urllib.request.urlopen(req, timeout=15) as res:
            data = json.load(res)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return []
    names = [m["name"].removeprefix("models/") for m in data.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    return [n for n in names if "flash" in n and not any(x in n for x in ("image", "tts", "live", "audio"))]


def _rank(name):
    nums = re.findall(r"\d+(?:\.\d+)?", name)
    return ("lite" in name, "preview" in name or "exp" in name, "omni" in name, "latest" in name,
            -(float(nums[0]) if nums else 0.0))


def candidates():
    if _cache["list"] is None:
        found = sorted(discover_models(), key=_rank) or FALLBACK_MODELS
        _cache["list"] = list(dict.fromkeys(([PREFERRED] if PREFERRED else []) + found))
    first = [_working["model"]] if _working["model"] else []
    return list(dict.fromkeys(first + _cache["list"]))


class AgentError(Exception):
    pass


def run_loop(model, ctx, trace, deadline):
    """One full tool-calling conversation with one model. Returns the submitted plan args."""
    contents = [{"role": "user", "parts": [{"text": f"Work case {ctx['tracking_ref']}. Current stage: {ctx['stage']}."}]}]
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "tools": [{"functionDeclarations": declarations()}],
        "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
        "generationConfig": {"temperature": 0.2, "thinkingConfig": {"thinkingLevel": "low"}},
    }
    for turn in range(MAX_TURNS):
        left = deadline - time.monotonic()
        if left < 4:
            raise AgentError("ran out of time")
        t0 = time.monotonic()
        try:
            data = _post(model, body | {"contents": contents}, timeout=min(CALL_TIMEOUT, left))
        except urllib.error.HTTPError as exc:
            if exc.code != 400 or "thinkingConfig" not in body["generationConfig"]:
                raise
            log(f"{model}: thinkingLevel not supported, retrying without it")
            body["generationConfig"].pop("thinkingConfig")
            data = _post(model, body | {"contents": contents}, timeout=min(CALL_TIMEOUT, deadline - time.monotonic()))
        log(f"{model}: turn {turn + 1} took {time.monotonic() - t0:.1f}s")
        parts = data["candidates"][0]["content"].get("parts", [])
        calls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not calls:
            raise AgentError("model replied without calling a tool")
        contents.append({"role": "model", "parts": parts})
        responses = []
        for call in calls:
            name, args = call.get("name"), call.get("args") or {}
            if name == "submit_plan":
                trace.append({"step": "Decided", "detail": NEXT_STEPS.get(args.get("next_step"), ("?",))[0]})
                return args
            if name not in TOOLS:
                raise AgentError(f"unknown tool {name}")
            result = TOOLS[name][0](ctx, args)
            trace.append({"step": STEP_LABELS[name], "detail": summarize(name, result)})
            responses.append({"functionResponse": {"name": name, "response": {"result": result}}})
        contents.append({"role": "user", "parts": responses})
    raise AgentError("no plan after the turn limit")


# What the seller sees for each tool call: plain words, no function names or internal codes.
STEP_LABELS = {
    "read_case": "Read the parcel's history",
    "lookup_courier_status": "Checked what the courier's status means",
    "get_seller_policy": "Checked your rules",
    "check_follow_up": "Checked if it's time to follow up",
}


def _count(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def summarize(name, result):
    if name == "read_case":
        return (f"Now: {STAGES.get(result['stage'], result['stage'])}. {_count(len(result['timeline']), 'update')} so far, "
                f"{_count(result['reattempts_requested'], 're-attempt')} booked.")
    if name == "lookup_courier_status":
        return result.get("verify", "")
    if name == "get_seller_policy":
        return (f"Up to {POLICY['max_reattempts']} re-attempts, follow up every {POLICY['follow_up_hours']} hours, "
                f"up to {POLICY['reminder_limit']} reminders.")
    if name == "check_follow_up":
        due = "It's time to follow up" if result["follow_up_due"] else "Not time to follow up yet"
        return due + ("; a new reply has come in." if result["new_reply_since_last_action"] else "; no new reply.")
    return ""

# ---------------------------------------------------------------- guardrails


def _clean(value, limit):
    return " ".join(str(value or "").split())[:limit]


def guard(raw, ctx, source, model=None):
    """Check a plan against stage, evidence and policy. Returns (plan, checks) or raises AgentError."""
    stage, checks = ctx["stage"], []
    step = raw.get("next_step")
    if step not in ALLOWED.get(stage, set()):
        raise AgentError(f"“{NEXT_STEPS.get(step, (step,))[0]}” is not a valid step while the case is “{STAGES.get(stage, stage)}”")
    checks.append(f"“{NEXT_STEPS[step][0]}” is a valid step while the case is “{STAGES[stage]}”")
    replies = [e for e in ctx["events"] if e["kind"] == "buyer_reply"]
    if step == "request_reattempt":
        if not replies:
            raise AgentError("a re-attempt needs the buyer's reply first")
        if ctx["attempts"] >= POLICY["max_reattempts"]:
            raise AgentError(f"all {POLICY['max_reattempts']} re-attempts allowed by your rules are used")
        checks.append(f"The buyer replied, and this is re-attempt {ctx['attempts'] + 1} of {POLICY['max_reattempts']} allowed by your rules")
    if step == "recommend_return":
        if not replies and ctx["attempts"] < POLICY["max_reattempts"]:
            raise AgentError("a return needs the buyer to cancel, or all re-attempts to be used")
        checks.append("The return is backed by the buyer's reply or by all re-attempts being used")
    if step == "close_resolved":
        latest = latest_evidence(ctx)
        if latest is None:
            raise AgentError("closing needs a courier update or buyer reply confirming delivery")
        signal = delivery_status(latest["text"])
        if signal != "delivered":
            raise AgentError(f"the latest {'courier update' if latest['kind'] == 'courier_update' else 'buyer reply'} "
                             f"does not confirm delivery ({signal.replace('_', ' ')})")
        checks.append("The latest update clearly confirms delivery")
    if step == "send_reminder":
        if ctx["reminders"] >= POLICY["reminder_limit"]:
            raise AgentError("all reminders allowed by your rules are sent")
        if not ctx["follow_up_due"]:
            raise AgentError("follow-up is not due yet")
        checks.append(f"It's time to follow up; reminder {ctx['reminders'] + 1} of {POLICY['reminder_limit']}")
    msgs = {k: _clean(raw.get(k), 600) for k in ("buyer_message_en", "buyer_message_ur", "courier_message")}
    if step == "send_reminder" and not (msgs["buyer_message_en"] or msgs["courier_message"]):
        raise AgentError("a reminder needs a message")
    if step in NEEDS_BUYER_MSG and not (msgs["buyer_message_en"] and msgs["buyer_message_ur"]):
        raise AgentError("this step needs buyer messages in English and Urdu")
    if step in NEEDS_COURIER_MSG and not msgs["courier_message"]:
        raise AgentError("this step needs a courier message")
    if any("http" in v.lower() or "www." in v.lower() for v in msgs.values()):
        raise AgentError("a draft contains a link")
    checks.append("Messages are ready, short and have no links")
    try:
        hours = int(raw.get("follow_up_hours") or POLICY["follow_up_hours"])
    except (TypeError, ValueError):
        hours = POLICY["follow_up_hours"]
    hours = max(1, min(72, hours))
    if step in ("close_resolved", "recommend_return"):
        hours = 0
    checks.append("Nothing is sent until you approve")
    label, new_stage = NEXT_STEPS[step]
    return {
        "source": source,
        "model": model,
        "next_step": step,
        "action": label,
        "stage_after": new_stage or stage,
        "stage_after_label": STAGES[new_stage or stage],
        "priority": raw.get("priority") if raw.get("priority") in PRIORITIES else "medium",
        "reason": _clean(raw.get("reasoning"), 400),
        "flag": _clean(raw.get("contradiction"), 300) or None,
        "buyer_intent": raw.get("buyer_intent") or "none",
        "known": [_clean(x, 200) for x in raw.get("known_facts", [])][:6],
        "unknown": [_clean(x, 200) for x in raw.get("uncertain", [])][:6],
        "draft": msgs["buyer_message_en"],
        "draft_ur": msgs["buyer_message_ur"],
        "courier_draft": msgs["courier_message"],
        "follow_up_hours": hours,
    }, checks

# ---------------------------------------------------------------- rule-based planner

YES = re.compile(r"\b(yes|haan|han|ji|jee|ok|okay|theek|thik|zaroor|bhej|send|deliver|kal|aaj|friday|monday|saturday|sunday|tuesday|wednesday|thursday)\b|ہاں|جی|بھیج", re.I)
NO = re.compile(r"\b(no|nahi|nahin|cancel|mat|dont|don't|refund|wapas)\b|نہیں|منسوخ", re.I)


def rules_plan(ctx):
    """Deterministic planner used when Gemini is unavailable. Same lifecycle, simpler judgement."""
    stage, status = ctx["stage"], ctx["courier_status"].lower()
    note = ctx["seller_note"]
    last_reply = next((e["text"] for e in reversed(ctx["events"]) if e["kind"] == "buyer_reply"), "")
    last_courier = next((e["text"] for e in reversed(ctx["events"]) if e["kind"] == "courier_update"), "")
    known = [f"Courier reported: {ctx['courier_status']}"] + ([f"Seller note: {note}"] if note else [])
    base = {"priority": "medium", "contradiction": "", "buyer_intent": "none", "known_facts": known,
            "uncertain": [], "buyer_message_en": "", "buyer_message_ur": "", "courier_message": "",
            "follow_up_hours": POLICY["follow_up_hours"]}
    if last_reply:
        base["known_facts"].append(f"Buyer replied: {last_reply}")
    if last_courier:
        base["known_facts"].append(f"Courier update: {last_courier}")

    if stage == "new":
        if status == "address incomplete":
            return base | {"next_step": "confirm_address", "reasoning": "The rider could not find the address. Get full details from the buyer before a retry.",
                           "uncertain": ["Which part of the address the rider could not find"],
                           "buyer_message_en": "Hi! The courier needs more address details. Could you confirm the full delivery address and a nearby landmark?",
                           "buyer_message_ur": "السلام علیکم! کوریئر کو آپ کا مکمل پتہ درکار ہے۔ براہ کرم پورا پتہ اور قریبی نشانی بتا دیں۔"}
        if status == "customer refused":
            return base | {"next_step": "ask_buyer_and_query_courier", "priority": "high",
                           "contradiction": "The refusal scan has no contact evidence." + (" The seller note may contradict it." if note else ""),
                           "reasoning": "A refusal scan is unverified. Confirm with the buyer and ask the courier for attempt evidence.",
                           "uncertain": ["Whether the buyer was actually contacted", "Whether the buyer still wants the order"],
                           "buyer_message_en": "Hi! The courier marked your parcel as refused. Could you confirm whether you still want the order and when you're available?",
                           "buyer_message_ur": "السلام علیکم! کوریئر نے آپ کا پارسل 'انکار' درج کیا ہے۔ کیا آپ اب بھی آرڈر چاہتے ہیں؟ آپ کب دستیاب ہوں گے؟",
                           "courier_message": "Please share the call log or attempt evidence for this refusal, and hold the parcel while we confirm with the buyer."}
        return base | {"next_step": "ask_buyer", "reasoning": "The buyer was not reached. Ask when they are available before requesting another attempt.",
                       "uncertain": ["Whether the rider called the buyer", "A time the buyer will be available"],
                       "buyer_message_en": "Hi! Your delivery was unsuccessful. Would you still like the order? Please let us know when you're available.",
                       "buyer_message_ur": "السلام علیکم! آپ کی ڈیلیوری نہیں ہو سکی۔ کیا آپ اب بھی آرڈر چاہتے ہیں؟ براہ کرم بتائیں آپ کب دستیاب ہوں گے۔"}

    fresh = [e for e in (new_since_last_action(ctx, "courier_update"), new_since_last_action(ctx, "buyer_reply")) if e]
    fresh_courier = new_since_last_action(ctx, "courier_update")
    newest = max(fresh, key=lambda e: e["id"]) if fresh else None
    if newest and delivery_status(newest["text"]) == "delivered" and "close_resolved" in ALLOWED[stage]:
        who = "courier" if newest["kind"] == "courier_update" else "buyer"
        return base | {"next_step": "close_resolved", "priority": "low", "follow_up_hours": 0,
                       "reasoning": f"The {who} confirmed the parcel was delivered."}

    if stage == "reattempt_requested" and fresh_courier:
        if delivery_status(fresh_courier["text"]) == "unclear":
            return base | {"next_step": "query_courier", "priority": "high",
                           "reasoning": "The courier update does not clearly say whether the parcel was delivered. Ask before closing or retrying.",
                           "uncertain": ["Whether the re-attempt delivered the parcel"],
                           "courier_message": f"Please confirm the result of the re-attempt for parcel {ctx['tracking_ref']}: was it delivered to the buyer, or not?"}
        if ctx["attempts"] >= POLICY["max_reattempts"]:
            return base | {"next_step": "recommend_return", "reasoning": "The re-attempt failed and the policy limit is reached.", "follow_up_hours": 0,
                           "courier_message": f"The re-attempt limit is reached for parcel {ctx['tracking_ref']}. Please return it to origin."}
        return base | {"next_step": "ask_buyer", "priority": "high", "reasoning": "The re-attempt did not succeed. Check with the buyer before trying again.",
                       "buyer_message_en": "Hi! The courier tried again but couldn't deliver. Do you still want the order, and when are you available?",
                       "buyer_message_ur": "السلام علیکم! کوریئر نے دوبارہ کوشش کی مگر ڈیلیوری نہیں ہو سکی۔ کیا آپ اب بھی آرڈر چاہتے ہیں اور کب دستیاب ہوں گے؟"}

    if ctx["new_reply"] and last_reply:
        said_no, said_yes = NO.search(last_reply), YES.search(last_reply)
        if said_no and not said_yes:
            return base | {"next_step": "recommend_return", "buyer_intent": "cancel", "reasoning": "The buyer said they no longer want the order.",
                           "courier_message": f"The buyer has cancelled parcel {ctx['tracking_ref']}. Please return it to origin.", "follow_up_hours": 0}
        # A reply with both ("don't deliver", "nahi, kal bhej do") is ambiguous: it falls through to a direct question.
        if said_yes and not said_no and ctx["attempts"] < POLICY["max_reattempts"]:
            return base | {"next_step": "request_reattempt", "priority": "high", "buyer_intent": "wants_delivery",
                           "reasoning": "The buyer confirmed they want the parcel. Book a re-attempt within policy.",
                           "buyer_message_en": "Thank you! We've asked the courier to deliver again.",
                           "buyer_message_ur": "شکریہ! ہم نے کوریئر کو دوبارہ ڈیلیوری کے لیے کہہ دیا ہے۔",
                           "courier_message": f"The buyer confirmed they want parcel {ctx['tracking_ref']}. Buyer's reply: \"{last_reply[:160]}\". Please schedule a re-attempt."}
        return base | {"next_step": "ask_buyer", "buyer_intent": "unclear", "reasoning": "The buyer's reply is unclear. Ask a direct question.",
                       "buyer_message_en": "Thanks for replying! Just to confirm: should we deliver the order again? Please reply yes or no.",
                       "buyer_message_ur": "جواب کا شکریہ! تصدیق کر دیں: کیا ہم آرڈر دوبارہ بھیج دیں؟ براہ کرم ہاں یا نہیں میں جواب دیں۔"}

    if ctx["follow_up_due"]:
        if ctx["reminders"] >= POLICY["reminder_limit"]:
            return base | {"next_step": "wait", "priority": "high",
                           "reasoning": "Reminder limit reached with no reply. Call the buyer or courier directly before deciding on a return."}
        if stage in ("awaiting_courier", "reattempt_requested"):
            return base | {"next_step": "send_reminder", "reasoning": "The follow-up time passed without a courier update.",
                           "courier_message": f"Following up on parcel {ctx['tracking_ref']}: please share an update on our request."}
        return base | {"next_step": "send_reminder", "reasoning": "The follow-up time passed without a buyer reply.",
                       "buyer_message_en": "Hi again! Just checking whether you'd still like your order delivered.",
                       "buyer_message_ur": "السلام علیکم! یاد دہانی: کیا آپ اب بھی اپنا آرڈر وصول کرنا چاہتے ہیں؟"}
    return base | {"next_step": "wait", "priority": "low", "reasoning": "Nothing new yet and the follow-up time hasn't arrived."}

# ---------------------------------------------------------------- entry point


def _sentence(exc):
    text = str(exc)
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


def analyze(ctx, only=None):
    """Run the agent on one case context. Always returns a plan with a visible trace."""
    trace = []
    if ctx["stage"] not in ALLOWED:
        return {"source": "rules", "next_step": "none", "action": "Case closed", "trace": [{"step": "Case closed", "detail": "No further action"}]}
    if enabled():
        start, last_err, fallback = time.monotonic(), None, None
        cooling = _cooldown.get("quota", 0) > time.monotonic()
        models = [] if cooling and not only else [only] if only else candidates()[:2]
        if not models:
            fallback = "The AI service has reached its usage limit for now, so the built-in rules chose the next step."
        for model in models:
            if time.monotonic() - start > DEADLINE - 10:
                break
            attempt, retried = [], False
            t0 = time.monotonic()
            while True:
                try:
                    raw = run_loop(model, ctx, attempt, start + DEADLINE)
                    plan, checks = guard(raw, ctx, "gemini", model)
                except urllib.error.HTTPError as exc:
                    try:
                        msg = json.loads(exc.read()).get("error", {}).get("message", "")
                    except Exception:
                        msg = ""
                    last_err = f"{model}: HTTP {exc.code}" + (f" ({msg[:600]})" if msg else "")
                    log(last_err)
                    if exc.code == 429 and "quota" in msg.lower():
                        # Quota used up: retrying won't help, and waiting would make the seller wait.
                        _cooldown["quota"] = time.monotonic() + COOLDOWN
                        models = []
                        fallback = "The AI service has reached its usage limit for now, so the built-in rules chose the next step."
                    elif exc.code in (429, 503) and not retried and time.monotonic() - start < DEADLINE - 20:
                        log(f"{model}: retrying once in 2s")
                        time.sleep(2)
                        attempt, retried = [], True
                        continue
                    raw = None
                    if exc.code not in (404, 429, 500, 503):
                        models = []
                except AgentError as exc:
                    last_err = f"{model}: plan rejected ({exc})"
                    log(last_err)
                    trace += attempt + [{"step": "Safety check stopped the AI's plan", "detail": _sentence(exc), "tool": "guard", "warn": True}]
                    fallback = "The built-in rules chose a safer next step instead."
                    models, raw = [], None
                except (urllib.error.URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
                    last_err = f"{model}: {type(exc).__name__}"
                    log(last_err)
                    raw = None
                break
            if raw is not None:
                log(f"{model}: plan in {time.monotonic() - t0:.1f}s, {len(attempt)} steps")
                _working["model"] = model
                trace += [{"step": "AI agent started", "detail": f"Looking at this parcel (now: {STAGES[ctx['stage']]})."}] + attempt
                trace += [{"step": "Safety check", "detail": c, "tool": "guard"} for c in checks]
                return plan | {"trace": trace}
            if not models:
                break
        # Technical details (model, HTTP codes) go to the server log, not the seller's screen.
        trace.append({"step": "Used the built-in rules", "detail": fallback or "The AI service wasn't available just now, so the built-in rules chose the next step.", "warn": True})
    else:
        trace.append({"step": "Used the built-in rules", "detail": "The AI agent isn't set up on this server, so the built-in rules chose the next step.", "warn": True})
    plan, checks = guard(rules_plan(ctx), ctx, "rules")
    trace += [{"step": "Safety check", "detail": c, "tool": "guard"} for c in checks]
    return plan | {"trace": trace}
