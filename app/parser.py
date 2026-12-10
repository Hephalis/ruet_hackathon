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
           (r"bill payments?", "BILL_PAY"), (r"transfers?", "TRANSFER"),
           (r"device changes?", "DEVICE_CHANGE"), (r"sim swaps?", "SIM_SWAP"),
           (r"password resets?", "PASSWORD_RESET"), (r"beneficiary adds?", "BENEFICIARY_ADD"),
           (r"salary credits?", "SALARY_CREDIT"), (r"incoming remittances?", "REMITTANCE_IN"),
           (r"analyst verdicts?", "ANALYST_VERDICT"), (r"log-?ins?", "LOGIN")]
VERDICTS = [(r"fraud(?:ulent)?", "FRAUD"), (r"legit(?:imate)?", "LEGIT")]
ENUMS = {
    "event.customer.segment": SEGMENTS, "event.customer.age_band": AGE_BANDS,
    "event.rail": RAILS, "event.entry_mode": ENTRY, "event.type": EVTYPES, "event.verdict": VERDICTS,
}
ENUM_WORD_RE = "|".join(p for table in ENUMS.values() for p, _ in table)

NUMWORDS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
REASONS = [(r"(?:as )?(?:an? )?account takeover", "ACCOUNT_TAKEOVER"), (r"(?:as )?(?:an? )?mule activity", "MULE_ACTIVITY"),
           (r"(?:as )?(?:an? )?social engineering scam", "SOCIAL_ENGINEERING_SCAM"),
           (r"(?:as )?(?:an? )?card testing", "CARD_TESTING"), (r"(?:as )?(?:an? )?dormant reactivation", "DORMANT_REACTIVATION"),
           (r"(?:with |for |giving |and )?no fraud reason", "NONE")]
DECISION_OBJ = r"(?:it|this one|this event|the event|this payment|the payment|the transaction|this transaction)"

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
    text = re.sub(r'"([^"]*)"', q, text)
    return text.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", " - ")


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


ITEM = rf"(?:the number -?\d+|the string @q\d+@|@q\d+@|-?\d+|true|false|null|(?:an? )?(?:{ENUM_WORD_RE}))"


def _mask_value_lists(s, ctx):
    def add(op, items):
        ctx.lists.append((op, items))
        return f" @v{len(ctx.lists) - 1}@ "

    # empty lists, said explicitly
    s = re.sub(r"contains any of an empty (?:list|set)[^.;]*?which is never true", lambda m: add("contains_any", []), s)
    s = re.sub(r"(?:is |are )?(?:not )?(one|none|any) of an empty (?:list|set)(?: of values)?[^,.;]*?,? which is (never|always) true",
               lambda m: add("in" if m.group(2) == "never" else "not_in", []), s)
    trig = re.compile(r"(contains\b[^@]{0,70}?(?=@q\d+@)"
                      r"|(?:is |are |was |were )?(?:not (?:one|any)|none|one|any|among) of"
                      r"(?: these| the following| the values| these values)?:?)\s*")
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
        op = "contains_any" if word.startswith("contains") else ("not_in" if "none" in word or "not " in word else "in")
        s = s[:m.start()] + add(op, items) + s[end:]
        pos = m.start() + 1


# ============================================================ outcome
_STEMS = {"appr": "approve", "hold": "hold", "held": "hold", "decl": "decline"}
LOOSE_DECISION = (r"(?<!these )(?<!following )(?<!conditions )(?<!things )(?<!both )(?<!all )(?<!together )"
                  r"\b(approv(?:e|ed|es|ing)|hold(?:s|ing)?(?!\s*:)(?! true)|held|declin(?:e|ed|es|ing))\b")
STOP_RE = (r"(?:(?:don't|do not|never|doesn't|does not) check any (?:further|more|other) rules|"
           r"check(?:ing)? no (?:further|more|other) rules|without checking any (?:further|more|other) rules|"
           r"no (?:further|more|other) rules (?:are|get|will be|should be|need to be) checked|"
           r"(?:further|more|other) rules (?:are|will be|should be) (?:not|never) (?:be )?checked)")
CONT_RE = (r"(?:keep(?: on)? checking the rest|continue(?: checking| to check) the rest|go on checking the rest|"
           r"still check the rest|the rest (?:of the rules )?(?:is|are) still checked)(?: of the rules)?")
