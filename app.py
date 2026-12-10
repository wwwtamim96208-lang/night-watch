"""Night Watch — real-time rule engine for Byte City Bank (RUET CSE Fest 2K27 AI Hackathon)."""
import asyncio
import json
import logging
import re
import time
from datetime import datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from features import (DHAKA, IN_TYPES, OUT_TYPES, MONEY_TYPES, MISSING, is_int,
                      resolve_fact)
from rules import compile_ruleset, eval_cond, reportable_facts

log = logging.getLogger("nightwatch")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = FastAPI(title="Night Watch")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
REQUEST_BUDGET = 7.3  # seconds; grader timeout is 8 s

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}

S, I, B, O = "str", "int", "bool", "obj"
TYPE_FIELDS = {
    "ANALYST_VERDICT": {"ref_seq": I, "verdict": S},
    "BENEFICIARY_ADD": {"customer": O, "beneficiary": O},
    "BILL_PAY": {"customer": O, "account_id": S, "amount": I, "biller_category": S},
    "CARD_TXN": {"customer": O, "account_id": S, "amount": I, "card_id": S, "merchant": O, "entry_mode": S},
    "DEVICE_CHANGE": {"customer": O, "old_device_id": S, "new_device_id": S},
    "LOGIN": {"customer": O, "device_id": S, "geo": S, "success": B},
    "MFS_CASHOUT": {"customer": O, "account_id": S, "amount": I, "agent_id": S, "geo": S},
    "PASSWORD_RESET": {"customer": O, "device_id": S, "method": S},
    "REMITTANCE_IN": {"customer": O, "account_id": S, "amount": I, "source_country": S},
    "RULES_UPDATE": {"rules": O},
    "SALARY_CREDIT": {"customer": O, "account_id": S, "amount": I, "source": S},
    "SESSION_END": {},
    "SESSION_START": {"config": O},
    "SIM_SWAP": {"customer": O},
    "TRANSFER": {"customer": O, "account_id": S, "amount": I, "rail": S, "device_id": S, "geo": S,
                 "counterparty": O},
}
CUSTOMER_FIELDS = {"id": S, "segment": S, "age_band": S, "account_age_days": I,
                   "last_active_days": I, "avg_monthly_out": I, "home_geo": S}
SUB_FIELDS = {
    "counterparty": {"account_id": S, "bank": S, "name": S},
    "beneficiary": {"account_id": S, "bank": S, "name": S},
    "merchant": {"id": S, "category": S, "country": S},
}


