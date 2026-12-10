"""Keyword table: built-in facts and features (Rule Language section 2)."""

OUT4 = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
MONEY_OUT = set(OUT4)
MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY = MONEY_OUT | MONEY_IN

# Event fields a rule may read (Rule Language section 2, "Event fields"), without the "event." prefix.
# Any other event.* path counts as missing, even if the event happens to carry it.
EVENT_FIELDS = frozenset({
    "type", "amount", "account_id",
    "customer.id", "customer.segment", "customer.age_band", "customer.account_age_days",
    "customer.last_active_days", "customer.avg_monthly_out", "customer.home_geo",
    "geo", "device_id", "rail", "memo",
    "counterparty.account_id", "counterparty.bank", "counterparty.name", "counterparty.first_seen",
    "agent_id", "card_id", "merchant.id", "merchant.category", "merchant.country", "entry_mode",
    "biller_category", "source", "source_country", "success", "old_device_id", "new_device_id", "method",
    "beneficiary.account_id", "beneficiary.bank", "beneficiary.name", "ref_seq", "verdict",
})

BUILTINS = {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def _success_false(e):
    return e.get("success") is False


def _success_true(e):
    return e.get("success") is True


def _amount_gte_10000(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a >= 10000


def _amount_lte_100(e):
    a = e.get("amount")
    return isinstance(a, int) and not isinstance(a, bool) and a <= 100


def _first_seen_null(e):
    cp = e.get("counterparty") or {}
    return cp.get("first_seen") is None


# kind: count | distinct | sum | max | last | since
# key: account | customer | card | device | payee
# empty: value when nothing counts (None = missing)
def F(kind, types, key, window=None, inc=False, flt=None, field=None, empty=0):
    return dict(kind=kind, types=set(types), key=key, window=window, inc=inc,
                flt=flt, field=field, empty=empty)


FEATURES = {
    "f.agents_90m": F("distinct", ["MFS_CASHOUT"], "account", 90, True, field="agent_id"),
    "f.bills_20m": F("count", ["BILL_PAY"], "account", 20),
    "f.card_30m": F("count", ["CARD_TXN"], "card", 30),
    "f.card_cnt_5m": F("count", ["CARD_TXN"], "card", 5),
    "f.card_count_10m": F("count", ["CARD_TXN"], "card", 10),
    "f.card_max_120m": F("max", ["CARD_TXN"], "card", 120, True, field="amount", empty=None),
    "f.card_max_30m": F("max", ["CARD_TXN"], "card", 30, False, field="amount", empty=None),
    "f.card_txn_15m": F("count", ["CARD_TXN"], "card", 15),
    "f.cash_count_60m": F("count", ["MFS_CASHOUT"], "customer", 60),
    "f.cash_max_45m": F("max", ["MFS_CASHOUT"], "account", 45, False, field="amount", empty=None),
    "f.cashouts_10m": F("count", ["MFS_CASHOUT"], "account", 10),
    "f.cp_senders_30m": F("distinct", ["TRANSFER"], "payee", 30, True, field="account_id"),
    "f.cust_amt_60m": F("sum", ["TRANSFER", "LOGIN"], "customer", 60, False, field="amount"),
    "f.dev_big_60m": F("count", ["TRANSFER", "MFS_CASHOUT"], "device", 60, flt=_amount_gte_10000),
    "f.dev_fail_30m": F("count", ["LOGIN"], "device", 30, flt=_success_false),
    "f.dev_people_60m": F("distinct", ["LOGIN", "TRANSFER"], "device", 60, False, field="customer.id"),
    "f.devices_60m": F("distinct", ["LOGIN"], "customer", 60, False, field="device_id"),
    "f.failed_25m": F("count", ["LOGIN"], "customer", 25, flt=_success_false),
    "f.last_memo": F("last", ["TRANSFER"], "account", field="memo", empty=None),
    "f.last_out_memo": F("last", ["TRANSFER", "MFS_CASHOUT"], "account", field="memo", empty=None),
    "f.last_reset_method": F("last", ["PASSWORD_RESET"], "customer", field="method", empty=None),
    "f.mins_since_device_change": F("since", ["DEVICE_CHANGE"], "customer", empty=None),
    "f.mins_since_fail": F("since", ["LOGIN"], "customer", flt=_success_false, empty=None),
    "f.mins_since_login": F("since", ["LOGIN"], "customer", flt=_success_true, empty=None),
    "f.mins_since_out": F("since", OUT4, "account", empty=None),
    "f.mins_since_reset": F("since", ["PASSWORD_RESET"], "customer", empty=None),
    "f.mins_since_sim_swap": F("since", ["SIM_SWAP"], "customer", empty=None),
    "f.new_device": F("last", ["DEVICE_CHANGE"], "customer", field="new_device_id", empty=None),
    "f.out_cnt_60m": F("count", OUT4, "account", 60),
    "f.out_new_sum_90m": F("sum", ["TRANSFER"], "account", 90, False, flt=_first_seen_null, field="amount"),
    "f.out_sum_30m_inc": F("sum", OUT4, "account", 30, True, field="amount"),
    "f.payers_60m": F("distinct", ["TRANSFER"], "payee", 60, False, field="account_id"),
    "f.senders_15m": F("distinct", ["TRANSFER"], "payee", 15, True, field="account_id"),
    "f.senders_to_cp_60m": F("distinct", ["TRANSFER"], "payee", 60, True, field="account_id"),
    "f.small_card_10m": F("count", ["CARD_TXN"], "card", 10, flt=_amount_lte_100),
    "f.tr_max_60m": F("max", ["TRANSFER"], "account", 60, False, field="amount", empty=None),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = F("count", ["LOGIN"], "customer", _n, flt=_success_false)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = F("count", OUT4, "account", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = F("sum", OUT4, "account", _n, False, field="amount")

KEYWORDS = BUILTINS | set(FEATURES)


def get_path(ev, path):
    cur = ev
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


KEY_PATHS = {
    "account": "account_id",
    "customer": "customer.id",
    "card": "card_id",
    "device": "device_id",
    "payee": "counterparty.account_id",
}


def _tkey(v):
    """Hashable key where values of different JSON types differ."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", v)
    if isinstance(v, str):
        return ("s", v)
    return ("o", repr(v))


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def compute_feature(name, ev, t, history):
    """history: list of (ts_epoch, event) processed earlier, in seq order."""
    spec = FEATURES[name]
    key_path = KEY_PATHS[spec["key"]]
    my_key = get_path(ev, key_path)
    if my_key is None:
        return None
    mk = _tkey(my_key)
    types, flt, field, kind, window = spec["types"], spec["flt"], spec["field"], spec["kind"], spec["window"]

    def qualifies(e):
        if e.get("type") not in types:
            return False
        k = get_path(e, key_path)
        if k is None or _tkey(k) != mk:
            return False
        if flt is not None and not flt(e):
            return False
        return True

    if kind in ("last", "since"):
        for (pt, pe) in reversed(history):
            if qualifies(pe):
                if kind == "since":
                    return int((t - pt) // 60)
                v = get_path(pe, field)
                return v
        return spec["empty"]

    lo = t - window * 60
    items = [pe for (pt, pe) in history if lo <= pt <= t and qualifies(pe)]
    if spec["inc"] and qualifies(ev):
        items.append(ev)

    if kind == "count":
        return len(items)
    if kind == "distinct":
        vals = set()
        for e in items:
            v = get_path(e, field)
            if v is not None:
                vals.add(_tkey(v))
        return len(vals)
    if kind == "sum":
        s = 0
        for e in items:
            v = get_path(e, field)
            if _num(v):
                s += v
        return s
    if kind == "max":
        vals = [get_path(e, field) for e in items]
        vals = [v for v in vals if _num(v)]
        return max(vals) if vals else spec["empty"]
    return None