def _outcome(s):
    decisions = set(re.findall(rf"\b(approve|hold|decline) {DECISION_OBJ}\b", s))
    if not decisions:      # another form of the same word: "it should be held", "declined"
        decisions = {_STEMS[m[:4]] for m in re.findall(LOOSE_DECISION, s)}
    if len(decisions) != 1:
        raise ParseError(f"need exactly one decision, found {decisions or 'none'}")
    decision = decisions.pop().upper()
    reasons = [code for pat, code in REASONS if re.search(pat, s)]
    if len(reasons) != 1 and re.search(r"no fraud reason", s):
        reasons = ["NONE"] if len(reasons) == 1 or reasons == [] else reasons
    if len(reasons) != 1:
        raise ParseError(f"need exactly one reason, found {reasons}")
    freeze = bool(re.search(r"freeze the account", s))
    if re.search(STOP_RE, s):
        stop = True
    elif re.search(CONT_RE, s):
        stop = False
    else:
        raise ParseError("stop flag not said")
    return {"decision": decision, "reason": reasons[0], "freeze": freeze and decision == "DECLINE"}, stop


GLUE_RE = (r"\b(?:after that|afterwards|if so|in that case|in which case|when that happens|if that happens|if it does|"
           r"if they do|if that is the case|if that's the case|when it does|when so|"
           r"(?:once|when|if|after) (?:that|this|it|the rule|this rule) (?:matches|has matched|is matched)|"
           r"the (?:decision|outcome) is to|but|then|please)\b,?")


def _strip_outcome(s):
    pre = r"(?:[,;]?\s*)(?:and\s+)?(?:then\s+)?(?:also\s+)?"
    rules = [
        pre + STOP_RE,
        pre + CONT_RE,
        pre + rf"(?:approve|hold|decline) {DECISION_OBJ}(?: for (?:the )?analysts?(?: to review)?)?",
        pre + r"(?:" + "|".join(p for p, _ in REASONS) + r")",
        pre + r"freeze the account",
    ]
    for r in rules:
        s = re.sub(r, " ", s)
    if True:    # the same decision word in another form ("it should be held"); rare, and flagged unsure
        s2 = re.sub(r"(?:\b(?:it|this one|the event|the payment|the transaction|this event|this payment)\s+)?"
                    r"(?:(?:should|must|will|is to|is|gets|has to|needs to)\s+)?(?:be\s+)?" + LOOSE_DECISION
                    + r"(?: for (?:the )?analysts?(?: to review)?)?", " ", s)
        if s2 != s:
            s = s2 + " @loose@ "
    s = re.sub(GLUE_RE, " ", s)
    return s


# ============================================================ structure
NOT_RE = re.compile(r"it(?: is|'s| isn't| is not)? (?:not )?(?:the case|true) that\s+|it is false that\s+")
HEAD_RE = re.compile(r"((?:(?!and\b|or\b)[a-z']+ ){0,9}(?!and\b|or\b)[a-z']+)\s*:\s*")
HEAD_KEY = re.compile(r"\b(?:all|any|both|either|each|every|one|two|three|four|five|six|seven|eight|nine|ten|"
                      r"things|conditions|following|these|together|\d+)\b")
HEAD_ANY = re.compile(r"\bany\b|at least one|\bone of\b|\beither\b|\bone ormore\b|\bone or more\b")
HEAD_N = re.compile(r"\b(two|three|four|five|six|seven|eight|nine|ten|\d+)\b")
NUMWORDS.update({"nine": 9, "ten": 10})
CONNECTORS = [("AND", re.compile(r"(?:\s*[,;]\s*|\s+)and\s+")), ("OR", re.compile(r"(?:\s*[,;]\s*|\s+)or\s+")),
              ("COMMA", re.compile(r"\s*[,;]\s*"))]


def _start_token(s, i):
    m = NOT_RE.match(s, i)
    if m and "not" in m.group(0) or (m and "false" in m.group(0)):
        return ("NOT", None), m.end()
    m = HEAD_RE.match(s, i)
    if m and HEAD_KEY.search(m.group(1)):
        head = m.group(1)
        n = HEAD_N.search(head)
        n = (NUMWORDS.get(n.group(1)) or int(n.group(1))) if n else None
        return (("ANYL" if HEAD_ANY.search(head) else "ALLL"), n), m.end()
    m = re.compile(r"both\s+").match(s, i)
    if m:
        return ("BOTH", None), m.end()
    m = re.compile(r"either\s+").match(s, i)
    if m:
        return ("EITHER", None), m.end()
    return None, i


