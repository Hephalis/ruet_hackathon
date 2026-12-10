"""Deterministic English -> rule compiler (no API needed).

Relies on the desk's conventions (Rule Language §1.7): fixed outcome words,
fixed boundary words, explicit grouping, numbers in digits, open text in
double quotes, and fact descriptions precise enough that one keyword fits.

parse_rule(text) -> (rule, uncertain)
  rule:      {"when": ..., "then": {...}, "stop": bool}
  uncertain: True when some phrase could not be linked to a keyword with
             confidence (it was compiled as an undefined fact = missing).
Raises ParseError when the text cannot be parsed at all.
"""
import re

from .keywords import FEATURES, OUTGOING


class ParseError(Exception):
    pass


# ============================================================ vocab
SEGMENTS = [(r"expat famil(?:y|ies)", "EXPAT_FAMILY"), (r"students?", "STUDENT"),
            (r"salaried", "SALARIED"), (r"business(?:es)?", "BUSINESS"),
            (r"elderly", "ELDERLY"), (r"general", "GENERAL")]
AGE_BANDS = [(r"18(?:-| to )25", "18-25"), (r"26(?:-| to )35", "26-35"), (r"36(?:-| to )45", "36-45"),
             (r"46(?:-| to )59", "46-59"), (r"60(?:\+| ormore| and older| or older)", "60+")]
RAILS = [(r"npsb", "NPSB"), (r"beftn", "BEFTN"), (r"rtgs", "RTGS"),
         (r"internal(?:ly)?|within the bank|inside the bank", "INTERNAL")]
ENTRY = [(r"online", "ONLINE"), (r"point of sale|\bpos\b|in person|in-person", "POS")]
EVTYPES = [(r"mfs cash-?outs?|cash-?outs?", "MFS_CASHOUT"), (r"card payments?", "CARD_TXN"),
           (r"bill payments?", "BILL_PAY"), (r"transfers?", "TRANSFER")]
ENUMS = {
    "event.customer.segment": SEGMENTS, "event.customer.age_band": AGE_BANDS,
    "event.rail": RAILS, "event.entry_mode": ENTRY, "event.type": EVTYPES,
}
ENUM_WORD_RE = "|".join(p for table in ENUMS.values() for p, _ in table)

NUMWORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
REASONS = [(r"as an account takeover", "ACCOUNT_TAKEOVER"), (r"as mule activity", "MULE_ACTIVITY"),
           (r"as a social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
           (r"as card testing", "CARD_TESTING"), (r"as a dormant reactivation", "DORMANT_REACTIVATION"),
           (r"with no fraud reason", "NONE")]

KIND_WORD = (r"(?:an? )?(?:outgoing payments?|transfers?|mfs cash-?outs?|cash-?outs?|card payments?|"
             r"bill payments?|log-?ins?|logins?)")
KIND_MAP = [(r"outgoing payments?", set(OUTGOING)), (r"mfs cash-?outs?|cash-?outs?", {"MFS_CASHOUT"}),
            (r"card payments?", {"CARD_TXN"}), (r"bill payments?", {"BILL_PAY"}),
            (r"transfers?", {"TRANSFER"}), (r"log-?ins?|logins?", {"LOGIN"})]

FEATURE_TAG = {"f.dev_big_60m": "big", "f.small_card_10m": "small", "f.out_new_sum_90m": "newpayee",
               "f.dev_fail_30m": "fail", "f.failed_25m": "fail", "f.mins_since_fail": "fail",
               "f.mins_since_login": "success",
               **{f"f.failed_logins_{n}m": "fail" for n in (20, 30, 45, 60)}}

VAL = r"(the number -?\d+|the string @q\d+@|@q\d+@|true|false|null|-?\d+)"


# ============================================================ masking
class Ctx:
    def __init__(self):
        self.quotes: list[str] = []
        self.kinds: list[set] = []
        self.lists: list[tuple] = []   # (op, [raw items])
        self.uncertain = False


def _mask_quotes(text, ctx):
    def q(m):
        ctx.quotes.append(m.group(1))
        return f"@q{len(ctx.quotes) - 1}@"
    text = text.replace("“", '"').replace("”", '"').replace("’", "'").replace("‘", "'")
    return re.sub(r'"([^"]*)"', q, text)


def _kinds_of(fragment):
    out = set()
    for pat, ks in KIND_MAP:
        if re.search(pat, fragment):
            out |= ks
    return out


def _mask_kind_lists(s, ctx):
    pat = re.compile(rf"\(?\s*{KIND_WORD}(?:\s*(?:,|,? or|,? and)\s*{KIND_WORD})+\s*\)?")

    def k(m):
        ctx.kinds.append(_kinds_of(m.group(0)))
        return f" @k{len(ctx.kinds) - 1}@ "
    return pat.sub(k, s)


ITEM = rf"(?:the number -?\d+|the string @q\d+@|@q\d+@|-?\d+|true|false|null|{ENUM_WORD_RE})"


def _mask_value_lists(s, ctx):
    def add(op, items):
        ctx.lists.append((op, items))
        return f" @v{len(ctx.lists) - 1}@ "

    # empty lists, said explicitly
    s = re.sub(r"contains any of an empty list[^,.;]*?,? which is never true", lambda m: add("contains_any", []), s)
    s = re.sub(r"(?:is |are )?(one|none) of an empty list of values,? which is (?:never|always) true",
               lambda m: add("in" if m.group(1) == "one" else "not_in", []), s)
    trig = re.compile(r"(contains any of (?:these|the following|these words|these texts)?,? ignoring case,?:?"
                      r"|(?:is |are )?(?:one|none) of(?: these| the following| the values)?:?)\s*")
    sep = re.compile(r"\s*(?:,\s*(?:or|and)\s+|,\s*|\s+or\s+|\s+and\s+)")
    item = re.compile(ITEM)
    pos = 0
    while True:
        m = trig.search(s, pos)
        if not m:
            return s
        items, end = [], m.end()
        im = item.match(s, end)
        if not im:
            pos = m.end()
            continue
        items.append(im.group(0))
        end = im.end()
        while True:
            sm = sep.match(s, end)
            if not sm:
                break
            im = item.match(s, sm.end())
            # stop if the separator is really a connector to the next condition
            if not im or (im.group(0) in ("true", "false", "null") and False):
                break
            nxt = s[im.end():im.end() + 1]
            if nxt and nxt not in " ,.;:)" and not s[im.end():].startswith("@"):
                break
            items.append(im.group(0))
            end = im.end()
        word = m.group(1)
        op = "contains_any" if word.startswith("contains") else ("not_in" if "none" in word else "in")
        s = s[:m.start()] + add(op, items) + s[end:]
        pos = m.start() + 1


# ============================================================ outcome
def _outcome(s):
    decisions = set(re.findall(r"\b(approve|hold|decline) it\b", s))
    if len(decisions) != 1:
        raise ParseError(f"need exactly one decision, found {decisions or 'none'}")
    decision = decisions.pop().upper()
    reasons = [code for pat, code in REASONS if re.search(pat, s)]
    if len(reasons) != 1:
        raise ParseError(f"need exactly one reason, found {reasons}")
    freeze = bool(re.search(r"freeze the account", s))
    if re.search(r"(?:don't|do not|never) check any (?:further|more|other) rules", s):
        stop = True
    elif re.search(r"keep checking the rest", s):
        stop = False
    else:
        raise ParseError("stop flag not said")
    return {"decision": decision, "reason": reasons[0], "freeze": freeze and decision == "DECLINE"}, stop


def _strip_outcome(s):
    pre = r"(?:[,;]?\s*)(?:and\s+)?(?:then\s+)?"
    rules = [
        pre + r"(?:once (?:that|this|it|the rule) matches,?\s*)?(?:then\s+)?(?:don't|do not|never) check any (?:further|more|other) rules",
        pre + r"keep checking the rest",
        pre + r"(?:approve|hold|decline) it(?: for (?:the )?analysts?(?: to review)?)?",
        pre + r"(?:" + "|".join(p for p, _ in REASONS) + r")",
        pre + r"freeze the account",
    ]
    for r in rules:
        s = re.sub(r, " ", s)
    s = re.sub(r"\bonce (?:that|this|it) matches\b,?", " ", s)
    return s


# ============================================================ structure
TOKEN_STARTS = [
    ("NOT", re.compile(r"it(?: is|'s) not the case that\s+")),
    ("ALLN", re.compile(r"(?:all )?(?:of )?(?:these |the following )?(two|three|four|five|six|seven|eight|\d+) "
                        r"(?:things|conditions)(?: [a-z']+){0,3}?\s*:\s*")),
    ("ANYL", re.compile(r"(?:any one|any|at least one|one) of (?:these|the following)"
                        r"(?: (?:two|three|four|five|six|seven|eight|\d+) (?:things|conditions))?(?: [a-z']+){0,3}?\s*:\s*")),
    ("ALLL", re.compile(r"all of (?:these|the following)(?: (?:two|three|four|five|six|seven|eight|\d+) "
                        r"(?:things|conditions))?(?: [a-z']+){0,3}?\s*:\s*")),
    ("BOTH", re.compile(r"both\s+")),
    ("EITHER", re.compile(r"either\s+")),
]
CONNECTORS = [("AND", re.compile(r"\s*,?\s*and\s+")), ("OR", re.compile(r"\s*,?\s*or\s+")),
              ("COMMA", re.compile(r"\s*[,;]\s*"))]


def _tokenize(s):
    toks, i, at_start, buf = [], 0, True, ""
    while i < len(s):
        if at_start:
            for name, rx in TOKEN_STARTS:
                m = rx.match(s, i)
                if m:
                    toks.append((name, m.group(1) if name == "ALLN" else None))
                    i = m.end()
                    break
            else:
                at_start = False
            continue
        for name, rx in CONNECTORS:
            m = rx.match(s, i)
            if m:
                if buf.strip():
                    toks.append(("TEXT", buf.strip()))
                buf = ""
                toks.append((name, None))
                i, at_start = m.end(), True
                break
        else:
            buf += s[i]
            i += 1
    if buf.strip():
        toks.append(("TEXT", buf.strip()))
    return toks


class _Parser:
    def __init__(self, toks, leaf):
        self.t, self.p, self.leaf = toks, 0, leaf

    def peek(self):
        return self.t[self.p][0] if self.p < len(self.t) else None

    def take(self, *kinds):
        if self.peek() not in kinds:
            raise ParseError(f"expected {kinds} got {self.peek()} at {self.p}")
        self.p += 1
        return self.t[self.p - 1]

    def seq(self):
        items, conns = [self.item()], set()
        while self.peek() in ("AND", "OR", "COMMA"):
            conns.add(self.take("AND", "OR", "COMMA")[0])
            items.append(self.item())
        if len(items) == 1:
            return items[0]
        if "AND" in conns and "OR" in conns:
            raise ParseError("bare mix of and/or")
        return {"any": items} if "OR" in conns else {"all": items}

    def lst(self, n=None):
        items = [self.item()]
        while (n is None or len(items) < n) and self.peek() in ("AND", "OR", "COMMA"):
            self.take("AND", "OR", "COMMA")
            items.append(self.item())
        if n is not None and len(items) != n:
            raise ParseError(f"expected {n} items, got {len(items)}")
        return items

    def item(self):
        kind = self.peek()
        if kind is None:
            raise ParseError("unexpected end")
        tok = self.take(kind)
        if kind == "NOT":
            return {"not": self.item()}
        if kind == "BOTH":
            a = self.item()
            self.take("AND")
            return {"all": [a, self.item()]}
        if kind == "EITHER":
            a = self.item()
            self.take("OR")
            return {"any": [a, self.item()]}
        if kind == "ALLN":
            n = tok[1]
            n = NUMWORDS.get(n) or int(n)
            return {"all": self.lst(n)}
        if kind == "ALLL":
            return {"all": self.lst()}
        if kind == "ANYL":
            return {"any": self.lst()}
        if kind == "TEXT":
            return self.leaf(tok[1])
        raise ParseError(f"unexpected {kind}")


# ============================================================ leaves
WINDOW_RES = [
    re.compile(r"(?:in|over|during|across|from|within)?\s*(?:the\s+)?(?:last|past|previous|preceding)?\s*"
               r"(\d+)\s+minutes?\s+(?:before|prior to|leading up to|ahead of|up to)\s+"
               r"(?:this|the current|the)(?:\s+(?:one|event|payment|transaction|transfer|cash-out|"
               r"card payment|bill payment|login))?"),
    re.compile(r"(?:in|over|during)\s+the\s+(?:last|past|previous)\s+(\d+)\s+minutes?"),
]
FILTER_RE = re.compile(r"(?:each\s+)?(?:of|for|worth|whose amount (?:is|was)|with an amount of|with amounts? of)\s+"
                       r"(at least\s+|no more than\s+)?(\d+)(?:\s+taka)?(\s+ormore|\s+orless)?(?:\s+each)?")
INCLUDE_RE = re.compile(r"@incl@|(?:including|counting|plus|as well as)(?: also)? (?:this|the current)"
                        r"(?: one| event| payment| transaction| transfer| cash-out| card payment)?"
                        r"|this one (?:included|too|counts|also counts)")


def _parse_value(raw, ctx):
    raw = raw.strip()
    if raw.startswith("the number "):
        return int(raw[len("the number "):])
    m = re.fullmatch(r"(?:the string )?@q(\d+)@", raw)
    if m:
        return ctx.quotes[int(m.group(1))]
    if raw == "true":
        return True
    if raw == "false":
        return False
    if raw == "null":
        return None
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    return ("ENUM", raw)


def _extract_op(t, ctx):
    """Returns (op, value) from the leaf text with window/filter phrases removed."""
    if "@missing@" in t:
        return "is_missing", None
    m = re.search(r"@v(\d+)@", t)
    if m:
        op, items = ctx.lists[int(m.group(1))]
        return op, [_parse_value(x, ctx) for x in items]
    m = re.search(rf"(?:is not equal to|is something other than|isn't equal to|does not equal|is not)\s+{VAL}", t)
    if m:
        return "neq", _parse_value(m.group(1), ctx)
    for rx, op in [(r"no more than (-?\d+)", "lte"), (r"no (?:fewer|less) than (-?\d+)", "gte"),
                   (r"at least (-?\d+)", "gte"), (r"at most (-?\d+)", "lte"),
                   (r"more than (-?\d+)", "gt"), (r"(?:less|fewer) than (-?\d+)", "lt"),
                   (r"(-?\d+)(?:\s+[a-z']+){0,2}?\s+ormore", "gte"),
                   (r"(-?\d+)(?:\s+[a-z']+){0,2}?\s+orless", "lte")]:
        m = re.search(rx, t)
        if m:
            return op, int(m.group(1))
    m = re.search(rf"(?:is equal to|equals|is exactly|is|was|are|be)\s+{VAL}(?![\w-])", t)
    if m:
        return "eq", _parse_value(m.group(1), ctx)
    m = re.search(r"@q(\d+)@", t)
    if m:
        return "eq", ctx.quotes[int(m.group(1))]
    return None, None


def _detect_key(t):
    t = t.replace("customer's account", "account")
    m = re.search(r"same (account|customer|card|device|payee)", t)
    if not m:
        m = re.search(r"\b(?:this|the|their|that) (account|customer|card|device|payee)\b", t)
    if not m:
        return None
    return {"account": "account_id", "customer": "customer.id", "card": "card_id",
            "device": "device_id", "payee": "counterparty.account_id"}[m.group(1)]


def _feature(t, window, filt, ctx):
    """Return a feature keyword, 'undefined.*', or None if this is not a feature phrase."""
    kinds = set()
    for k in re.findall(r"@k(\d+)@", t):
        kinds |= ctx.kinds[int(k)]
    tag = None
    plain = re.sub(r"@k\d+@", " ", t)
    if re.search(r"fail(?:ed)? (?:to )?log|failed log|unsuccessful log", plain):
        kinds.add("LOGIN"); tag = "fail"
    elif re.search(r"successful(?:ly)? log|logged in successfully", plain):
        kinds.add("LOGIN"); tag = "success"
    elif re.search(r"\blog-?ins?\b|\blogged in\b|\blog in\b", plain):
        kinds.add("LOGIN")
    if re.search(r"\bsim\b", plain):
        kinds.add("SIM_SWAP")
    if re.search(r"device change|changed (?:their |the )?device|moved (?:the|their) account|new device|switched (?:to a new )?device", plain):
        kinds.add("DEVICE_CHANGE")
    if re.search(r"password", plain):
        kinds.add("PASSWORD_RESET")
    for pat, ks in KIND_MAP[:5]:
        if re.search(rf"\b(?:{pat})\b", plain):
            kinds |= ks
    if not kinds:
        return None

    agg = field = None
    if window is None and re.search(r"minutes? (?:ago|since|have passed|has passed|had passed|passed|after)"
                                    r"|since (?:the|their|this|its) (?:latest|last|most recent)", plain):
        agg = "mins_since"
    elif re.search(r"\b(?:latest|last|most recent|previous)\b", plain) and \
            re.search(r"memo|method|new device|device (?:it|they) moved", plain):
        agg = "latest"
        field = "memo" if "memo" in plain else ("method" if "method" in plain else "new_device_id")
    elif re.search(r"\bdifferent\b|\bdistinct\b", plain):
        agg = "distinct"
        if re.search(r"different (?:mfs )?agents", plain):
            field = "agent_id"
        elif re.search(r"different (?:sending )?accounts|different senders|different payers|different (?:sending|paying) accounts", plain):
            field = "account_id"
        elif re.search(r"different (?:customers|people|persons|users)", plain):
            field = "customer.id"
        elif re.search(r"different devices", plain):
            field = "device_id"
    elif re.search(r"\blargest\b|\bbiggest\b|\bhighest\b|\bmaximum\b|\bmax\b", plain):
        agg = "max"
    elif re.search(r"\btotal\b|\bsum\b|added up|\bcombined\b|\baltogether\b", plain):
        agg = "sum"
    elif window is not None or re.search(r"number of|\btimes\b|how many|\bcount\b", plain):
        agg = "count"
    if agg is None:
        return None

    if filt is None and agg == "sum" and re.search(r"never paid|new payees?|not paid before|first time", plain):
        tag = "newpayee"
    if filt is not None:
        tag = filt

    cands = []
    for name, spec in FEATURES.items():
        if spec["agg"] != agg or spec["types"] != kinds:
            continue
        if agg not in ("mins_since", "latest") and spec["window"] != window:
            continue
        if FEATURE_TAG.get(name) != tag:
            continue
        if field and spec["field"] != field:
            continue
        cands.append(name)
    if not cands:
        ctx.uncertain = True
        return "undefined.feature"
    if len(cands) > 1:
        include = bool(INCLUDE_RE.search(plain))
        narrowed = [c for c in cands if FEATURES[c]["include_current"] == include]
        cands = narrowed or cands
    if len(cands) > 1:
        key = _detect_key(plain)
        narrowed = [c for c in cands if FEATURES[c]["key"] == key]
        cands = narrowed or cands
    if len(cands) > 1:
        ctx.uncertain = True
    # strict checks for the chosen feature: key and include must not contradict the text
    name = cands[0]
    key = _detect_key(plain)
    if re.search(r"same (account|customer|card|device|payee)", plain) and key and FEATURES[name]["key"] != key:
        ctx.uncertain = True
    if agg not in ("mins_since", "latest") and bool(INCLUDE_RE.search(plain)) != FEATURES[name]["include_current"]:
        ctx.uncertain = True
    return name


BUILTIN_RULES = [
    (r"beneficiar|saved (?:this|the) payee|added (?:this|the) payee", "counterparty.mins_since_beneficiary_add"),
    (r"confirmed.*fraud|fraud.*confirmed", "counterparty.confirmed_fraud"),
    (r"first paid|first sent money|first payment to", "counterparty.first_seen_days"),
    (r"never paid|not paid (?:this payee |them )?before|new payee|payee is new|has never sent|have never sent"
     r"|never sent money", "counterparty.is_new"),
    (r"balance|could still spend|can still spend|available to spend", "account.balance"),
    (r"percent|%|percentage", "txn.amount_pct_of_monthly_avg"),
    (r"\bhour\b|o'clock|\bclock\b", "txn.hour"),
]
FIELD_RULES = [
    (r"average monthly|monthly average|average outgoing", "event.customer.avg_monthly_out"),
    (r"account (?:was )?opened|opened (?:the|their) account|account(?:'s)? age|days old|age of the account",
     "event.customer.account_age_days"),
    (r"last active|inactive|last activity|dormant|been active", "event.customer.last_active_days"),
    (r"\baged?\b|age band|years old", "event.customer.age_band"),
    (r"segment|\belderly\b|\bstudents?\b|\bsalaried\b|expat famil|\bbusiness (?:customers?|segment)"
     r"|customer is (?:a |an )?(?:business|general)\b|\bgeneral customers?", "event.customer.segment"),
    (r"\bmemo\b|\bnote\b|message|wrote|description", "event.memo"),
    (r"merchant(?:'s)? (?:category|type|kind)|merchant sells|kind of merchant|category of (?:the )?merchant"
     r"|what the merchant sells", "event.merchant.category"),
    (r"merchant(?:'s)? country|merchant (?:is )?(?:based|located) in|country of the merchant", "event.merchant.country"),
    (r"merchant", "event.merchant.id"),
    (r"bill(?:er)? category|kind of bill|type of bill|category of (?:the )?bill|biller", "event.biller_category"),
    (r"entry mode|\bonline\b|point of sale|\bpos\b|in person|in-person|how the card was used", "event.entry_mode"),
    (r"\bagent\b", "event.agent_id"),
    (r"payee(?:'s)? bank|receiving bank|bank of the payee", "event.counterparty.bank"),
    (r"payee(?:'s)? name|name of the payee|payee (?:is )?(?:called|named)", "event.counterparty.name"),
    (r"payee(?:'s)? account|payee account|receiving account|account being paid", "event.counterparty.account_id"),
    (r"\brail\b|sent (?:by|over|via|through|on)\b|\b(?:npsb|beftn|rtgs)\b", "event.rail"),
    (r"(?:event|payment|transaction)(?:'s)? (?:type|kind)|kind of (?:event|payment|transaction)"
     r"|(?:it's|it is|this is|the event is|the payment is) an? (?:transfer|mfs cash-?out|cash-?out|card payment|bill payment)\b",
     "event.type"),
    (r"(?:home|usual) (?:city|district|town|place|area)", "@HOME"),
    (r"\bcard\b", "event.card_id"),
    (r"\bdevice\b", "event.device_id"),
    (r"made (?:from|in|at)|(?:place|location|city|district) (?:where|it was made|of the)|where (?:it|the payment|this) was made"
     r"|happened in|took place in|\bgeo\b", "event.geo"),
    (r"customer(?:'s)? id\b|customer identifier", "event.customer.id"),
    (r"\bamount\b|\btaka\b", "event.amount"),
]
BOOLEAN = {"counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home"}


def _leaf(text, ctx):
    t = " " + text.strip().rstrip(".") + " "
    if t.strip() == "@all0@":
        return {"all": []}
    if t.strip() == "@any0@":
        return {"any": []}

    window = None
    stripped = t
    for rx in WINDOW_RES:
        m = rx.search(stripped)
        if m:
            window = int(m.group(1))
            stripped = stripped[:m.start()] + " " + stripped[m.end():]
            break
    filt = None
    m = FILTER_RE.search(stripped)
    if m and (re.search(r"@k\d+@", stripped[:m.start()]) or re.search(KIND_WORD, stripped[:m.start()])):
        num, bound = int(m.group(2)), (m.group(1) or "") + (m.group(3) or "")
        if num == 10000 and ("least" in bound or "ormore" in bound):
            filt = "big"
        elif num == 100 and ("no more" in bound or "orless" in bound):
            filt = "small"
        else:
            filt = "other"
        stripped = stripped[:m.start()] + " " + stripped[m.end():]
    # INCLUDE phrases are not part of op detection
    op_text = INCLUDE_RE.sub(" ", stripped)
    op, value = _extract_op(op_text, ctx)

    fact = _feature(t, window, filt, ctx)
    if fact is None:
        for rx, name in BUILTIN_RULES:
            if re.search(rx, t):
                fact = name
                break
    if fact is None:
        for rx, name in FIELD_RULES:
            if re.search(rx, t):
                fact = name
                break
    if fact == "@HOME":
        fact = "event.customer.home_geo" if isinstance(value, str) else "txn.geo_is_home"

    # enum values said in plain words
    if fact in ENUMS:
        def enum_of(raw):
            for pat, v in ENUMS[fact]:
                if re.fullmatch(pat, raw) or re.search(rf"\b(?:{pat})(?![\w-])", raw):
                    return v
            return None
        if isinstance(value, tuple) and value[0] == "ENUM":
            value = enum_of(value[1])
        elif isinstance(value, list):
            value = [enum_of(v[1]) if isinstance(v, tuple) else v for v in value]
        elif op is None or (op == "gte" and fact == "event.customer.age_band"):
            body = t if fact != "event.type" else re.sub(r"^.*?\b(?:it's|it is|this is|the event is|the payment is)\s+", "", t)
            found = enum_of(body)
            if found is not None:
                neg = re.search(r"\bnot\b|something other than", t) and op is None
                op, value = ("neq" if neg else "eq"), found
    if isinstance(value, tuple):
        value = value[1]
    if isinstance(value, list):
        value = [v[1] if isinstance(v, tuple) else v for v in value]

    if fact in BOOLEAN and op is None:
        op, value = "eq", True
    if fact is None:
        ctx.uncertain = True
        fact = "undefined." + re.sub(r"[^a-z]+", "_", t.strip())[:40]
    if op is None:
        raise ParseError(f"no comparison found in: {text!r}")
    return {"fact": fact, "op": op, "value": value}


# ============================================================ entry point
def parse_rule(text: str):
    ctx = Ctx()
    s = _mask_quotes(text, ctx)
    s = s.lower()
    s = re.sub(r"\s+", " ", s)
    then, stop = _outcome(s)

    s = re.sub(r"\(?both ends (?:of the window )?(?:are )?included\)?", " ", s)
    s = re.sub(r"all of an empty list of conditions (?:are|is) met,? which is always true", " @all0@ ", s)
    s = re.sub(r"any (?:one )?of an empty list of conditions (?:is|are) met,? which is never true", " @any0@ ", s)
    s = re.sub(r"is missing or (?:is )?null", " @missing@ ", s)
    s = _mask_kind_lists(s, ctx)
    s = _mask_value_lists(s, ctx)
    s = re.sub(r",?\s*(?:and\s+)?(?:including|counting|plus|as well as)(?: also)? (?:this|the current)"
               r"(?: one| event| payment| transaction| transfer| cash-out| card payment)?(?: too| as well)?\s*,?",
               " @incl@ ", s)
    s = re.sub(r",?\s*this one (?:included|too|counts|also counts)\s*,?", " @incl@ ", s)
    s = re.sub(r"\bor more\b", " ormore", s)
    s = re.sub(r"\bor less\b", " orless", s)
    s = re.sub(r"\bor older\b", " ormore", s)

    s = _strip_outcome(s)
    s = re.sub(r",?\s*and,? on top of (?:both of those|both|those|that|all of those|all that),?\s*", ", and ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,.;")
    s = re.sub(r"^(?:if|when|whenever|only if|only when|in case)\s+", "", s)
    s = re.sub(r"[\s,;:.]*(?:then)?[\s,;:.]*$", "", s)
    s = re.sub(r"\.\s+", ", and ", s)
    if not s:
        raise ParseError("empty condition")

    toks = _tokenize(s)
    p = _Parser(toks, lambda txt: _leaf(txt, ctx))
    when = p.seq()
    if p.p != len(toks):
        raise ParseError(f"trailing tokens: {toks[p.p:]}")
    return {"when": when, "then": then, "stop": stop}, ctx.uncertain
