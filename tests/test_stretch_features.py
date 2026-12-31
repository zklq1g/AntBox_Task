"""Unit and integration tests for stretch features: replay, dirty feed, audit log."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.audit import get_exception_status_map, list_audit_log, record_exception_action
from src.db import get_connection
from src.ingest import ingest_all_seed_files, replay_quarantined_record
from src.reconcile import run_reconciliation
from src.simulator import simulate_dirty_feed


def test_quarantine_edit_and_replay_validates_and_inserts(temp_db: Path, temp_seed_dir: Path) -> None:
    ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    with get_connection(temp_db) as conn:
        qrow = conn.execute(
            "SELECT * FROM quarantine WHERE record_key = 'ORD-BAD-1'"
        ).fetchone()
    assert qrow is not None
    payload = json.loads(qrow["raw_payload"])

    # Still broken -> rejected cleanly without changing status
    ok_bad, code_bad, _ = replay_quarantined_record(int(qrow["quarantine_id"]), payload, db_path=temp_db)
    assert ok_bad is False
    assert code_bad == "MISSING_CARRIER"

    # Fix carrier code -> validates, inserts into erp_orders, marks REPLAYED!
    payload["carrier"] = "NORTH"
    ok_good, code_good, _ = replay_quarantined_record(int(qrow["quarantine_id"]), payload, db_path=temp_db)
    assert ok_good is True
    assert code_good == "REPLAYED"

    with get_connection(temp_db) as conn:
        erp_row = conn.execute("SELECT carrier FROM erp_orders WHERE order_id = 'ORD-BAD-1'").fetchone()
        updated_q = conn.execute("SELECT status FROM quarantine WHERE quarantine_id = ?", (qrow["quarantine_id"],)).fetchone()
    assert erp_row["carrier"] == "NORTH"
    assert updated_q["status"] == "REPLAYED"


def test_simulate_dirty_feed_normalizes_renamed_columns_and_updates_totals(temp_db: Path, temp_seed_dir: Path) -> None:
    ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    before = run_reconciliation(db_path=temp_db)

    sim = simulate_dirty_feed(db_path=temp_db, tag="TEST")
    after = sim["summary"]

    assert sim["erp_result"].rows_inserted == 2
    assert sim["erp_result"].rows_quarantined == 1
    assert sim["column_mappings"]["shipper_code"] == "carrier"
    assert sim["column_mappings"]["sla_due_date"] == "promised_delivery_date"
    assert sim["tracking_result"].rows_inserted == 2
    assert sim["tracking_result"].rows_duplicate == 1
    assert sim["invoice_result"].rows_inserted == 2

    # Exposure increased by:
    # - Enterprise SLA breach $5,200 * 15% = $780.00 (78000 cents)
    # - EUR overcharge €410 * 1.08 = $442.80 - $220.00 = $222.80 (22280 cents)
    # - Orphan invoice = $295.00 (29500 cents)
    # Total delta = $1,297.80 (129780 cents)
    assert after["total_at_risk_cents"] - before["total_at_risk_cents"] == 129780


def test_audit_log_persists_actions_across_reconciliation_reruns(temp_db: Path, temp_seed_dir: Path) -> None:
    ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    summary = run_reconciliation(db_path=temp_db)
    exc_id = summary["top_3_exceptions"][0]["exception_id"]

    rec1 = record_exception_action(exc_id, "APPROVE_DISPUTE", actor="VP Ops", note="Approved for claim", db_path=temp_db)
    assert rec1["previous_status"] == "OPEN"
    assert rec1["new_status"] == "DISPUTE_APPROVED"

    rec2 = record_exception_action(exc_id, "ESCALATE", actor="AP Lead", note="Needs legal", db_path=temp_db)
    assert rec2["previous_status"] == "DISPUTE_APPROVED"
    assert rec2["new_status"] == "ESCALATED"

    # Re-run reconciliation: status must NOT be reset to OPEN!
    run_reconciliation(db_path=temp_db)
    status_map = get_exception_status_map(db_path=temp_db)
    assert status_map[exc_id] == "ESCALATED"

    logs = list_audit_log(db_path=temp_db)
    assert len(logs) == 2
    assert logs[0]["action"] == "ESCALATE"
    assert logs[1]["action"] == "APPROVE_DISPUTE"

    with pytest.raises(ValueError):
        record_exception_action(exc_id, "INVALID_ACTION", db_path=temp_db)
