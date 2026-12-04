"""The Stage-5 screen's ONE definition (P2b #1134): the question, the request, the reply parser and the
decision rule, shared by the production runner (`process_governance/stage5_screen.py`) and the Council
Lab (`process_governance/council_lab/screen.py`, which imports these names) — identity, not copies.

Pure: no network, no DB, no OpenRouter client (a stage package may not import Stage 7). The request is the
2026-12-01 bake-off's frozen `v1-2026-12-01` (system prompt, strict JSON schema, per-model request
settings); a parameter is sent only when the model's frozen setting asks for it AND its OpenRouter catalog
entry lists it, so `build_request` takes the catalog entry.
"""
from __future__ import annotations

import json

from infrastructure.acquisition.common.model_catalog import routing, supports

PROMPT_VERSION = "v1-2026-12-01"
SEED_V1 = 20261201
MAX_CHARS = 60_000

SCHEMA_KINDS = ["bell_table", "start_end_list", "start_end_prose", "district_hub",
                "instructional_minutes_statement", "non_regular_day_only",
                "other_times_not_school_day", "none"]
SCHEMA = {
    "type": "object",
    "properties": {
        "contains_bell_schedule": {"type": "boolean"},
        "schedule_kind": {"type": "string", "enum": SCHEMA_KINDS},
        "evidence_quote": {"type": "string"},
    },
    "required": ["contains_bell_schedule", "schedule_kind", "evidence_quote"],
    "additionalProperties": False,
}
SYSTEM_PROMPT = """You screen public school-district web documents for a research project that measures instructional time. Decide whether THIS document itself states regular-school-day times.

POSITIVE (contains_bell_schedule = true) only when the document text itself states, for one or more K-12 schools, the regular school day's start AND end times, or the total daily instructional minutes/hours. Qualifying shapes (schedule_kind):
- bell_table: a bell or period schedule table with times for a regular school day
- start_end_list: a list of schools (or grade levels) with their start and end times
- start_end_prose: sentences stating when the school day starts and ends (e.g. "School hours are 8:00 a.m. to 3:10 p.m.")
- district_hub: a district page listing regular-day start/end times by school or by grade band (elementary/middle/high)
- instructional_minutes_statement: an explicit statement of the daily instructional minutes or hours for a regular day

NEGATIVE (contains_bell_schedule = false), even when the page contains clock times:
- academic or community calendars, event listings, news feeds and announcements
- athletics/sports, clubs and activities, board-meeting or public-meeting times
- office, front-desk or building hours, registration hours, staff duty hours only
- bus/transportation pickup and drop-off times
- pages that only link to or mention a bell schedule without stating its times
- pages whose only school-day times are for early-release, late-start, minimum-day, half-day, exam/testing or other non-regular days (schedule_kind = non_regular_day_only)
- login walls, error pages, empty or unreadable pages
Use schedule_kind = other_times_not_school_day when the clock times present are for something other than the school day, and none when there are no relevant times.

A document that contains a regular-day schedule together with other material is POSITIVE. The school year of the schedule does not matter.
evidence_quote: copy up to 200 characters verbatim from the document that best supports a positive verdict (e.g. the line with the start/end times); use an empty string when the verdict is negative.
Reply with the JSON object only."""
# The bake-off's per-model request settings (its MODELS), carried over unchanged — every field, so the
# request is the same request (#1185): `temperature`/`seed`/`logprobs` are sent only when the setting is
# on AND the model supports the parameter. A model not listed gets DEFAULT_SETTINGS.
MODEL_SETTINGS = {
    "deepseek/deepseek-v4.1-flash-1017": {"temperature": True, "seed": True, "max_tokens": 3000,
                                          "logprobs": False, "extra": {"reasoning": {"effort": "low"}}},
    "openai/gpt-oss-120b": {"temperature": True, "seed": True, "max_tokens": 3000, "logprobs": True,
                            "extra": {"reasoning": {"effort": "low"}}},
    "anthropic/claude-haiku-5.5": {"temperature": False, "seed": False, "max_tokens": 600, "logprobs": False,
                                   "extra": {}},
    "google/gemini-3.1-flash-lite": {"temperature": True, "seed": True, "max_tokens": 600, "logprobs": False,
                                     "extra": {}},
}
DEFAULT_SETTINGS = {"temperature": True, "seed": True, "max_tokens": 3000, "logprobs": False, "extra": {}}
# Lab candidates beyond the bake-off's four (same prompt; settings chosen like the bake-off's for a
# reasoning model: low effort + 3000-token headroom). Kept apart so MODEL_SETTINGS stays the v1 copy.
# qwen3.7-flash, measured 2026-12-03: every call 404'd "No endpoints found that can handle the requested
# parameters" (no provider serves the strict-schema + require_parameters v1 request) at $0.
LAB_MODEL_SETTINGS = {
    "qwen/qwen3.7-flash": {"temperature": True, "seed": True, "max_tokens": 3000, "logprobs": False,
                           "extra": {"reasoning": {"effort": "low"}}},
}


