"""Parser tests: official Night 0 texts + desk-style paraphrases.

    python -m tests.test_parser
"""
import json
import os
import sys

from app.parser import ParseError, parse_rule

HERE = os.path.dirname(os.path.abspath(__file__))
OFFICIAL = json.load(open(os.path.join(HERE, "fixtures", "rule_cache.json"), encoding="utf-8"))

L = lambda f, o, v: {"fact": f, "op": o, "value": v}  # noqa: E731
OUT = lambda d, r, fr=False: {"decision": d, "reason": r, "freeze": fr}  # noqa: E731

CASES = [
    # --- outcome first, two sentences
    ("Hold it for the analysts as mule activity, and keep checking the rest, when the number of different "
     "sending accounts among transfers to the same payee account in the 60 minutes before this one, counting "
     "this one too, is 3 or more.",
     {"when": L("f.senders_to_cp_60m", "gte", 3), "then": OUT("HOLD", "MULE_ACTIVITY"), "stop": False}),
    # same window/key but current does NOT count -> f.payers_60m
    ("If the number of different sending accounts among transfers to the same payee account in the 60 minutes "
     "before this one is 3 or more, hold it as mule activity and keep checking the rest.",
     {"when": L("f.payers_60m", "gte", 3), "then": OUT("HOLD", "MULE_ACTIVITY"), "stop": False}),
    # card testing, either/or, card features
    ("If either the same card made 3 or more card payments in the 5 minutes before this one, or the number of "
     "card payments of 100 Taka or less on the same card in the 10 minutes before this one is at least 4, "
     "decline it as card testing, freeze the account, and don't check any further rules.",
     {"when": {"any": [L("f.card_cnt_5m", "gte", 3), L("f.small_card_10m", "gte", 4)]},
      "then": OUT("DECLINE", "CARD_TESTING", True), "stop": True}),
    # enums in plain words, quoted list, contains_any
    ("Hold it for the analysts as a social engineering scam and keep checking the rest when all of these are "
     "true: the customer is elderly, the transfer is sent by RTGS, and the memo contains any of these, ignoring "
     "case: \"gift\", \"lottery\", \"প্রাইজ\".",
     {"when": {"all": [L("event.customer.segment", "eq", "ELDERLY"), L("event.rail", "eq", "RTGS"),
                       L("event.memo", "contains_any", ["gift", "lottery", "প্রাইজ"])]},
      "then": OUT("HOLD", "SOCIAL_ENGINEERING_SCAM"), "stop": False}),
    # not over a group, is none of (one element), neq
    ("If it is not the case that both the merchant's country is none of these: \"BD\" and the card was used "
     "online, approve it with no fraud reason and keep checking the rest.",
     {"when": {"not": {"all": [L("event.merchant.country", "not_in", ["BD"]),
                               L("event.entry_mode", "eq", "ONLINE")]}},
      "then": OUT("APPROVE", "NONE"), "stop": False}),
    # dormant: last active, amount pct, is_missing
    ("Decline it as a dormant reactivation and don't check any further rules if three things come together: "
     "the customer was last active 365 days ago or more, the amount is more than 300 percent of the customer's "
     "average monthly outgoing amount, and the memo is missing or null.",
     {"when": {"all": [L("event.customer.last_active_days", "gte", 365),
                       L("txn.amount_pct_of_monthly_avg", "gt", 300), L("event.memo", "is_missing", None)]},
      "then": OUT("DECLINE", "DORMANT_REACTIVATION"), "stop": True}),
    # type named explicitly: boolean vs number (never matches)
    ("If whether this is a transfer to a payee the customer has never paid before equals the number 1, hold it "
     "as an account takeover and keep checking the rest.",
     {"when": L("counterparty.is_new", "eq", 1), "then": OUT("HOLD", "ACCOUNT_TAKEOVER"), "stop": False}),
    # undefined window -> undefined feature (reads as missing)
    ("If the customer failed to log in 2 or more times in the 50 minutes before this event, hold it as an "
     "account takeover and keep checking the rest.",
     {"when": L("undefined.feature", "gte", 2), "then": OUT("HOLD", "ACCOUNT_TAKEOVER"), "stop": False}),
    # empty list / empty group
    ("If the rail is one of an empty list of values, which is never true, decline it as mule activity and "
     "don't check any further rules.",
     {"when": L("event.rail", "in", []), "then": OUT("DECLINE", "MULE_ACTIVITY"), "stop": True}),
    ("If all of an empty list of conditions are met, which is always true, approve it with no fraud reason and "
     "keep checking the rest.",
     {"when": {"all": []}, "then": OUT("APPROVE", "NONE"), "stop": False}),
    # device features + negative number + balance
    ("Hold it as an account takeover and keep checking the rest when either the number of transfers or MFS "
     "cash-outs of 10000 Taka or more from the same device in the 60 minutes before this one is at least 2, or "
     "the account's balance is less than -5.",
     {"when": {"any": [L("f.dev_big_60m", "gte", 2), L("account.balance", "lt", -5)]},
      "then": OUT("HOLD", "ACCOUNT_TAKEOVER"), "stop": False}),
    # mins since + confirmed fraud + beneficiary add
    ("If any one of these: the payee has been confirmed as a fraudster by the analysts, the customer added this "
     "payee as a beneficiary 10 minutes ago or less, or the customer's password was reset less than 30 minutes "
     "ago, decline it as an account takeover, freeze the account, and don't check any further rules.",
     {"when": {"any": [L("counterparty.confirmed_fraud", "eq", True),
                       L("counterparty.mins_since_beneficiary_add", "lte", 10),
                       L("f.mins_since_reset", "lt", 30)]},
      "then": OUT("DECLINE", "ACCOUNT_TAKEOVER", True), "stop": True}),
    # sums, max, hour, age band
    ("If the customer is aged 60 or more and the total amount of outgoing payments (transfers, MFS cash-outs, "
     "card payments or bill payments) from the same account in the 30 minutes before this one is more than "
     "40000, hold it as a social engineering scam and keep checking the rest.",
     {"when": {"all": [L("event.customer.age_band", "eq", "60+"), L("f.out_sum_30m", "gt", 40000)]},
      "then": OUT("HOLD", "SOCIAL_ENGINEERING_SCAM"), "stop": False}),
    ("If the hour on a Dhaka clock is less than 5, and the largest transfer amount from the same account in the "
     "60 minutes before this one is at least 20000, decline it as mule activity and keep checking the rest.",
     {"when": {"all": [L("txn.hour", "lt", 5), L("f.tr_max_60m", "gte", 20000)]},
      "then": OUT("DECLINE", "MULE_ACTIVITY"), "stop": False}),
    # string type named explicitly; something other than
    ("If the amount equals the string \"7000\" or the biller category is something other than "
     "\"ELECTRICITY\", hold it with no fraud reason and keep checking the rest.",
     None),  # bare 'A or B' with no 'either' is still unambiguous (single connector) -> any
]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    fails = 0
    for text, expected in OFFICIAL.items():
        if text.startswith("TEST:"):
            continue
        got, unc = parse_rule(text)
        ok = got == expected and not unc
        fails += not ok
        print(("PASS" if ok else "FAIL"), "official:", text[:70])
        if not ok:
            print("   got ", json.dumps(got), "uncertain" if unc else "")
    for text, expected in CASES:
        try:
            got, unc = parse_rule(text)
        except ParseError as e:
            got, unc = f"ParseError: {e}", True
        if expected is None:
            print("INFO", text[:70], "\n   ->", json.dumps(got, ensure_ascii=False))
            continue
        ok = got == expected
        fails += not ok
        print(("PASS" if ok else "FAIL"), text[:80])
        if not ok:
            print("   got ", json.dumps(got, ensure_ascii=False), "uncertain" if unc else "")
            print("   want", json.dumps(expected, ensure_ascii=False))
    print("\nALL PASSED" if not fails else f"\n{fails} FAILED")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