def _tokenize(s):
    toks, i, at_start, buf = [], 0, True, ""
    while i < len(s):
        if at_start:
            tok, j = _start_token(s, i)
            if tok:
                toks.append(tok)
                i = j
            else:
                at_start = False
            continue
        for name, rx in CONNECTORS:
            m = rx.match(s, i)
            if m:
                if buf.strip():
                    toks.append(("TEXT", buf.strip()))
                buf = ""
                toks.append((name, "semi" if ";" in m.group(0) else None))
                i, at_start = m.end(), True
                break
        else:
            buf += s[i]
            i += 1
    if buf.strip():
        toks.append(("TEXT", buf.strip()))
    # drop connectors that connect nothing (left over from removed outcome words)
    out = []
    for k, tok in enumerate(toks):
        if tok[0] in ("AND", "OR", "COMMA"):
            if not out or out[-1][0] != "TEXT" or k == len(toks) - 1:
                continue
        out.append(tok)
    return out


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
        items, first_semi = [self.item()], None
        while (n is None or len(items) < n) and self.peek() in ("AND", "OR", "COMMA"):
            semi = self.t[self.p][1] == "semi"
            if first_semi is None:
                first_semi = semi
            elif semi and not first_semi and n is None:
                break       # "all of these: A, B; C" - the semicolon belongs to the list outside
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
            items = [self.item()]
            while self.peek() == "COMMA":
                self.take("COMMA")
                items.append(self.item())
            self.take("OR")
            items.append(self.item())
            return {"any": items}
        if kind == "ALLL":
            return {"all": self.lst(tok[1])}
        if kind == "ANYL":
            return {"any": self.lst(tok[1])}
        if kind == "TEXT":
            return self.leaf(tok[1])
        raise ParseError(f"unexpected {kind}")


# ============================================================ leaves
_EVW = r"(?:one|event|payment|transaction|transfer|cash-out|card payment|bill payment|login)"
WINDOW_RES = [
    re.compile(r"(?:in|over|during|across|from|within|throughout)?\s*(?:the\s+)?(?:last|past|previous|preceding)?\s*"
               r"(\d+)[\s-]+minutes?(?:\s+window)?\s+(?:just\s+|right\s+|immediately\s+)?"
               r"(?:before|prior to|leading up to|ahead of|up to|preceding)\s+"
               rf"(?:it\b|(?:this|the current|the)(?:\s+{_EVW})?)"),
    re.compile(r"(?:in|over|during|within)\s+the\s+(?:last|past|previous|preceding)\s+(\d+)\s+minutes?"),
]
_BOUND = r"at least|no more than|at most|no less than|no fewer than|more than|less than|exactly"
FILTER_RE = re.compile(
    r"(?:,\s*)?(?:each\s+)?(?:of|for|worth|whose amounts? (?:is|was|are|were)|with an amount(?: of)?|with amounts?(?: of)?|"
    r"amounting to|each|\(\s*(?:each\s+|of\s+)?)\s*(?:(?:an? )?amount (?:of )?)?"
    rf"((?:{_BOUND})\s+)?(\d+)(?:\s+taka)?(\s+ormore|\s+orless)?(?:\s+each)?\s*\)?,?")
INCL_RE = re.compile(r"@incl@")
EXCL_RE = re.compile(r"@excl@")
UNDEF_HINT = re.compile(r"\b(?:risk|score|scores|rating|reputation|kyc|credit limit|income|ip address|browser|currency|"
                        r"fee|gender|occupation|nationality|blacklist|watchlist|sanctions?|trust level|loyalty|"
                        r"velocity|probability|likelihood)\b")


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
    m = re.search(rf"(?:(?:is|are|was|were) not equal to|(?:is|are|was|were) (?:something|anything) other than|"
                  rf"isn't equal to|does not equal|doesn't equal|is not)\s+{VAL}", t)
    if m:
        return "neq", _parse_value(m.group(1), ctx)
    best, seen = None, set()
    for rx, op in [(r"no more than (-?\d+)", "lte"), (r"no (?:fewer|less) than (-?\d+)", "gte"),
                   (r"at least (-?\d+)", "gte"), (r"at most (-?\d+)", "lte"),
                   (r"(?<!no )more than (-?\d+)", "gt"), (r"(?<!no )(?:less|fewer) than (-?\d+)", "lt"),
                   (r"(-?\d+)(?:\s+[a-z']+){0,2}?\s+ormore", "gte"),
                   (r"(-?\d+)(?:\s+[a-z']+){0,2}?\s+orless", "lte")]:
        found = list(re.finditer(rx, t))
        seen.update(m.start(1) for m in found)
        m = found[0] if found else None
        if m and (best is None or m.start() < best[0]):
            best = (m.start(), op, int(m.group(1)))
    if best:
        if len(seen) > 1:
            ctx.uncertain = True      # two boundaries in one clause: one of them is a filter we did not recognise
        return best[1], best[2]
    m = re.search(rf"(?:is equal to|are equal to|equals|equal to|is exactly|is|was|are|were|be)\s+{VAL}(?![\w-])", t)
    if m:
        return "eq", _parse_value(m.group(1), ctx)
    m = re.search(r"@q(\d+)@", t)
    if m:
        return "eq", ctx.quotes[int(m.group(1))]
    return None, None