class Bad(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status


def _check_type(v, t):
    if t == S:
        return isinstance(v, str)
    if t == I:
        return is_int(v)
    if t == B:
        return isinstance(v, bool)
    if t == O:
        return isinstance(v, dict)
    return True


def _require(obj, fields):
    for k in fields:
        if k not in obj or obj[k] is None:
            raise Bad("MISSING_FIELD")
    for k, t in fields.items():
        if not _check_type(obj[k], t):
            raise Bad("INVALID_FIELD")


def _ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        raise Bad("INVALID_FIELD")
    try:
        return datetime.fromisoformat(v).timestamp()
    except ValueError:
        raise Bad("INVALID_FIELD")


def validate(ev):
    """Structural validation that does not need session state. Returns ts epoch."""
    _require(ev, {"session_id": S, "seq": None, "type": None, "ts": None, "received_at": None})
    if not isinstance(ev["type"], str):
        raise Bad("INVALID_FIELD")
    if ev["type"] not in TYPE_FIELDS:
        raise Bad("UNKNOWN_TYPE")
    if not is_int(ev["seq"]) or ev["seq"] < 1:
        raise Bad("INVALID_FIELD")
    t = _ts(ev["ts"])
    r = _ts(ev["received_at"])
    if r < t:
        raise Bad("INVALID_FIELD")
    typ = ev["type"]
    _require(ev, TYPE_FIELDS[typ])
    if "customer" in TYPE_FIELDS[typ]:
        c = ev["customer"]
        _require(c, CUSTOMER_FIELDS)
        if c["segment"] not in SEGMENTS or c["age_band"] not in AGE_BANDS:
            raise Bad("INVALID_FIELD")
        if c["account_age_days"] < 0 or c["last_active_days"] < 0 or c["avg_monthly_out"] < 0:
            raise Bad("INVALID_FIELD")
    for blk, fields in SUB_FIELDS.items():
        if blk in TYPE_FIELDS[typ]:
            _require(ev[blk], fields)
    if typ == "TRANSFER":
        cp = ev["counterparty"]
        if "first_seen" not in cp:
            raise Bad("MISSING_FIELD")
        fs = cp["first_seen"]
        if fs is not None:
            if not isinstance(fs, str) or not DATE_RE.match(fs):
                raise Bad("INVALID_FIELD")
            try:
                datetime.strptime(fs, "%Y-%m-%d")
            except ValueError:
                raise Bad("INVALID_FIELD")
        if ev["rail"] not in RAILS:
            raise Bad("INVALID_FIELD")
    if typ in ("TRANSFER", "MFS_CASHOUT") and ev.get("memo") is not None and not isinstance(ev["memo"], str):
        raise Bad("INVALID_FIELD")
    if "amount" in TYPE_FIELDS[typ] and ev["amount"] <= 0:
        raise Bad("INVALID_FIELD")
    if typ == "CARD_TXN" and ev["entry_mode"] not in ("ONLINE", "POS"):
        raise Bad("INVALID_FIELD")
    if typ == "ANALYST_VERDICT":
        if ev["verdict"] not in ("FRAUD", "LEGIT") or ev["ref_seq"] < 1:
            raise Bad("INVALID_FIELD")
    if typ == "SESSION_START":
        cfg = ev["config"]
        _require(cfg, {"night_start": None, "night_end": None, "hold_capacity_per_hour": I,
                       "gap_timeout_ms": I, "accounts": None, "rules": O})
        _ts(cfg["night_start"]), _ts(cfg["night_end"])
        if not isinstance(cfg["accounts"], list) or cfg["hold_capacity_per_hour"] < 0 or cfg["gap_timeout_ms"] < 0:
            raise Bad("INVALID_FIELD")
        for a in cfg["accounts"]:
            if not isinstance(a, dict):
                raise Bad("INVALID_FIELD")
            _require(a, {"account_id": S, "customer_id": S, "balance": I})
    return t


def payload_key(ev):
    e = {k: v for k, v in ev.items() if k != "received_at"}
    return json.dumps(e, sort_keys=True, ensure_ascii=False)


# ------------------------------------------------------------------ night state
class Night:
    def __init__(self, sid, cfg):
        self.sid = sid
        self.cfg = cfg
        self.cap = cfg["hold_capacity_per_hour"]
        self.gap = cfg["gap_timeout_ms"] / 1000.0
        self.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        self.frozen = set()
        self.fraud_payees = set()
        self.history = []            # [(ts_epoch, event)] processed, in seq order
        self.events = {}             # seq -> event (processed)
        self.ruleset = None          # compiled
        self.default = (cfg.get("rules") or {}).get("default") or {"decision": "APPROVE", "reason": "NONE"}
        self.responses = {}          # seq -> (payload_key, status, body)
        self.given_up = set()
        self.pending = {}            # seq -> (key, event, ts, future, precompile_task)
        self.next_seq = 2
        self.lock = asyncio.Lock()
        self.timer = None
        self.timer_target = None
        self.holds = {}              # seq -> dict(account, amount, internal_to, open)
        self.hold_counts = {}        # "YYYY-mm-dd HH" -> n


NIGHTS = {}
START_LOCKS = {}


def money_body(decision, reasons, matched, actions, bal, facts, expl):
    return {"decision": decision, "reason_codes": reasons, "matched_rules": matched,
            "actions": actions, "balance_after": bal, "facts": facts, "explanation": expl}


def process_money(n: Night, ev, t):
    acct = ev["account_id"]
    amt = ev["amount"]
    typ = ev["type"]
    if typ in IN_TYPES:
        n.balances[acct] += amt
        return money_body("APPROVE", ["NONE"], [], [], n.balances[acct], {},
                          f"Incoming {typ} of {amt} credited to {acct}; money in is always approved.")
    if acct in n.frozen:
        return money_body("DECLINE", ["ACCOUNT_FROZEN"], [], [], n.balances[acct], {},
                          f"Account {acct} is frozen; every money-out event is declined.")
    if n.balances[acct] < amt:
        return money_body("DECLINE", ["INSUFFICIENT_FUNDS"], [], [], n.balances[acct], {},
                          f"Available balance {n.balances[acct]} is lower than the amount {amt}.")

    # ---- step 4: rule engine
    cache = {}
    get = lambda name: resolve_fact(name, ev, t, n, cache)
    facts, matched, mrules = {}, [], []
    if n.ruleset is not None:
        for name in reportable_facts(n.ruleset):
            v = get(name)
            facts[name] = None if v is MISSING else v
        for r in n.ruleset["rules"]:
            if eval_cond(r["when"], get):
                matched.append(r["id"])
                mrules.append(r)
                if r["stop"]:
                    break
    if mrules:
        decision = max((r["then"]["decision"] for r in mrules), key=lambda d: SEVERITY[d])
        reasons = []
        for r in mrules:
            rc = r["then"]["reason"]
            if rc != "NONE" and rc not in reasons:
                reasons.append(rc)
        reasons = reasons or ["NONE"]
    else:
        decision = n.default.get("decision", "APPROVE")
        reasons = [n.default.get("reason", "NONE")]

    # ---- step 5: hold capacity
    if decision == "HOLD":
        hk = datetime.fromtimestamp(t, DHAKA).strftime("%Y-%m-%d %H")
        if n.hold_counts.get(hk, 0) >= n.cap:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        else:
            n.hold_counts[hk] = n.hold_counts.get(hk, 0) + 1

    # ---- step 6: freeze
    actions = []
    if decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in mrules):
        actions = [{"type": "FREEZE", "account_id": acct}]
        n.frozen.add(acct)

    # ---- step 7: apply
    internal_to = None
    if typ == "TRANSFER" and ev["rail"] == "INTERNAL":
        internal_to = ev["counterparty"]["account_id"]
    if decision == "APPROVE":
        n.balances[acct] -= amt
        if internal_to is not None:
            n.balances[internal_to] = n.balances.get(internal_to, 0) + amt
    elif decision == "HOLD":
        n.balances[acct] -= amt
        n.holds[ev["seq"]] = {"account": acct, "amount": amt, "internal_to": internal_to, "open": True}

    fact_txt = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
    if mrules:
        expl = f"{decision} by {', '.join(matched)} ({', '.join(reasons)}); facts: {fact_txt}."
    else:
        expl = f"{decision}: no rule matched, ruleset default applied ({', '.join(reasons)}); facts: {fact_txt}."
    if reasons == ["HOLD_CAPACITY_EXCEEDED"]:
        expl = f"Rules said HOLD ({', '.join(matched)}) but this hour's analyst capacity is used up, so APPROVE; facts: {fact_txt}."
    return money_body(decision, reasons, matched, actions, n.balances[acct], facts, expl)


