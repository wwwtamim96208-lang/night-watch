"""Feature and built-in fact computation (Rule Language §1.5, §1.6, §2)."""
from datetime import datetime, timezone, timedelta

DHAKA = timezone(timedelta(hours=6))

OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_TYPES = OUT_TYPES | IN_TYPES


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def parse_ts(s):
    return datetime.fromisoformat(s)


# ---- key extractors -------------------------------------------------------
def _cust(ev):
    c = ev.get("customer")
    return c.get("id") if isinstance(c, dict) else None


def _payee(ev):
    c = ev.get("counterparty")
    return c.get("account_id") if isinstance(c, dict) else None


KEYS = {
    "account": lambda ev: ev.get("account_id"),
    "customer": _cust,
    "card": lambda ev: ev.get("card_id"),
    "device": lambda ev: ev.get("device_id"),
    "payee": _payee,
}


def _path(ev, path):
    cur = ev
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def _typed(v):
    # "values of different types differ"
    return (type(v).__name__, v) if not isinstance(v, (dict, list)) else (type(v).__name__, repr(v))


# ---- feature specs --------------------------------------------------------
# agg: count | sum | max | distinct:<path> | mins_since | last:<path>
def F(types, key, agg, window=None, inc=False, filt=None):
    return dict(types=set(types), key=key, agg=agg, window=window, inc=inc, filt=filt)


failed = lambda ev: ev.get("success") is False
succeeded = lambda ev: ev.get("success") is True
OUT = list(OUT_TYPES)

FEATURES = {
    "f.agents_90m": F(["MFS_CASHOUT"], "account", "distinct:agent_id", 90, inc=True),
    "f.bills_20m": F(["BILL_PAY"], "account", "count", 20),
    "f.card_30m": F(["CARD_TXN"], "card", "count", 30),
    "f.card_cnt_5m": F(["CARD_TXN"], "card", "count", 5),
    "f.card_count_10m": F(["CARD_TXN"], "card", "count", 10),
    "f.card_max_120m": F(["CARD_TXN"], "card", "max", 120, inc=True),
    "f.card_max_30m": F(["CARD_TXN"], "card", "max", 30),
    "f.card_txn_15m": F(["CARD_TXN"], "card", "count", 15),
    "f.cash_count_60m": F(["MFS_CASHOUT"], "customer", "count", 60),
    "f.cash_max_45m": F(["MFS_CASHOUT"], "account", "max", 45),
    "f.cashouts_10m": F(["MFS_CASHOUT"], "account", "count", 10),
    "f.cp_senders_30m": F(["TRANSFER"], "payee", "distinct:account_id", 30, inc=True),
    "f.cust_amt_60m": F(["TRANSFER", "LOGIN"], "customer", "sum", 60),
    "f.dev_big_60m": F(["TRANSFER", "MFS_CASHOUT"], "device", "count", 60,
                       filt=lambda ev: is_int(ev.get("amount")) and ev["amount"] >= 10000),
    "f.dev_fail_30m": F(["LOGIN"], "device", "count", 30, filt=failed),
    "f.dev_people_60m": F(["LOGIN", "TRANSFER"], "device", "distinct:customer.id", 60),
    "f.devices_60m": F(["LOGIN"], "customer", "distinct:device_id", 60),
    "f.failed_25m": F(["LOGIN"], "customer", "count", 25, filt=failed),
    "f.last_memo": F(["TRANSFER"], "account", "last:memo"),
    "f.last_out_memo": F(["TRANSFER", "MFS_CASHOUT"], "account", "last:memo"),
    "f.last_reset_method": F(["PASSWORD_RESET"], "customer", "last:method"),
    "f.mins_since_device_change": F(["DEVICE_CHANGE"], "customer", "mins_since"),
    "f.mins_since_fail": F(["LOGIN"], "customer", "mins_since", filt=failed),
    "f.mins_since_login": F(["LOGIN"], "customer", "mins_since", filt=succeeded),
    "f.mins_since_out": F(OUT, "account", "mins_since"),
    "f.mins_since_reset": F(["PASSWORD_RESET"], "customer", "mins_since"),
    "f.mins_since_sim_swap": F(["SIM_SWAP"], "customer", "mins_since"),
    "f.new_device": F(["DEVICE_CHANGE"], "customer", "last:new_device_id"),
    "f.out_cnt_60m": F(OUT, "account", "count", 60),
    "f.out_new_sum_90m": F(["TRANSFER"], "account", "sum", 90,
                           filt=lambda ev: _path(ev, "counterparty.first_seen") is None),
    "f.out_sum_30m_inc": F(OUT, "account", "sum", 30, inc=True),
    "f.payers_60m": F(["TRANSFER"], "payee", "distinct:account_id", 60),
    "f.senders_15m": F(["TRANSFER"], "payee", "distinct:account_id", 15, inc=True),
    "f.senders_to_cp_60m": F(["TRANSFER"], "payee", "distinct:account_id", 60, inc=True),
    "f.small_card_10m": F(["CARD_TXN"], "card", "count", 10,
                          filt=lambda ev: is_int(ev.get("amount")) and ev["amount"] <= 100),
    "f.tr_max_60m": F(["TRANSFER"], "account", "max", 60),
}
for n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{n}m"] = F(["LOGIN"], "customer", "count", n, filt=failed)
for n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{n}m"] = F(OUT, "account", "count", n)
for n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{n}m"] = F(OUT, "account", "sum", n)