_KEYS = {"account": "account_id", "customer": "customer.id", "card": "card_id",
         "device": "device_id", "payee": "counterparty.account_id"}


def _explicit_key(t):
    m = re.search(r"same (account|customer|card|device|payee)", t)
    return _KEYS[m.group(1)] if m else None


def _detect_key(t):
    k = _explicit_key(t)
    if k:
        return k
    t = t.replace("customer's account", "account")
    m = re.search(r"\b(?:this|the|their|that) (account|customer|card|device|payee)\b", t)
    return _KEYS[m.group(1)] if m else None


def _soft_keys(t):
    t = t.replace("customer's account", "account")
    return {_KEYS[w] for w in re.findall(r"\b(?:this|the|their|that|same) (account|customer|card|device|payee)\b", t)}


def _undef(ctx, name, sure=False):
    if not sure:
        ctx.uncertain = True
    return "undefined." + name


def _feature(t, window, filt, ctx):
    """Return a feature keyword, 'undefined.*', or None if this is not a feature phrase."""
    kinds = set()
    for k in re.findall(r"@k(\d+)@", t):
        kinds |= ctx.kinds[int(k)]
    tag = None
    plain = re.sub(r"@k\d+@", " ", t)
    if re.search(r"\blog-?ins?\b|\blogged in\b|\blog in\b|\blogging in\b|\blogs in\b", plain):
        kinds.add("LOGIN")
        if re.search(r"\bfail|unsuccessful|not successful|did not work|didn't work|not work", plain):
            tag = "fail"
        elif re.search(r"success|succeed|\bworked\b", plain):
            tag = "success"
    if re.search(r"\bsim\b", plain):
        kinds.add("SIM_SWAP")
    if re.search(r"device change|changed (?:their |the |to a new )?device|moved (?:the|their) account|new device|"
                 r"switched (?:to a new )?device|device (?:was |has been |had been )?(?:changed|switched|replaced)", plain):
        kinds.add("DEVICE_CHANGE")
    if re.search(r"password", plain):
        kinds.add("PASSWORD_RESET")
    if re.search(r"cashed out|cash(?:es|ing)? out|\bmfs agents\b|different (?:mfs )?agents", plain):
        kinds.add("MFS_CASHOUT")
    if re.search(r"\bpaid \d+(?: ormore| orless)? bills\b|\bbills paid\b", plain):
        kinds.add("BILL_PAY")
    for pat, ks in KIND_MAP[:5]:
        if re.search(rf"\b(?:{pat})\b", plain):
            kinds |= ks

    agg = field = None
    latest_word = re.search(r"\b(?:latest|last|most recent(?:ly)?|previous|newest)\b", plain)
    if window is None and re.search(r"minutes? (?:ago|since|have passed|has passed|had passed|passed|after|earlier|before)"
                                    r"|since (?:the|their|this|its) (?:latest|last|most recent)", plain):
        agg = "mins_since"
    elif latest_word and "memo" in plain:
        agg, field = "latest", "memo"
    elif latest_word and kinds == {"PASSWORD_RESET"}:
        agg, field = "latest", "method"
    elif latest_word and "DEVICE_CHANGE" in kinds and re.search(r"new device|device after|moved to|moved (?:the|their) account to|device (?:it|they|the customer) ", plain):
        agg, field = "latest", "new_device_id"
    elif re.search(r"\bdifferent\b|\bdistinct\b|\bunique\b|\bseparate\b", plain):
        agg = "distinct"
        m = re.search(r"(?:different|distinct|unique|separate) (?:[a-z]+ ){0,2}?"
                      r"(agents?|accounts?|senders?|payers?|customers?|people|persons?|users?|devices?)\b", plain)
        if m:
            w = m.group(1)
            field = ("agent_id" if w.startswith("agent") else "account_id" if w[:4] in ("acco", "send", "paye")
                     else "device_id" if w.startswith("device") else "customer.id")
            if field == "account_id" and not kinds:
                kinds.add("TRANSFER")
    elif re.search(r"\blargest\b|\bbiggest\b|\bhighest\b|\bmaximum\b|\bmax\b|\bgreatest\b", plain):
        agg = "max"
    elif re.search(r"\btotal\b|\bsum\b|added up|\bcombined\b|\baltogether\b", plain):
        agg = "sum"
    elif window is not None or re.search(r"number of|\btimes\b|how many|\bcount\b", plain):
        agg = "count"
    if agg is None or not kinds:
        return None

    if filt is None and agg == "sum" and re.search(r"never paid|new payees?|not paid before|first time|never been paid", plain):
        tag = "newpayee"
    if filt is not None:
        tag = filt

    timeless = agg in ("mins_since", "latest")

    def cands_for(use_window=True, use_tag=True):
        out = []
        for name, spec in FEATURES.items():
            if spec["agg"] != agg or spec["types"] != kinds:
                continue
            if use_window and not timeless and spec["window"] != window:
                continue
            if use_tag and FEATURE_TAG.get(name) != tag:
                continue
            if field and spec["field"] != field:
                continue
            out.append(name)
        return out

    cands = cands_for()
    if not cands:
        # a window the table does not have is a sure 'undefined'; anything else may be our misreading
        sure = (not timeless and window is not None and bool(cands_for(use_window=False))) or tag == "other"
        return _undef(ctx, "feature", sure)
    if not timeless:
        include = True if INCL_RE.search(plain) else (False if EXCL_RE.search(plain) else None)
        if include is not None:
            cands = [c for c in cands if FEATURES[c]["include_current"] == include]
            if not cands:
                return _undef(ctx, "feature_include", True)
        elif len(cands) > 1:
            cands = [c for c in cands if not FEATURES[c]["include_current"]] or cands
    key = _explicit_key(plain)
    if key:
        cands = [c for c in cands if FEATURES[c]["key"] == key]
        if not cands:
            return _undef(ctx, "feature_key", True)
    elif len(cands) > 1:
        said = _soft_keys(plain)
        cands = [c for c in cands if FEATURES[c]["key"] in said] or cands
    if len(cands) > 1:
        ctx.uncertain = True
        cands.sort(key=lambda c: FEATURES[c]["key"] != "customer.id")
    if not key:
        said = _soft_keys(plain)
        if said and FEATURES[cands[0]]["key"] not in said:
            ctx.uncertain = True       # the text names another owner (account vs customer vs card ...)
    return cands[0]


