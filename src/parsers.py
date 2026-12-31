"""Strict, deterministic parsing helpers for dates, money, carriers, and headers.

All monetary conversions use Decimal with ROUND_HALF_UP and return integer cents
to prevent floating-point drift.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from src.config import (
    CARRIER_NAME_TO_CODE,
    CURRENCY_SYMBOLS,
    DEFAULT_FX_RATES_TO_USD,
    ERP_COLUMN_ALIASES,
    VALID_CHARGE_TYPES,
    VALID_ERP_STATUSES,
    VALID_TIERS,
    VALID_TRACKING_STATUSES,
)

# Explicit formats tried deterministically; avoids locale-dependent guessing.
_DATETIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y",
    "%m-%d-%Y %H:%M:%S",
    "%m-%d-%Y",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y",
    "%d %b %Y %H:%M:%S",
    "%d %b %Y %H:%M",
    "%d %b %Y",
    "%b %d, %Y %H:%M:%S",
    "%b %d, %Y",
    "%b %d %Y",
)

_SLASH_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$")
_DASH_DMY_RE = re.compile(r"^(\d{1,2})-(\d{1,2})-(\d{4})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$")
_MONEY_RE = re.compile(
    r"^\s*(?P<prefix>US\$|CA\$|C\$|RS\.?|USD|EUR|GBP|CAD|INR|[$€£₹])?\s*"
    r"(?P<sign>-)?\s*"
    r"(?P<num>[0-9][0-9,\s.]*)\s*"
    r"(?P<suffix>USD|EUR|GBP|CAD|INR)?\s*$",
    re.IGNORECASE,
)


class ParseError(ValueError):
    """Structured parse error carrying a machine-readable quarantine code."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


def stable_hash(payload: dict[str, Any] | str) -> str:
    """Compute a deterministic SHA-256 hash for deduplication/idempotency."""
    if isinstance(payload, str):
        canonical = payload
    else:
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def format_usd(cents: int) -> str:
    """Format integer USD cents as a clean dollar string, e.g. $1,234.56."""
    sign = "-" if cents < 0 else ""
    abs_cents = abs(int(cents))
    dollars, rem = divmod(abs_cents, 100)
    return f"{sign}${dollars:,}.{rem:02d}"


def format_human_utc(iso_utc: str | None) -> str:
    """Format canonical ISO-8601 UTC string for customer/VP readability."""
    if not iso_utc:
        return "Not recorded"
    dt = iso_to_datetime(iso_utc)
    month_name = dt.strftime("%B")
    day_num = dt.day
    hour_12 = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{month_name} {day_num}, {dt.year} at {hour_12}:{dt.minute:02d} {ampm} UTC"


def is_ambiguous_numeric_date(value: Any) -> bool:
    """Return True when a slash/dash date has both day and month <= 12 and unequal."""
    if value is None:
        return False
    text = str(value).strip()
    m = _SLASH_DATE_RE.match(text) or _DASH_DMY_RE.match(text)
    if not m:
        return False
    p1, p2 = int(m.group(1)), int(m.group(2))
    return p1 <= 12 and p2 <= 12 and p1 != p2


def cents_from_decimal(amount: Decimal) -> int:
    """Convert a Decimal dollar amount to integer cents using ROUND_HALF_UP."""
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int((quantized * 100).to_integral_value(rounding=ROUND_HALF_UP))