def process_verdict(n: Night, ev):
    ref = ev["ref_seq"]
    target = n.events.get(ref)
    h = n.holds.get(ref)
    if h and h["open"]:
        h["open"] = False
        if ev["verdict"] == "FRAUD":
            n.balances[h["account"]] += h["amount"]
        elif h["internal_to"] is not None:
            n.balances[h["internal_to"]] = n.balances.get(h["internal_to"], 0) + h["amount"]
    if ev["verdict"] == "FRAUD" and target is not None and target["type"] == "TRANSFER":
        n.fraud_payees.add(target["counterparty"]["account_id"])


async def process_event(n: Night, ev, t, pre):
    """Process one in-order event. Returns (status, body)."""
    typ = ev["type"]
    status, body = 200, dict(ACK)
    if typ == "RULES_UPDATE":
        try:
            n.ruleset = await pre
            n.default = n.ruleset["default"]
        except Exception as e:
            log.warning("%s seq %s compile failed: %s", n.sid, ev["seq"], e)
            status, body = 422, {"error": "COMPILATION_FAILED"}
    elif typ in MONEY_TYPES:
        body = process_money(n, ev, t)
    elif typ == "ANALYST_VERDICT":
        process_verdict(n, ev)
    n.history.append((t, ev))
    n.events[ev["seq"]] = ev
    return status, body


# ------------------------------------------------------------------ ordering
async def drain(n: Night):
    async with n.lock:
        while n.next_seq in n.pending:
            seq = n.next_seq
            key, ev, t, fut, pre = n.pending.pop(seq)
            try:
                status, body = await process_event(n, ev, t, pre)
            except Exception as e:  # never crash a night
                log.exception("processing error %s seq %s: %s", n.sid, seq, e)
                status, body = 200, dict(ACK)
            n.responses[seq] = (key, status, body)
            n.next_seq += 1
            if not fut.done():
                fut.set_result((status, body))
        _arm_timer(n)


