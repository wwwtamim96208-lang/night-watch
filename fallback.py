"""Deterministic backup compiler for the desk's spoken rules (used when the LLM is unavailable or fails).

It follows the conventions of Rule Language §1.7: fixed outcome words, fixed boundary words, explicit grouping
("both … and …", "either … or …", "all of these: …", "any one of these: …", "N things: …"), quoted open values
and digits for numbers. Anything it cannot map to a keyword becomes an `undefined.*` fact (always missing).
"""
import re

REASONS = [
    ("account takeover", "ACCOUNT_TAKEOVER"), ("mule activity", "MULE_ACTIVITY"),
    ("social engineering scam", "SOCIAL_ENGINEERING_SCAM"), ("card testing", "CARD_TESTING"),
    ("dormant reactivation", "DORMANT_REACTIVATION"), ("no fraud reason", "NONE"),
]


class ParseError(Exception):
    pass


# ------------------------------------------------------------------ masking
def _mask(text):
    store = {}
    n = [0]

    def put(v, p):
        k = f"{p}{n[0]}"
        n[0] += 1
        store[k] = v
        return k

    t = text.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
    t = re.sub(r'"([^"]*)"', lambda m: " " + put(m.group(1), "QQ") + " ", t)
    t = re.sub(r"\s+", " ", t)
    # empty lists / groups
    t = re.sub(r"\ball of an empty list of conditions[^.;:]*?always true", " TRUECOND ", t, flags=re.I)
    t = re.sub(r"\b(?:any|at least one|one)(?: one)? of an empty list of conditions[^.;:]*?never true", " FALSECOND ", t, flags=re.I)
    t = re.sub(r"\ban empty list of values,? which is (?:never|always) true", lambda m: " " + put([], "LL") + " ", t, flags=re.I)
    t = re.sub(r"\ban empty list(?: of values)?", lambda m: " " + put([], "LL") + " ", t, flags=re.I)
    t = re.sub(r"\bor (more|less|fewer|older|over)\b", lambda m: "OR" + m.group(1).upper(), t, flags=re.I)
    t = re.sub(r"\bcontains any of(?: these| the following)?(?: values| words)?,?\s*ignoring case\s*:?", " CONTAINSANY ", t, flags=re.I)
    t = re.sub(r",?\s*\b(?:counting|including|together with|plus) (?:this|the current) (?:one|event|payment|transfer|card payment|cash-?out|transaction)(?: too| as well| itself)?\s*,?",
               " INCCURRENT ", t, flags=re.I)
    # outgoing-payment family and other type lists
    t = re.sub(r"\(?\s*(?:an? )?transfers?,\s*(?:an? )?MFS cash-?outs?,\s*(?:an? )?card payments?,?\s*(?:or|and)\s*"
               r"(?:an? )?bill payments?\s*\)?", " OUTPAY ", t, flags=re.I)
    t = re.sub(r"\(?\s*(?:an? )?transfers? or (?:an? )?MFS cash-?outs?\s*\)?", " TRORMFS ", t, flags=re.I)
    t = re.sub(r"\(?\s*(?:an? )?MFS cash-?outs? or (?:an? )?transfers?\s*\)?", " TRORMFS ", t, flags=re.I)
    t = re.sub(r"\(?\s*(?:an? )?(?:transfers? or (?:an? )?logins?|logins? or (?:an? )?transfers?)\s*\)?", " TRORLOGIN ", t, flags=re.I)
    # value lists
    val = r"(?!LL\d)(?:QQ\d+|-?\d+|true|false|null|[A-Z][A-Z0-9_+\-]{1,})"
    lst = rf"({val}(?:\s*(?:,\s*(?:and |or )?|and |or )\s*{val})*)"

    def mk_list(m):
        items = re.findall(val, m.group(2))
        return m.group(1) + " " + put([_value(i, store) for i in items], "LL") + " "

    t = re.sub(rf"((?i:one of|none of|CONTAINSANY)\s*(?i:these|the following|the values|these values)?\s*"
               rf"(?i:values)?\s*:?\s*){lst}", mk_list, t)
    t = re.sub(r"\s+", " ", t).strip()
    return t, store


def _value(tok, store):
    if tok.startswith("QQ") and tok in store:
        return store[tok]
    if re.fullmatch(r"-?\d+", tok):
        return int(tok)
    if tok == "true":
        return True
    if tok == "false":
        return False
    if tok == "null":
        return None
    return tok


