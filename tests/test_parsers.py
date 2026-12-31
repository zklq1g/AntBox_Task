"""Unit tests for deterministic parsing and normalization helpers."""

from decimal import Decimal

import pytest

from src.parsers import (
    ParseError,
    cents_from_decimal,
    format_human_utc,
    format_usd,
    is_ambiguous_numeric_date,
    normalize_erp_row_keys,
    parse_carrier,
    parse_charge_type,
    parse_erp_status,
    parse_money_to_usd_cents,
    parse_tier,
    parse_timestamp_utc,
    parse_tracking_status,
)


class TestTimestampParsing:
    def test_parses_iso_z_format(self) -> None:
        assert parse_timestamp_utc("2026-12-20T14:30:00Z") == "2026-12-20T14:30:00Z"

    def test_parses_iso_with_offset_to_utc(self) -> None:
        assert parse_timestamp_utc("2026-12-20T19:30:00+05:30") == "2026-12-20T14:00:00Z"

    def test_parses_dmy_slash_when_day_gt_12(self) -> None:
        assert parse_timestamp_utc("29/12/2026") == "2026-12-29T00:00:00Z"

    def test_parses_mdy_slash_when_second_part_gt_12(self) -> None:
        assert parse_timestamp_utc("12/29/2026") == "2026-12-29T00:00:00Z"

    def test_parses_month_name_and_end_of_day(self) -> None:
        assert parse_timestamp_utc("Dec 18, 2026", default_end_of_day=True) == "2026-12-18T23:59:59Z"

    def test_parses_date_only_iso_with_end_of_day(self) -> None:
        assert parse_timestamp_utc("2026-12-21", default_end_of_day=True) == "2026-12-21T23:59:59Z"

    def test_parses_unix_epoch_seconds(self) -> None:
        assert parse_timestamp_utc("1767182400") == "2025-12-31T12:00:00Z"

    def test_ambiguous_date_detection_and_human_format(self) -> None:
        assert is_ambiguous_numeric_date("04/07/2026") is True
        assert is_ambiguous_numeric_date("29/12/2026") is False
        assert is_ambiguous_numeric_date("2026-12-29") is False
        assert format_human_utc("2026-12-29T04:00:00Z") == "December 29, 2026 at 4:00 AM UTC"

    @pytest.mark.parametrize("bad_value", ["", None, "TBD", "N/A", "not-a-date", "32/13/2026"])
    def test_rejects_invalid_dates(self, bad_value: object) -> None:
        with pytest.raises(ParseError) as exc_info:
            parse_timestamp_utc(bad_value, field_name="promised_delivery_date")
        assert exc_info.value.reason_code == "INVALID_DATE"


class TestMoneyParsing:
    def test_parses_usd_with_symbol_and_commas(self) -> None:
        ccy, raw, rate, cents = parse_money_to_usd_cents("$1,234.56")
        assert ccy == "USD"
        assert raw == "1234.56"
        assert rate == Decimal("1.00")
        assert cents == 123456

    def test_parses_eur_european_decimal_and_converts(self) -> None:
        ccy, raw, rate, cents = parse_money_to_usd_cents("€450,00")
        assert ccy == "EUR"
        assert raw == "450.00"
        assert rate == Decimal("1.08")
        assert cents == 48600

    def test_parses_gbp_with_explicit_currency_and_rounds_half_up(self) -> None:
        ccy, raw, rate, cents = parse_money_to_usd_cents("100.01", explicit_currency="GBP")
        assert ccy == "GBP"
        assert raw == "100.01"
        assert rate == Decimal("1.27")
        # 100.01 * 1.27 = 127.0127 -> 12701 cents
        assert cents == 12701

    def test_round_half_up_exact_boundary(self) -> None:
        assert cents_from_decimal(Decimal("10.005")) == 1001
        assert format_usd(123456) == "$1,234.56"
        assert format_usd(-5000) == "-$50.00"

    def test_rejects_negative_amount(self) -> None:
        with pytest.raises(ParseError) as exc_info:
            parse_money_to_usd_cents("-120.00")
        assert exc_info.value.reason_code == "NEGATIVE_AMOUNT"

    def test_rejects_unsupported_currency(self) -> None:
        with pytest.raises(ParseError) as exc_info:
            parse_money_to_usd_cents("54000", explicit_currency="JPY")
        assert exc_info.value.reason_code == "INVALID_CURRENCY"

    def test_rejects_conflicting_symbol_and_currency_field(self) -> None:
        with pytest.raises(ParseError) as exc_info:
            parse_money_to_usd_cents("€100.00", explicit_currency="USD")
        assert exc_info.value.reason_code == "INVALID_CURRENCY"

    @pytest.mark.parametrize("bad_amount", ["", None, "N/A", "abc"])
    def test_rejects_unreadable_amount(self, bad_amount: object) -> None:
        with pytest.raises(ParseError) as exc_info:
            parse_money_to_usd_cents(bad_amount)
        assert exc_info.value.reason_code == "INVALID_AMOUNT"


class TestDomainNormalizers:
    def test_carrier_aliases(self) -> None:
        assert parse_carrier("apex freight") == "APEX"
        assert parse_carrier("METRO") == "METRO"
        with pytest.raises(ParseError) as exc_info:
            parse_carrier("")
        assert exc_info.value.reason_code == "MISSING_CARRIER"

    def test_tier_and_statuses(self) -> None:
        assert parse_tier("enterprise") == "Enterprise"
        assert parse_erp_status("canceled") == "CANCELLED"
        assert parse_erp_status("completed") == "DELIVERED"
        assert parse_tracking_status("out_for_delivery") == "OutForDelivery"
        assert parse_charge_type("refund") == "REFUND_CLAIM"

    def test_rejects_invalid_tracking_status(self) -> None:
        with pytest.raises(ParseError) as exc_info:
            parse_tracking_status("Teleported")
        assert exc_info.value.reason_code == "INVALID_EVENT_STATUS"

    def test_normalizes_renamed_erp_columns(self) -> None:
        row, mapping = normalize_erp_row_keys({
            "OrderID": "ORD-777",
            "shipper_code": "APEX",
            "sla_due_date": "2026-12-30",
            "order_total": "1500.00",
        })
        assert row["order_id"] == "ORD-777"
        assert row["carrier"] == "APEX"
        assert row["promised_delivery_date"] == "2026-12-30"
        assert row["order_value"] == "1500.00"
        assert mapping["shipper_code"] == "carrier"
        assert mapping["sla_due_date"] == "promised_delivery_date"
