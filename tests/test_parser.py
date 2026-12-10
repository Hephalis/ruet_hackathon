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


# ====================================================================== paraphrase suite
# C(cond, when): condition text wrapped in a standard outcome.  U = any undefined fact (reads as missing).
U = "undefined"
OUTG = "outgoing payments (transfers, MFS cash-outs, card payments or bill payments)"


def C(cond, when):
    return (f"If {cond}, hold it for the analysts as mule activity and keep checking the rest.",
            {"when": when, "then": OUT("HOLD", "MULE_ACTIVITY"), "stop": False})


CASES2 = [
    # ---------------- event fields, one row each
    C("it's an MFS cash-out and the amount is 20000 Taka or more",
      {"all": [L("event.type", "eq", "MFS_CASHOUT"), L("event.amount", "gte", 20000)]}),
    C("the event is a card payment", L("event.type", "eq", "CARD_TXN")),
    C("the event type is one of a transfer, a bill payment", L("event.type", "in", ["TRANSFER", "BILL_PAY"])),
    C("it is a bill payment and the amount is more than 75000 Taka",
      {"all": [L("event.type", "eq", "BILL_PAY"), L("event.amount", "gt", 75000)]}),
    C("the customer's own account is \"ACC-1001\"", L("event.account_id", "eq", "ACC-1001")),
    C("the customer is one of \"C-1\", \"C-2\"", L("event.customer.id", "in", ["C-1", "C-2"])),
    C("the customer's segment is one of \"STUDENT\", \"GENERAL\"",
      L("event.customer.segment", "in", ["STUDENT", "GENERAL"])),
    C("the customer is a student", L("event.customer.segment", "eq", "STUDENT")),
    C("the customer belongs to the expat family segment", L("event.customer.segment", "eq", "EXPAT_FAMILY")),
    C("the customer is in the business segment", L("event.customer.segment", "eq", "BUSINESS")),
    C("the customer's segment is something other than salaried", L("event.customer.segment", "neq", "SALARIED")),
    C("the customer's age band is \"18-25\"", L("event.customer.age_band", "eq", "18-25")),
    C("the customer is aged 26 to 35", L("event.customer.age_band", "eq", "26-35")),
    C("the customer's age band is one of \"46-59\", \"60+\"", L("event.customer.age_band", "in", ["46-59", "60+"])),
    C("the customer's account was opened 30 days ago or less", L("event.customer.account_age_days", "lte", 30)),
    C("the days since the customer's account was opened is less than 14",
      L("event.customer.account_age_days", "lt", 14)),
    C("the customer was last active 180 days ago or more", L("event.customer.last_active_days", "gte", 180)),
    C("the days since the customer was last active before tonight is at least 90",
      L("event.customer.last_active_days", "gte", 90)),
    C("the customer's average monthly outgoing amount is less than 5000 Taka",
      L("event.customer.avg_monthly_out", "lt", 5000)),
    C("the customer's usual city or district is \"Sylhet\"", L("event.customer.home_geo", "eq", "Sylhet")),
    C("this event was made in \"Chattogram\"", L("event.geo", "eq", "Chattogram")),
    C("where this event was made is none of these: \"Dhaka\", \"Gazipur\"",
      L("event.geo", "not_in", ["Dhaka", "Gazipur"])),
    C("the device used is \"D-77\"", L("event.device_id", "eq", "D-77")),
    C("the transfer rail is one of NPSB, BEFTN", L("event.rail", "in", ["NPSB", "BEFTN"])),
    C("the rail is something other than INTERNAL", L("event.rail", "neq", "INTERNAL")),
    C("it is sent over BEFTN", L("event.rail", "eq", "BEFTN")),
    C("the memo is \"rent\"", L("event.memo", "eq", "rent")),
    C("the memo is not equal to \"Salary \"", L("event.memo", "neq", "Salary ")),
    C("the payee's account is \"ACC-9\"", L("event.counterparty.account_id", "eq", "ACC-9")),
    C("the payee's bank is \"DBBL\"", L("event.counterparty.bank", "eq", "DBBL")),
    C("the payee's name contains any of these, ignoring case: \"traders\", \"& Sons\"",
      L("event.counterparty.name", "contains_any", ["traders", "& Sons"])),
    C("the date this customer first paid this payee is missing or null",
      L("event.counterparty.first_seen", "is_missing", None)),
    C("the MFS agent who paid the cash out is \"AG-12\"", L("event.agent_id", "eq", "AG-12")),
    C("the card used is \"CARD-5\"", L("event.card_id", "eq", "CARD-5")),
    C("the merchant is \"M-88\"", L("event.merchant.id", "eq", "M-88")),
    C("what the merchant sells is one of \"GROCERY\", \"FUEL\"",
      L("event.merchant.category", "in", ["GROCERY", "FUEL"])),
    C("the merchant's category is \"GAMBLING\"", L("event.merchant.category", "eq", "GAMBLING")),
    C("the merchant's country is something other than \"BD\"", L("event.merchant.country", "neq", "BD")),
    C("the card was used at a point of sale", L("event.entry_mode", "eq", "POS")),
    C("how the card was used is \"ONLINE\"", L("event.entry_mode", "eq", "ONLINE")),
    C("the kind of bill is \"GAS\"", L("event.biller_category", "eq", "GAS")),
    C("the bill's category is none of these: \"ELECTRICITY\"", L("event.biller_category", "not_in", ["ELECTRICITY"])),
    C("who paid the salary is \"ACME Ltd\"", L("event.source", "eq", "ACME Ltd")),
    C("where the remittance came from is \"AE\"", L("event.source_country", "eq", "AE")),
    C("whether the login worked is false", L("event.success", "eq", False)),
    C("the device before the change is \"D-1\"", L("event.old_device_id", "eq", "D-1")),
    C("the device after the change is \"D-2\"", L("event.new_device_id", "eq", "D-2")),
    C("how the password was reset is \"CALL_CENTER\"", L("event.method", "eq", "CALL_CENTER")),
    C("the account saved as a payee is \"ACC-3\"", L("event.beneficiary.account_id", "eq", "ACC-3")),
    C("the saved payee's bank is \"BRAC\"", L("event.beneficiary.bank", "eq", "BRAC")),
    C("the saved payee's name is \"Rahim\"", L("event.beneficiary.name", "eq", "Rahim")),
    C("the seq of the earlier event the verdict is about is 12", L("event.ref_seq", "eq", 12)),
    C("the analysts' verdict is \"FRAUD\"", L("event.verdict", "eq", "FRAUD")),
    # ---------------- built-ins
    C("what the customer could still spend from the account just before this event is less than 1000 Taka",
      L("account.balance", "lt", 1000)),
    C("the hour on a clock in Dhaka is 23 or more", L("txn.hour", "gte", 23)),
    C("the hour a clock in Dhaka showed when the event happened is one of 0, 1, 2, 3",
      L("txn.hour", "in", [0, 1, 2, 3])),
    C("whether this event was made in exactly the customer's usual city is false",
      L("txn.geo_is_home", "eq", False)),
    C("the amount is 250 percent or more of the customer's average monthly outgoing amount",
      L("txn.amount_pct_of_monthly_avg", "gte", 250)),
    C("the amount, as a percentage of the customer's average monthly outgoing amount, is at least 400",
      L("txn.amount_pct_of_monthly_avg", "gte", 400)),
    C("whether this is a transfer to a payee this customer has never paid before is false",
      L("counterparty.is_new", "eq", False)),
    C("the customer first paid this payee 7 days ago or less", L("counterparty.first_seen_days", "lte", 7)),
    C("the bank's analysts have confirmed this payee as a fraudster", L("counterparty.confirmed_fraud", "eq", True)),
    C("this customer last added this payee as a beneficiary 15 minutes ago or less",
      L("counterparty.mins_since_beneficiary_add", "lte", 15)),
    C("the minutes since the customer last saved this payee as a beneficiary is less than 60",
      L("counterparty.mins_since_beneficiary_add", "lt", 60)),
    # ---------------- features, one row each
    C("the number of different MFS agents this account cashed out through in the 90 minutes before this one, "
      "counting this one, is 3 or more", L("f.agents_90m", "gte", 3)),
    C("the number of bill payments from the same account in the 20 minutes before this one is 2 or more",
      L("f.bills_20m", "gte", 2)),
    C("the number of card payments on the same card in the 30 minutes before this one is more than 5",
      L("f.card_30m", "gt", 5)),
    C("the same card made at least 3 card payments in the 5 minutes before this one", L("f.card_cnt_5m", "gte", 3)),
    C("there were 4 or more card payments on the same card in the 10 minutes before this event",
      L("f.card_count_10m", "gte", 4)),
    C("the largest amount among card payments on the same card in the 120 minutes before this one, counting "
      "this one, is 50000 or more", L("f.card_max_120m", "gte", 50000)),
    C("the largest card payment on the same card in the 30 minutes before this one was 100 Taka or less",
      L("f.card_max_30m", "lte", 100)),
    C("the number of card payments made with the same card in the 15 minutes before this one is no more than 1",
      L("f.card_txn_15m", "lte", 1)),
    C("the same customer made 3 or more MFS cash-outs in the 60 minutes before this one",
      L("f.cash_count_60m", "gte", 3)),
    C("the largest MFS cash-out from the same account in the 45 minutes before this one is at least 15000 Taka",
      L("f.cash_max_45m", "gte", 15000)),
    C("the number of MFS cash-outs from the same account in the 10 minutes before this one is 2 or more",
      L("f.cashouts_10m", "gte", 2)),
    C("the number of different accounts that sent transfers to the same payee account in the 30 minutes before "
      "this one, counting this one, is 4 or more", L("f.cp_senders_30m", "gte", 4)),
    C("the total amount of the same customer's transfers or logins in the 60 minutes before this one is more "
      "than 100000", L("f.cust_amt_60m", "gt", 100000)),
    C("the number of transfers or MFS cash-outs from the same device, each of at least 10000 Taka, in the 60 "
      "minutes before this one is 2 or more", L("f.dev_big_60m", "gte", 2)),
    C("the number of failed logins on the same device in the 30 minutes before this one is 3 or more",
      L("f.dev_fail_30m", "gte", 3)),
    C("the number of different customers who logged in or made transfers on the same device in the 60 minutes "
      "before this one is 2 or more", L("f.dev_people_60m", "gte", 2)),
    C("the number of different customers among logins or transfers on the same device in the 60 minutes before "
      "this one is more than 1", L("f.dev_people_60m", "gt", 1)),
    C("the number of different devices the customer logged in from in the 60 minutes before this one is more "
      "than 2", L("f.devices_60m", "gt", 2)),
    C("the customer failed to log in 3 or more times in the 25 minutes before this one", L("f.failed_25m", "gte", 3)),
    C("the customer has had at least 5 failed logins in the 20 minutes before this event",
      L("f.failed_logins_20m", "gte", 5)),
    C("the number of the customer's failed logins in the 30 minutes before this one is 2 or more",
      L("f.failed_logins_30m", "gte", 2)),
    C("the same customer's logins failed 4 or more times in the 60 minutes before this one",
      L("f.failed_logins_60m", "gte", 4)),
    C("the memo of the latest earlier transfer from the same account contains any of these, ignoring case: "
      "\"loan\"", L("f.last_memo", "contains_any", ["loan"])),
    C("the memo of the latest earlier transfer or MFS cash-out from the same account is \"Cash\"",
      L("f.last_out_memo", "eq", "Cash")),
    C("the method of the customer's latest password reset is \"CALL_CENTER\"",
      L("f.last_reset_method", "eq", "CALL_CENTER")),
    C("how the customer's most recent password reset was done is something other than \"SMS_OTP\"",
      L("f.last_reset_method", "neq", "SMS_OTP")),
    C("the customer's latest device change was less than 120 minutes ago", L("f.mins_since_device_change", "lt", 120)),
    C("the customer moved the account to a new device 20 minutes ago or less",
      L("f.mins_since_device_change", "lte", 20)),
    C("the customer's latest failed login was 5 minutes ago or less", L("f.mins_since_fail", "lte", 5)),
    C("the customer's latest successful login was more than 600 minutes ago", L("f.mins_since_login", "gt", 600)),
    C("the minutes since the customer last logged in successfully is 10 or less", L("f.mins_since_login", "lte", 10)),
    C("the same account's latest outgoing payment (a transfer, MFS cash-out, card payment or bill payment) was "
      "2 minutes ago or less", L("f.mins_since_out", "lte", 2)),
    C("the minutes since the customer's latest password reset is 15 or less", L("f.mins_since_reset", "lte", 15)),
    C("no more than 45 minutes have passed since the customer's latest SIM swap", L("f.mins_since_sim_swap", "lte", 45)),
    C("the minutes since the customer's SIM card was last replaced is missing or null",
      L("f.mins_since_sim_swap", "is_missing", None)),
    C("the new device of the customer's latest device change is \"D-9\"", L("f.new_device", "eq", "D-9")),
    C(f"the number of {OUTG} from the same account in the 60 minutes before this one is 6 or more",
      L("f.out_cnt_60m", "gte", 6)),
    C(f"this account made more than 3 {OUTG} in the 15 minutes before this one", L("f.out_count_15m", "gt", 3)),
    C(f"the number of {OUTG} from the same account in the 20 minutes before this one is at least 2",
      L("f.out_count_20m", "gte", 2)),
    C(f"the account has already sent 5 or more {OUTG} in the 25 minutes before this one",
      L("f.out_count_25m", "gte", 5)),
    C(f"the number of {OUTG} from the same account in the 30 minutes before this one is 0",
      L("f.out_count_30m", "eq", 0)),
    C("the total amount of transfers from the same account to payees the customer had never paid before, in the "
      "90 minutes before this one, is 50000 Taka or more", L("f.out_new_sum_90m", "gte", 50000)),
    C(f"the total amount of {OUTG} from the same account in the 30 minutes before this one, counting this one, "
      "is 100000 or more", L("f.out_sum_30m_inc", "gte", 100000)),
    C(f"the total amount of {OUTG} from the same account in the 15 minutes before this one is more than 30000",
      L("f.out_sum_15m", "gt", 30000)),
    C(f"the sum of the amounts of {OUTG} from the same account in the 60 minutes before this one is at least "
      "200000 Taka", L("f.out_sum_60m", "gte", 200000)),
    C(f"the same account sent a total of 90000 Taka or more in {OUTG} in the 90 minutes before this one",
      L("f.out_sum_90m", "gte", 90000)),
    C("the number of different accounts that sent transfers to the same payee account in the 15 minutes before "
      "this one, counting this one, is 3 or more", L("f.senders_15m", "gte", 3)),
    C("the number of different sending accounts among transfers to the same payee account in the 60 minutes "
      "before this one, this one included, is more than 4", L("f.senders_to_cp_60m", "gt", 4)),
    C("the number of different sending accounts among transfers to the same payee account in the 60 minutes "
      "before this one, not counting this one, is more than 4", L("f.payers_60m", "gt", 4)),
    C("the number of card payments of no more than 100 Taka on the same card in the 10 minutes before this one "
      "is 3 or more", L("f.small_card_10m", "gte", 3)),
    C("the largest transfer from the same account in the 60 minutes before this one is less than 500 Taka",
      L("f.tr_max_60m", "lt", 500)),
    C("the number of small card payments (100 Taka or less) on the same card in the 10 minutes before this one "
      "is 3 or more", L("f.small_card_10m", "gte", 3)),
    C("the number of card payments whose amount is at most 100 on the same card in the 10 minutes before this "
      "event is 6 or more", L("f.small_card_10m", "gte", 6)),
    C("the number of transfers or MFS cash-outs on the same device whose amount is at least 10000 in the 60 "
      "minutes before this event is 2 or more", L("f.dev_big_60m", "gte", 2)),
    # ---------------- undefined things must read as missing, never the nearest keyword
    C("the customer's risk score is 80 or more", L(U, "gte", 80)),
    C("the merchant's risk rating is \"HIGH\"", L(U, "eq", "HIGH")),
    C("the number of card payments on the same card in the 45 minutes before this one is 3 or more", L(U, "gte", 3)),
    C(f"the number of {OUTG} from the same account in the 45 minutes before this one is 3 or more", L(U, "gte", 3)),
    C(f"the total amount of {OUTG} from the same account in the 45 minutes before this one is more than 9000",
      L(U, "gt", 9000)),
    C("the customer failed to log in 2 or more times in the 10 minutes before this event", L(U, "gte", 2)),
    C("the number of different MFS agents this account cashed out through in the 60 minutes before this one, "
      "counting this one, is 3 or more", L(U, "gte", 3)),
    C("the largest transfer from the same account in the 30 minutes before this one is at least 500", L(U, "gte", 500)),
    C("the number of MFS cash-outs by the same customer in the 10 minutes before this one is 2 or more",
      L(U, "gte", 2)),
    C("the number of card payments of 500 Taka or less on the same card in the 10 minutes before this one is 3 "
      "or more", L(U, "gte", 3)),
    C("the number of different MFS agents this account cashed out through in the 90 minutes before this one, "
      "not counting this one, is 3 or more", L(U, "gte", 3)),
    C("the customer's latest login was 5 minutes ago or less", L(U, "lte", 5)),
    # ---------------- value types
    C("the amount is equal to the string \"7000\"", L("event.amount", "eq", "7000")),
    C("the memo is equal to the number 5", L("event.memo", "eq", 5)),
    C("the memo is null", L("event.memo", "eq", None)),
    C("the account's balance is less than -5000000000", L("account.balance", "lt", -5000000000)),
    C("the hour on a Dhaka clock is one of the number 1, the string \"2\", true",
      L("txn.hour", "in", [1, "2", True])),
    C("the merchant's country is one of an empty list of values, which is never true",
      L("event.merchant.country", "in", [])),
    C("the memo is none of an empty list of values, which is always true", L("event.memo", "not_in", [])),
    C("any one of an empty list of conditions is met, which is never true", {"any": []}),
    # ---------------- grouping / nesting
    C("both the amount is 1000 Taka or more and the transfer is sent by NPSB",
      {"all": [L("event.amount", "gte", 1000), L("event.rail", "eq", "NPSB")]}),
    C("all of these hold: the amount is 1000 Taka or more, the customer is elderly, and the memo is missing or null",
      {"all": [L("event.amount", "gte", 1000), L("event.customer.segment", "eq", "ELDERLY"),
               L("event.memo", "is_missing", None)]}),
    C("any one of these is true: the amount is 1000 Taka or more, the customer is elderly, or the memo is "
      "missing or null",
      {"any": [L("event.amount", "gte", 1000), L("event.customer.segment", "eq", "ELDERLY"),
               L("event.memo", "is_missing", None)]}),
    C("at least one of the following holds: the amount is more than 5; the amount is less than -5",
      {"any": [L("event.amount", "gt", 5), L("event.amount", "lt", -5)]}),
    C("two things are both true: the card was used online, and the merchant's country is none of these: \"BD\"",
      {"all": [L("event.entry_mode", "eq", "ONLINE"), L("event.merchant.country", "not_in", ["BD"])]}),
    C("all three of the following are true: the amount is at least 10, the amount is no more than 20, and the "
      "hour on a Dhaka clock is less than 6",
      {"all": [L("event.amount", "gte", 10), L("event.amount", "lte", 20), L("txn.hour", "lt", 6)]}),
    C("the amount is 500 Taka or more, and it is not the case that either the customer is salaried or the "
      "payee's bank is one of \"DBBL\", \"BRAC\"",
      {"all": [L("event.amount", "gte", 500),
               {"not": {"any": [L("event.customer.segment", "eq", "SALARIED"),
                                L("event.counterparty.bank", "in", ["DBBL", "BRAC"])]}}]}),
    # 5 levels: all > any > not > all > any
    C("both the amount is 500 Taka or more and either the customer is elderly or it is not the case that both "
      "the transfer is sent by RTGS and either the memo is missing or null or the hour on a Dhaka clock is less "
      "than 6",
      {"all": [L("event.amount", "gte", 500),
               {"any": [L("event.customer.segment", "eq", "ELDERLY"),
                        {"not": {"all": [L("event.rail", "eq", "RTGS"),
                                         {"any": [L("event.memo", "is_missing", None),
                                                  L("txn.hour", "lt", 6)]}]}}]}]}),
    C("any one of these: both the amount is more than 9 and the card was used online, it is not the case that "
      "the merchant's country is \"BD\", or all of an empty list of conditions are met, which is always true",
      {"any": [{"all": [L("event.amount", "gt", 9), L("event.entry_mode", "eq", "ONLINE")]},
               {"not": L("event.merchant.country", "eq", "BD")}, {"all": []}]}),
    C("either the customer is aged 60 or more, the customer is a student, or the amount is more than 99999",
      {"any": [L("event.customer.age_band", "eq", "60+"), L("event.customer.segment", "eq", "STUDENT"),
               L("event.amount", "gt", 99999)]}),
]

