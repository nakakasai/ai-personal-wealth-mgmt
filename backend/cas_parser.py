"""CAMS/KFintech CAS holdings parser. Folio identifiers stay in memory only."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import re

NUMBER = r"[\d,]+(?:\.\d+)?"
DATE = r"\d{1,2}[-/]\w{2,3}[-/]\d{4}|\d{1,2}[-/]\d{1,2}[-/]\d{4}"
ISIN = r"INF[A-Z0-9]{9}"
ROW = re.compile(
    rf"^(?P<folio>\d+(?:\s*/\s*\d+)?)\s*(?P<isin>{ISIN})\s+"
    rf"(?P<name>.+?)\s+(?P<cost>{NUMBER})\s+(?P<units>{NUMBER})\s+"
    rf"(?P<date>{DATE})\s+(?P<nav>{NUMBER})\s+(?P<value>{NUMBER})\s+"
    r"(?P<registrar>CAMS|K\s*FINTECH|KARVY)\s*$", re.I,
)
HEADER = re.compile(r"Folio\s+No\.?\s+ISIN\s+Scheme\s+Name\s+Cost\s+Value\s+Unit\s+Balance", re.I)
TOTAL = re.compile(rf"^(?:Grand\s+)?Total\s+({NUMBER})\s+({NUMBER})$", re.I)
FOLIO = re.compile(r"\bFolio\s*(?:No\.?|Number)\s*[:.\-]?\s*(\d+(?:\s*/\s*\d+)?)", re.I)
BALANCE = re.compile(r"^(?:closing\s+(?:unit\s+)?balance|unit\s+balance)\s*[:\-]?\s*(" + NUMBER + r")\b", re.I)
CENT = Decimal("0.01")


class CasParseError(ValueError):
    pass


def _decimal(value):
    return Decimal(value.replace(",", ""))


def _money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _clean(value):
    return " ".join(value.split())


@dataclass
class Portfolio:
    schemes: list
    statement_format: str
    total_current_value: Decimal
    total_invested_value: Decimal | None
    holdings_market_value: Decimal
    reported_market_value: Decimal | None = None


def _holding(name, isin, units, nav, cost, value, **extra):
    return {
        "scheme_name": _clean(name)[:255], "isin": isin,
        "units": float(units), "nav": float(nav) if nav is not None else None,
        "invested_value": float(_money(cost)) if cost is not None else None,
        "current_value": float(_money(value)), **extra,
    }


def _key(folio, isin, name):
    return (re.sub(r"\s+", "", folio or ""), (isin or _clean(name)).upper())


def _add_unique(rows, key, row):
    if key in rows:
        previous = rows[key]
        fields = ("units", "current_value", "invested_value")
        if any(previous[f] != row[f] for f in fields):
            raise CasParseError("Conflicting balances for one CAS holding. Check the statement.")
        return
    rows[key] = row


def _portfolio(rows, kind, reported=None):
    holdings = [r for r in rows.values() if r["units"] > 0]
    current = sum((Decimal(str(r["current_value"])) for r in holdings), Decimal(0))
    cost = (sum((Decimal(str(r["invested_value"])) for r in holdings), Decimal(0))
            if holdings and all(r["invested_value"] is not None for r in holdings) else None)
    if reported is not None:
        reported_cost, reported_value = reported
        # Printed rows may be rounded individually. Do not rewrite their values
        # or silently accept a material mismatch / partial extraction.
        tolerance = CENT * (len(rows) + 1) / 2
        if abs(current - reported_value) > tolerance:
            raise CasParseError("CAS market value does not reconcile with the statement total.")
        if cost is None or abs(cost - reported_cost) > tolerance:
            raise CasParseError("CAS cost value does not reconcile with the statement total.")
        return Portfolio(holdings, kind, reported_value, reported_cost, current, reported_value)
    return Portfolio(holdings, kind, _money(current), _money(cost) if cost is not None else None, current)


def _parse_summary(lines):
    rows = {}
    active = False
    pending = None
    reported = None

    def finish():
        nonlocal pending
        if pending is None:
            return
        fields, name = pending
        row = _holding(name, fields["isin"].upper(), _decimal(fields["units"]),
                       _decimal(fields["nav"]), _decimal(fields["cost"]),
                       _decimal(fields["value"]), nav_date=fields["date"],
                       registrar=fields["registrar"].upper().replace(" ", ""))
        # The same ISIN can represent different holdings in distinct folios.
        _add_unique(rows, _key(fields["folio"], fields["isin"], name), row)
        pending = None

    for line in lines:
        if HEADER.search(line):
            active = True
            continue
        if not active:
            continue
        if match := TOTAL.fullmatch(line):
            finish()
            reported = tuple(_decimal(v) for v in match.groups())
            break
        if match := ROW.fullmatch(line):
            finish()
            pending = (match.groupdict(), match["name"])
            continue
        if re.match(r"^\d+(?:\s*/\s*\d+)?\s*INF", line, re.I):
            raise CasParseError("A CAS summary holding could not be read completely.")
        if re.match(r"^(?:Page\s+\d+|CAMSCASWS-|Consolidated Account Summary|As on\s|\(INR\))", line, re.I):
            continue
        if re.match(r"^(?:Loads and Fees|Terms and Conditions)", line, re.I):
            break
        if pending:
            pending = (pending[0], pending[1] + " " + line)
    finish()
    if reported is None:
        raise CasParseError("The CAS summary total was not found; upload the complete statement.")
    return _portfolio(rows, "summary", reported)


def _number(label, block):
    match = re.search(rf"(?:{label})\s*[:\-]?\s*(?:INR|Rs\.?|₹)?\s*({NUMBER})", block, re.I)
    return _decimal(match[1]) if match else None


def _parse_detailed(lines):
    """Parse labelled closing-balance sections, including the legacy layout.

    The folio and scheme header bound each holding; transaction rows and opening
    balances are not valuations. Do not match a NAV date as a numeric NAV.
    """
    rows = {}
    folio = ""
    start = 0
    for i, line in enumerate(lines):
        if match := FOLIO.search(line):
            folio, start = match[1], i
        balance = BALANCE.search(line)
        if not balance:
            continue
        units = _decimal(balance[1])
        # Restrict the forward search to this closing section.
        end = i + 1
        while end < min(len(lines), i + 10):
            if FOLIO.search(lines[end]) or BALANCE.search(lines[end]) or re.search(r"opening\s+(?:unit\s+)?balance", lines[end], re.I):
                break
            end += 1
        block = " ".join(lines[i:end])
        nav = _number(rf"NAV(?:\s+(?:as\s+on|on|as\s+of)\s+(?:{DATE}))?", block)
        current = _number(rf"(?:valuation|market\s+value|current\s+value)(?:\s+(?:as\s+on|on|as\s+of)\s+(?:{DATE}))?", block)
        cost = _number(r"cost\s+value|amount\s+invested|invested\s+value|cost\s+of\s+investment", block)
        if units <= 0:
            start = i + 1
            continue
        if current is None and nav is not None:
            current = units * nav
        if current is None or current < 0:
            raise CasParseError("A non-zero CAS closing balance is missing its valuation.")
        before = lines[start:i]
        # Prefer explicit ISIN / scheme-code headers even when a long transaction
        # history separates that header from the closing balance.
        candidates = [j for j, v in enumerate(before)
                      if re.search(rf"\bISIN\s*[:\-]?\s*{ISIN}\b|^\w+\s+-\s+.*(?:fund|plan)", v, re.I)]
        name_lines = []
        isin = None
        if candidates:
            j = candidates[-1]
            header = before[j]
            match = re.search(ISIN, header, re.I)
            isin = match[0].upper() if match else None
            name = re.split(r"\b(?:ISIN|Advisor|Registrar)\s*[:\-]?", header, maxsplit=1, flags=re.I)[0].strip(" -:|(")
            if not name and j > 0:
                name = before[j-1]
            name_lines = [name]
            for continuation in before[j+1:j+4]:
                if re.match(r"^(?:Opening|Folio|PAN|Date|Transaction|Registrar|Advisor|Nominee|\d{1,2}[-/]|ISIN)", continuation, re.I):
                    break
                if re.search(r"\b(?:growth|plan|fund|option|demat|direct|regular)\b", continuation, re.I):
                    name_lines.append(continuation)
                else:
                    break
        else:
            for candidate in reversed(before):
                if re.search(r"\b(?:fund|scheme|plan)\b", candidate, re.I) and not re.search(r"transaction|opening|closing|folio|date|mutual fund$", candidate, re.I):
                    name_lines = [candidate]
                    break
        name = _clean(" ".join(name_lines))
        if not name:
            raise CasParseError("A CAS closing balance could not be associated with a scheme.")
        if not isin:
            match = re.search(ISIN, " ".join(before), re.I)
            isin = match[0].upper() if match else None
        if cost is None:
            cost = _number(r"cost\s+value|amount\s+invested|invested\s+value|cost\s+of\s+investment", " ".join(before))
        row = _holding(name, isin, units, nav, cost, current)
        _add_unique(rows, _key(folio, isin, name), row)
        start = i + 1
    return _portfolio(rows, "detailed")


def parse_cas_text(text: str) -> Portfolio:
    lines = [_clean(line) for line in text.splitlines() if _clean(line)]
    if any(HEADER.search(line) for line in lines):
        return _parse_summary(lines)
    return _parse_detailed(lines)
