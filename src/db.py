"""SQLite database schema and connection helpers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from src.config import DEFAULT_DB_PATH

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS ingest_batches (
    batch_id TEXT PRIMARY KEY,
    source_type TEXT NOT NULL,
    file_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    rows_seen INTEGER NOT NULL DEFAULT 0,
    rows_inserted INTEGER NOT NULL DEFAULT 0,
    rows_duplicate INTEGER NOT NULL DEFAULT 0,
    rows_quarantined INTEGER NOT NULL DEFAULT 0,
    column_mappings TEXT NOT NULL DEFAULT '{}',
    warnings TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS erp_orders (
    order_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    customer_email TEXT NOT NULL DEFAULT '',
    customer_tier TEXT NOT NULL CHECK (customer_tier IN ('Enterprise', 'Standard')),
    carrier TEXT NOT NULL,
    order_date_utc TEXT NOT NULL,
    promised_delivery_utc TEXT NOT NULL,
    order_value_cents INTEGER NOT NULL CHECK (order_value_cents >= 0),
    contracted_amount_cents INTEGER NOT NULL CHECK (contracted_amount_cents >= 0),
    erp_status TEXT NOT NULL CHECK (erp_status IN ('OPEN', 'IN_TRANSIT', 'DELIVERED', 'CANCELLED')),
    origin_city TEXT NOT NULL DEFAULT '',
    dest_city TEXT NOT NULL DEFAULT '',
    raw_payload TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracking_events (
    event_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PickedUp', 'InTransit', 'Delayed', 'OutForDelivery', 'Delivered')),
    event_ts_utc TEXT NOT NULL,
    received_ts_utc TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    raw_payload TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tracking_order_ts
    ON tracking_events(order_id, event_ts_utc);

CREATE TABLE IF NOT EXISTS billing_invoices (
    invoice_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    carrier TEXT NOT NULL,
    charge_type TEXT NOT NULL CHECK (charge_type IN ('FREIGHT', 'REFUND_CLAIM', 'SURCHARGE')),
    invoice_date_utc TEXT NOT NULL,
    original_currency TEXT NOT NULL,
    original_amount_raw TEXT NOT NULL,
    fx_rate_used TEXT NOT NULL,
    invoiced_usd_cents INTEGER NOT NULL CHECK (invoiced_usd_cents >= 0),
    notes TEXT NOT NULL DEFAULT '',
    raw_payload TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_invoices_order
    ON billing_invoices(order_id, charge_type);

CREATE TABLE IF NOT EXISTS quarantine (
    quarantine_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    raw_hash TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    record_key TEXT NOT NULL DEFAULT '',
    reason_code TEXT NOT NULL,
    reason_detail TEXT NOT NULL,
    raw_payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'REPLAYED', 'RESOLVED')),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(source_type, raw_hash)
);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    run_id TEXT PRIMARY KEY,
    as_of_utc TEXT NOT NULL,
    created_at TEXT NOT NULL,
    total_orders INTEGER NOT NULL,
    total_tracking_events INTEGER NOT NULL,
    total_invoices INTEGER NOT NULL,
    total_quarantined_open INTEGER NOT NULL,
    total_exceptions INTEGER NOT NULL,
    total_at_risk_cents INTEGER NOT NULL,
    sla_breach_count INTEGER NOT NULL,
    sla_breach_rate_pct REAL NOT NULL,
    overcharge_count INTEGER NOT NULL,
    overcharge_total_cents INTEGER NOT NULL,
    stalled_count INTEGER NOT NULL,
    orphan_conflict_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    exception_type TEXT NOT NULL CHECK (exception_type IN ('SLA_BREACH', 'BILLING_OVERCHARGE', 'STALLED_SHIPMENT', 'ORPHAN_OR_CONFLICT')),
    sub_type TEXT NOT NULL,
    carrier TEXT NOT NULL,
    customer_tier TEXT NOT NULL,
    customer_name TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL CHECK (severity IN ('HIGH', 'MEDIUM', 'LOW')),
    dollar_impact_cents INTEGER NOT NULL CHECK (dollar_impact_cents >= 0),
    contracted_amount_cents INTEGER,
    invoiced_amount_cents INTEGER,
    promised_delivery_utc TEXT,
    actual_or_latest_ts_utc TEXT,
    delay_or_stall_hours REAL,
    related_record_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    root_cause_note TEXT NOT NULL,
    recommended_fix TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_exceptions_type_carrier
    ON exceptions(exception_type, carrier);

CREATE TABLE IF NOT EXISTS exception_status (
    exception_id TEXT PRIMARY KEY,
    current_status TEXT NOT NULL CHECK (current_status IN ('OPEN', 'DISPUTE_APPROVED', 'RESOLVED', 'ESCALATED')),
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    last_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS audit_log (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    exception_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('APPROVE_DISPUTE', 'MARK_RESOLVED', 'ESCALATE', 'REOPEN')),
    actor TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    previous_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    """Open a SQLite connection configured with dict-like Row factory."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Path | str | None = None) -> Path:
    """Initialize all database tables idempotently and return the DB path."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    with get_connection(target) as conn:
        conn.executescript(SCHEMA_SQL)
        # Lightweight forward-compatible migration for existing SQLite files.
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(ingest_batches)").fetchall()
        }
        if "warnings" not in cols:
            conn.execute("ALTER TABLE ingest_batches ADD COLUMN warnings TEXT NOT NULL DEFAULT '[]'")
        conn.commit()
    return target