def _arm_timer(n: Night):
    if n.pending and n.next_seq not in n.pending:
        if n.timer_target != n.next_seq or n.timer is None or n.timer.done():
            if n.timer and not n.timer.done():
                n.timer.cancel()
            n.timer_target = n.next_seq
            n.timer = asyncio.ensure_future(_gap_timer(n, n.next_seq))
    else:
        if n.timer and not n.timer.done():
            n.timer.cancel()
        n.timer, n.timer_target = None, None


async def _gap_timer(n: Night, target):
    await asyncio.sleep(n.gap)
    async with n.lock:
        if n.next_seq != target or target in n.pending or not n.pending:
            return
        low = min(n.pending)
        for s in range(n.next_seq, low):
            n.given_up.add(s)
            log.info("%s gave up seq %s", n.sid, s)
        n.next_seq = low
        n.timer, n.timer_target = None, None
    await drain(n)


def err(code, status=400):
    return JSONResponse({"error": code}, status_code=status)


def reply(status, body):
    return JSONResponse(body, status_code=status)


# ------------------------------------------------------------------ HTTP
@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/")
async def root():
    return {"service": "Night Watch", "status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    started = time.monotonic()
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return err("MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err("MALFORMED_JSON")
    try:
        t = validate(ev)
    except Bad as b:
        return err(b.code, b.status)

    sid, seq, typ = ev["session_id"], ev["seq"], ev["type"]
    key = payload_key(ev)

    # ---------------- SESSION_START
    if typ == "SESSION_START":
        lock = START_LOCKS.setdefault(sid, asyncio.Lock())
        async with lock:
            n = NIGHTS.get(sid)
            if n is not None:
                if 1 in n.responses:
                    k0, st, body = n.responses[1]
                    return reply(st, body) if k0 == key else err("PAYLOAD_MISMATCH", 409)
            if seq != 1:
                return err("INVALID_FIELD")
            n = Night(sid, ev["config"])
            status, body = 200, dict(ACK)
            try:
                n.ruleset = await compile_ruleset(ev["config"]["rules"],
                                                  REQUEST_BUDGET - (time.monotonic() - started))
                n.default = n.ruleset["default"]
            except Exception as e:
                log.warning("%s SESSION_START compile failed: %s", sid, e)
                status, body = 422, {"error": "COMPILATION_FAILED"}
            n.history.append((t, ev))
            n.events[1] = ev
            n.responses[1] = (key, status, body)
            NIGHTS[sid] = n
            return reply(status, body)

    n = NIGHTS.get(sid)
    if n is None:
        return err("UNKNOWN_SESSION")

    # session-dependent validation
    if typ in MONEY_TYPES:
        if ev["account_id"] not in n.balances:
            return err("UNKNOWN_ACCOUNT")
        if typ == "TRANSFER" and ev["rail"] == "INTERNAL" and ev["counterparty"]["account_id"] not in n.balances:
            return err("UNKNOWN_ACCOUNT")

    # ---------------- idempotency / staleness
    if seq in n.responses:
        k0, st, body = n.responses[seq]
        return reply(st, body) if k0 == key else err("PAYLOAD_MISMATCH", 409)
    if seq in n.given_up or seq < n.next_seq:
        return err("STALE_SEQ", 409)
    if seq in n.pending:
        k0, _, _, fut, _ = n.pending[seq]
        if k0 != key:
            return err("PAYLOAD_MISMATCH", 409)
    else:
        fut = asyncio.get_event_loop().create_future()
        pre = None
        if typ == "RULES_UPDATE":
            pre = asyncio.ensure_future(compile_ruleset(ev["rules"], REQUEST_BUDGET - (time.monotonic() - started)))
        n.pending[seq] = (key, ev, t, fut, pre)
        asyncio.ensure_future(drain(n))

    try:
        status, body = await asyncio.wait_for(asyncio.shield(fut), timeout=max(0.1, 7.8 - (time.monotonic() - started)))
    except asyncio.TimeoutError:
        log.error("%s seq %s timed out waiting", sid, seq)
        return err("STALE_SEQ", 409)
    return reply(status, body)
