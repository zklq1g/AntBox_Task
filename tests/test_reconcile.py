"""Unit and integration tests for deterministic reconciliation rules and math."""

from __future__ import annotations

from pathlib import Path

from src.db import get_connection
from src.ingest import (
    ingest_all_seed_files,
    ingest_erp_rows,
    ingest_invoice_rows,
    ingest_tracking_rows,
)
from src.reconcile import run_reconciliation

AS_OF = "2026-12-31T12:00:00Z"


def test_full_seed_reconciliation_invariants(temp_db: Path, temp_seed_dir: Path) -> None:
    ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    summary = run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)

    # All 4 exception types must be present
    found_types = {row["exception_type"] for row in summary["by_exception_type"]}
    assert found_types == {
        "SLA_BREACH",
        "BILLING_OVERCHARGE",
        "STALLED_SHIPMENT",
        "ORPHAN_OR_CONFLICT",
    }

    # ZERO double-counting invariant: sums match total to the exact penny!
    sum_by_type = sum(row["dollar_impact_cents"] for row in summary["by_exception_type"])
    sum_by_carrier = sum(row["dollar_impact_cents"] for row in summary["by_carrier"])
    sum_by_tier = sum(row["dollar_impact_cents"] for row in summary["by_tier"])
    assert sum_by_type == summary["total_at_risk_cents"]
    assert sum_by_carrier == summary["total_at_risk_cents"]
    assert sum_by_tier == summary["total_at_risk_cents"]

    # Realistic SwiftShip magnitude around ~$18k/month
    assert 1400000 <= summary["total_at_risk_cents"] <= 2600000
    assert len(summary["top_3_fixes"]) == 3
    assert [f["fix_id"] for f in summary["top_3_fixes"]] == [
        "SLA_RECOVERY_PROGRAM",
        "RATE_CARD_VALIDATION",
        "STATUS_CONFLICT_AUDIT",
    ]
    assert summary["top_3_fixes"][0]["dollar_impact_cents"] == 920000
    assert summary["top_3_fixes"][1]["dollar_impact_cents"] == 399250
    assert summary["top_3_fixes"][2]["dollar_impact_cents"] == 283000
    assert len(summary["top_3_fixes"][0]["carrier_breakdown"]) == 4

    # Confirm healthy rounding-noise orders (ORD-1001..ORD-1022) produced zero false exceptions
    with get_connection(temp_db) as conn:
        healthy_exc = conn.execute(
            "SELECT COUNT(*) FROM exceptions WHERE order_id BETWEEN 'ORD-1001' AND 'ORD-1022'"
        ).fetchone()[0]
    assert healthy_exc == 0


def test_out_of_order_webhooks_reconstructed_chronologically(temp_db: Path) -> None:
    ingest_erp_rows(
        [
            {
                "order_id": "ORD-T1",
                "customer_name": "Chrono Corp",
                "customer_tier": "Enterprise",
                "carrier": "APEX",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-25T23:59:59Z",
                "order_value": "5000.00",
                "contracted_amount": "300.00",
                "erp_status": "DELIVERED",
            }
        ],
        db_path=temp_db,
    )
    # Delivered arrives FIRST in webhook stream, PickedUp arrives LAST,
    # yet Delivered timestamp is BEFORE promised window -> NO SLA breach!
    ingest_tracking_rows(
        [
            {
                "event_id": "E-2",
                "order_id": "ORD-T1",
                "carrier": "APEX",
                "status": "Delivered",
                "event_ts": "2026-12-24T12:00:00Z",
                "received_ts": "2026-12-24T12:05:00Z",
            },
            {
                "event_id": "E-1",
                "order_id": "ORD-T1",
                "carrier": "APEX",
                "status": "PickedUp",
                "event_ts": "2026-12-21T08:00:00Z",
                "received_ts": "2026-12-26T09:00:00Z",
            },
        ],
        db_path=temp_db,
    )
    summary = run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)
    assert summary["total_exceptions"] == 0
    assert summary["total_at_risk_cents"] == 0


