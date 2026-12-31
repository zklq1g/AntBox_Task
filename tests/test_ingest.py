"""Unit and integration tests for idempotent ingestion and quarantine."""

from __future__ import annotations

import json
from pathlib import Path

from src.db import get_connection
from src.ingest import (
    ingest_all_seed_files,
    ingest_erp_rows,
    ingest_invoice_rows,
    ingest_tracking_rows,
)


def _table_counts(db_path: Path) -> dict[str, int]:
    with get_connection(db_path) as conn:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("erp_orders", "tracking_events", "billing_invoices", "quarantine")
        }


def test_seed_ingest_counts_and_quarantine_reasons(temp_db: Path, temp_seed_dir: Path) -> None:
    results = ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    erp_res, trk_res, inv_res = results

    # Seed volume meets assignment minimums (50+ orders, 150+ tracking, 50+ invoices)
    assert erp_res.rows_inserted == 60
    assert erp_res.rows_duplicate == 3
    assert erp_res.rows_quarantined == 4

    assert trk_res.rows_inserted > 150
    assert trk_res.rows_duplicate == 12
    assert trk_res.rows_quarantined == 3

    assert inv_res.rows_inserted > 50
    assert inv_res.rows_duplicate == 5
    assert inv_res.rows_quarantined == 3

    counts = _table_counts(temp_db)
    assert counts["quarantine"] == 10

    with get_connection(temp_db) as conn:
        reason_codes = {r["reason_code"] for r in conn.execute("SELECT reason_code FROM quarantine").fetchall()}
    assert {
        "MISSING_CARRIER",
        "INVALID_DATE",
        "NEGATIVE_AMOUNT",
        "MISSING_ORDER_ID",
        "INVALID_EVENT_STATUS",
        "MISSING_EVENT_ID",
        "INVALID_CURRENCY",
        "INVALID_AMOUNT",
    }.issubset(reason_codes)


def test_running_same_batch_twice_is_completely_idempotent(temp_db: Path, temp_seed_dir: Path) -> None:
    ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    first_counts = _table_counts(temp_db)

    second_results = ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    second_counts = _table_counts(temp_db)

    assert second_counts == first_counts
    assert all(r.rows_inserted == 0 for r in second_results)
    assert all(r.rows_quarantined == 0 for r in second_results)


def test_renamed_erp_columns_normalize_or_quarantine_safely(temp_db: Path) -> None:
    rows = [
        {
            "OrderID": "ORD-7001",
            "client_name": "Acme B2B",
            "account_tier": "Enterprise",
            "shipper_code": "APEX",
            "created_at": "2026-12-20",
            "sla_due_date": "2026-12-24",
            "order_total": "$3,000.00",
            "contract_freight": "250.00",
            "order_status": "IN_TRANSIT",
        },
        {
            "completely_unknown_col": "oops",
            "OrderID": "ORD-7002",
        },
    ]
    res = ingest_erp_rows(rows, db_path=temp_db, file_name="renamed.csv")
    assert res.rows_inserted == 1
    assert res.rows_quarantined == 1
    assert res.column_mappings["shipper_code"] == "carrier"
    assert res.column_mappings["sla_due_date"] == "promised_delivery_date"

    with get_connection(temp_db) as conn:
        q = conn.execute("SELECT reason_code, record_key FROM quarantine").fetchone()
    assert q["reason_code"] == "MISSING_REQUIRED_COLUMN"
    assert q["record_key"] == "ORD-7002"


def test_foreign_currency_invoice_stores_exact_fx_conversion(temp_db: Path) -> None:
    res = ingest_invoice_rows(
        [
            {
                "invoice_id": "INV-FX-1",
                "order_id": "ORD-1001",
                "carrier": "METRO",
                "charge_type": "FREIGHT",
                "invoice_date": "28/12/2026",
                "currency": "",
                "amount": "€500,00",
            }
        ],
        db_path=temp_db,
        file_name="fx.json",
    )
    assert res.rows_inserted == 1
    with get_connection(temp_db) as conn:
        row = conn.execute("SELECT * FROM billing_invoices WHERE invoice_id = 'INV-FX-1'").fetchone()
    assert row["original_currency"] == "EUR"
    assert row["original_amount_raw"] == "500.00"
    assert row["fx_rate_used"] == "1.08"
    assert row["invoiced_usd_cents"] == 54000


def test_non_dict_payload_quarantined_without_crash(temp_db: Path) -> None:
    res = ingest_tracking_rows(["corrupt-string", 12345], db_path=temp_db, file_name="bad.json")
    assert res.rows_inserted == 0
    assert res.rows_quarantined == 2
    with get_connection(temp_db) as conn:
        raws = [json.loads(json.dumps(r["reason_code"])) for r in conn.execute("SELECT reason_code FROM quarantine").fetchall()]
    assert raws == ["CORRUPT_SCHEMA", "CORRUPT_SCHEMA"]


def test_conflicting_duplicate_order_quarantined_and_ambiguous_date_warned(temp_db: Path) -> None:
    base_row = {
        "order_id": "ORD-UPD-1",
        "customer_name": "Delta Co",
        "customer_tier": "Enterprise",
        "carrier": "APEX",
        "order_date": "04/07/2026",  # Ambiguous numeric date
        "promised_delivery_date": "2026-12-28",
        "order_value": "5000.00",
        "contracted_amount": "300.00",
        "erp_status": "IN_TRANSIT",
    }
    res1 = ingest_erp_rows([base_row], db_path=temp_db, file_name="batch1.csv")
    assert res1.rows_inserted == 1
    assert any("Ambiguous date" in w for w in res1.warnings)

    changed_row = dict(base_row, erp_status="CANCELLED")
    res2 = ingest_erp_rows([changed_row], db_path=temp_db, file_name="batch2.csv")
    assert res2.rows_inserted == 0
    assert res2.rows_quarantined == 1

    with get_connection(temp_db) as conn:
        q = conn.execute("SELECT reason_code, reason_detail FROM quarantine WHERE record_key = 'ORD-UPD-1'").fetchone()
    assert q["reason_code"] == "CONFLICTING_DUPLICATE_ORDER"
    assert "IN_TRANSIT -> CANCELLED" in q["reason_detail"]