PRE_RULES = [
    (r"saved payee(?:'s)? bank|bank of the saved payee|beneficiary(?:'s)? bank", "event.beneficiary.bank"),
    (r"saved payee(?:'s)? name|name of the saved payee|beneficiary(?:'s)? name", "event.beneficiary.name"),
    (r"account (?:that was |being |just )?saved as a (?:payee|beneficiary)|saved payee(?:'s)? account|beneficiary(?:'s)? account",
     "event.beneficiary.account_id"),
    (r"\bdate\b.*first paid|first[- ]paid date|date of (?:the|their) first payment", "event.counterparty.first_seen"),
]
BUILTIN_RULES = [
    (r"beneficiar|saved (?:this|the) payee|added (?:this|the) payee", "counterparty.mins_since_beneficiary_add"),
    (r"confirmed.*fraud|fraud.*confirmed", "counterparty.confirmed_fraud"),
    (r"first paid|first sent money|first payment to", "counterparty.first_seen_days"),
    (r"never paid|not paid (?:this payee |them )?before|new payee|payee is new|has never sent|have never sent"
     r"|never sent money|never been paid", "counterparty.is_new"),
    (r"balance|could still spend|can still spend|available to spend|still spend", "account.balance"),
    (r"percent|%|percentage", "txn.amount_pct_of_monthly_avg"),
    (r"\bhour\b|o'clock|\bclock\b", "txn.hour"),
]
FIELD_RULES = [
    (r"average monthly|monthly average|average outgoing", "event.customer.avg_monthly_out"),
    (r"account (?:was )?opened|opened (?:the|their) account|account(?:'s)? age|days old|age of the account",
     "event.customer.account_age_days"),
    (r"last active|inactive|last activity|dormant|been active", "event.customer.last_active_days"),
    (r"who paid the salary|salary (?:was |is )?paid by|payer of the salary|source of the salary|"
     r"salary(?:'s)? (?:source|payer)|employer", "event.source"),
    (r"remittance (?:came|comes|was sent|originated|is) from|where the remittance|remittance(?:'s)? (?:source )?country|"
     r"country (?:the remittance|of the remittance)|source country", "event.source_country"),
    (r"login worked|login (?:was )?success|login succeeded|whether the login|log-?in attempt (?:worked|succeeded)|"
     r"login (?:has )?failed", "event.success"),
    (r"device before|old device|previous device|device (?:the account )?(?:was )?moved from", "event.old_device_id"),
    (r"device after|new device|device (?:the account )?(?:was )?moved to", "event.new_device_id"),
    (r"password was reset|reset method|method of the (?:password )?reset|how the (?:password )?reset|way the password",
     "event.method"),
    (r"verdict is about|seq of|\bseq\b|sequence number", "event.ref_seq"),
    (r"verdict", "event.verdict"),
    (r"\baged?\b|age band|years old", "event.customer.age_band"),
    (r"segment|\belderly\b|\bstudents?\b|\bsalaried\b|expat famil|\bbusiness (?:customers?|segment)"
     r"|customer is (?:a |an )?(?:business|general)\b|\bgeneral customers?", "event.customer.segment"),
    (r"\bmemo\b|\bnote\b|message|wrote|description", "event.memo"),
    (r"merchant(?:'s)? (?:category|type|kind)|merchant sells|kind of merchant|category of (?:the )?merchant"
     r"|what the merchant sells", "event.merchant.category"),
    (r"merchant(?:'s)? country|merchant (?:is )?(?:based|located) in|country of the merchant", "event.merchant.country"),
    (r"\bthe merchant(?:'s)? (?:id\b|identifier\b|is\b|was\b|@)|\bmerchant id\b", "event.merchant.id"),
    (r"bill(?:er|'s|er's)? (?:category|kind|type)|kind of bill|type of bill|category of (?:the )?bill|biller", "event.biller_category"),
    (r"entry mode|\bonline\b|point of sale|\bpos\b|in person|in-person|how the card was used", "event.entry_mode"),
    (r"\bagent\b", "event.agent_id"),
    (r"payee(?:'s)? bank|receiving bank|bank of the payee", "event.counterparty.bank"),
    (r"payee(?:'s)? name|name of the payee|payee (?:is )?(?:called|named)", "event.counterparty.name"),
    (r"payee(?:'s)? account|payee account|receiving account|account being paid", "event.counterparty.account_id"),
    (r"\brail\b|sent (?:by|over|via|through|on)\b|\b(?:npsb|beftn|rtgs)\b|\binternal(?:ly)? transfer|transfer(?:red)? internally",
     "event.rail"),
    (r"(?:event|payment|transaction)(?:'s)? (?:type|kind)|kind of (?:event|payment|transaction)"
     r"|(?:it's|it is|this is|the event is|the payment is|this event is) an? "
     r"(?:transfer|mfs cash-?out|cash-?out|card payment|bill payment)\b", "event.type"),
    (r"(?:home|usual) (?:city|district|town|place|area|location)|customer's home\b|\bat home\b|\bhome geo", "@HOME"),
    (r"\bthe card(?:'s)? (?:used|id\b|identifier\b|is\b|was\b|@)|\bcard (?:id|number)\b|\bcard used\b", "event.card_id"),
    (r"\bthe device(?:'s)? (?:used|id\b|identifier\b|is\b|was\b|@)|\bdevice id\b|\bdevice used\b", "event.device_id"),
    (r"made (?:from|in|at)|(?:place|location|city|district) (?:where|it was made|of the)"
     r"|where (?:it|this|the)(?: [a-z]+)? (?:was|is) made|happened in|took place in|\bgeo\b", "event.geo"),
    (r"customer(?:'s)? id\b|customer identifier", "event.customer.id"),
    (r"own account|customer's account (?:id|number|is\b|@)|account (?:id|number)\b", "event.account_id"),
    (r"\bamount\b|\btaka\b|(?:payment|transaction|transfer|event)(?:'s)? (?:value|size)", "event.amount"),
    (r"^\s*(?:the|this) customer (?:is\b|@)", "event.customer.id"),
]
BOOLEAN = {"counterparty.is_new", "counterparty.confirmed_fraud", "txn.geo_is_home", "event.success"}


