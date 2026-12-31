"""Full end-to-end integration tests for the SwiftShip reconciliation pipeline."""

from __future__ import annotations

import json
from pathlib import Path

from src.diagnosis import verify_text_grounding
from src.pipeline import run_full_pipeline


def test_end_to_end_pipeline_and_reports(tmp_path: Path) -> None:
    db_file = tmp_path / "e2e.db"
    seed_dir = tmp_path / "seed"
    reports_dir = tmp_path / "reports"

    out1 = run_full_pipeline(
        db_path=db_file,
        seed_dir=seed_dir,
        reports_dir=reports_dir,
        regenerate_seed=True,
        reset_db=True,
    )
    s1 = out1["summary"]

    # Re-run WITHOUT reset_db to prove end-to-end pipeline idempotency
    out2 = run_full_pipeline(
        db_path=db_file,
        seed_dir=seed_dir,
        reports_dir=reports_dir,
        regenerate_seed=False,
        reset_db=False,
    )
    s2 = out2["summary"]

    assert s2["total_orders"] == s1["total_orders"] == 60
    assert s2["total_tracking_events"] == s1["total_tracking_events"] == 220
    assert s2["total_invoices"] == s1["total_invoices"] == 64
    assert s2["total_quarantined_open"] == s1["total_quarantined_open"] == 10
    assert s2["total_exceptions"] == s1["total_exceptions"]
    assert s2["total_at_risk_cents"] == s1["total_at_risk_cents"]

    # Verify exported artifacts exist and every single cited ID & dollar passes grounding
    summary_json = json.loads((reports_dir / "reconciliation_summary.json").read_text(encoding="utf-8"))
    assert summary_json["total_at_risk_usd"] == s1["total_at_risk_usd"]

    diag_md = (reports_dir / "top_3_diagnoses.md").read_text(encoding="utf-8")
    carrier_email = (reports_dir / "email_carrier_dispute.txt").read_text(encoding="utf-8")
    customer_email = (reports_dir / "email_customer_update.txt").read_text(encoding="utf-8")

    assert verify_text_grounding(diag_md, db_path=db_file).passed is True
    assert verify_text_grounding(carrier_email, db_path=db_file).passed is True
    assert verify_text_grounding(customer_email, db_path=db_file).passed is True
