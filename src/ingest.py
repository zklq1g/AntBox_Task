"""Idempotent ingestion and quarantine engine for ERP, tracking, and billing feeds.

Guarantees:
1. Running the same batch twice never duplicates clean rows or quarantine rows.
2. Malformed rows never crash the batch; they are routed to `quarantine` with
   an exact machine-readable reason_code, plain-English reason_detail, and raw JSON.
3. Renamed ERP columns are normalized via ERP_COLUMN_ALIASES and logged in batch metadata.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import (
    DEFAULT_DB_PATH,
    DEFAULT_FX_RATES_TO_USD,
    ERP_SEED_FILE,
    INVOICE_SEED_FILE,
    REQUIRED_ERP_FIELDS,
    TRACKING_SEED_FILE,
)
from src.db import get_connection, init_db
from src.parsers import (
    ParseError,
    is_ambiguous_numeric_date,
    normalize_erp_row_keys,
    parse_carrier,
    parse_charge_type,
    parse_erp_status,
    parse_money_to_usd_cents,
    parse_tier,
    parse_timestamp_utc,
    parse_tracking_status,
    stable_hash,
)


@dataclass
class IngestResult:
    batch_id: str
    source_type: str
    file_name: str
    rows_seen: int = 0
    rows_inserted: int = 0
    rows_duplicate: int = 0
    rows_quarantined: int = 0
    column_mappings: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _quarantine_row(
    conn: sqlite3.Connection,
    *,
    source_type: str,
    batch_id: str,
    record_key: str,
    reason_code: str,
    reason_detail: str,
    raw_payload: dict[str, Any] | str,
    now_iso: str,
) -> bool:
    """Insert a rejected row idempotently into quarantine.

    Returns True if a new quarantine row was inserted, False if this exact raw
    payload was already quarantined for this source_type.
    """
    raw_json = raw_payload if isinstance(raw_payload, str) else json.dumps(raw_payload, sort_keys=True, default=str)
    raw_hash = stable_hash(raw_json)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO quarantine (
            source_type, raw_hash, batch_id, record_key,
            reason_code, reason_detail, raw_payload, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
        """,
        (source_type, raw_hash, batch_id, record_key, reason_code, reason_detail, raw_json, now_iso),
    )
    return cur.rowcount == 1