def _leaf(text, ctx, strict=False, info=None):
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
    m = None
    for fm in FILTER_RE.finditer(stripped):
        if re.search(r"@k\d+@", stripped[:fm.start()]) or re.search(KIND_WORD, stripped[:fm.start()]):
            m = fm
            break
    if m:
        num, bound = int(m.group(2)), (m.group(1) or "") + (m.group(3) or "")
        gte = "least" in bound or "ormore" in bound or "no less" in bound or "no fewer" in bound
        lte = "no more" in bound or "orless" in bound or "at most" in bound
        if num == 10000 and gte:
            filt = "big"
        elif num == 100 and lte:
            filt = "small"
        else:
            filt = "other"
        stripped = stripped[:m.start()] + " " + stripped[m.end():]
    op, value = _extract_op(stripped, ctx)
    if info is not None:
        info["explicit"] = op is not None

    fact = None
    if UNDEF_HINT.search(t):
        fact = _undef(ctx, "unknown_attribute", True)
    if fact is None:
        for rx, name in PRE_RULES:
            if re.search(rx, t):
                fact = name
                break
    if fact is None:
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
        fact = "event.customer.home_geo" if isinstance(value, (str, list)) or op == "is_missing" else "txn.geo_is_home"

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
            body = t if fact != "event.type" else re.sub(
                r"^.*?\b(?:it's|it is|this is|the event is|the payment is|this event is)\s+", "", t)
            found = enum_of(body)
            if found is not None:
                neg = re.search(r"\bnot\b|(?:something|anything) other than", t) and op is None
                op, value = ("neq" if neg else "eq"), found
    if isinstance(value, tuple):
        value = value[1]
    if isinstance(value, list):
        value = [v[1] if isinstance(v, tuple) else v for v in value]

    if fact and not fact.startswith(("f.", "undefined")):
        hits = [k for k in ("event.customer.segment", "event.customer.age_band", "event.rail", "event.entry_mode")
                if any(re.search(rf"\b(?:{pat})(?![\w-])", t) for pat, _ in ENUMS[k])]
        if len(hits) >= 2 or (fact in ENUMS and fact != "event.customer.age_band" and op in ("gt", "gte", "lt", "lte")):
            ctx.uncertain = True      # looks like two conditions in one clause ("an elderly customer sends 50000 ...")
    if fact in BOOLEAN and op is None:
        op, value = "eq", True
    if fact is None:
        fact = _undef(ctx, re.sub(r"[^a-z]+", "_", t.strip())[:40])
    if op is None:
        if strict:
            raise ParseError(f"no comparison found in: {text!r}")
        ctx.uncertain = True     # unreadable leaf: compile it as a fact that is missing (leaf is false)
        return {"fact": "undefined.unparsed", "op": "eq", "value": None}
    return {"fact": fact, "op": op, "value": value}


