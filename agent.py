"""COD Resolve case agent.

The agent reads one failed-delivery case (courier status + seller note), separates
what is known from what is uncertain, picks a next step from a fixed list, and drafts
the buyer and courier messages. Gemini does the reading and writing; deterministic
guardrails check every answer, and the rule-based templates take over if Gemini is
unavailable or returns something unusable. Nothing is ever sent: a seller approves.
"""
import json
import re
import sys
import time
import os
import urllib.error
import urllib.request

BASE = "https://generativelanguage.googleapis.com/v1beta"
API = BASE + "/models/{}:generateContent"
PREFERRED = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")  # tested working; others are backups
# Tried in order after GEMINI_MODEL; the first one the key can use is remembered.
FALLBACK_MODELS = ["gemini-flash-latest", "gemini-3-flash", "gemini-3-flash-preview",
                   "gemini-2.5-flash", "gemini-flash-lite-latest"]
MODEL = PREFERRED or "auto"
_working = {"model": None}

NEXT_STEPS = {
    "ask_buyer": "Ask the buyer",
    "query_courier": "Query the courier",
    "ask_buyer_and_query_courier": "Ask the buyer and query the courier",
    "confirm_address": "Confirm the delivery address",
}
PRIORITIES = ("high", "medium", "low")

SYSTEM = """You are the case agent inside COD Resolve, a tool that helps small Pakistani
cash-on-delivery sellers recover failed parcels. For ONE case you get the courier's status
and the seller's free-text note (may be English, Urdu or Roman Urdu, may be empty).

Do this:
1. known_facts: only facts stated in the input. Never invent names, dates, phone numbers or amounts.
2. uncertain: what the seller cannot know yet (e.g. whether the rider really called).
3. contradiction: if the seller note conflicts with the courier status, describe it in one
   sentence; otherwise an empty string. A courier "refused" scan is unverified: do not treat it as proof.
4. next_step: exactly one of ask_buyer, query_courier, ask_buyer_and_query_courier, confirm_address.
5. priority: high (contradiction or likely recoverable soon), medium, or low.
6. reasoning: 1-2 sentences tied to the facts.
7. buyer_message_en and buyer_message_ur: short, polite WhatsApp-style messages to the buyer
   (Urdu in Urdu script). Ask, do not accuse. No links, no prices, no promises of delivery dates.
8. courier_message: a short, factual query to the courier asking for attempt evidence or a
   re-attempt as appropriate. Never claim the rider lied.
Return only JSON matching the schema."""

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "known_facts": {"type": "ARRAY", "items": {"type": "STRING"}},
        "uncertain": {"type": "ARRAY", "items": {"type": "STRING"}},
        "contradiction": {"type": "STRING"},
        "next_step": {"type": "STRING", "enum": list(NEXT_STEPS)},
        "priority": {"type": "STRING", "enum": list(PRIORITIES)},
        "reasoning": {"type": "STRING"},
        "buyer_message_en": {"type": "STRING"},
        "buyer_message_ur": {"type": "STRING"},
        "courier_message": {"type": "STRING"},
    },
    "required": ["known_facts", "uncertain", "contradiction", "next_step", "priority",
                 "reasoning", "buyer_message_en", "buyer_message_ur", "courier_message"],
}


def api_key():
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def enabled():
    return bool(api_key())


def _get(url):
    req = urllib.request.Request(url, headers={"x-goog-api-key": api_key()})
    with urllib.request.urlopen(req, timeout=15) as res:
        return json.load(res)