def test_sla_breach_enterprise_vs_standard_exact_math(temp_db: Path) -> None:
    ingest_erp_rows(
        [
            {
                "order_id": "ORD-ENT",
                "customer_name": "Ent Co",
                "customer_tier": "Enterprise",
                "carrier": "APEX",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-24T12:00:00Z",
                "order_value": "10000.00",
                "contracted_amount": "400.00",
                "erp_status": "DELIVERED",
            },
            {
                "order_id": "ORD-STD",
                "customer_name": "Std Co",
                "customer_tier": "Standard",
                "carrier": "METRO",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-24T12:00:00Z",
                "order_value": "1000.00",
                "contracted_amount": "150.00",
                "erp_status": "DELIVERED",
            },
        ],
        db_path=temp_db,
    )
    ingest_tracking_rows(
        [
            {
                "event_id": "EV-ENT",
                "order_id": "ORD-ENT",
                "carrier": "APEX",
                "status": "Delivered",
                "event_ts": "2026-12-25T12:00:00Z",
            },
            {
                "event_id": "EV-STD",
                "order_id": "ORD-STD",
                "carrier": "METRO",
                "status": "Delivered",
                "event_ts": "2026-12-26T00:00:00Z",
            },
        ],
        db_path=temp_db,
    )
    run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)
    with get_connection(temp_db) as conn:
        rows = {
            r["order_id"]: dict(r)
            for r in conn.execute("SELECT * FROM exceptions").fetchall()
        }
    # Enterprise 15% of $10,000 = $1,500.00 (150000 cents)
    assert rows["ORD-ENT"]["dollar_impact_cents"] == 150000
    assert rows["ORD-ENT"]["delay_or_stall_hours"] == 24.0
    # Standard 8% of $1,000 = $80.00 (8000 cents)
    assert rows["ORD-STD"]["dollar_impact_cents"] == 8000
    assert rows["ORD-STD"]["delay_or_stall_hours"] == 36.0


def test_overcharge_tolerance_cancelled_bill_and_duplicate_invoice(temp_db: Path) -> None:
    ingest_erp_rows(
        [
            {
                "order_id": "ORD-TOL",
                "customer_name": "Tol Co",
                "customer_tier": "Standard",
                "carrier": "APEX",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-28T23:59:59Z",
                "order_value": "2000.00",
                "contracted_amount": "500.00",
                "erp_status": "DELIVERED",
            },
            {
                "order_id": "ORD-CANC",
                "customer_name": "Canc Co",
                "customer_tier": "Enterprise",
                "carrier": "METRO",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-28T23:59:59Z",
                "order_value": "3000.00",
                "contracted_amount": "300.00",
                "erp_status": "CANCELLED",
            },
            {
                "order_id": "ORD-DUP",
                "customer_name": "Dup Co",
                "customer_tier": "Standard",
                "carrier": "NORTH",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-28T23:59:59Z",
                "order_value": "2500.00",
                "contracted_amount": "200.00",
                "erp_status": "DELIVERED",
            },
        ],
        db_path=temp_db,
    )
    ingest_tracking_rows(
        [
            {"event_id": "EV-TOL", "order_id": "ORD-TOL", "carrier": "APEX", "status": "Delivered", "event_ts": "2026-12-24T15:00:00Z"},
            {"event_id": "EV-DUP", "order_id": "ORD-DUP", "carrier": "NORTH", "status": "Delivered", "event_ts": "2026-12-24T15:00:00Z"},
        ],
        db_path=temp_db,
    )
    ingest_invoice_rows(
        [
            # Within 2% tolerance of $500 ($10 tolerance) -> NOT flagged!
            {"invoice_id": "I-TOL", "order_id": "ORD-TOL", "carrier": "APEX", "invoice_date": "2026-12-25", "amount": "509.50"},
            # Cancelled order billed $325.00 -> FULL $325.00 flagged!
            {"invoice_id": "I-CANC", "order_id": "ORD-CANC", "carrier": "METRO", "invoice_date": "2026-12-22", "amount": "325.00"},
            # Duplicate distinct invoices on same order -> 2nd invoice flagged!
            {"invoice_id": "I-DUP-1", "order_id": "ORD-DUP", "carrier": "NORTH", "invoice_date": "2026-12-24", "amount": "200.00"},
            {"invoice_id": "I-DUP-2", "order_id": "ORD-DUP", "carrier": "NORTH", "invoice_date": "2026-12-25", "amount": "200.00"},
        ],
        db_path=temp_db,
    )
    summary = run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)
    with get_connection(temp_db) as conn:
        sub_types = {
            r["order_id"]: (r["sub_type"], r["dollar_impact_cents"])
            for r in conn.execute("SELECT order_id, sub_type, dollar_impact_cents FROM exceptions").fetchall()
        }
    assert "ORD-TOL" not in sub_types
    assert sub_types["ORD-CANC"] == ("CANCELLED_ORDER_BILLED", 32500)
    assert sub_types["ORD-DUP"] == ("DUPLICATE_INVOICE", 20000)
    assert summary["overcharge_total_cents"] == 52500