_CW = {"AND": " and ", "OR": " or ", "COMMA": ", "}
_SUBJECT = re.compile(r"(?:the|this|that|it|it's|its|their|there|whether|what|how|where|who|a|an|at|no|more|less)\b")


def _merge_fragments(toks, ctx):
    """A leaf may itself contain 'or' / 'and' / commas ("usual city or district", "logged in or made
    transfers", "…, each of at least 10000 Taka, …").  A fragment with no comparison of its own is glued
    to its neighbour when the result reads as one leaf."""
    def status(text):
        saved, ctx.uncertain = ctx.uncertain, False
        info = {}
        try:
            leaf = _leaf(text, ctx, strict=True, info=info)
            st = "undef" if str(leaf.get("fact", "")).startswith("undefined") else "ok"
        except ParseError:
            st = "fail"
        ctx.uncertain = saved
        return st, info.get("explicit", False)

    out, i = list(toks), 0
    while i < len(out):
        if out[i][0] != "TEXT":
            i += 1
            continue
        st, explicit = status(out[i][1])
        if st == "fail":
            merged, j, done, risky = out[i][1], i, False, False
            while j + 2 < len(out) and out[j + 1][0] in _CW and out[j + 2][0] == "TEXT" and j - i < 8:
                risky = risky or out[j + 1][0] == "AND"
                merged = merged + _CW[out[j + 1][0]] + out[j + 2][1]
                j += 2
                if status(merged)[0] != "fail":
                    out[i:j + 1] = [("TEXT", merged)]
                    ctx.uncertain = ctx.uncertain or risky
                    done = True
                    break
            if done:
                continue
            if i >= 2 and out[i - 1][0] in _CW and out[i - 2][0] == "TEXT":
                merged = out[i - 2][1] + _CW[out[i - 1][0]] + out[i][1]
                if status(merged)[0] != "fail":
                    ctx.uncertain = ctx.uncertain or out[i - 1][0] == "AND"
                    out[i - 2:i + 1] = [("TEXT", merged)]
                    i -= 2
                    continue
        elif st == "undef" and explicit and i >= 2 and out[i - 1][0] in ("OR", "AND") and out[i - 2][0] == "TEXT" \
                and not _SUBJECT.match(out[i][1]):
            pst, pexp = status(out[i - 2][1])
            if not pexp:
                merged = out[i - 2][1] + _CW[out[i - 1][0]] + out[i][1]
                if status(merged)[0] == "ok":
                    out[i - 2:i + 1] = [("TEXT", merged)]
                    i -= 2
                    continue
        i += 1
    return out


