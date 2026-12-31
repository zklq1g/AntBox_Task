"""Audit log workflow for Approve Dispute, Mark Resolved, Escalate, and Reopen."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import AUDIT_ACTIONS, DEFAULT_DB_PATH
from src.db import get_connection, init_db

_ACTION_TO_STATUS: dict[str, str] = {
    "APPROVE_DISPUTE": "DISPUTE_APPROVED",
    "MARK_RESOLVED": "RESOLVED",
    "ESCALATE": "ESCALATED",
    "REOPEN": "OPEN",
}


def record_exception_action(
    exception_id: str,
    action: str,
    *,
    actor: str = "Ops Manager",
    note: str = "",
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Persist a workflow action and immutable audit log entry in SQLite."""
    normalized_action = action.strip().upper()
    if normalized_action not in AUDIT_ACTIONS:
        raise ValueError(f"Unsupported action {action!r}. Expected one of {sorted(AUDIT_ACTIONS)}.")

    target = init_db(db_path or DEFAULT_DB_PATH)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_status = _ACTION_TO_STATUS[normalized_action]

    with get_connection(target) as conn:
        exc_row = conn.execute(
            "SELECT order_id FROM exceptions WHERE exception_id = ?",
            (exception_id,),
        ).fetchone()
        if exc_row is None:
            raise KeyError(f"Exception {exception_id!r} not found.")
        order_id = str(exc_row["order_id"])

        cur_row = conn.execute(
            "SELECT current_status FROM exception_status WHERE exception_id = ?",
            (exception_id,),
        ).fetchone()
        prev_status = str(cur_row["current_status"]) if cur_row else "OPEN"

        conn.execute(
            """
            INSERT INTO exception_status (exception_id, current_status, updated_at, updated_by, last_note)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(exception_id) DO UPDATE SET
                current_status = excluded.current_status,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by,
                last_note = excluded.last_note
            """,
            (exception_id, new_status, now_iso, actor.strip() or "Ops Manager", note.strip()),
        )
        conn.execute(
            """
            INSERT INTO audit_log (
                exception_id, order_id, action, actor, note,
                previous_status, new_status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                exception_id,
                order_id,
                normalized_action,
                actor.strip() or "Ops Manager",
                note.strip(),
                prev_status,
                new_status,
                now_iso,
            ),
        )
        conn.commit()

    return {
        "exception_id": exception_id,
        "order_id": order_id,
        "action": normalized_action,
        "previous_status": prev_status,
        "new_status": new_status,
        "actor": actor.strip() or "Ops Manager",
        "note": note.strip(),
        "created_at": now_iso,
    }


def list_audit_log(*, limit: int = 100, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Return most recent audit log entries."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    with get_connection(target) as conn:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY audit_id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_exception_status_map(*, db_path: Path | str | None = None) -> dict[str, str]:
    """Return mapping exception_id -> current workflow status."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    with get_connection(target) as conn:
        rows = conn.execute("SELECT exception_id, current_status FROM exception_status").fetchall()
    return {str(r["exception_id"]): str(r["current_status"]) for r in rows}