def discover_models():
    """Ask Google which Flash models this key can call with generateContent."""
    try:
        data = _get(BASE + "/models?pageSize=200")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return []
    names = [m["name"].removeprefix("models/") for m in data.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    return [n for n in names if "flash" in n and not any(x in n for x in ("image", "tts", "live", "audio"))]


def _rank(name):
    """Stable full Flash first, newest version first; then -latest; previews, omni and lite last."""
    nums = re.findall(r"\d+(?:\.\d+)?", name)
    version = float(nums[0]) if nums else 0.0
    return ("lite" in name, "preview" in name or "exp" in name, "omni" in name,
            "latest" in name, -version)


def candidates():
    if _working["model"]:
        return [_working["model"]] + [m for m in _candidate_list() if m != _working["model"]]
    return _candidate_list()


_cache = {"list": None}


def _candidate_list():
    if _cache["list"] is None:
        found = sorted(discover_models(), key=_rank) or FALLBACK_MODELS
        _cache["list"] = list(dict.fromkeys(([PREFERRED] if PREFERRED else []) + found))
    return _cache["list"]


RETRYABLE = {404, 429, 500, 503}
MAX_ATTEMPTS = 4


DEADLINE = 45  # seconds for all attempts together


def log(msg):
    print(f"[agent] {msg}", file=sys.stderr, flush=True)


def call_gemini(status, note, only=None):
    """Returns (parsed_json, model_used). Moves to the next model when one is missing or overloaded."""
    last, start = None, time.monotonic()
    for model in ([only] if only else candidates()[:MAX_ATTEMPTS]):
        left = DEADLINE - (time.monotonic() - start)
        if left < 5:
            break
        t0 = time.monotonic()
        try:
            result = _call_model(model, status, note, timeout=min(30, left))
            log(f"{model}: ok in {time.monotonic() - t0:.1f}s")
            _working["model"] = model
            return result, model
        except urllib.error.HTTPError as exc:
            log(f"{model}: HTTP {exc.code} after {time.monotonic() - t0:.1f}s")
            if exc.code not in RETRYABLE:
                raise
            if _working["model"] == model:
                _working["model"] = None
            last = exc
        except (TimeoutError, urllib.error.URLError) as exc:
            log(f"{model}: {type(exc).__name__} after {time.monotonic() - t0:.1f}s")
            last = exc
    raise last or ValueError("no Gemini model available for this key")


def _call_model(model, status, note, timeout=20):
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(
            {"courier_status": status, "seller_note": note or ""}, ensure_ascii=False)}]}],
        "generationConfig": {"responseMimeType": "application/json",
                             "responseSchema": SCHEMA, "temperature": 0.2},
    }
    req = urllib.request.Request(
        API.format(model), data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key()},
    )
    with urllib.request.urlopen(req, timeout=timeout) as res:
        data = json.load(res)
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(text)


def _clean(value, limit):
    return " ".join(str(value or "").split())[:limit]


def guard(raw, status, model=MODEL):
    """Deterministic checks on the model's answer. Returns (result, checks) or raises ValueError."""
    checks = []
    step = raw.get("next_step")
    if step not in NEXT_STEPS:
        raise ValueError("next step outside the allowed list")
    checks.append("Next step is one of the allowed actions")
    if status.lower() == "address incomplete" and step not in ("confirm_address", "ask_buyer", "ask_buyer_and_query_courier"):
        step = "confirm_address"
        checks.append("Address cases must involve the buyer: switched to Confirm the delivery address")
    priority = raw.get("priority") if raw.get("priority") in PRIORITIES else "medium"
    msgs = {k: _clean(raw.get(k), 600) for k in ("buyer_message_en", "buyer_message_ur", "courier_message")}
    if not all(msgs.values()):
        raise ValueError("a draft message is empty")
    for k, v in msgs.items():
        if "http" in v.lower() or "www." in v.lower():
            raise ValueError("a draft contains a link")
    checks.append("All three drafts present, no links, length capped")
    known = [_clean(x, 200) for x in raw.get("known_facts", [])][:6]
    if not any(status.lower() in k.lower() for k in known):
        known.insert(0, f"Courier reported: {status}")
    checks.append("Courier status kept as a known fact")
    checks.append("Seller approval required before anything is used")
    contradiction = _clean(raw.get("contradiction"), 300)
    return {
        "source": "gemini",
        "model": model,
        "next_step": step,
        "action": NEXT_STEPS[step],
        "priority": priority,
        "reason": _clean(raw.get("reasoning"), 400),
        "flag": contradiction or None,
        "known": known,
        "unknown": [_clean(x, 200) for x in raw.get("uncertain", [])][:6],
        "draft": msgs["buyer_message_en"],
        "draft_ur": msgs["buyer_message_ur"],
        "courier_draft": msgs["courier_message"],
    }, checks


def analyze(status, note, fallback, only=None):
    """Run the agent on one case. `fallback` is the rule-based recommendation."""
    trace = [{"step": "Read evidence", "detail": f"Courier status “{status}”" + (" plus seller note" if note else ", no seller note")}]
    if not enabled():
        trace.append({"step": "Gemini skipped", "detail": "No GEMINI_API_KEY set: using rule templates"})
        return fallback | {"source": "rules", "priority": "high" if fallback.get("flag") else "medium", "trace": trace}
    try:
        raw, model = call_gemini(status, note, only)
        trace.append({"step": "Gemini analysed the case", "detail": f"{model} returned facts, uncertainty, next step and drafts"})
        result, checks = guard(raw, status, model)
        trace += [{"step": "Guardrail", "detail": c} for c in checks]
        return result | {"trace": trace}
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            try:
                msg = json.loads(exc.read()).get("error", {}).get("message", "")
            except Exception:
                msg = ""
            reason = f"HTTP {exc.code}" + (f": {msg[:140]}" if msg else "")
        else:
            reason = str(exc)[:140]
        trace.append({"step": "Fell back to rules", "detail": f"Gemini answer not usable ({reason})"})
        return fallback | {"source": "rules", "priority": "high" if fallback.get("flag") else "medium", "trace": trace}