# ---------------- outcome forms: (text, expected)
A5 = L("event.amount", "gte", 5)
CASES3 = [
    ("Approve it with no fraud reason and keep checking the rest if the amount is 5 Taka or more.",
     {"when": A5, "then": OUT("APPROVE", "NONE"), "stop": False}),
    ("When the amount is at least 5 Taka, decline it as card testing and freeze the account. Don't check any "
     "further rules after that.",
     {"when": A5, "then": OUT("DECLINE", "CARD_TESTING", True), "stop": True}),
    ("The amount is 5 Taka or more. If so, hold it for the analysts as a dormant reactivation and keep checking "
     "the rest.",
     {"when": A5, "then": OUT("HOLD", "DORMANT_REACTIVATION"), "stop": False}),
    ("Keep checking the rest, but hold it for the analysts as card testing, whenever the amount is 5 or more.",
     {"when": A5, "then": OUT("HOLD", "CARD_TESTING"), "stop": False}),
    ("Decline it as mule activity when the amount is 5 Taka or more; don't check any further rules.",
     {"when": A5, "then": OUT("DECLINE", "MULE_ACTIVITY"), "stop": True}),
    ("If the amount is 5 Taka or more then decline it as a social engineering scam and don't check any further "
     "rules.",
     {"when": A5, "then": OUT("DECLINE", "SOCIAL_ENGINEERING_SCAM"), "stop": True}),
    ("Whenever the amount is 5 or more: decline it as an account takeover, freeze the account and keep checking "
     "the rest.",
     {"when": A5, "then": OUT("DECLINE", "ACCOUNT_TAKEOVER", True), "stop": False}),
    ("Hold it for the analysts, as mule activity, in case the amount is at least 5. Keep checking the rest.",
     {"when": A5, "then": OUT("HOLD", "MULE_ACTIVITY"), "stop": False}),
    ("Don't check any further rules and approve it with no fraud reason when the amount is 5 Taka or more.",
     {"when": A5, "then": OUT("APPROVE", "NONE"), "stop": True}),
    ("If the amount is 5 Taka or more, approve it, with no fraud reason, and keep checking the rest.",
     {"when": A5, "then": OUT("APPROVE", "NONE"), "stop": False}),
    ("Decline it as an account takeover, freeze the account and don't check any further rules when both the "
     "customer's SIM was swapped 60 minutes ago or less and the amount is 5 Taka or more.",
     {"when": {"all": [L("f.mins_since_sim_swap", "lte", 60), A5]},
      "then": OUT("DECLINE", "ACCOUNT_TAKEOVER", True), "stop": True}),
]