# ------------------------------------------------------------------ outcome
def _outcome(t):
    low = t.lower()
    m = re.search(r"\b(approve|hold|decline) it\b", low)
    if not m:
        raise ParseError("no decision")
    decision = {"approve": "APPROVE", "hold": "HOLD", "decline": "DECLINE"}[m.group(1)]
    reason = None
    for phrase, code in REASONS:
        if phrase in low:
            reason = code
            break
    if reason is None:
        raise ParseError("no reason")
    freeze = "freeze the account" in low or "freezes the account" in low
    if re.search(r"(?:don't|do not|doesn't|never) check any (?:further|more|other) rules", low):
        stop = True
    elif "keep checking the rest" in low or "keep checking" in low:
        stop = False
    else:
        raise ParseError("no stop")
    return decision, reason, freeze and decision == "DECLINE", stop, m


OUTCOME_BITS = [
    r"\b(?:then |and |so |,\s*)*(?:approve|hold|decline) it(?: for (?:the )?analysts?(?: to review)?)?",
    r"\b(?:and |,\s*)*(?:treat it )?as (?:an? )?(?:account takeover|mule activity|social engineering scam|card testing|dormant reactivation)",
    r"\b(?:and |,\s*)*with no fraud reason",
    r"\b(?:and |,\s*)*(?:also )?freeze the account",
    r"\b(?:and |,\s*)*(?:once|when|if) (?:that|this|it) (?:matches|fires|applies)[, ]*",
    r"\b(?:and |,\s*)*(?:then )?(?:don't|do not) check any (?:further|more|other) rules",
    r"\b(?:and |,\s*)*(?:then )?keep checking the rest",
]


def _condition_text(t, dm):
    low = t.lower()
    lead = re.match(r"\s*(?:if|when|whenever|in case)\b\s*", low)
    if lead:
        cond = t[lead.end():dm.start()]
    else:
        after = low[dm.end():]
        k = re.search(r"\b(?:when|if|whenever|in case)\b", after)
        if not k:
            raise ParseError("no condition")
        cond = t[dm.end() + k.end():]
    for pat in OUTCOME_BITS:
        cond = re.sub(pat, " ", cond, flags=re.I)
    cond = re.split(r"\.\s+(?=[A-Z])", cond.strip())[0]
    cond = re.sub(r"\s+", " ", cond).strip(" ,.;")
    cond = re.sub(r"(?:,\s*)?\bthen$", "", cond, flags=re.I).strip(" ,.;")
    return cond


# ------------------------------------------------------------------ grouping
LEAD_JUNK = re.compile(
    r"^(?:(?:and|but|also|then|plus|as well)\b[ ,]*|on top of (?:both of |all of )?(?:those|that|these|this|them)[ ,]*|"
    r"in addition[ ,]*|additionally[ ,]*|at the same time[ ,]*)+", re.I)
LIST_ALL = re.compile(r"^(?:all of (?:these|the following)(?: \w+)?|(?:these |the following )?(?:two|three|four|five|six|\d+) "
                      r"(?:things|conditions)(?: (?:come together|are (?:all )?true|all hold|hold|at once|together))?|"
                      r"all (?:two|three|four|five|six|\d+) of (?:these|the following)(?: are true)?|every one of these)"
                      r"(?: (?:are|is) (?:true|met))?\s*:\s*", re.I)
LIST_ANY = re.compile(r"^(?:any (?:one )?of (?:these|the following)(?: \w+)?|at least one of (?:these|the following)"
                      r"(?: \w+)?)(?: (?:is|are) (?:true|met))?\s*:\s*", re.I)


def _clean(s):
    s = s.strip(" ,.;:")
    prev = None
    while prev != s:
        prev = s
        s = LEAD_JUNK.sub("", s).strip(" ,.;:")
    return s


def _words(s):
    return [(m.group(0), m.start(), m.end()) for m in re.finditer(r"\S+", s)]


def _split_binary(s, opener, closer):
    """s starts after 'both'/'either'; returns (left, right) split at the matching closer."""
    stack = [closer]
    for w, a, b in _words(s):
        lw = w.lower().strip(",;:")
        if lw == "both":
            stack.append("and")
        elif lw == "either":
            stack.append("or")
        elif lw == stack[-1] and a > 0:
            stack.pop()
            if not stack:
                return s[:a], s[b:]
    raise ParseError(f"unbalanced {opener}")