BUILTINS = {
    "account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}

MISSING = object()  # sentinel for "missing"


def compute_feature(name, ev, t, history):
    """history: list of (ts_epoch, event) of earlier processed events, in seq order."""
    spec = FEATURES.get(name)
    if spec is None:
        return MISSING
    keyf = KEYS[spec["key"]]
    k = keyf(ev)
    if k is None:
        return MISSING
    W = spec["window"]
    agg = spec["agg"]
    filt = spec["filt"]

    def qualifies(e, et):
        if e["type"] not in spec["types"]:
            return False
        kv = keyf(e)
        if kv is None or kv != k or type(kv) is not type(k):
            return False
        if W is not None and not (t - W * 60 <= et <= t):
            return False
        if filt and not filt(e):
            return False
        return True

    items = [(et, e) for et, e in history if qualifies(e, et)]
    if spec["inc"] and qualifies(ev, t):
        items.append((t, ev))

    if agg == "count":
        return len(items)
    if agg == "sum":
        return sum(e["amount"] for _, e in items if is_int(e.get("amount")))
    if agg == "max":
        vals = [e["amount"] for _, e in items if is_int(e.get("amount"))]
        return max(vals) if vals else MISSING
    if agg.startswith("distinct:"):
        p = agg.split(":", 1)[1]
        vals = set()
        for _, e in items:
            v = _path(e, p)
            if v is not None:
                vals.add(_typed(v))
        return len(vals)
    if agg == "mins_since":
        if not items:
            return MISSING
        et = items[-1][0]
        return int((t - et) // 60)
    if agg.startswith("last:"):
        if not items:
            return MISSING
        v = _path(items[-1][1], agg.split(":", 1)[1])
        return MISSING if v is None else v
    return MISSING


def compute_builtin(name, ev, t, state):
    typ = ev.get("type")
    out = typ in OUT_TYPES
    if name == "account.balance":
        return state.balances.get(ev.get("account_id"), MISSING) if out else MISSING
    if name == "txn.hour":
        return datetime.fromtimestamp(t, DHAKA).hour if out else MISSING
    if name == "txn.geo_is_home":
        if not out or ev.get("geo") is None:
            return MISSING
        return ev.get("geo") == _path(ev, "customer.home_geo")
    if name == "txn.amount_pct_of_monthly_avg":
        if not out or not is_int(ev.get("amount")):
            return MISSING
        avg = _path(ev, "customer.avg_monthly_out")
        avg = avg if is_int(avg) else 0
        return (ev["amount"] * 100) // max(1, avg)
    if typ != "TRANSFER":
        return MISSING
    cp = ev.get("counterparty") or {}
    if name == "counterparty.is_new":
        return cp.get("first_seen") is None
    if name == "counterparty.first_seen_days":
        fs = cp.get("first_seen")
        if fs is None:
            return MISSING
        d0 = datetime.strptime(fs, "%Y-%m-%d").date()
        d1 = datetime.fromtimestamp(t, DHAKA).date()
        return (d1 - d0).days
    if name == "counterparty.confirmed_fraud":
        return cp.get("account_id") in state.fraud_payees
    if name == "counterparty.mins_since_beneficiary_add":
        payee = cp.get("account_id")
        cust = _cust(ev)
        last = None
        for et, e in state.history:
            if (e["type"] == "BENEFICIARY_ADD" and _cust(e) == cust
                    and _path(e, "beneficiary.account_id") == payee):
                last = et
        return MISSING if last is None else int((t - last) // 60)
    return MISSING


def resolve_fact(name, ev, t, state, cache):
    if name in cache:
        return cache[name]
    if name.startswith("event."):
        v = _path(ev, name[6:])
        v = MISSING if v is None else v
    elif name.startswith("f."):
        v = compute_feature(name, ev, t, state.history)
    elif name in BUILTINS:
        v = compute_builtin(name, ev, t, state)
    else:
        v = MISSING
    cache[name] = v
    return v


def is_known_reportable(name):
    """Facts that go into the `facts` object: features and built-ins in the table."""
    return name in FEATURES or name in BUILTINS
