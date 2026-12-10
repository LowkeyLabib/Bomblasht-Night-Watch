"""Request validation (Problem Statement sections 7 and 8.4)."""
import re
from datetime import datetime, date

# Exactly YYYY-MM-DDTHH:MM:SS+06:00 (Problem Statement 7.2), ASCII digits only; used with fullmatch
# so a trailing newline is not accepted.
TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+06:00")
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}
RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}

TYPES = {
    "ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
    "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
    "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER",
}


class Invalid(Exception):
    def __init__(self, code, status=400):
        self.code = code
        self.status = status


def parse_ts(s):
    """Return epoch seconds (float) or raise Invalid."""
    if not isinstance(s, str) or not TS_RE.fullmatch(s):
        raise Invalid("INVALID_FIELD")
    try:  # rejects impossible calendar dates and times (Feb 30, hour 24, second 60)
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        raise Invalid("INVALID_FIELD")


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


# field specs: (name, kind, extra)
def S(name, kind, extra=None, nullable=False, optional=False):
    return (name, kind, extra, nullable, optional)


CUSTOMER = [
    S("id", "str"), S("segment", "enum", SEGMENTS), S("age_band", "enum", AGE_BANDS),
    S("account_age_days", "nonneg"), S("last_active_days", "nonneg"),
    S("avg_monthly_out", "nonneg"), S("home_geo", "str"),
]
COUNTERPARTY = [S("account_id", "str"), S("bank", "str"), S("name", "str"),
                S("first_seen", "date", nullable=True)]
BENEFICIARY = [S("account_id", "str"), S("bank", "str"), S("name", "str")]
MERCHANT = [S("id", "str"), S("category", "str"), S("country", "str")]
ACCOUNT_ROW = [S("account_id", "str"), S("customer_id", "str"), S("balance", "nonneg")]
CONFIG = [S("night_start", "ts"), S("night_end", "ts"), S("hold_capacity_per_hour", "nonneg"),
          S("gap_timeout_ms", "nonneg"), S("accounts", "accounts"), S("rules", "obj")]

ENVELOPE = [S("session_id", "str"), S("seq", "pos"), S("ts", "ts"), S("received_at", "ts")]

CUST = S("customer", "block", CUSTOMER)
ACCT = S("account_id", "str")
AMT = S("amount", "pos")

TYPE_FIELDS = {
    "ANALYST_VERDICT": [S("ref_seq", "pos"), S("verdict", "enum", VERDICTS)],
    "BENEFICIARY_ADD": [CUST, S("beneficiary", "block", BENEFICIARY)],
    "BILL_PAY": [CUST, ACCT, AMT, S("biller_category", "str")],
    "CARD_TXN": [CUST, ACCT, AMT, S("card_id", "str"), S("merchant", "block", MERCHANT),
                 S("entry_mode", "enum", ENTRY_MODES)],
    "DEVICE_CHANGE": [CUST, S("old_device_id", "str"), S("new_device_id", "str")],
    "LOGIN": [CUST, S("device_id", "str"), S("geo", "str"), S("success", "bool")],
    "MFS_CASHOUT": [CUST, ACCT, AMT, S("agent_id", "str"), S("geo", "str"),
                    S("memo", "str", nullable=True, optional=True)],
    "PASSWORD_RESET": [CUST, S("device_id", "str"), S("method", "str")],
    "REMITTANCE_IN": [CUST, ACCT, AMT, S("source_country", "str")],
    "RULES_UPDATE": [S("rules", "obj")],
    "SALARY_CREDIT": [CUST, ACCT, AMT, S("source", "str")],
    "SESSION_END": [],
    "SESSION_START": [S("config", "block", CONFIG)],
    "SIM_SWAP": [CUST],
    "TRANSFER": [CUST, ACCT, AMT, S("rail", "enum", RAILS), S("device_id", "str"), S("geo", "str"),
                 S("counterparty", "block", COUNTERPARTY),
                 S("memo", "str", nullable=True, optional=True)],
}


def _check_value(v, kind, extra):
    if kind == "str":
        return isinstance(v, str)
    if kind == "enum":
        return isinstance(v, str) and v in extra
    if kind == "pos":
        return is_int(v) and v > 0
    if kind == "nonneg":
        return is_int(v) and v >= 0
    if kind == "bool":
        return isinstance(v, bool)
    if kind == "obj":
        return isinstance(v, dict)
    if kind == "ts":
        try:
            parse_ts(v)
            return True
        except Invalid:
            return False
    if kind == "date":
        if not isinstance(v, str) or not DATE_RE.fullmatch(v):
            return False
        try:
            date.fromisoformat(v)
            return True
        except ValueError:
            return False
    return True


def check_fields(obj, specs):
    """Two passes so MISSING_FIELD is reported before INVALID_FIELD."""
    # pass 1: missing (recursively)
    _missing(obj, specs)
    _invalid(obj, specs)


def _missing(obj, specs):
    for (name, kind, extra, nullable, optional) in specs:
        if name not in obj:
            if optional:
                continue
            raise Invalid("MISSING_FIELD")
        v = obj[name]
        if v is None:
            if nullable:
                continue
            raise Invalid("MISSING_FIELD")
        if kind == "block" and isinstance(v, dict):
            _missing(v, extra)
        if kind == "accounts" and isinstance(v, list):
            for row in v:
                if isinstance(row, dict):
                    _missing(row, ACCOUNT_ROW)


def _invalid(obj, specs):
    for (name, kind, extra, nullable, optional) in specs:
        if name not in obj or obj[name] is None:
            continue
        v = obj[name]
        if kind == "block":
            if not isinstance(v, dict):
                raise Invalid("INVALID_FIELD")
            _invalid(v, extra)
        elif kind == "accounts":
            if not isinstance(v, list):
                raise Invalid("INVALID_FIELD")
            for row in v:
                if not isinstance(row, dict):
                    raise Invalid("INVALID_FIELD")
                _invalid(row, ACCOUNT_ROW)
        elif not _check_value(v, kind, extra):
            raise Invalid("INVALID_FIELD")


def validate_shape(ev):
    """Validate everything that does not need session state. Raises Invalid."""
    if not isinstance(ev, dict):
        raise Invalid("MALFORMED_JSON")
    t = ev.get("type")
    if t is None:
        raise Invalid("MISSING_FIELD")
    if not isinstance(t, str):
        raise Invalid("INVALID_FIELD")
    if t not in TYPES:
        raise Invalid("UNKNOWN_TYPE")
    specs = ENVELOPE + TYPE_FIELDS[t]
    check_fields(ev, specs)
    if parse_ts(ev["received_at"]) < parse_ts(ev["ts"]):
        raise Invalid("INVALID_FIELD")