LIST_MARK = re.compile(r"(?:all of (?:these|the following)(?: \w+)?|(?:two|three|four|five|six|\d+) (?:things|conditions)[^:]{0,30}|"
                       r"any (?:one )?of (?:these|the following)(?: \w+)?|at least one of (?:these|the following)(?: \w+)?)\s*:$", re.I)


def _split_top(s):
    """Split a spoken list at depth 0. Returns (items, kind)."""
    items, kind, stack, last = [], "all", [], 0
    for m in re.finditer(r"[,;]\s*(?:and |or )?|[^\s,;]+", s):
        tok = m.group(0)
        if tok[0] in ",;":
            if not stack:
                items.append(s[last:m.start()])
                last = m.end()
                if tok.rstrip().endswith("or"):
                    kind = "any"
            continue
        if tok.endswith(":") and LIST_MARK.search(s[:m.end()]) and not stack:
            break  # a nested list marker absorbs the rest
        w = tok.lower().strip(",;:")
        if w == "both":
            stack.append("and")
        elif w == "either":
            stack.append("or")
        elif stack and w == stack[-1]:
            stack.pop()
    items.append(s[last:])
    items = [x for x in (_clean(i) for i in items) if x]
    return items, kind


def parse_cond(s, store, depth=0):
    if depth > 12:
        raise ParseError("too deep")
    s = _clean(s)
    if not s:
        raise ParseError("empty condition")
    m = re.match(r"^it is not the case that\s+", s, re.I)
    if m and (LIST_ALL.match(s[m.end():]) or LIST_ANY.match(s[m.end():])):
        return {"not": parse_cond(s[m.end():], store, depth + 1)}
    m2 = LIST_ALL.match(s)
    if m2:
        items, _ = _split_top(s[m2.end():])
        return {"all": [parse_cond(i, store, depth + 1) for i in items]}
    m2 = LIST_ANY.match(s)
    if m2:
        items, _ = _split_top(s[m2.end():])
        return {"any": [parse_cond(i, store, depth + 1) for i in items]}
    items, kind = _split_top(s)
    if len(items) > 1:
        return {kind: [parse_cond(i, store, depth + 1) for i in items]}
    if m:
        return {"not": parse_cond(s[m.end():], store, depth + 1)}
    m = re.match(r"^(both|either)\s+", s, re.I)
    if m:
        op = m.group(1).lower()
        left, right = _split_binary(s[m.end():], op, "and" if op == "both" else "or")
        return {"all" if op == "both" else "any": [parse_cond(left, store, depth + 1),
                                                   parse_cond(right, store, depth + 1)]}
    # "A and B" / "A or B" with explicit group words inside
    for word, kind in ((" and ", "all"), (" or ", "any")):
        if re.search(r"\b(?:both|either|it is not the case)\b", s, re.I):
            break
    return parse_leaf(s, store)


# ------------------------------------------------------------------ leaves
NUM = r"(-?\d+)"
UNIT = r"(?:\s*(?:taka|tk|minutes?|mins?|times|days?|hours?|percent|%|payments?|logins?|attempts?|transactions?))?(?:\s*(?:ago|old))?"


def _window(low):
    m = re.search(r"(?:in|within|during|over|across) (?:the )?(?:last |past |previous )?(\d+) minutes", low)
    if not m:
        m = re.search(r"(?:last|past|previous) (\d+) minutes", low)
    return int(m.group(1)) if m else None


def _strip_window(low):
    return re.sub(r"(?:in|within|during|over|across) (?:the )?(?:last |past |previous )?\d+ minutes(?: (?:before|leading up to|prior to) (?:this|the current)(?: one| event| payment| transaction)?)?", " ", low)


ENUMS = {
    "event.rail": {"npsb": "NPSB", "beftn": "BEFTN", "rtgs": "RTGS", "internal": "INTERNAL"},
    "event.entry_mode": {"online": "ONLINE", "point of sale": "POS", "pos": "POS", "in person": "POS"},
    "event.customer.segment": {"student": "STUDENT", "salaried": "SALARIED", "business": "BUSINESS",
                               "elderly": "ELDERLY", "expat famil": "EXPAT_FAMILY", "general": "GENERAL"},
}
TYPE_WORDS = [("mfs cash", "MFS_CASHOUT"), ("card payment", "CARD_TXN"), ("bill payment", "BILL_PAY"),
              ("transfer", "TRANSFER"), ("salary credit", "SALARY_CREDIT"), ("remittance", "REMITTANCE_IN")]


