"""Stretch simulator: push live messy batches (including renamed ERP columns)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from src.config import DEFAULT_AS_OF_UTC, DEFAULT_DB_PATH
from src.ingest import ingest_erp_rows, ingest_invoice_rows, ingest_tracking_rows
from src.parsers import iso_to_datetime
from src.reconcile import run_reconciliation


def simulate_dirty_feed(
    *,
    db_path: Path | str | None = None,
    as_of_utc: str = DEFAULT_AS_OF_UTC,
    tag: str | None = None,
) -> dict[str, Any]:
    """Inject a live dirty batch across ERP (renamed columns!), tracking, and billing.

    Demonstrates:
    - Safe normalization of renamed ERP columns (`OrderID`, `shipper_code`, `sla_due_date`, `order_total`)
    - Quarantine of an unreadable ERP row (`missing required column` / `invalid date`)
    - Duplicate webhook delivery inside the same batch
    - Foreign-currency overcharge (`EUR`) and orphan invoice
    """
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    run_tag = (tag or uuid.uuid4().hex[:4]).upper()
    as_of_dt = iso_to_datetime(as_of_utc)

    oid_late = f"ORD-SIM-{run_tag}A"
    oid_over = f"ORD-SIM-{run_tag}B"
    oid_ghost = f"ORD-SIM-{run_tag}G"

    # Intentionally renamed ERP headers to exercise ERP_COLUMN_ALIASES live.
    erp_batch = [
        {
            "OrderID": oid_late,
            "client_name": "Simulated Enterprise Co",
            "customer_email": "sim-ops@example.com",
            "account_tier": "Enterprise",
            "shipper_code": "METRO",
            "created_at": (as_of_dt - timedelta(days=7)).strftime("%Y-%m-%d"),
            "sla_due_date": (as_of_dt - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "order_total": "$5,200.00",
            "contract_freight": "310.00",
            "order_status": "DELIVERED",
            "origin": "Atlanta, GA",
            "destination": "New York, NY",
        },
        {
            "OrderID": oid_over,
            "client_name": "Simulated Standard LLC",
            "customer_email": "sim-std@example.com",
            "account_tier": "Standard",
            "shipper_code": "APEX",
            "created_at": (as_of_dt - timedelta(days=6)).strftime("%d/%m/%Y"),
            "sla_due_date": (as_of_dt - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "order_total": "2100.00",
            "contract_freight": "220.00",
            "order_status": "DELIVERED",
            "origin": "Denver, CO",
            "destination": "Dallas, TX",
        },
        # Bad ERP row missing carrier & using bad date -> safely quarantined!
        {
            "OrderID": f"ORD-SIM-{run_tag}BAD",
            "client_name": "Corrupt Feed Co",
            "account_tier": "Standard",
            "shipper_code": "",
            "created_at": "2026-12-25",
            "sla_due_date": "UNREADABLE",
            "order_total": "1400.00",
            "contract_freight": "180.00",
            "order_status": "OPEN",
        },
    ]

    dup_evt_id = f"EVT-SIM-{run_tag}-1"
    tracking_batch = [
        {
            "event_id": dup_evt_id,
            "order_id": oid_late,
            "carrier": "METRO",
            "status": "Delivered",
            "event_ts": (as_of_dt - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "received_ts": as_of_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "New York, NY",
            "notes": "Arrived late (live dirty feed)",
        },
        # Exact duplicate webhook delivery
        {
            "event_id": dup_evt_id,
            "order_id": oid_late,
            "carrier": "METRO",
            "status": "Delivered",
            "event_ts": (as_of_dt - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "received_ts": as_of_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "New York, NY",
            "notes": "Duplicate webhook retry",
        },
        {
            "event_id": f"EVT-SIM-{run_tag}-2",
            "order_id": oid_over,
            "carrier": "APEX",
            "status": "Delivered",
            "event_ts": (as_of_dt - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": "Dallas, TX",
            "notes": "Delivered on time",
        },
    ]

    invoice_batch = [
        {
            "invoice_id": f"INV-SIM-{run_tag}-1",
            "order_id": oid_over,
            "carrier": "APEX",
            "charge_type": "FREIGHT",
            "invoice_date": as_of_dt.strftime("%d/%m/%Y"),
            "currency": "",
            "amount": "€410,00",  # $442.80 vs $220.00 contracted -> $222.80 overcharge!
            "notes": "Live feed EUR overcharge",
        },
        {
            "invoice_id": f"INV-SIM-{run_tag}-G",
            "order_id": oid_ghost,
            "carrier": "NORTH",
            "charge_type": "FREIGHT",
            "invoice_date": as_of_dt.strftime("%Y-%m-%d"),
            "currency": "USD",
            "amount": "$295.00",  # Orphan invoice
            "notes": "Live feed orphan invoice",
        },
    ]

    erp_res = ingest_erp_rows(erp_batch, db_path=target, file_name=f"live_erp_renamed_{run_tag}.csv")
    trk_res = ingest_tracking_rows(tracking_batch, db_path=target, file_name=f"live_tracking_{run_tag}.json")
    inv_res = ingest_invoice_rows(invoice_batch, db_path=target, file_name=f"live_invoices_{run_tag}.json")
    summary = run_reconciliation(db_path=target, as_of_utc=as_of_utc)

    return {
        "tag": run_tag,
        "erp_result": erp_res,
        "tracking_result": trk_res,
        "invoice_result": inv_res,
        "column_mappings": erp_res.column_mappings,
        "summary": summary,
    }