# ---------------- second batch: other wordings of the same rows (keyword-table style, verb forms, soft keys)
CASES4 = [
    C("the date this customer first paid this payee is missing or null",
      {'fact': 'event.counterparty.first_seen', 'op': 'is_missing', 'value': None}),
    C("the date on which the customer first paid this payee is \"2026-11-01\"",
      {'fact': 'event.counterparty.first_seen', 'op': 'eq', 'value': '2026-11-01'}),
    C("the customer's own account is one of \"A-1\", \"A-2\"",
      {'fact': 'event.account_id', 'op': 'in', 'value': ['A-1', 'A-2']}),
    C("the customer's own account at the bank is \"A-1\"",
      {'fact': 'event.account_id', 'op': 'eq', 'value': 'A-1'}),
    C("how many days ago the customer first paid this payee is less than 3",
      {'fact': 'counterparty.first_seen_days', 'op': 'lt', 'value': 3}),
    C("this card has made more than 6 card payments in the 30 minutes before this one",
      {'fact': 'f.card_30m', 'op': 'gt', 'value': 6}),
    C("the customer's account is 30 days old or less and the customer is a student",
      {'all': [{'fact': 'event.customer.account_age_days', 'op': 'lte', 'value': 30}, {'fact': 'event.customer.segment', 'op': 'eq', 'value': 'STUDENT'}]}),
    C("the payee is someone the customer has not paid before",
      {'fact': 'counterparty.is_new', 'op': 'eq', 'value': True}),
    C("the hour in Dhaka is 2 or less",
      {'fact': 'txn.hour', 'op': 'lte', 'value': 2}),
    C("the event happened at an hour of 22 or more on a Dhaka clock",
      {'fact': 'txn.hour', 'op': 'gte', 'value': 22}),
    C("the account could still spend less than 500 Taka just before this event",
      {'fact': 'account.balance', 'op': 'lt', 'value': 500}),
    C("the event was made in the customer's usual city or district",
      {'fact': 'txn.geo_is_home', 'op': 'eq', 'value': True}),
    C("the device used has seen 2 or more different customers log in or make transfers in the 60 minutes before this one",
      {'fact': 'f.dev_people_60m', 'op': 'gte', 'value': 2}),
    C("3 or more logins from the same device failed in the 30 minutes before this one",
      {'fact': 'f.dev_fail_30m', 'op': 'gte', 'value': 3}),
    C("the same device was used for at least 2 transfers or MFS cash-outs of 10000 Taka or more in the 60 minutes before this one",
      {'fact': 'f.dev_big_60m', 'op': 'gte', 'value': 2}),
    C("the customer logged in from more than 3 different devices in the 60 minutes before this one",
      {'fact': 'f.devices_60m', 'op': 'gt', 'value': 3}),
    C("money was cashed out through 3 or more different MFS agents from the same account in the 90 minutes before this one, counting this one",
      {'fact': 'f.agents_90m', 'op': 'gte', 'value': 3}),
    C("the same payee account received transfers from 5 or more different accounts in the 60 minutes before this one",
      {'fact': 'f.payers_60m', 'op': 'gte', 'value': 5}),
    C("the same payee account received transfers from 5 or more different accounts in the 15 minutes before this one, counting this one",
      {'fact': 'f.senders_15m', 'op': 'gte', 'value': 5}),
    C("the customer's total amount across transfers or logins in the 60 minutes before this one is 250000 Taka or more",
      {'fact': 'f.cust_amt_60m', 'op': 'gte', 'value': 250000}),
    C("the biggest card payment on the same card in the 120 minutes before this one, this one included, is more than 9000",
      {'fact': 'f.card_max_120m', 'op': 'gt', 'value': 9000}),
    C("the last transfer from the same account had a memo that contains any of these, ignoring case: \"fee\", \"tax\"",
      {'fact': 'f.last_memo', 'op': 'contains_any', 'value': ['fee', 'tax']}),
    C("the memo on the same account's most recent transfer or MFS cash-out is missing or null",
      {'fact': 'f.last_out_memo', 'op': 'is_missing', 'value': None}),
    C("the customer's last password reset was done by \"SMS_OTP\"",
      {'fact': 'f.last_reset_method', 'op': 'eq', 'value': 'SMS_OTP'}),
    C("the device the customer most recently moved the account to is \"D-5\"",
      {'fact': 'f.new_device', 'op': 'eq', 'value': 'D-5'}),
    C("it has been less than 10 minutes since the customer's last failed login",
      {'fact': 'f.mins_since_fail', 'op': 'lt', 'value': 10}),
    C("fewer than 3 minutes have passed since the same account's last outgoing payment (a transfer, MFS cash-out, card payment or bill payment)",
      {'fact': 'f.mins_since_out', 'op': 'lt', 'value': 3}),
    C("the customer reset their password 30 minutes ago or less",
      {'fact': 'f.mins_since_reset', 'op': 'lte', 'value': 30}),
    C("the customer's device was changed 15 minutes ago or less",
      {'fact': 'f.mins_since_device_change', 'op': 'lte', 'value': 15}),
    C("the customer has made at least 4 MFS cash-outs in the 60 minutes before this one",
      {'fact': 'f.cash_count_60m', 'op': 'gte', 'value': 4}),
    C("this account has made at least 2 MFS cash-outs in the 60 minutes before this one",
      {'fact': 'f.cash_count_60m', 'op': 'gte', 'value': 2}),
    C("the customer has sent 3 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one",
      {'fact': 'f.out_count_10m', 'op': 'gte', 'value': 3}),
    C("two conditions must both hold: the amount is 5 or more and the amount is 9 or less",
      {'all': [{'fact': 'event.amount', 'op': 'gte', 'value': 5}, {'fact': 'event.amount', 'op': 'lte', 'value': 9}]}),
    C("one of two things is true: the amount is 5 or more or the customer is elderly",
      {'any': [{'fact': 'event.amount', 'op': 'gte', 'value': 5}, {'fact': 'event.customer.segment', 'op': 'eq', 'value': 'ELDERLY'}]}),
    C("the payee's bank is not one of \"DBBL\", \"BRAC\"",
      {'fact': 'event.counterparty.bank', 'op': 'not_in', 'value': ['DBBL', 'BRAC']}),
    C("the memo contains, ignoring case, any of these: \"x\", \"y\"",
      {'fact': 'event.memo', 'op': 'contains_any', 'value': ['x', 'y']}),
    C("the memo contains any of an empty list of values, ignoring case, which is never true",
      {'fact': 'event.memo', 'op': 'contains_any', 'value': []}),
    C("it is an internal transfer",
      {'fact': 'event.rail', 'op': 'eq', 'value': 'INTERNAL'}),
    C("the customer is in the 60+ age band",
      {'fact': 'event.customer.age_band', 'op': 'eq', 'value': '60+'}),
    C("the analysts' verdict is fraud",
      {'fact': 'event.verdict', 'op': 'eq', 'value': 'FRAUD'}),
    C("the amount is −5 or less",
      {'fact': 'event.amount', 'op': 'lte', 'value': -5}),
    C("the number of earlier card payments of the same card whose time is in the 10 minutes before this event (both ends of the window included) is 3 or more",
      {'fact': 'f.card_count_10m', 'op': 'gte', 'value': 3}),
    C("the number of different values of the MFS agent among the earlier MFS cash-outs of the same account in the 90 minutes before this event, the current event also counting, is 2 or more",
      {'fact': 'f.agents_90m', 'op': 'gte', 'value': 2}),
    C("the sum of the amounts of earlier transfers of the same account whose payee had never been paid before, in the 90 minutes before this event, is more than 70000",
      {'fact': 'f.out_new_sum_90m', 'op': 'gt', 'value': 70000}),
    C("the customer failed to log in at least 3 times in the 60 minutes leading up to this one",
      {'fact': 'f.failed_logins_60m', 'op': 'gte', 'value': 3}),
    C("there have been 2 or more failed logins by this customer in the last 20 minutes",
      {'fact': 'f.failed_logins_20m', 'op': 'gte', 'value': 2}),
    C("the customer's most recent successful login was at least 30 minutes ago",
      {'fact': 'f.mins_since_login', 'op': 'gte', 'value': 30}),
    C("the total sent from the same account in outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this one, this one included, is 80000 Taka or more",
      {'fact': 'f.out_sum_30m_inc', 'op': 'gte', 'value': 80000}),
    C("the total sent from the same account in outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 60 minutes before this one, this one included, is 80000 Taka or more",
      {'fact': 'undefined.feature_include', 'op': 'gte', 'value': 80000}),
    C("the customer's credit score is less than 300",
      {'fact': 'undefined.unknown_attribute', 'op': 'lt', 'value': 300}),
    C("the number of logins by the same customer in the 60 minutes before this one is 5 or more",
      {'fact': 'undefined.feature', 'op': 'gte', 'value': 5}),
    C("the payee was added as a beneficiary by this customer less than 5 minutes ago",
      {'fact': 'counterparty.mins_since_beneficiary_add', 'op': 'lt', 'value': 5}),
    C("the merchant sells one of \"JEWELLERY\", \"ELECTRONICS\"",
      {'fact': 'event.merchant.category', 'op': 'in', 'value': ['JEWELLERY', 'ELECTRONICS']}),
    C("the card payment was made online",
      {'fact': 'event.entry_mode', 'op': 'eq', 'value': 'ONLINE'}),
    C("the customer is elderly or the customer is aged 60 or more",
      {'any': [{'fact': 'event.customer.segment', 'op': 'eq', 'value': 'ELDERLY'}, {'fact': 'event.customer.age_band', 'op': 'eq', 'value': '60+'}]}),
]