def _fact(low):
    """Map a leaf phrase (lower-case, masked) to a keyword."""
    W = _window(low)
    inc = "inccurrent" in low or bool(re.search(r"(?:including|counting|together with|plus) (?:this|the current)|this one (?:included|counts|too)|"
                         r"(?:this|the current) (?:one|payment|event|transfer|card payment|cash-out) (?:also |itself )?(?:counts|included)", low))
    distinct = bool(re.search(r"\bdifferent\b|\bdistinct\b|\bseparate\b|\bunique\b", low))
    largest = bool(re.search(r"\b(?:largest|biggest|highest|maximum|max|single largest)\b", low))
    total = bool(re.search(r"\b(?:total|sum|added up|combined|altogether|in all)\b", low))
    since = bool(re.search(r"\bago\b|\bsince\b|minutes (?:have )?passed|how long", low))
    failed = bool(re.search(r"fail|unsuccessful|wrong password|did not work|didn't work", low))
    login = bool(re.search(r"log ?in|logins?|sign(?:ed)? in", low))

    def win(name, allowed):
        return name.format(W) if W in allowed else f"undefined.{name.format(W)}"

    if re.search(r"\b(?:score|risk level|rating|reputation|probability|likelihood|velocity)\b", low):
        return "undefined.unmapped"
    if "sim" in low and ("swap" in low or "replaced" in low):
        return "f.mins_since_sim_swap"
    if "password" in low and "reset" in low:
        if re.search(r"method|how (?:the|their|its)|by what|way", low):
            return "f.last_reset_method"
        return "f.mins_since_reset"
    if "device change" in low or re.search(r"(?:changed|moved|switched)\b.*\bdevice|device.*\b(?:changed|moved|switched)", low):
        if since or W is None and re.search(r"minutes", low):
            return "f.mins_since_device_change"
        return "f.new_device"
    if "beneficiar" in low or re.search(r"(?:added|saved) (?:this|the) payee", low):
        return "counterparty.mins_since_beneficiary_add"
    if login:
        if "device" in low and failed and re.search(r"same device|this device|that device|the device", low) and not distinct:
            return win("f.dev_fail_{}m", {30})
        if distinct and "device" in low:
            return win("f.devices_{}m", {60})
        if distinct and re.search(r"customer|people|person|users?", low):
            return win("f.dev_people_{}m", {60})
        if failed and since and W is None:
            return "f.mins_since_fail"
        if failed:
            if W == 25:
                return "f.failed_25m"
            return win("f.failed_logins_{}m", {20, 30, 45, 60})
        if since:
            return "f.mins_since_login"
    if "trorlogin" in low:
        if distinct:
            return win("f.dev_people_{}m", {60})
        return win("f.cust_amt_{}m", {60})
    if distinct and re.search(r"agent", low):
        return win("f.agents_{}m", {90})
    if distinct and re.search(r"customer|people|person", low) and "device" in low:
        return win("f.dev_people_{}m", {60})
    if distinct and re.search(r"account|sender|payer|people|customer", low) and re.search(r"payee|receiv|same account|this account|to it", low):
        if W == 30:
            return "f.cp_senders_30m"
        if W == 15:
            return "f.senders_15m"
        if W == 60:
            return "f.senders_to_cp_60m" if inc else "f.payers_60m"
        return f"undefined.senders_{W}m"
    if W is None and re.search(r"\bonline\b|point of sale|in person|\bpos\b|entry mode", low):
        return "event.entry_mode"
    if "card" in low and re.search(r"same card|this card|that card|the card", low):
        if largest:
            return win("f.card_max_{}m", {120, 30})
        if re.search(r"(?:100|small)", low):
            return win("f.small_card_{}m", {10})
        return {5: "f.card_cnt_5m", 10: "f.card_count_10m", 15: "f.card_txn_15m", 30: "f.card_30m"}.get(W, f"undefined.card_{W}m")
    if "trormfs" in low:
        if "memo" in low or "note" in low or "text" in low:
            return "f.last_out_memo"
        if "device" in low:
            return win("f.dev_big_{}m", {60})
    if "mfs" in low and ("cash" in low):
        if largest:
            return win("f.cash_max_{}m", {45})
        if re.search(r"same customer|this customer|the customer|they|customer has", low) and W == 60:
            return "f.cash_count_60m"
        if W == 10:
            return "f.cashouts_10m"
        if W == 60:
            return "f.cash_count_60m"
    if "bill payment" in low and W is not None:
        return win("f.bills_{}m", {20})
    if "outpay" in low:
        if since and W is None:
            return "f.mins_since_out"
        if total or "amount" in low:
            if inc:
                return win("f.out_sum_{}m_inc", {30})
            return win("f.out_sum_{}m", {15, 30, 60, 90})
        if W == 60:
            return "f.out_cnt_60m"
        return win("f.out_count_{}m", {10, 15, 20, 25, 30})
    if "transfer" in low and W is not None and (total or "amount" in low) and re.search(r"never paid|new payee|not paid before|first time", low):
        return win("f.out_new_sum_{}m", {90})
    if "transfer" in low and largest and W is not None:
        return win("f.tr_max_{}m", {60})
    if "memo" in low or "note" in low:
        if re.search(r"latest|last|previous|earlier", low) and "transfer" in low:
            return "f.last_memo"
        return "event.memo"
    if re.search(r"confirmed|fraudster", low):
        return "counterparty.confirmed_fraud"
    if re.search(r"first paid|first sent", low) and re.search(r"days", low):
        return "counterparty.first_seen_days"
    if re.search(r"never paid|not paid .*before|new payee|payee is new|paid before|has paid", low):
        return "counterparty.is_new"
    if re.search(r"balance|could still spend|available|can still spend", low):
        return "account.balance"
    if re.search(r"\bhour\b|clock", low):
        return "txn.hour"
    if re.search(r"percent|%|per cent", low) and "average" in low:
        return "txn.amount_pct_of_monthly_avg"
    if "home" in low and re.search(r"made|place|city|district|where|geo|from|in their|in the customer", low) and "usual" not in low:
        if re.search(r"(?:home city|home district|home geo|usual city) (?:is|equals)", low):
            return "event.customer.home_geo"
        return "txn.geo_is_home"
    if re.search(r"average monthly", low):
        return "event.customer.avg_monthly_out"
    if re.search(r"account (?:was )?opened|account age|age of the account|old is the account|how old", low):
        return "event.customer.account_age_days"
    if re.search(r"last active|inactive|since (?:the customer|they) (?:was|were) (?:last )?active|dormant for", low):
        return "event.customer.last_active_days"
    if re.search(r"\baged\b|age band|years old|age group", low):
        return "event.customer.age_band"
    if re.search(r"segment|elderly|student|salaried|expat|business customer|general customer", low):
        return "event.customer.segment"
    if re.search(r"\brail\b|sent (?:by|over|via|through)|\bnpsb|\bbeftn|\brtgs|internal", low):
        return "event.rail"
    if "merchant" in low:
        if re.search(r"countr", low):
            return "event.merchant.country"
        if re.search(r"categor|sells|kind|type", low):
            return "event.merchant.category"
        return "event.merchant.id"
    if re.search(r"online|point of sale|in person|entry mode|how the card", low):
        return "event.entry_mode"
    if "biller" in low or ("bill" in low and re.search(r"categor|kind|type", low)):
        return "event.biller_category"
    if re.search(r"salary", low) and re.search(r"paid|source|employer|who", low):
        return "event.source"
    if re.search(r"remittance|country", low) and re.search(r"from|country|source", low):
        return "event.source_country"
    if "payee" in low:
        if "bank" in low:
            return "event.counterparty.bank"
        if "name" in low:
            return "event.counterparty.name"
        if "account" in low:
            return "event.counterparty.account_id"
    if "agent" in low:
        return "event.agent_id"
    if "card" in low and re.search(r"\bid\b|which card|card used", low):
        return "event.card_id"
    if "device" in low:
        return "event.device_id"
    if re.search(r"\bamount\b|taka|sum of this|it is for|for \d+", low):
        return "event.amount"
    if re.search(r"(?:city|district|place|location|where)", low):
        return "event.geo"
    if re.search(r"it(?:'s| is) an? |the event is an? |this is an? ", low):
        return "event.type"
    return "undefined.unmapped"


