"""Single entrypoint orchestrating seed generation, ingest, reconciliation, and reports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.config import DEFAULT_AS_OF_UTC, DEFAULT_DB_PATH, REPORTS_DIR, SEED_DIR
from src.db import init_db
from src.diagnosis import export_diagnosis_reports
from src.generate_seed import write_seed_files
from src.ingest import ingest_all_seed_files
from src.reconcile import export_summary_json, run_reconciliation


def run_full_pipeline(
    *,
    db_path: Path | str | None = None,
    seed_dir: Path | None = None,
    reports_dir: Path | None = None,
    regenerate_seed: bool = False,
    reset_db: bool = False,
    as_of_utc: str = DEFAULT_AS_OF_UTC,
) -> dict[str, Any]:
    """Run init -> (optional seed gen) -> ingest -> reconcile -> report exports."""
    target_db = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    target_seed = seed_dir or SEED_DIR
    target_reports = reports_dir or REPORTS_DIR

    if reset_db and target_db.exists():
        target_db.unlink()

    if regenerate_seed or not (target_seed / "erp_orders.csv").exists():
        write_seed_files(out_dir=target_seed)

    init_db(target_db)
    ingest_results = ingest_all_seed_files(
        db_path=target_db,
        erp_file=target_seed / "erp_orders.csv",
        tracking_file=target_seed / "tracking_events.json",
        invoice_file=target_seed / "billing_invoices.json",
    )
    summary = run_reconciliation(db_path=target_db, as_of_utc=as_of_utc)
    summary_path = export_summary_json(summary, target_reports / "reconciliation_summary.json")
    diag_paths = export_diagnosis_reports(target_reports, db_path=target_db)

    return {
        "db_path": str(target_db),
        "ingest_results": ingest_results,
        "summary": summary,
        "summary_path": str(summary_path),
        "diagnosis_paths": {k: str(v) for k, v in diag_paths.items()},
    }


def ensure_db_ready(db_path: Path | str | None = None) -> Path:
    """Guarantee SQLite DB exists and is populated (used by Streamlit app on first boot)."""
    target_db = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    if not target_db.exists():
        run_full_pipeline(db_path=target_db)
        return target_db

    from src.db import get_connection

    init_db(target_db)
    with get_connection(target_db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM reconciliation_runs").fetchone()[0]
    if count == 0:
        run_full_pipeline(db_path=target_db)
    return target_db


if __name__ == "__main__":
    output = run_full_pipeline(reset_db=True)
    s = output["summary"]
    print(f"Pipeline complete -> DB: {output['db_path']}")
    print(f"  Orders: {s['total_orders']} | Tracking: {s['total_tracking_events']} | Invoices: {s['total_invoices']}")
    print(f"  Quarantined (open): {s['total_quarantined_open']} | Exceptions: {s['total_exceptions']}")
    print(f"  Total $ at risk: {s['total_at_risk_usd']} | SLA breach rate: {s['sla_breach_rate_pct']}%")
    print(f"  Reports written: {output['summary_path']}, {list(output['diagnosis_paths'].values())}")