def _record_batch(conn: sqlite3.Connection, result: IngestResult, started_at: str) -> None:
    conn.execute(
        """
        INSERT INTO ingest_batches (
            batch_id, source_type, file_name, started_at,
            rows_seen, rows_inserted, rows_duplicate, rows_quarantined,
            column_mappings, warnings
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            result.batch_id,
            result.source_type,
            result.file_name,
            started_at,
            result.rows_seen,
            result.rows_inserted,
            result.rows_duplicate,
            result.rows_quarantined,
            json.dumps(result.column_mappings, sort_keys=True),
            json.dumps(result.warnings),
        ),
    )


def _read_tabular_file(path: Path) -> list[Any]:
    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return [data]
        raise ValueError(f"Expected JSON array or object in {path.name}.")
    raise ValueError(f"Unsupported input format for {path.name}: {suffix}")


def _validate_erp_row(raw_row: Any) -> tuple[dict[str, Any], dict[str, str]]:
    if not isinstance(raw_row, dict):
        raise ParseError("CORRUPT_SCHEMA", "ERP row is not a JSON object or CSV record.")

    norm, remapped = normalize_erp_row_keys(raw_row)
    missing_cols = [col for col in REQUIRED_ERP_FIELDS if col not in norm]
    if missing_cols:
        raise ParseError(
            "MISSING_REQUIRED_COLUMN",
            f"Missing required ERP column(s) after alias check: {', '.join(missing_cols)}.",
        )

    order_id = str(norm.get("order_id") or "").strip().upper()
    if not order_id:
        raise ParseError("MISSING_ORDER_ID", "ERP row is missing order_id.")

    customer_name = str(norm.get("customer_name") or "").strip()
    if not customer_name:
        raise ParseError("MISSING_CUSTOMER", f"Order {order_id} is missing customer_name.")

    customer_email = str(norm.get("customer_email") or "").strip()
    customer_tier = parse_tier(norm.get("customer_tier"))
    carrier = parse_carrier(norm.get("carrier"))
    order_date_utc = parse_timestamp_utc(norm.get("order_date"), field_name="order_date")
    promised_delivery_utc = parse_timestamp_utc(
        norm.get("promised_delivery_date"),
        field_name="promised_delivery_date",
        default_end_of_day=True,
    )
    _, _, _, order_value_cents = parse_money_to_usd_cents(norm.get("order_value"), field_name="order_value")
    _, _, _, contracted_amount_cents = parse_money_to_usd_cents(
        norm.get("contracted_amount"), field_name="contracted_amount"
    )
    erp_status = parse_erp_status(norm.get("erp_status"))
    origin_city = str(norm.get("origin_city") or "").strip()
    dest_city = str(norm.get("dest_city") or "").strip()

    parsed = {
        "order_id": order_id,
        "customer_name": customer_name,
        "customer_email": customer_email,
        "customer_tier": customer_tier,
        "carrier": carrier,
        "order_date_utc": order_date_utc,
        "promised_delivery_utc": promised_delivery_utc,
        "order_value_cents": order_value_cents,
        "contracted_amount_cents": contracted_amount_cents,
        "erp_status": erp_status,
        "origin_city": origin_city,
        "dest_city": dest_city,
    }
    return parsed, remapped


def _validate_tracking_row(raw_row: Any) -> dict[str, Any]:
    if not isinstance(raw_row, dict):
        raise ParseError("CORRUPT_SCHEMA", "Tracking webhook payload is not a JSON object.")

    event_id = str(raw_row.get("event_id") or "").strip().upper()
    if not event_id:
        raise ParseError("MISSING_EVENT_ID", "Tracking event is missing event_id.")

    order_id = str(raw_row.get("order_id") or "").strip().upper()
    if not order_id:
        raise ParseError("MISSING_ORDER_ID", f"Tracking event {event_id} is missing order_id.")

    carrier = parse_carrier(raw_row.get("carrier"))
    status = parse_tracking_status(raw_row.get("status"))
    event_ts_utc = parse_timestamp_utc(raw_row.get("event_ts"), field_name="event_ts")
    received_raw = raw_row.get("received_ts") or raw_row.get("event_ts")
    received_ts_utc = parse_timestamp_utc(received_raw, field_name="received_ts")

    return {
        "event_id": event_id,
        "order_id": order_id,
        "carrier": carrier,
        "status": status,
        "event_ts_utc": event_ts_utc,
        "received_ts_utc": received_ts_utc,
        "location": str(raw_row.get("location") or "").strip(),
        "notes": str(raw_row.get("notes") or "").strip(),
    }


def _validate_invoice_row(raw_row: Any) -> dict[str, Any]:
    if not isinstance(raw_row, dict):
        raise ParseError("CORRUPT_SCHEMA", "Billing invoice row is not a JSON object.")

    invoice_id = str(raw_row.get("invoice_id") or "").strip().upper()
    if not invoice_id:
        raise ParseError("MISSING_INVOICE_ID", "Invoice row is missing invoice_id.")

    order_id = str(raw_row.get("order_id") or "").strip().upper()
    if not order_id:
        raise ParseError("MISSING_ORDER_ID", f"Invoice {invoice_id} is missing order_id.")

    carrier = parse_carrier(raw_row.get("carrier"))
    charge_type = parse_charge_type(raw_row.get("charge_type"))
    invoice_date_utc = parse_timestamp_utc(raw_row.get("invoice_date"), field_name="invoice_date")
    currency, raw_amt_norm, fx_rate, usd_cents = parse_money_to_usd_cents(
        raw_row.get("amount"),
        explicit_currency=raw_row.get("currency"),
        fx_rates=DEFAULT_FX_RATES_TO_USD,
        field_name="amount",
    )

    return {
        "invoice_id": invoice_id,
        "order_id": order_id,
        "carrier": carrier,
        "charge_type": charge_type,
        "invoice_date_utc": invoice_date_utc,
        "original_currency": currency,
        "original_amount_raw": raw_amt_norm,
        "fx_rate_used": str(fx_rate),
        "invoiced_usd_cents": usd_cents,
        "notes": str(raw_row.get("notes") or "").strip(),
    }


def ingest_erp_rows(
    rows: list[Any],
    *,
    db_path: Path | str | None = None,
    file_name: str = "erp_orders.csv",
) -> IngestResult:
    """Ingest ERP order rows idempotently, quarantining invalid records."""
    target = init_db(db_path or DEFAULT_DB_PATH)
    now_iso = _now_utc_iso()
    batch_id = f"ERP-{uuid.uuid4().hex[:8].upper()}"
    result = IngestResult(batch_id=batch_id, source_type="ERP_ORDER", file_name=file_name)

    with get_connection(target) as conn:
        for raw_row in rows:
            result.rows_seen += 1
            raw_json = json.dumps(raw_row, sort_keys=True, default=str) if isinstance(raw_row, dict) else str(raw_row)
            try:
                parsed, remapped = _validate_erp_row(raw_row)
                result.column_mappings.update(remapped)

                norm_raw, _ = normalize_erp_row_keys(raw_row)
                for df_field in ("order_date", "promised_delivery_date"):
                    raw_dt = norm_raw.get(df_field)
                    if is_ambiguous_numeric_date(raw_dt):
                        msg = (
                            f"Ambiguous date {raw_dt!r} on {parsed['order_id']}.{df_field}; "
                            f"parsed using configured rule (DD/MM for '/', MM-DD for '-')."
                        )
                        if len(result.warnings) < 25 and msg not in result.warnings:
                            result.warnings.append(msg)

                new_hash = stable_hash(parsed)
                existing = conn.execute(
                    "SELECT record_hash, erp_status, order_value_cents, contracted_amount_cents, carrier FROM erp_orders WHERE order_id = ?",
                    (parsed["order_id"],),
                ).fetchone()
                if existing is not None:
                    if str(existing["record_hash"]) == new_hash:
                        result.rows_duplicate += 1
                    else:
                        # Conflicting update for the same order_id: quarantine for human review
                        # rather than silently discarding a changed status/value!
                        diffs = []
                        if existing["erp_status"] != parsed["erp_status"]:
                            diffs.append(f"status {existing['erp_status']} -> {parsed['erp_status']}")
                        if existing["carrier"] != parsed["carrier"]:
                            diffs.append(f"carrier {existing['carrier']} -> {parsed['carrier']}")
                        if int(existing["order_value_cents"]) != int(parsed["order_value_cents"]):
                            diffs.append(f"order_value_cents {existing['order_value_cents']} -> {parsed['order_value_cents']}")
                        if int(existing["contracted_amount_cents"]) != int(parsed["contracted_amount_cents"]):
                            diffs.append(
                                f"contracted_amount_cents {existing['contracted_amount_cents']} -> {parsed['contracted_amount_cents']}"
                            )
                        diff_text = ", ".join(diffs) or "field payload changed"
                        is_new = _quarantine_row(
                            conn,
                            source_type="ERP_ORDER",
                            batch_id=batch_id,
                            record_key=parsed["order_id"],
                            reason_code="CONFLICTING_DUPLICATE_ORDER",
                            reason_detail=(
                                f"Order {parsed['order_id']} already exists with different values ({diff_text}). "
                                "Held in quarantine instead of silently dropping or overwriting."
                            ),
                            raw_payload=raw_json,
                            now_iso=now_iso,
                        )
                        if is_new:
                            result.rows_quarantined += 1
                        else:
                            result.rows_duplicate += 1
                    continue

                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO erp_orders (
                        order_id, customer_name, customer_email, customer_tier, carrier,
                        order_date_utc, promised_delivery_utc, order_value_cents,
                        contracted_amount_cents, erp_status, origin_city, dest_city,
                        raw_payload, record_hash, batch_id, ingested_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["order_id"],
                        parsed["customer_name"],
                        parsed["customer_email"],
                        parsed["customer_tier"],
                        parsed["carrier"],
                        parsed["order_date_utc"],
                        parsed["promised_delivery_utc"],
                        parsed["order_value_cents"],
                        parsed["contracted_amount_cents"],
                        parsed["erp_status"],
                        parsed["origin_city"],
                        parsed["dest_city"],
                        raw_json,
                        new_hash,
                        batch_id,
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    result.rows_inserted += 1
                else:
                    result.rows_duplicate += 1
            except ParseError as exc:
                record_key = ""
                if isinstance(raw_row, dict):
                    norm_keys, remapped = normalize_erp_row_keys(raw_row)
                    result.column_mappings.update(remapped)
                    record_key = str(norm_keys.get("order_id") or "").strip()
                is_new = _quarantine_row(
                    conn,
                    source_type="ERP_ORDER",
                    batch_id=batch_id,
                    record_key=record_key,
                    reason_code=exc.reason_code,
                    reason_detail=exc.detail,
                    raw_payload=raw_json,
                    now_iso=now_iso,
                )
                if is_new:
                    result.rows_quarantined += 1
                else:
                    result.rows_duplicate += 1

        _record_batch(conn, result, now_iso)
        conn.commit()
    return result


def ingest_tracking_rows(
    rows: list[Any],
    *,
    db_path: Path | str | None = None,
    file_name: str = "tracking_events.json",
) -> IngestResult:
    """Ingest carrier tracking webhook events idempotently."""
    target = init_db(db_path or DEFAULT_DB_PATH)
    now_iso = _now_utc_iso()
    batch_id = f"TRK-{uuid.uuid4().hex[:8].upper()}"
    result = IngestResult(batch_id=batch_id, source_type="TRACKING_EVENT", file_name=file_name)

    with get_connection(target) as conn:
        for raw_row in rows:
            result.rows_seen += 1
            raw_json = json.dumps(raw_row, sort_keys=True, default=str) if isinstance(raw_row, dict) else str(raw_row)
            try:
                parsed = _validate_tracking_row(raw_row)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO tracking_events (
                        event_id, order_id, carrier, status, event_ts_utc,
                        received_ts_utc, location, notes, raw_payload,
                        record_hash, batch_id, ingested_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["event_id"],
                        parsed["order_id"],
                        parsed["carrier"],
                        parsed["status"],
                        parsed["event_ts_utc"],
                        parsed["received_ts_utc"],
                        parsed["location"],
                        parsed["notes"],
                        raw_json,
                        stable_hash(parsed),
                        batch_id,
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    result.rows_inserted += 1
                else:
                    result.rows_duplicate += 1
            except ParseError as exc:
                record_key = str(raw_row.get("event_id") or raw_row.get("order_id") or "").strip() if isinstance(raw_row, dict) else ""
                is_new = _quarantine_row(
                    conn,
                    source_type="TRACKING_EVENT",
                    batch_id=batch_id,
                    record_key=record_key,
                    reason_code=exc.reason_code,
                    reason_detail=exc.detail,
                    raw_payload=raw_json,
                    now_iso=now_iso,
                )
                if is_new:
                    result.rows_quarantined += 1
                else:
                    result.rows_duplicate += 1

        _record_batch(conn, result, now_iso)
        conn.commit()
    return result


def ingest_invoice_rows(
    rows: list[Any],
    *,
    db_path: Path | str | None = None,
    file_name: str = "billing_invoices.json",
) -> IngestResult:
    """Ingest billing and invoice ledger rows idempotently."""
    target = init_db(db_path or DEFAULT_DB_PATH)
    now_iso = _now_utc_iso()
    batch_id = f"INV-{uuid.uuid4().hex[:8].upper()}"
    result = IngestResult(batch_id=batch_id, source_type="BILLING_INVOICE", file_name=file_name)

    with get_connection(target) as conn:
        for raw_row in rows:
            result.rows_seen += 1
            raw_json = json.dumps(raw_row, sort_keys=True, default=str) if isinstance(raw_row, dict) else str(raw_row)
            try:
                parsed = _validate_invoice_row(raw_row)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO billing_invoices (
                        invoice_id, order_id, carrier, charge_type, invoice_date_utc,
                        original_currency, original_amount_raw, fx_rate_used,
                        invoiced_usd_cents, notes, raw_payload, record_hash,
                        batch_id, ingested_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["invoice_id"],
                        parsed["order_id"],
                        parsed["carrier"],
                        parsed["charge_type"],
                        parsed["invoice_date_utc"],
                        parsed["original_currency"],
                        parsed["original_amount_raw"],
                        parsed["fx_rate_used"],
                        parsed["invoiced_usd_cents"],
                        parsed["notes"],
                        raw_json,
                        stable_hash(parsed),
                        batch_id,
                        now_iso,
                    ),
                )
                if cur.rowcount == 1:
                    result.rows_inserted += 1
                else:
                    result.rows_duplicate += 1
            except ParseError as exc:
                record_key = str(raw_row.get("invoice_id") or raw_row.get("order_id") or "").strip() if isinstance(raw_row, dict) else ""
                is_new = _quarantine_row(
                    conn,
                    source_type="BILLING_INVOICE",
                    batch_id=batch_id,
                    record_key=record_key,
                    reason_code=exc.reason_code,
                    reason_detail=exc.detail,
                    raw_payload=raw_json,
                    now_iso=now_iso,
                )
                if is_new:
                    result.rows_quarantined += 1
                else:
                    result.rows_duplicate += 1

        _record_batch(conn, result, now_iso)
        conn.commit()
    return result


def ingest_all_seed_files(
    *,
    db_path: Path | str | None = None,
    erp_file: Path | None = None,
    tracking_file: Path | None = None,
    invoice_file: Path | None = None,
) -> list[IngestResult]:
    """Load all three seed sources into SQLite in sequence."""
    erp_path = erp_file or ERP_SEED_FILE
    tracking_path = tracking_file or TRACKING_SEED_FILE
    invoice_path = invoice_file or INVOICE_SEED_FILE

    erp_res = ingest_erp_rows(_read_tabular_file(erp_path), db_path=db_path, file_name=erp_path.name)
    trk_res = ingest_tracking_rows(_read_tabular_file(tracking_path), db_path=db_path, file_name=tracking_path.name)
    inv_res = ingest_invoice_rows(_read_tabular_file(invoice_path), db_path=db_path, file_name=invoice_path.name)
    return [erp_res, trk_res, inv_res]


def replay_quarantined_record(
    quarantine_id: int,
    corrected_payload: dict[str, Any],
    *,
    db_path: Path | str | None = None,
) -> tuple[bool, str, str]:
    """Validate and replay an edited quarantined record back into the pipeline.

    Returns (success, code, message).
    """
    target = init_db(db_path or DEFAULT_DB_PATH)
    now_iso = _now_utc_iso()
    batch_id = f"REPLAY-{quarantine_id}"
    raw_json = json.dumps(corrected_payload, sort_keys=True, default=str)

    with get_connection(target) as conn:
        qrow = conn.execute(
            "SELECT source_type, status FROM quarantine WHERE quarantine_id = ?",
            (quarantine_id,),
        ).fetchone()
        if qrow is None:
            return False, "NOT_FOUND", f"Quarantine record #{quarantine_id} does not exist."
        source_type = qrow["source_type"]

        try:
            if source_type == "ERP_ORDER":
                parsed, _ = _validate_erp_row(corrected_payload)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO erp_orders (
                        order_id, customer_name, customer_email, customer_tier, carrier,
                        order_date_utc, promised_delivery_utc, order_value_cents,
                        contracted_amount_cents, erp_status, origin_city, dest_city,
                        raw_payload, record_hash, batch_id, ingested_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["order_id"],
                        parsed["customer_name"],
                        parsed["customer_email"],
                        parsed["customer_tier"],
                        parsed["carrier"],
                        parsed["order_date_utc"],
                        parsed["promised_delivery_utc"],
                        parsed["order_value_cents"],
                        parsed["contracted_amount_cents"],
                        parsed["erp_status"],
                        parsed["origin_city"],
                        parsed["dest_city"],
                        raw_json,
                        stable_hash(parsed),
                        batch_id,
                        now_iso,
                    ),
                )
                key = parsed["order_id"]
            elif source_type == "TRACKING_EVENT":
                parsed = _validate_tracking_row(corrected_payload)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO tracking_events (
                        event_id, order_id, carrier, status, event_ts_utc,
                        received_ts_utc, location, notes, raw_payload,
                        record_hash, batch_id, ingested_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["event_id"],
                        parsed["order_id"],
                        parsed["carrier"],
                        parsed["status"],
                        parsed["event_ts_utc"],
                        parsed["received_ts_utc"],
                        parsed["location"],
                        parsed["notes"],
                        raw_json,
                        stable_hash(parsed),
                        batch_id,
                        now_iso,
                    ),
                )
                key = parsed["event_id"]
            elif source_type == "BILLING_INVOICE":
                parsed = _validate_invoice_row(corrected_payload)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO billing_invoices (
                        invoice_id, order_id, carrier, charge_type, invoice_date_utc,
                        original_currency, original_amount_raw, fx_rate_used,
                        invoiced_usd_cents, notes, raw_payload, record_hash,
                        batch_id, ingested_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        parsed["invoice_id"],
                        parsed["order_id"],
                        parsed["carrier"],
                        parsed["charge_type"],
                        parsed["invoice_date_utc"],
                        parsed["original_currency"],
                        parsed["original_amount_raw"],
                        parsed["fx_rate_used"],
                        parsed["invoiced_usd_cents"],
                        parsed["notes"],
                        raw_json,
                        stable_hash(parsed),
                        batch_id,
                        now_iso,
                    ),
                )
                key = parsed["invoice_id"]
            else:
                return False, "UNKNOWN_SOURCE", f"Unsupported source type: {source_type}"
        except ParseError as exc:
            return False, exc.reason_code, exc.detail

        conn.execute(
            """
            UPDATE quarantine
            SET status = 'REPLAYED',
                record_key = ?,
                reason_detail = reason_detail || ' [Corrected & replayed]',
                resolved_at = ?
            WHERE quarantine_id = ?
            """,
            (key, now_iso, quarantine_id),
        )
        conn.commit()
    return True, "REPLAYED", f"Record {key} validated and replayed into {source_type}."