def _enum_value(fact, low):
    if fact == "event.customer.age_band":
        m = re.search(r"(18-25|26-35|36-45|46-59|60\+)", low)
        if m:
            return m.group(1)
        if re.search(r"60 or ?(?:more|older|over)|over 60|60\+", low):
            return "60+"
        m = re.search(r"(\d+) (?:to|and|-) (\d+)", low)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
    if fact == "event.type":
        for w, v in TYPE_WORDS:
            if w in low:
                return v
    for word, v in ENUMS.get(fact, {}).items():
        if re.search(r"\b" + re.escape(word), low):
            return v
    return None


def parse_leaf(s, store):
    if s.strip() == "TRUECOND":
        return {"all": []}
    if s.strip() == "FALSECOND":
        return {"any": []}
    low = s.lower()
    fact = _fact(low)
    work = _strip_window(low)
    # remove fixed filters that belong to the feature definition
    if fact.startswith("f.dev_big"):
        work = re.sub(r"(?:of |with an amount of |worth |for )?(?:at least |)10000(?: taka)?(?: or more)?", " ", work, count=1)
    if fact.startswith("f.small_card"):
        work = re.sub(r"(?:of |for |worth )?(?:at most |no more than |)100(?: taka)?(?: or less)?", " ", work, count=1)
    qv = lambda k: store.get(k)

    # typed value phrases
    tm = re.search(r"the number (-?\d+)", work)
    typed = int(tm.group(1)) if tm else None
    sm = re.search(r"the string (qq\d+)", work)
    if sm:
        typed = store[sm.group(1).upper()]

    def lit(text):
        if typed is not None:
            return typed
        m = re.search(r"\b(qq\d+)\b", text)
        if m:
            return store[m.group(1).upper()]
        m = re.search(r"\b(true|false|null)\b", text)
        if m:
            return {"true": True, "false": False, "null": None}[m.group(1)]
        m = re.search(r"(?<![\w-])(-?\d+)\b", text)
        if m:
            return int(m.group(1))
        ev = _enum_value(fact, text)
        if ev is not None:
            return ev
        return None

    if re.search(r"is missing or null|missing or null", work):
        return {"fact": fact, "op": "is_missing", "value": None}
    m = re.search(r"containsany\s*(ll\d+)", work)
    if m:
        return {"fact": fact, "op": "contains_any", "value": store[m.group(1).upper()]}
    m = re.search(r"\b(none|one) of[^l]*?(ll\d+)", work)
    if m:
        return {"fact": fact, "op": "not_in" if m.group(1) == "none" else "in", "value": store[m.group(2).upper()]}
    m = re.search(r"(?:is not equal to|is something other than|is anything other than|is different from|does not equal|isn't equal to)\s+(.*)", work)
    if m:
        return {"fact": fact, "op": "neq", "value": lit(m.group(1))}
    if fact == "event.customer.age_band" or fact == "event.type" or fact in ENUMS:
        v = _enum_value(fact, work) if typed is None and not re.search(r"qq\d+", work) else lit(work)
        if v is not None:
            return {"fact": fact, "op": "eq", "value": v}
    for pat, op in ((rf"{NUM}{UNIT}\s*or ?(?:more|over|older)", "gte"), (rf"at least {NUM}", "gte"), (rf"{NUM}{UNIT}\s*or ?(?:less|fewer)", "lte"),
                    (rf"no more than {NUM}", "lte"), (rf"(?:more|greater|higher|larger) than {NUM}", "gt"),
                    (rf"(?:less|fewer|lower|smaller) than {NUM}", "lt")):
        m = re.search(pat, work)
        if m and typed is None:
            return {"fact": fact, "op": op, "value": int(m.group(1))}
    # booleans said by meaning
    if fact == "counterparty.is_new" and not re.search(r"\b(?:true|false)\b", work):
        neg = bool(re.search(r"has paid (?:them|this payee|it)? ?before|already paid|paid before", work)) and "never" not in work
        return {"fact": fact, "op": "eq", "value": not neg}
    if fact == "counterparty.confirmed_fraud" and not re.search(r"\b(?:true|false)\b", work):
        return {"fact": fact, "op": "eq", "value": not re.search(r"\bnot\b|\bnever\b", work)}
    if fact == "txn.geo_is_home" and not re.search(r"\b(?:true|false)\b", work):
        return {"fact": fact, "op": "eq", "value": not re.search(r"outside|away from|\bnot\b|other than", work)}
    v = lit(re.split(r"\b(?:is|equals|equal to|was|are|of)\b", work)[-1]) if re.search(r"\b(?:is|equals|was)\b", work) else lit(work)
    if v is None and typed is None and fact.startswith("undefined"):
        return {"fact": fact, "op": "eq", "value": True}
    if v is None and typed is None:
        raise ParseError(f"no value in leaf: {s}")
    return {"fact": fact, "op": "eq", "value": v}


def compile_fallback(text):
    t, store = _mask(text)
    decision, reason, freeze, stop, dm = _outcome(t)
    cond = _condition_text(t, dm)
    when = parse_cond(cond, store)
    return {"when": when, "then": {"decision": decision, "reason": reason, "freeze": freeze}, "stop": stop}