def settings_for(model: str) -> dict:
    return MODEL_SETTINGS.get(model) or LAB_MODEL_SETTINGS.get(model) or DEFAULT_SETTINGS


# ------------------------------------------------------------------ the request
def build_request(model: str, payload: str, entry: dict, pin: dict = None):
    """(request_body, extra_body, max_tokens, temperature|None) for one screen call through
    `openrouter.call` — the frozen v1 request: strict JSON schema, `require_parameters`, and each
    optional parameter (temperature 0, seed 20261201, logprobs, the model's extra fields) only when the
    model's frozen setting asks for it AND the catalog says the model supports it. temperature None =
    not sent (#1185). `pin` = {'order': [...], 'allow_fallbacks': bool} adds a provider pin (a lab variant).
    THE live definition of the screen request (#1194); the dated 2026-12-01 bake-off script is historical
    evidence, pinned to this by tests/test_council_lab_review.py (identical request JSON per model)."""
    cfg = settings_for(model)
    body = {"model": model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": "DOCUMENT START\n" + payload + "\nDOCUMENT END"}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "bell_schedule_screen", "strict": True,
                                                "schema": SCHEMA}}}
    if cfg.get("logprobs") and supports(entry, "logprobs") and supports(entry, "top_logprobs"):
        body["logprobs"], body["top_logprobs"] = True, 5
    extra = routing(provider_order=(pin or {}).get("order"),
                    allow_fallbacks=(pin or {}).get("allow_fallbacks", True),
                    require_parameters=True,
                    seed=SEED_V1 if cfg["seed"] and supports(entry, "seed") else None)
    for k, v in cfg["extra"].items():
        if supports(entry, k):
            extra[k] = v
    temp = 0 if cfg["temperature"] and supports(entry, "temperature") else None
    return body, extra, cfg["max_tokens"], temp


def request_json(model: str, payload: str, entry: dict, pin: dict = None) -> dict:
    """The JSON body `openrouter.call` sends for this request, minus `stream` (how the client layers
    temperature, max_tokens, the body and `extra_body` + usage telemetry)."""
    body, extra, mt, temp = build_request(model, payload, entry, pin)
    return {**({"temperature": temp} if temp is not None else {}), "max_tokens": mt, **body,
            **extra, "usage": {"include": True}}


def sent_params(model: str, payload: str, entry: dict, pin: dict = None) -> list:
    """The request's parameter NAMES (everything but the messages) — the bake-off cache recorded the
    same list as `sent_params`, so a cached response is reused only for the same parameter set."""
    return sorted(k for k in request_json(model, payload, entry, pin) if k != "messages")