def parse_timestamp_utc(value: Any, *, field_name: str = "timestamp", default_end_of_day: bool = False) -> str:
    """Parse mixed date/datetime strings into canonical ISO-8601 UTC string.

    Disambiguates slash/dash numeric dates deterministically:
    - If first part > 12 -> DD/MM/YYYY
    - If second part > 12 -> MM/DD/YYYY
    - Otherwise assumes DD/MM/YYYY for slash dates (standard EU/India ERP exports)
      and MM-DD-YYYY only when explicitly formatted with US-style month > 12.
    """
    if value is None:
        raise ParseError("INVALID_DATE", f"{field_name} is missing.")
    text = str(value).strip()
    if not text or text.upper() in {"N/A", "NA", "NULL", "NONE", "TBD", "INVALID"}:
        raise ParseError("INVALID_DATE", f"{field_name} has unreadable value {value!r}.")

    # Fast path: Unix epoch seconds / milliseconds.
    if re.fullmatch(r"\d{10}(?:\.\d+)?", text):
        dt = datetime.fromtimestamp(float(text), tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if re.fullmatch(r"\d{13}", text):
        dt = datetime.fromtimestamp(int(text) / 1000.0, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    # Standard ISO-8601 with explicit offset (e.g. +05:30 or -05:00).
    try:
        iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", iso_candidate):
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass

    # Disambiguate numeric DD/MM/YYYY vs MM/DD/YYYY before generic loop.
    slash_match = _SLASH_DATE_RE.match(text)
    if slash_match:
        p1, p2, year = int(slash_match.group(1)), int(slash_match.group(2)), int(slash_match.group(3))
        hh = int(slash_match.group(4)) if slash_match.group(4) is not None else (23 if default_end_of_day else 0)
        mm = int(slash_match.group(5)) if slash_match.group(5) is not None else (59 if default_end_of_day else 0)
        ss = int(slash_match.group(6)) if slash_match.group(6) is not None else (59 if default_end_of_day else 0)
        if p1 > 12:
            day, month = p1, p2
        elif p2 > 12:
            month, day = p1, p2
        else:
            day, month = p1, p2  # Default DD/MM/YYYY
        try:
            dt = datetime(year, month, day, hh, mm, ss, tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise ParseError("INVALID_DATE", f"{field_name} has invalid calendar date {value!r}: {exc}") from exc

    dash_match = _DASH_DMY_RE.match(text)
    if dash_match:
        p1, p2, year = int(dash_match.group(1)), int(dash_match.group(2)), int(dash_match.group(3))
        hh = int(dash_match.group(4)) if dash_match.group(4) is not None else (23 if default_end_of_day else 0)
        mm = int(dash_match.group(5)) if dash_match.group(5) is not None else (59 if default_end_of_day else 0)
        ss = int(dash_match.group(6)) if dash_match.group(6) is not None else (59 if default_end_of_day else 0)
        if p1 > 12:
            day, month = p1, p2
        elif p2 > 12:
            month, day = p1, p2
        else:
            month, day = p1, p2  # Default MM-DD-YYYY for US ERP dash exports
        try:
            dt = datetime(year, month, day, hh, mm, ss, tzinfo=timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise ParseError("INVALID_DATE", f"{field_name} has invalid calendar date {value!r}: {exc}") from exc

    for fmt in _DATETIME_FORMATS:
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            if default_end_of_day and "%H" not in fmt:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue

    raise ParseError("INVALID_DATE", f"{field_name} format not recognized: {value!r}.")


def iso_to_datetime(iso_utc: str) -> datetime:
    """Parse canonical ISO-8601 UTC string back to timezone-aware datetime."""
    cleaned = iso_utc.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _normalize_numeric_token(token: str) -> str:
    """Handle US (1,234.56) and European (1.234,56) decimal separators cleanly."""
    cleaned = token.replace(" ", "")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            # European style: 1.234,56
            return cleaned.replace(".", "").replace(",", ".")
        return cleaned.replace(",", "")
    if "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            return cleaned.replace(",", ".")
        return cleaned.replace(",", "")
    return cleaned


def parse_money_to_usd_cents(
    raw_amount: Any,
    explicit_currency: Any = None,
    fx_rates: dict[str, Decimal] | None = None,
    *,
    field_name: str = "amount",
) -> tuple[str, str, Decimal, int]:
    """Parse currency-tagged or raw money values into USD integer cents.

    Returns (currency_code, normalized_raw_amount, fx_rate_used, usd_cents).
    """
    rates = fx_rates or DEFAULT_FX_RATES_TO_USD
    if raw_amount is None or str(raw_amount).strip() == "":
        raise ParseError("INVALID_AMOUNT", f"{field_name} is missing.")

    text = str(raw_amount).strip()
    if text.startswith("-"):
        raise ParseError("NEGATIVE_AMOUNT", f"{field_name} cannot be negative: {raw_amount!r}.")

    match = _MONEY_RE.match(text)
    if not match:
        raise ParseError("INVALID_AMOUNT", f"{field_name} is not a valid monetary value: {raw_amount!r}.")

    if match.group("sign"):
        raise ParseError("NEGATIVE_AMOUNT", f"{field_name} cannot be negative: {raw_amount!r}.")

    prefix = (match.group("prefix") or "").upper()
    suffix = (match.group("suffix") or "").upper()
    raw_num = match.group("num")

    explicit_ccy = str(explicit_currency).strip().upper() if explicit_currency is not None else ""
    inferred_ccy = CURRENCY_SYMBOLS.get(prefix) or CURRENCY_SYMBOLS.get(suffix) or ""

    if explicit_ccy and explicit_ccy not in CURRENCY_SYMBOLS:
        raise ParseError("INVALID_CURRENCY", f"Unsupported currency code: {explicit_currency!r}.")
    resolved_explicit = CURRENCY_SYMBOLS.get(explicit_ccy, "") if explicit_ccy else ""

    if resolved_explicit and inferred_ccy and resolved_explicit != inferred_ccy:
        raise ParseError(
            "INVALID_CURRENCY",
            f"Conflicting currencies for {field_name}: symbol says {inferred_ccy}, field says {resolved_explicit}.",
        )

    currency = resolved_explicit or inferred_ccy or "USD"
    if currency not in rates:
        raise ParseError("INVALID_CURRENCY", f"No FX rate configured for currency {currency!r}.")

    normalized_num = _normalize_numeric_token(raw_num)
    try:
        amount_dec = Decimal(normalized_num)
    except InvalidOperation as exc:
        raise ParseError("INVALID_AMOUNT", f"{field_name} numeric parsing failed for {raw_amount!r}.") from exc

    if amount_dec < 0:
        raise ParseError("NEGATIVE_AMOUNT", f"{field_name} cannot be negative: {raw_amount!r}.")

    fx_rate = rates[currency]
    usd_decimal = amount_dec * fx_rate
    usd_cents = cents_from_decimal(usd_decimal)
    return currency, f"{amount_dec.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}", fx_rate, usd_cents


def parse_carrier(value: Any, *, allow_unknown: bool = False) -> str:
    """Normalize carrier name/alias to canonical carrier code."""
    if value is None or str(value).strip() == "":
        raise ParseError("MISSING_CARRIER", "Carrier code is missing.")
    raw = str(value).strip().upper()
    code = CARRIER_NAME_TO_CODE.get(raw)
    if code:
        return code
    if allow_unknown:
        return raw
    raise ParseError("UNKNOWN_CARRIER", f"Unrecognized carrier code: {value!r}.")


def parse_tier(value: Any) -> str:
    """Normalize customer tier to Enterprise or Standard."""
    if value is None or str(value).strip() == "":
        raise ParseError("INVALID_TIER", "Customer tier is missing.")
    normalized = str(value).strip().title()
    if normalized not in VALID_TIERS:
        raise ParseError("INVALID_TIER", f"Unsupported customer tier: {value!r}. Expected Enterprise or Standard.")
    return normalized


def parse_erp_status(value: Any) -> str:
    """Normalize ERP order status."""
    if value is None or str(value).strip() == "":
        raise ParseError("INVALID_STATUS", "ERP order status is missing.")
    normalized = str(value).strip().upper().replace(" ", "_").replace("-", "_")
    if normalized == "COMPLETE" or normalized == "COMPLETED":
        normalized = "DELIVERED"
    elif normalized == "CANCELED":
        normalized = "CANCELLED"
    if normalized not in VALID_ERP_STATUSES:
        raise ParseError("INVALID_STATUS", f"Unsupported ERP status: {value!r}.")
    return normalized


def parse_tracking_status(value: Any) -> str:
    """Normalize carrier webhook event status."""
    if value is None or str(value).strip() == "":
        raise ParseError("INVALID_EVENT_STATUS", "Tracking event status is missing.")
    compact = re.sub(r"[\s_-]+", "", str(value).strip()).lower()
    mapping = {
        "pickedup": "PickedUp",
        "pickup": "PickedUp",
        "intransit": "InTransit",
        "transit": "InTransit",
        "delayed": "Delayed",
        "delay": "Delayed",
        "outfordelivery": "OutForDelivery",
        "delivered": "Delivered",
    }
    canonical = mapping.get(compact)
    if not canonical or canonical not in VALID_TRACKING_STATUSES:
        raise ParseError("INVALID_EVENT_STATUS", f"Unsupported tracking status: {value!r}.")
    return canonical


def parse_charge_type(value: Any) -> str:
    """Normalize invoice charge type."""
    if value is None or str(value).strip() == "":
        return "FREIGHT"
    normalized = str(value).strip().upper().replace(" ", "_").replace("-", "_")
    if normalized in {"REFUND", "CLAIM", "CREDIT_CLAIM", "REFUND_CLAIM"}:
        normalized = "REFUND_CLAIM"
    if normalized not in VALID_CHARGE_TYPES:
        raise ParseError("INVALID_CHARGE_TYPE", f"Unsupported invoice charge type: {value!r}.")
    return normalized


def normalize_erp_row_keys(raw_row: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Map renamed ERP column headers to canonical schema field names.

    Returns (normalized_row, mapping_log) where mapping_log lists non-identity remaps.
    """
    normalized: dict[str, Any] = {}
    remapped: dict[str, str] = {}
    for key, val in raw_row.items():
        if key is None:
            continue
        clean_key = re.sub(r"[\s\-]+", "_", str(key).strip().lower())
        canonical = ERP_COLUMN_ALIASES.get(clean_key, clean_key)
        if canonical != str(key).strip():
            remapped[str(key)] = canonical
        # Keep first non-empty value if two alias columns coexist.
        if canonical not in normalized or (str(normalized[canonical]).strip() == "" and str(val).strip() != ""):
            normalized[canonical] = val
    return normalized, remapped