# ============================================================ entry point
def parse_outcome(text: str):
    """Just the outcome words: ({"decision", "reason", "freeze"}, stop)."""
    return _outcome(re.sub(r"\s+", " ", _mask_quotes(text, Ctx()).lower()))


def parse_rule(text: str):
    ctx = Ctx()
    s = _mask_quotes(text, ctx)
    s = s.lower()
    s = re.sub(r"\s+", " ", s)
    then, stop = _outcome(s)

    s = re.sub(r"\(?both ends (?:of the window )?(?:are )?included\)?", " ", s)
    s = re.sub(r"(?:all|every one|each)(?: of)? an empty (?:list|group|set) of conditions[^,.;:]*,? which is always true", " @all0@ ", s)
    s = re.sub(r"(?:any(?: one)?|at least one|one|either) of an empty (?:list|group|set) of conditions[^,.;:]*,? which is never true",
               " @any0@ ", s)
    s = re.sub(r"(?:is|are|was|were) (?:either )?missing or (?:is )?null", " @missing@ ", s)
    s = _mask_value_lists(s, ctx)
    s = _mask_kind_lists(s, ctx)
    ev = r"(?: one| event| payment| transaction| transfer| cash-out| card payment| bill payment| login)?"
    s = re.sub(r",?\s*\(?(?:and\s+)?(?:not (?:counting|including)|excluding|without(?: counting)?|leaving out) "
               rf"(?:this|the current){ev}\)?\s*,?", " @excl@ ", s)
    s = re.sub(rf",?\s*\(?(?:this|the current){ev} (?:is )?(?:not included|excluded|does not count|doesn't count|not counted)\)?\s*,?",
               " @excl@ ", s)
    s = re.sub(r",?\s*\(?(?:and\s+)?(?:including|counting|plus|as well as|together with)(?: also)? "
               rf"(?:this|the current){ev}(?: too| as well)?\)?\s*,?", " @incl@ ", s)
    s = re.sub(rf",?\s*\(?(?:this|the current){ev} (?:is )?(?:included|too|counts|also counts|counted|counts too)\)?\s*,?",
               " @incl@ ", s)
    s = re.sub(r"\bor more\b", " ormore", s)
    s = re.sub(r"\bor less\b", " orless", s)
    s = re.sub(r"\bor fewer\b", " orless", s)
    s = re.sub(r"\bor older\b", " ormore", s)

    s = _strip_outcome(s)
    if "@loose@" in s:
        s = s.replace("@loose@", " ")
        ctx.uncertain = True      # outcome said in an unusual form: let the model double-check if it can
    s = re.sub(r",?\s*and,? on top of (?:both of those|both|those|that|all of those|all that|this|these),?\s*", ", and ", s)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s*([,;.:])(?:\s*[,;.])+", r"\1", s)      # punctuation left behind by the outcome
    s = s.strip(" ,.;:")
    s = re.sub(r"^(?:(?:this (?:rule|one|check) |the rule |it )?(?:applies|matches|fires|triggers|kicks in) )?"
               r"(?:if|when|whenever|only if|only when|in case|provided that|as long as|once|where|should)\s+", "", s)
    s = re.sub(r"\(\d\)\s*|\([a-e]\)\s*", "", s)
    s = re.sub(r"[\s,;:.]*(?:\b(?:if|when|whenever|and|then|in case))?[\s,;:.]*$", "", s)
    s = re.sub(r"\.\s+", ", and ", s)
    if not s:
        raise ParseError("empty condition")

    toks = _merge_fragments(_tokenize(s), ctx)
    p = _Parser(toks, lambda txt: _leaf(txt, ctx))
    when = p.seq()
    if p.p != len(toks):
        raise ParseError(f"trailing tokens: {toks[p.p:]}")
    return {"when": when, "then": then, "stop": stop}, ctx.uncertain