def parse_content(content):
    """The bake-off's JSON reader: whole reply, else the outermost {...}."""
    if not content:
        return None
    try:
        return json.loads(content)
    except (ValueError, TypeError):
        a, b = content.find("{"), content.rfind("}")
        if a >= 0 and b > a:
            try:
                return json.loads(content[a:b + 1])
            except ValueError:
                return None
    return None


def answer_of(content) -> "bool | None":
    """The yes/no a screen reply states: `contains_bell_schedule` when the reply parses to an object
    carrying a boolean there, else None (no parseable answer)."""
    obj = parse_content(content)
    v = obj.get("contains_bell_schedule") if isinstance(obj, dict) else None
    return v if isinstance(v, bool) else None


# ------------------------------------------------------------------ the council rule
def decide(v1, v2, judge=None) -> dict:
    """Pair + judge with the 2-of-3 rule. `judge` is a zero-arg callable returning True/False/None,
    called ONLY when the voters do not agree (a voter with no parseable answer is non-agreement)."""
    if v1 is not None and v1 == v2:
        return {"final": "keep" if v1 else "reject", "path": "voters_agree", "judge": None,
                "judge_called": False}
    j = judge() if judge is not None else None
    votes = [v for v in (v1, v2, j) if v is not None]
    for val in (True, False):
        if votes.count(val) >= 2:
            return {"final": "keep" if val else "reject", "path": "judge_decided", "judge": j,
                    "judge_called": judge is not None}
    return {"final": "hold", "path": "no_two_of_three", "judge": j, "judge_called": judge is not None}


RULES = ("hold_on_disagreement", "judge", "either_keeps", "any_of_three")
# The owner's choice for the screen (2026-12-04): agreement stands, ANY non-agreement (including an
# unparseable voter) is a HOLD for a person; no judge. It is exactly the earlier "disagreement to human".
DEFAULT_RULE = "hold_on_disagreement"
_RULE_ALIASES = {"disagreement_to_human": "hold_on_disagreement"}


def canonical_rule(rule: str) -> str:
    r = _RULE_ALIASES.get(rule, rule)
    if r not in RULES:
        raise ValueError(f"unknown rule {rule!r}; one of {RULES}")
    return r


def third_needed(rule: str, v1, v2) -> bool:
    """Does `rule` consult the third model for these two voter answers? (what to fetch, #1186)"""
    asked = []
    decide_rule(rule, v1, v2, lambda: asked.append(1))
    return bool(asked)


def decide_rule(rule: str, v1, v2, third=None) -> dict:
    """The candidate decision rules over two voters and an optional third model (`third` is a zero-arg
    callable, called only where the rule needs it). final in keep | reject | hold | human.
      judge                  the 2-of-3 council rule (`decide`): third consulted on non-agreement
      either_keeps           keep if either voter says yes, reject only on two no's; no third model;
                             an unparseable voter holds
      any_of_three           as either_keeps, but a double no consults the third model; reject only on
                             three no's; an unparseable answer anywhere it is needed holds
      hold_on_disagreement   both yes -> keep, both no -> reject, anything else -> HOLD; no third model
                             (alias: disagreement_to_human)"""
    rule = canonical_rule(rule)
    if rule == "judge":
        return decide(v1, v2, third)
    if rule == "hold_on_disagreement":
        if v1 is not None and v1 == v2:
            return {"final": "keep" if v1 else "reject", "path": "voters_agree", "judge_called": False}
        return {"final": "hold", "path": "disagreement", "judge_called": False}
    if v1 is None or v2 is None:
        return {"final": "hold", "path": "unparseable_voter", "judge_called": False}
    if v1 or v2:
        return {"final": "keep", "path": "a_voter_keeps", "judge_called": False}
    if rule == "either_keeps":
        return {"final": "reject", "path": "two_no", "judge_called": False}
    j = third() if third is not None else None
    if j is None:
        return {"final": "hold", "path": "third_silent", "judge_called": third is not None}
    return {"final": "keep" if j else "reject", "path": "third_decides", "judge_called": True}