# ---------------- third batch: whole rules (semicolon lists, nested heads, not over a list, odd outcome forms)
CASES5 = [
    ("If all of the following hold: the customer's SIM was swapped 30 minutes ago or less; it's a transfer to a payee they have never paid before; and the amount is 20000 Taka or more, then decline it as an account takeover, freeze the account, and don't check any further rules.",
     {'when': {'all': [{'fact': 'f.mins_since_sim_swap', 'op': 'lte', 'value': 30}, {'fact': 'counterparty.is_new', 'op': 'eq', 'value': True}, {'fact': 'event.amount', 'op': 'gte', 'value': 20000}]}, 'then': {'decision': 'DECLINE', 'reason': 'ACCOUNT_TAKEOVER', 'freeze': True}, 'stop': True}),
    ("Decline it as card testing and don't check any further rules when either of these is true: the same card made 5 or more card payments in the 5 minutes before this one, or the number of card payments of 100 Taka or less on the same card in the 10 minutes before this one is 3 or more.",
     {'when': {'any': [{'fact': 'f.card_cnt_5m', 'op': 'gte', 'value': 5}, {'fact': 'f.small_card_10m', 'op': 'gte', 'value': 3}]}, 'then': {'decision': 'DECLINE', 'reason': 'CARD_TESTING', 'freeze': False}, 'stop': True}),
    ("If the event is a transfer, and both the customer is elderly and the amount is 50000 Taka or more, hold it for the analysts as a social engineering scam and keep checking the rest.",
     {'when': {'all': [{'fact': 'event.type', 'op': 'eq', 'value': 'TRANSFER'}, {'all': [{'fact': 'event.customer.segment', 'op': 'eq', 'value': 'ELDERLY'}, {'fact': 'event.amount', 'op': 'gte', 'value': 50000}]}]}, 'then': {'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False}, 'stop': False}),
    ("Hold it for the analysts as mule activity when it is not the case that any one of these holds: the payee's bank is \"DBBL\", the transfer is sent by INTERNAL, the amount is less than 1000 Taka. Keep checking the rest.",
     {'when': {'not': {'any': [{'fact': 'event.counterparty.bank', 'op': 'eq', 'value': 'DBBL'}, {'fact': 'event.rail', 'op': 'eq', 'value': 'INTERNAL'}, {'fact': 'event.amount', 'op': 'lt', 'value': 1000}]}}, 'then': {'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False}, 'stop': False}),
    ("If the amount is more than 100000 Taka, decline it with no fraud reason and don't check any further rules.",
     {'when': {'fact': 'event.amount', 'op': 'gt', 'value': 100000}, 'then': {'decision': 'DECLINE', 'reason': 'NONE', 'freeze': False}, 'stop': True}),
    ("If the amount is 5 Taka or more, hold it for the analysts — as mule activity — and keep checking the rest.",
     {'when': {'fact': 'event.amount', 'op': 'gte', 'value': 5}, 'then': {'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False}, 'stop': False}),
    ("For elderly customers, when the amount is 70000 Taka or more, hold it for the analysts as a social engineering scam and keep checking the rest.",
     {'when': {'all': [{'fact': 'event.customer.segment', 'op': 'eq', 'value': 'ELDERLY'}, {'fact': 'event.amount', 'op': 'gte', 'value': 70000}]}, 'then': {'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False}, 'stop': False}),
    ("If the customer is elderly, the transfer is sent by RTGS and the memo contains any of these, ignoring case: \"prize\", \"won\", then hold it for the analysts as a social engineering scam and keep checking the rest.",
     {'when': {'all': [{'fact': 'event.customer.segment', 'op': 'eq', 'value': 'ELDERLY'}, {'fact': 'event.rail', 'op': 'eq', 'value': 'RTGS'}, {'fact': 'event.memo', 'op': 'contains_any', 'value': ['prize', 'won']}]}, 'then': {'decision': 'HOLD', 'reason': 'SOCIAL_ENGINEERING_SCAM', 'freeze': False}, 'stop': False}),
    ("Hold it as a dormant reactivation, and keep checking the rest, if the customer was last active 200 days ago or more and either the amount is 30000 Taka or more or the amount is 500 percent or more of the customer's average monthly outgoing amount.",
     {'when': {'all': [{'fact': 'event.customer.last_active_days', 'op': 'gte', 'value': 200}, {'any': [{'fact': 'event.amount', 'op': 'gte', 'value': 30000}, {'fact': 'txn.amount_pct_of_monthly_avg', 'op': 'gte', 'value': 500}]}]}, 'then': {'decision': 'HOLD', 'reason': 'DORMANT_REACTIVATION', 'freeze': False}, 'stop': False}),
    ("If either both the amount is 5 or more and the customer is a student, or both the amount is 9 or more and the customer is salaried, approve it with no fraud reason and keep checking the rest.",
     {'when': {'any': [{'all': [{'fact': 'event.amount', 'op': 'gte', 'value': 5}, {'fact': 'event.customer.segment', 'op': 'eq', 'value': 'STUDENT'}]}, {'all': [{'fact': 'event.amount', 'op': 'gte', 'value': 9}, {'fact': 'event.customer.segment', 'op': 'eq', 'value': 'SALARIED'}]}]}, 'then': {'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False}, 'stop': False}),
    ("If any one of these: all of these: the amount is 1 or more, the amount is 2 or more; the amount is 3 or more, decline it as mule activity and keep checking the rest.",
     {'when': {'any': [{'all': [{'fact': 'event.amount', 'op': 'gte', 'value': 1}, {'fact': 'event.amount', 'op': 'gte', 'value': 2}]}, {'fact': 'event.amount', 'op': 'gte', 'value': 3}]}, 'then': {'decision': 'DECLINE', 'reason': 'MULE_ACTIVITY', 'freeze': False}, 'stop': False}),
    ("If the memo is one of \"a, and b\", \"c or d\" and the amount is 5 or more, approve it with no fraud reason and keep checking the rest.",
     {'when': {'all': [{'fact': 'event.memo', 'op': 'in', 'value': ['a, and b', 'c or d']}, {'fact': 'event.amount', 'op': 'gte', 'value': 5}]}, 'then': {'decision': 'APPROVE', 'reason': 'NONE', 'freeze': False}, 'stop': False}),
    ("DECLINE IT AS CARD TESTING AND DON'T CHECK ANY FURTHER RULES IF THE AMOUNT IS 5 OR MORE.",
     {'when': {'fact': 'event.amount', 'op': 'gte', 'value': 5}, 'then': {'decision': 'DECLINE', 'reason': 'CARD_TESTING', 'freeze': False}, 'stop': True}),
    ("If the amount is at least 5 Taka, it should be held for the analysts as mule activity, and keep checking the rest.",
     {'when': {'fact': 'event.amount', 'op': 'gte', 'value': 5}, 'then': {'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False}, 'stop': False}),
    ("if the amount is 5 or more hold it as mule activity and keep checking the rest",
     {'when': {'fact': 'event.amount', 'op': 'gte', 'value': 5}, 'then': {'decision': 'HOLD', 'reason': 'MULE_ACTIVITY', 'freeze': False}, 'stop': False}),
]

# texts the parser must NOT be sure about (so the model, if configured, gets to look)
MUST_BE_UNSURE = [
    "If an elderly customer sends 50000 Taka or more by RTGS, hold it for the analysts as a social engineering "
    "scam and keep checking the rest.",
    "If the amount is at least 5 Taka, it should be held for the analysts as mule activity, and keep checking the rest.",
    "If this account has made at least 2 MFS cash-outs in the 60 minutes before this one, hold it for the analysts "
    "as mule activity and keep checking the rest.",
    "If the customer's latest login was 5 minutes ago or less, hold it for the analysts as mule activity and keep "
    "checking the rest.",
    "If the payee looks suspicious, hold it for the analysts as mule activity and keep checking the rest.",
    "If the number of card payments not above 100 Taka, that is 100 or less, on the same card in the 10 minutes "
    "before this one is 3 or more, hold it for the analysts as card testing and keep checking the rest.",
]
# texts that cannot be parsed at all (the compiler turns these into a never-matching rule)
MUST_FAIL = ["", "If , hold it as mule activity and keep checking the rest.",
             "If the amount is 5 or more and the amount is 6 or more or the amount is 7 or more, hold it as mule "
             "activity and keep checking the rest.",
             "If the amount is 5 or more, hold it as mule activity."]


# ====================================================================== compiler behaviour
def compiler_tests():
    """Disabled rules are skipped, an unreadable rule never 422s, the model fallback is time-boxed."""
    import asyncio
    import time

    from app import compiler as C_

    ok_text = "If the amount is 5 Taka or more, hold it for the analysts as mule activity and keep checking the rest."
    junk = "Blorp the frobnicator and/or maybe decline stuff."
    unsure = ("If the customer's latest login was 5 minutes ago or less, hold it for the analysts as mule "
              "activity and keep checking the rest.")
    results = []

    def check(name, cond):
        results.append(bool(cond))
        print("PASS" if cond else "FAIL", "compiler:", name)

    def ruleset(*rules):
        return {"version": "T", "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": f"R{i}", "priority": i, "enabled": en, "text": tx}
                          for i, (tx, en) in enumerate(rules)]}

    async def run():
        saved = {k: os.environ.pop(k, None) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        try:
            # 1. disabled + unreadable: not compiled, not in the live set, no 422, no model call
            rc = C_.RuleCompiler()
            calls = []

            async def boom(text):
                calls.append(text)
                raise AssertionError("model must not be called")
            rc._call_model = boom
            os.environ["ANTHROPIC_API_KEY"] = "test-key"
            out = await rc.compile_ruleset(ruleset((ok_text, True), (junk, False), (unsure, False)))
            check("disabled rules are skipped", [r["id"] for r in out["rules"]] == ["R0"] and not calls)
            check("disabled rule text never compiled", junk not in rc.cache and unsure not in rc.cache)

            # 2. enabled + unreadable, model fails: ruleset still compiles, rule never matches
            async def fail(text):
                raise RuntimeError("api down")
            rc._call_model = fail
            out = await rc.compile_ruleset(ruleset((ok_text, True), (junk, True)))
            check("unreadable rule degrades to never-match, no 422",
                  [r["when"] for r in out["rules"]] == [L("event.amount", "gte", 5), {"any": []}])

            # 3. slow model: answered by the parser inside the budget
            rc = C_.RuleCompiler()

            async def slow(text):
                await asyncio.sleep(30)
            rc._call_model = slow
            old = C_.BUDGET_S, C_.MODEL_BUDGET_S
            C_.BUDGET_S, C_.MODEL_BUDGET_S = 0.6, 0.3
            t0 = time.monotonic()
            out = await rc.compile_ruleset(ruleset((unsure, True), (ok_text, True), (junk, True)))
            took = time.monotonic() - t0
            C_.BUDGET_S, C_.MODEL_BUDGET_S = old
            check(f"slow model is cut off ({took:.2f}s) and the parser answers",
                  took < 1.0 and len(out["rules"]) == 3
                  and out["rules"][0]["when"]["fact"].startswith("undefined")
                  and out["rules"][2]["when"] == {"any": []})

            # 4. model disagrees on structure -> parser kept; agrees -> model's fact names used
            rc = C_.RuleCompiler()

            async def flat(text):
                return {"when": {"all": [L("f.mins_since_login", "lte", 5), L("event.amount", "gte", 1)]},
                        "then": OUT("HOLD", "MULE_ACTIVITY"), "stop": False}
            rc._call_model = flat
            got = await rc.compile_text(unsure)
            check("ungrounded model answer (number not in text) is ignored", got["when"]["fact"].startswith("undefined"))
            rc = C_.RuleCompiler()

            async def same(text):
                return {"when": L("undefined.any_login", "lte", 5), "then": OUT("DECLINE", "NONE"), "stop": True}
            rc._call_model = same
            got = await rc.compile_text(unsure)
            check("model fact names used, parser outcome kept",
                  got == {"when": L("undefined.any_login", "lte", 5), "then": OUT("HOLD", "MULE_ACTIVITY"),
                          "stop": False})

            # 5. sure parser result never calls the model
            rc = C_.RuleCompiler()
            rc._call_model = boom
            got = await rc.compile_text(ok_text)
            check("sure parse never calls the model", got["when"] == L("event.amount", "gte", 5) and not calls)
            check("default budgets fit the 8 s limit", C_.BUDGET_S <= 6.0 and C_.MODEL_BUDGET_S < C_.BUDGET_S)
        finally:
            os.environ.pop("ANTHROPIC_API_KEY", None)
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
    asyncio.run(run())
    return results.count(False)


def _norm(c):
    if isinstance(c, dict):
        if "fact" in c:
            f = c["fact"]
            return {**c, "fact": U if str(f).startswith("undefined") else f}
        return {k: _norm(v) for k, v in c.items()}
    if isinstance(c, list):
        return [_norm(x) for x in c]
    return c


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
    for text, expected in CASES + CASES2 + CASES3 + CASES4 + CASES5:
        try:
            got, unc = parse_rule(text)
        except ParseError as e:
            got, unc = f"ParseError: {e}", True
        if expected is None:
            print("INFO", text[:70], "\n   ->", json.dumps(got, ensure_ascii=False))
            continue
        ok = _norm(got) == _norm(expected)
        fails += not ok
        print(("PASS" if ok else "FAIL"), text[:80])
        if not ok:
            print("   got ", json.dumps(got, ensure_ascii=False), "uncertain" if unc else "")
            print("   want", json.dumps(expected, ensure_ascii=False))
    for text in MUST_BE_UNSURE:
        try:
            _, unc = parse_rule(text)
        except ParseError:
            unc = True
        fails += not unc
        print("PASS" if unc else "FAIL", "unsure:", text[:70])
    for text in MUST_FAIL:
        try:
            parse_rule(text)
            ok = False
        except ParseError:
            ok = True
        fails += not ok
        print("PASS" if ok else "FAIL", "unparseable:", text[:70])
    sure = 0
    for text, _ in CASES2 + CASES3 + CASES4 + CASES5:
        sure += not parse_rule(text)[1]
    print(f"INFO parser sure on {sure}/{len(CASES2 + CASES3 + CASES4 + CASES5)} paraphrases")
    fails += compiler_tests()
    print("\nALL PASSED" if not fails else f"\n{fails} FAILED")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