def test_stalled_shipment_and_orphan_detection(temp_db: Path) -> None:
    ingest_erp_rows(
        [
            {
                "order_id": "ORD-STALL",
                "customer_name": "Wait Co",
                "customer_tier": "Enterprise",
                "carrier": "VORTEX",
                "order_date": "2026-12-26",
                "promised_delivery_date": "2027-01-03T23:59:59Z",
                "order_value": "4000.00",
                "contracted_amount": "250.00",
                "erp_status": "IN_TRANSIT",
            }
        ],
        db_path=temp_db,
    )
    ingest_tracking_rows(
        [
            {
                "event_id": "EV-S1",
                "order_id": "ORD-STALL",
                "carrier": "VORTEX",
                "status": "InTransit",
                "event_ts": "2026-12-28T12:00:00Z",  # 72h silent before AS_OF
            },
            {
                "event_id": "EV-ORPH",
                "order_id": "ORD-GHOST",
                "carrier": "APEX",
                "status": "PickedUp",
                "event_ts": "2026-12-30T12:00:00Z",
            },
        ],
        db_path=temp_db,
    )
    ingest_invoice_rows(
        [
            {
                "invoice_id": "INV-GHOST",
                "order_id": "ORD-GHOST",
                "carrier": "APEX",
                "invoice_date": "2026-12-30",
                "amount": "410.00",
            }
        ],
        db_path=temp_db,
    )
    summary = run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)
    with get_connection(temp_db) as conn:
        rows = {
            r["exception_id"]: (r["sub_type"], r["dollar_impact_cents"])
            for r in conn.execute("SELECT exception_id, sub_type, dollar_impact_cents FROM exceptions").fetchall()
        }
    # Enterprise stall reserve = 10% of $4,000 = $400.00
    assert rows["EXC-STALL-ORD-STALL"] == ("STALLED_IN_WINDOW", 40000)
    # Orphan invoice captures $410.00; orphan tracking for same order adds $0 (no double count!)
    assert rows["EXC-ORPH-ORD-GHOST-INV-GHOST"] == ("ORPHAN_INVOICE", 41000)
    assert rows["EXC-ORPH-TRK-ORD-GHOST"] == ("ORPHAN_TRACKING", 0)
    assert summary["total_at_risk_cents"] == 81000


def test_legitimate_split_invoices_not_flagged_as_duplicate(temp_db: Path) -> None:
    ingest_erp_rows(
        [
            {
                "order_id": "ORD-SPLIT",
                "customer_name": "Split Co",
                "customer_tier": "Standard",
                "carrier": "NORTH",
                "order_date": "2026-12-20",
                "promised_delivery_date": "2026-12-28T23:59:59Z",
                "order_value": "2000.00",
                "contracted_amount": "200.00",
                "erp_status": "DELIVERED",
            }
        ],
        db_path=temp_db,
    )
    ingest_tracking_rows(
        [
            {
                "event_id": "EV-SPLIT",
                "order_id": "ORD-SPLIT",
                "carrier": "NORTH",
                "status": "Delivered",
                "event_ts": "2026-12-24T12:00:00Z",
            }
        ],
        db_path=temp_db,
    )
    ingest_invoice_rows(
        [
            {"invoice_id": "I-SP-1", "order_id": "ORD-SPLIT", "carrier": "NORTH", "invoice_date": "2026-12-24", "amount": "120.00"},
            {"invoice_id": "I-SP-2", "order_id": "ORD-SPLIT", "carrier": "NORTH", "invoice_date": "2026-12-25", "amount": "80.00"},
        ],
        db_path=temp_db,
    )
    summary = run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)
    assert summary["total_exceptions"] == 0
    assert summary["overcharge_total_cents"] == 0
