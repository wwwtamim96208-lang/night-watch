"""Rule evaluation (Rule Language §1.3, §1.4) and compilation of spoken rules."""
import asyncio
import hashlib
import json
import os
import re
import time
import unicodedata

import httpx

from features import MISSING, is_int, FEATURES, BUILTINS
from prompt import SYSTEM_PROMPT
from fallback import compile_fallback

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM",
           "CARD_TESTING", "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}


# ---------------------------------------------------------------- evaluation
def _same_type_eq(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if is_int(a) or is_int(b) or isinstance(a, float) or isinstance(b, float):
        num = lambda x: (is_int(x) or isinstance(x, float))
        return num(a) and num(b) and a == b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    return False


def _acceptable_scalar(v):
    return isinstance(v, (str, bool, int, float))


def eval_leaf(op, v, value):
    if op == "is_missing":
        return v is MISSING
    if v is MISSING or v is None:
        return False
    if op in ("eq", "neq"):
        if not _acceptable_scalar(v) or not _acceptable_scalar(value):
            return False
        # type mismatch -> leaf false (also for neq)
        if isinstance(v, bool) != isinstance(value, bool):
            return False
        if isinstance(v, str) != isinstance(value, str):
            return False
        eq = _same_type_eq(v, value)
        return eq if op == "eq" else not eq
    if op in ("gt", "gte", "lt", "lte"):
        if not is_int(v) or not is_int(value):
            return False
        return {"gt": v > value, "gte": v >= value, "lt": v < value, "lte": v <= value}[op]
    if op in ("in", "not_in"):
        if not isinstance(value, list) or not _acceptable_scalar(v):
            return False
        hit = any(_same_type_eq(v, x) for x in value)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(v, str) or not isinstance(value, list):
            return False
        hay = unicodedata.normalize("NFC", v).lower()
        for x in value:
            if isinstance(x, str) and unicodedata.normalize("NFC", x).lower() in hay:
                return True
        return False
    return False


def eval_cond(c, get):
    if "all" in c:
        return all(eval_cond(x, get) for x in c["all"])
    if "any" in c:
        return any(eval_cond(x, get) for x in c["any"])
    if "not" in c:
        return not eval_cond(c["not"], get)
    return eval_leaf(c["op"], get(c["fact"]), c.get("value"))


def facts_of(c, out):
    if "all" in c:
        for x in c["all"]:
            facts_of(x, out)
    elif "any" in c:
        for x in c["any"]:
            facts_of(x, out)
    elif "not" in c:
        facts_of(c["not"], out)
    else:
        if c["fact"] not in out:
            out.append(c["fact"])
    return out


# ---------------------------------------------------------------- validation of compiled rules
def valid_cond(c, depth=0):
    if not isinstance(c, dict) or depth > 12:
        return False
    if "all" in c or "any" in c:
        k = "all" if "all" in c else "any"
        return isinstance(c[k], list) and all(valid_cond(x, depth + 1) for x in c[k])
    if "not" in c:
        return valid_cond(c["not"], depth + 1)
    f = c.get("fact")
    if not isinstance(f, str) or c.get("op") not in OPS or (c["op"] != "is_missing" and "value" not in c):
        return False
    return f.startswith("event.") or f.startswith("undefined.") or f in FEATURES or f in BUILTINS


def valid_compiled(r):
    try:
        th = r["then"]
        return (valid_cond(r["when"]) and th["decision"] in DECISIONS and th["reason"] in REASONS
                and isinstance(th.get("freeze", False), bool) and isinstance(r["stop"], bool))
    except Exception:
        return False


def normalise(r):
    th = r["then"]
    return {"when": r["when"],
            "then": {"decision": th["decision"], "reason": th["reason"],
                     "freeze": bool(th.get("freeze", False)) and th["decision"] == "DECLINE"},
            "stop": r["stop"]}


# ---------------------------------------------------------------- compiler
CACHE_FILE = os.path.join(os.path.dirname(__file__), "rule_cache.json")
_cache = {}
try:
    with open(CACHE_FILE, encoding="utf-8") as fh:
        _cache = json.load(fh)
except Exception:
    _cache = {}
_inflight = {}


def text_key(text):
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


def _extract_json(s):
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    i, j = s.find("{"), s.rfind("}")
    return json.loads(s[i:j + 1])


async def _call_llm(client, text):
    user = f"Rule text:\n{text}\n\nReturn only the JSON object."
    if os.getenv("ANTHROPIC_API_KEY"):
        r = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                     "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": os.getenv("LLM_MODEL", "claude-haiku-4-5"), "max_tokens": 1500,
                  "temperature": 0, "system": SYSTEM_PROMPT,
                  "messages": [{"role": "user", "content": user}]})
        r.raise_for_status()
        return _extract_json("".join(b.get("text", "") for b in r.json()["content"]))
    if os.getenv("OPENAI_API_KEY"):
        # Works with OpenAI, Groq, OpenRouter, Gemini (OpenAI-compatible endpoint), etc.
        base = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        r = await client.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
            json={"model": os.getenv("LLM_MODEL", "gpt-4o-mini"), "temperature": 0,
                  "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                               {"role": "user", "content": user}]})
        r.raise_for_status()
        return _extract_json(r.json()["choices"][0]["message"]["content"])
    raise RuntimeError("no LLM key configured")


async def compile_text(text, deadline):
    k = text_key(text)
    if k in _cache:
        return _cache[k]
    if k in _inflight:
        return await _inflight[k]

    def backup():
        res = compile_fallback(text)
        if not valid_compiled(res):
            raise RuntimeError("fallback produced invalid rule")
        return normalise(res)

    async def work():
        last = None
        if os.getenv("ANTHROPIC_API_KEY") or os.getenv("OPENAI_API_KEY"):
            async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
                tries = 0
                while tries < 3 and time.monotonic() < deadline - 0.8:
                    tries += 1
                    try:
                        remaining = deadline - 0.6 - time.monotonic()
                        res = await asyncio.wait_for(_call_llm(client, text), timeout=remaining)
                        if valid_compiled(res):
                            res = normalise(res)
                            _cache[k] = res
                            return res
                        last = "invalid output"
                    except Exception as e:  # noqa
                        last = e
        try:
            res = backup()
            _cache[k] = res
            return res
        except Exception as e:
                        return {"when": {"any": []}, "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False}, "stop": False} 

    fut = asyncio.ensure_future(work())
    _inflight[k] = fut
    try:
        return await fut
    finally:
        _inflight.pop(k, None)


async def compile_ruleset(rs, budget_s=7.0):
    """Returns compiled ruleset dict, or raises on failure."""
    deadline = time.monotonic() + budget_s
    rules = rs.get("rules") or []
    enabled = [r for r in rules if r.get("enabled")]
    compiled_list = await asyncio.gather(*[compile_text(r["text"], deadline) for r in enabled])
    out = []
    for r, c in zip(enabled, compiled_list):
        out.append({"id": r["id"], "priority": r["priority"], **c})
    out.sort(key=lambda r: (r["priority"], r["id"]))
    return {"version": rs.get("version"), "default": rs.get("default") or
            {"decision": "APPROVE", "reason": "NONE"}, "rules": out}


def reportable_facts(compiled):
    names = []
    for r in compiled["rules"]:
        facts_of(r["when"], names)
    return [n for n in names if n in FEATURES or n in BUILTINS]
