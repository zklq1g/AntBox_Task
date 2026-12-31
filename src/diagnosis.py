"""Plain-English diagnosis, customer/carrier emails, and DB grounding checker.

Part C guarantees:
1. Top 3 exceptions are explained in plain English (no duplicate clauses or
   internal enum leaks) citing exact order ID, readable timestamps, and
   invoiced vs contracted amounts pulled directly from SQLite.
2. Carrier Dispute Notice separates AP invoice payment holds from contractual
   SLA credit claims; Customer Update uses human-readable dates without
   exposing internal webhook event IDs.
3. `verify_text_grounding()` validates BOTH global ID/amount validity AND
   per-order `(order_id, amount)` bindings so swapped amounts between two
   orders are caught immediately.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

from src.config import CARRIERS, DEFAULT_DB_PATH
from src.db import get_connection
from src.parsers import format_human_utc, format_usd
from src.reconcile import get_reconciliation_summary

_ORDER_ID_RE = re.compile(r"\bORD-[A-Z0-9-]+\b")
_INVOICE_ID_RE = re.compile(r"\bINV-[A-Z0-9-]+\b")
_EVENT_ID_RE = re.compile(r"\bEVT-[A-Z0-9-]+\b")
_DOLLAR_RE = re.compile(r"\$[0-9][0-9,]*(?:\.\d{2})?")
_SEGMENT_SPLIT_RE = re.compile(r"(?:\n+|(?<=[.!?])\s+)")

_SUB_TYPE_LABELS: dict[str, str] = {
    "LATE_DELIVERY": "Late delivery past SLA window",
    "OVERDUE_UNDELIVERED": "Overdue and still not delivered",
    "RATE_OVERCHARGE": "Billed above contracted rate",
    "CANCELLED_ORDER_BILLED": "Invoice billed for a cancelled order",
    "DUPLICATE_INVOICE": "Duplicate freight invoice under a new invoice number",
    "STALLED_IN_WINDOW": "No tracking scan for over 48 hours",
    "STALLED_PAST_SLA": "No tracking scan for over 48 hours (past SLA)",
    "ORPHAN_INVOICE": "Invoice has no matching ERP order",
    "ORPHAN_TRACKING": "Tracking scan has no matching ERP order",
    "PHANTOM_DELIVERY_ON_CANCELLED": "Delivered despite cancelled status in ERP",
    "CLOCK_SEQUENCE_CONFLICT": "Delivery timestamp precedes pickup scan",
    "DELIVERED_REFUND_CLAIM": "Lost-in-transit claim conflicts with delivery scan",
    "CARRIER_MISMATCH": "Invoice carrier differs from assigned ERP carrier",
}


@dataclass
class GroundingResult:
    passed: bool
    checked_order_ids: list[str] = field(default_factory=list)
    checked_invoice_ids: list[str] = field(default_factory=list)
    checked_event_ids: list[str] = field(default_factory=list)
    checked_amounts: list[str] = field(default_factory=list)
    checked_bindings: int = 0
    mismatches: list[str] = field(default_factory=list)


def _dollar_str_to_cents(token: str) -> int:
    clean = token.replace("$", "").replace(",", "")
    if "." in clean:
        dollars, frac = clean.split(".", 1)
        return int(dollars) * 100 + int(frac.ljust(2, "0")[:2])
    return int(clean) * 100


def _collect_valid_db_facts(
    db_path: Path | str,
) -> tuple[set[str], set[str], set[str], set[int], dict[str, set[int]]]:
    """Collect valid IDs, global amounts, AND per-order allowed dollar sets."""
    valid_orders: set[str] = set()
    valid_invoices: set[str] = set()
    valid_events: set[str] = set()
    valid_cents: set[int] = {0}
    cents_by_order: dict[str, set[int]] = defaultdict(lambda: {0})

    with get_connection(db_path) as conn:
        for row in conn.execute(
            "SELECT order_id, order_value_cents, contracted_amount_cents FROM erp_orders"
        ).fetchall():
            oid = str(row["order_id"])
            valid_orders.add(oid)
            ov = int(row["order_value_cents"])
            ca = int(row["contracted_amount_cents"])
            valid_cents.update({ov, ca})
            cents_by_order[oid].update({ov, ca})

        for row in conn.execute("SELECT event_id, order_id FROM tracking_events").fetchall():
            valid_events.add(str(row["event_id"]))
            valid_orders.add(str(row["order_id"]))

        for row in conn.execute(
            "SELECT invoice_id, order_id, invoiced_usd_cents FROM billing_invoices"
        ).fetchall():
            oid = str(row["order_id"])
            amt = int(row["invoiced_usd_cents"])
            valid_invoices.add(str(row["invoice_id"]))
            valid_orders.add(oid)
            valid_cents.add(amt)
            cents_by_order[oid].add(amt)

        exc_rows = conn.execute(
            """
            SELECT order_id, carrier, exception_type, sub_type,
                   dollar_impact_cents, contracted_amount_cents, invoiced_amount_cents
            FROM exceptions
            """
        ).fetchall()
        carrier_totals: dict[str, int] = defaultdict(int)
        type_totals: dict[str, int] = defaultdict(int)
        carrier_billing_hold_totals: dict[str, int] = defaultdict(int)
        carrier_sla_totals: dict[str, int] = defaultdict(int)
        carrier_dispute_totals: dict[str, int] = defaultdict(int)
        grand_total = 0

        for row in exc_rows:
            oid = str(row["order_id"])
            carrier = str(row["carrier"])
            etype = str(row["exception_type"])
            amt = int(row["dollar_impact_cents"])

            valid_orders.add(oid)
            valid_cents.add(amt)
            cents_by_order[oid].add(amt)
            grand_total += amt
            carrier_totals[carrier] += amt
            type_totals[etype] += amt

            if etype in {"BILLING_OVERCHARGE", "ORPHAN_OR_CONFLICT"} and amt > 0:
                carrier_billing_hold_totals[carrier] += amt
            if etype == "SLA_BREACH" and amt > 0:
                carrier_sla_totals[carrier] += amt
            if etype in {"SLA_BREACH", "BILLING_OVERCHARGE", "ORPHAN_OR_CONFLICT"} and amt > 0:
                carrier_dispute_totals[carrier] += amt

            if row["contracted_amount_cents"] is not None:
                cval = int(row["contracted_amount_cents"])
                valid_cents.add(cval)
                cents_by_order[oid].add(cval)
            if row["invoiced_amount_cents"] is not None:
                ival = int(row["invoiced_amount_cents"])
                valid_cents.add(ival)
                cents_by_order[oid].add(ival)

        valid_cents.add(grand_total)
        valid_cents.update(carrier_totals.values())
        valid_cents.update(type_totals.values())
        valid_cents.update(carrier_billing_hold_totals.values())
        valid_cents.update(carrier_sla_totals.values())
        valid_cents.update(carrier_dispute_totals.values())

    summary = get_reconciliation_summary(db_path=db_path)
    for fix in summary["top_3_fixes"]:
        valid_cents.add(int(fix["dollar_impact_cents"]))
    valid_cents.add(sum(int(f["dollar_impact_cents"]) for f in summary["top_3_fixes"]))

    return valid_orders, valid_invoices, valid_events, valid_cents, dict(cents_by_order)


def verify_text_grounding(
    text: str,
    *,
    db_path: Path | str | None = None,
    extra_valid_cents: set[int] | None = None,
) -> GroundingResult:
    """Verify IDs, global amounts, AND per-order (order_id, amount) bindings against SQLite."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    valid_orders, valid_invoices, valid_events, valid_cents, cents_by_order = _collect_valid_db_facts(target)
    if extra_valid_cents:
        valid_cents = valid_cents | set(extra_valid_cents)

    order_ids = sorted(set(_ORDER_ID_RE.findall(text)))
    invoice_ids = sorted(set(_INVOICE_ID_RE.findall(text)))
    event_ids = sorted(set(_EVENT_ID_RE.findall(text)))
    dollar_tokens = _DOLLAR_RE.findall(text)

    mismatches: list[str] = []
    for oid in order_ids:
        if oid not in valid_orders:
            mismatches.append(f"Unknown order ID cited: {oid}")
    for iid in invoice_ids:
        if iid not in valid_invoices:
            mismatches.append(f"Unknown invoice ID cited: {iid}")
    for eid in event_ids:
        if eid not in valid_events:
            mismatches.append(f"Unknown tracking event ID cited: {eid}")
    for tok in sorted(set(dollar_tokens)):
        cents = _dollar_str_to_cents(tok)
        if cents not in valid_cents:
            mismatches.append(f"Ungrounded dollar figure cited: {tok}")

    # Per-order binding check: track the active order ID within each paragraph/bullet
    # so even multi-sentence paragraphs for one order bind every dollar figure back
    # to that specific order (catching swapped amounts between orders!).
    checked_bindings = 0
    for block in re.split(r"\n\s*\n+", text):
        block_lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not block_lines:
            continue
        is_bullet_list = any(ln.startswith("-") for ln in block_lines)
        segments = block_lines if is_bullet_list else [ln for line in block_lines for ln in re.split(r"(?<=[.!?])\s+", line) if ln.strip()]
        active_order: str | None = None
        for seg in segments:
            seg_orders = set(_ORDER_ID_RE.findall(seg))
            if len(seg_orders) == 1:
                active_order = next(iter(seg_orders))
            elif len(seg_orders) > 1:
                active_order = None  # Aggregate/comparison sentence; skip single-order binding
            elif is_bullet_list:
                active_order = None  # Each bullet line stands alone

            seg_dollars = _DOLLAR_RE.findall(seg)
            if active_order and seg_dollars and active_order in valid_orders:
                allowed = cents_by_order.get(active_order, {0})
                for tok in sorted(set(seg_dollars)):
                    checked_bindings += 1
                    cents = _dollar_str_to_cents(tok)
                    if cents not in allowed:
                        msg = f"Amount {tok} does not belong to order {active_order}"
                        if msg not in mismatches:
                            mismatches.append(msg)

    return GroundingResult(
        passed=(len(mismatches) == 0),
        checked_order_ids=order_ids,
        checked_invoice_ids=invoice_ids,
        checked_event_ids=event_ids,
        checked_amounts=sorted(set(dollar_tokens)),
        checked_bindings=checked_bindings,
        mismatches=mismatches,
    )


def get_order_evidence(order_id: str, *, db_path: Path | str | None = None) -> dict[str, Any]:
    """Fetch side-by-side ERP, tracking, and invoice records for a single order."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    with get_connection(target) as conn:
        erp_row = conn.execute("SELECT * FROM erp_orders WHERE order_id = ?", (order_id,)).fetchone()
        tracking = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tracking_events WHERE order_id = ? ORDER BY event_ts_utc, event_id",
                (order_id,),
            ).fetchall()
        ]
        invoices = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM billing_invoices WHERE order_id = ? ORDER BY invoice_date_utc, invoice_id",
                (order_id,),
            ).fetchall()
        ]
        excs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exceptions WHERE order_id = ? ORDER BY dollar_impact_cents DESC",
                (order_id,),
            ).fetchall()
        ]
    return {
        "order_id": order_id,
        "erp": dict(erp_row) if erp_row else None,
        "tracking_events": tracking,
        "invoices": invoices,
        "exceptions": excs,
    }


def _format_money_or_na(cents: int | None) -> str:
    return format_usd(int(cents)) if cents is not None else "Not recorded"


def _build_plain_english_root_cause(exc: dict[str, Any], ev: dict[str, Any]) -> str:
    """Write a crisp, non-repetitive VP-ready root cause directly from DB records."""
    erp = ev["erp"]
    tracking = ev["tracking_events"]
    invoices = ev["invoices"]
    oid = exc["order_id"]
    carrier_name = str(CARRIERS.get(exc["carrier"], {}).get("name", exc["carrier"]))
    impact_str = format_usd(int(exc["dollar_impact_cents"]))
    contracted_str = _format_money_or_na(exc["contracted_amount_cents"])
    invoiced_str = _format_money_or_na(exc["invoiced_amount_cents"])
    inv_detail = ", ".join(
        f"{i['invoice_id']} ({format_usd(int(i['invoiced_usd_cents']))} on {format_human_utc(i['invoice_date_utc'])})"
        for i in invoices
    ) or "no invoice on file"

    sub = exc["sub_type"]
    promised_human = format_human_utc(erp["promised_delivery_utc"]) if erp else "No ERP record"
    ordered_human = format_human_utc(erp["order_date_utc"]) if erp else "No ERP record"
    latest_human = format_human_utc(exc["actual_or_latest_ts_utc"])
    first_scan = format_human_utc(tracking[0]["event_ts_utc"]) if tracking else "no pickup scan"

    if sub == "PHANTOM_DELIVERY_ON_CANCELLED":
        return (
            f"Order {oid} ({exc['customer_name']}, {exc['customer_tier']}) is marked cancelled in the ERP, "
            f"yet {carrier_name} confirmed delivery on {latest_human} (picked up {first_scan}). "
            f"Because the cancellation stayed in the ERP while goods shipped unbilled ({inv_detail}), "
            f"the full order value of {impact_str} is at risk (contracted freight: {contracted_str}). "
            f"Next step: {exc['recommended_fix']}"
        )
    if sub == "LATE_DELIVERY":
        delay_hrs = f"{exc['delay_or_stall_hours']:.1f}" if exc["delay_or_stall_hours"] is not None else "N/A"
        return (
            f"Order {oid} ({exc['customer_name']}, {exc['customer_tier']}) carries {impact_str} in modeled "
            f"SLA penalty exposure after {carrier_name} delivered it {delay_hrs} hours past deadline "
            f"(ordered {ordered_human}; promised by {promised_human}; delivered {latest_human}). "
            f"Freight billed matched the contracted rate: {invoiced_str} vs. {contracted_str} ({inv_detail}). "
            f"Next step: {exc['recommended_fix']}"
        )
    if sub == "OVERDUE_UNDELIVERED":
        delay_hrs = f"{exc['delay_or_stall_hours']:.1f}" if exc["delay_or_stall_hours"] is not None else "N/A"
        return (
            f"Order {oid} ({exc['customer_name']}, {exc['customer_tier']}) is {delay_hrs} hours past its "
            f"{promised_human} promise with no delivery scan from {carrier_name} (latest update: {latest_human}). "
            f"Modeled SLA exposure is {impact_str}; contracted freight is {contracted_str} vs. {invoiced_str} billed ({inv_detail}). "
            f"Next step: {exc['recommended_fix']}"
        )

    issue_label = _SUB_TYPE_LABELS.get(sub, sub.replace("_", " ").lower())
    return (
        f"Order {oid} ({exc['customer_name']}, {exc['customer_tier']}) with {carrier_name} triggered "
        f"'{issue_label}' worth {impact_str} (ordered {ordered_human}; promised {promised_human}; latest event {latest_human}). "
        f"Contracted freight: {contracted_str}; invoiced: {invoiced_str} ({inv_detail}). "
        f"Next step: {exc['recommended_fix']}"
    )


def generate_top_3_diagnoses(
    *,
    db_path: Path | str | None = None,
    llm_callable: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Generate plain-English root causes for the top 3 exceptions by dollar impact."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    summary = get_reconciliation_summary(db_path=target)
    top3 = summary["top_3_exceptions"]

    items: list[dict[str, Any]] = []
    md_lines = [
        "# Top 3 Exceptions — Plain-English Root Cause Diagnosis",
        "",
        f"Snapshot: {format_human_utc(summary['as_of_utc'])} | Total at risk: **{summary['total_at_risk_usd']}**",
        "",
    ]

    for idx, exc in enumerate(top3, start=1):
        ev = get_order_evidence(exc["order_id"], db_path=target)
        impact_str = format_usd(int(exc["dollar_impact_cents"]))
        template_text = _build_plain_english_root_cause(exc, ev)

        used_provider = "deterministic_template"
        fallback_reason = ""
        final_text = template_text
        if llm_callable is not None or os.getenv("OPENAI_API_KEY"):
            prompt = (
                "Rewrite this logistics exception root cause in 3-4 clear plain-English "
                "sentences for a VP of Operations. Preserve EVERY order ID, invoice ID, "
                "timestamp, and exact dollar figure verbatim:\n\n" + template_text
            )
            try:
                candidate = llm_callable(prompt) if llm_callable is not None else _call_openai_chat(prompt)
                check = verify_text_grounding(candidate, db_path=target)
                if check.passed and exc["order_id"] in candidate and impact_str in candidate:
                    final_text = candidate.strip()
                    used_provider = "llm_grounded"
                else:
                    reasons = check.mismatches or ["Required order ID or dollar impact missing from LLM output."]
                    fallback_reason = f"Grounding check failed: {'; '.join(reasons)}"
            except Exception as exc_err:  # pragma: no cover - defensive runtime guard
                fallback_reason = f"LLM call failed ({type(exc_err).__name__}); used verified template."

        grounding = verify_text_grounding(final_text, db_path=target)
        items.append({
            "rank": idx,
            "exception_id": exc["exception_id"],
            "order_id": exc["order_id"],
            "carrier": exc["carrier"],
            "exception_type": exc["exception_type"],
            "sub_type": exc["sub_type"],
            "dollar_impact_cents": int(exc["dollar_impact_cents"]),
            "dollar_impact_usd": impact_str,
            "diagnosis": final_text,
            "provider": used_provider,
            "fallback_reason": fallback_reason,
            "grounding_passed": grounding.passed,
            "grounding_bindings": grounding.checked_bindings,
            "grounding_mismatches": grounding.mismatches,
        })

        md_lines.extend([
            f"## #{idx} — {exc['order_id']} ({impact_str})",
            "",
            final_text,
            "",
            f"*Source: `{used_provider}` | Grounding check: `{'PASS' if grounding.passed else 'FAIL'}` "
            f"({grounding.checked_bindings} order-amount bindings verified)*",
            "",
        ])

    return {
        "as_of_utc": summary["as_of_utc"],
        "total_at_risk_usd": summary["total_at_risk_usd"],
        "items": items,
        "markdown": "\n".join(md_lines),
    }


def _call_openai_chat(prompt: str) -> str:
    """Minimal HTTP call to OpenAI Chat Completions (only used if OPENAI_API_KEY is set)."""
    api_key = os.environ["OPENAI_API_KEY"]
    model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    resp = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=15,
    )
    resp.raise_for_status()
    return str(resp.json()["choices"][0]["message"]["content"])


def generate_customer_and_carrier_emails(*, db_path: Path | str | None = None) -> dict[str, Any]:
    """Generate 2 ready-to-send, plain-English emails grounded strictly in SQLite."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    summary = get_reconciliation_summary(db_path=target)

    top_carrier_entry = summary["by_carrier"][0]
    carrier_code = top_carrier_entry["carrier"]
    carrier_meta = CARRIERS.get(
        carrier_code,
        {"name": carrier_code, "contact_email": f"billing@{carrier_code.lower()}.example"},
    )

    with get_connection(target) as conn:
        carrier_disputes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM exceptions
                WHERE carrier = ?
                  AND exception_type IN ('SLA_BREACH', 'BILLING_OVERCHARGE', 'ORPHAN_OR_CONFLICT')
                  AND dollar_impact_cents > 0
                ORDER BY dollar_impact_cents DESC, order_id
                """,
                (carrier_code,),
            ).fetchall()
        ]
        cust_exc = conn.execute(
            """
            SELECT e.*, o.customer_email, o.origin_city, o.dest_city
            FROM exceptions e
            JOIN erp_orders o ON o.order_id = e.order_id
            WHERE e.exception_type = 'SLA_BREACH'
              AND e.sub_type = 'OVERDUE_UNDELIVERED'
            ORDER BY e.dollar_impact_cents DESC
            LIMIT 1
            """
        ).fetchone()
        if cust_exc is None:
            cust_exc = conn.execute(
                """
                SELECT e.*, o.customer_email, o.origin_city, o.dest_city
                FROM exceptions e
                JOIN erp_orders o ON o.order_id = e.order_id
                WHERE e.exception_type IN ('SLA_BREACH', 'STALLED_SHIPMENT')
                ORDER BY e.dollar_impact_cents DESC
                LIMIT 1
                """
            ).fetchone()

    billing_holds = [d for d in carrier_disputes if d["exception_type"] in {"BILLING_OVERCHARGE", "ORPHAN_OR_CONFLICT"}]
    sla_claims = [d for d in carrier_disputes if d["exception_type"] == "SLA_BREACH"]
    holds_total_cents = sum(int(d["dollar_impact_cents"]) for d in billing_holds)
    sla_total_cents = sum(int(d["dollar_impact_cents"]) for d in sla_claims)
    dispute_total_cents = holds_total_cents + sla_total_cents

    hold_lines = [
        (
            f"- {item['order_id']} ({item['related_record_id']}): "
            f"{_SUB_TYPE_LABELS.get(item['sub_type'], item['sub_type'])} — "
            f"Contracted: {_format_money_or_na(item['contracted_amount_cents'])}, "
            f"Invoiced: {_format_money_or_na(item['invoiced_amount_cents'])}, "
            f"Amount held: {format_usd(int(item['dollar_impact_cents']))}"
        )
        for item in billing_holds
    ]
    sla_lines = [
        (
            f"- {item['order_id']}: {_SUB_TYPE_LABELS.get(item['sub_type'], item['sub_type'])} "
            f"({format_human_utc(item['actual_or_latest_ts_utc'])}) — "
            f"Contracted freight: {_format_money_or_na(item['contracted_amount_cents'])}, "
            f"Credit requested: {format_usd(int(item['dollar_impact_cents']))}"
        )
        for item in sla_claims
    ]

    email_sections = [
        f"To: {carrier_meta['contact_email']}",
        "From: ap-reconciliation@swiftship.example",
        f"Subject: Invoice Holds & SLA Credit Review — {carrier_meta['name']} ({format_usd(dispute_total_cents)} Total)",
        "",
        f"Hi {carrier_meta['name']} Billing & Operations Team,",
        "",
        (
            f"In our account reconciliation as of {format_human_utc(summary['as_of_utc'])}, "
            f"we flagged {len(carrier_disputes)} open items totaling {format_usd(dispute_total_cents)}, "
            "grouped below into payment holds and SLA credit claims:"
        ),
        "",
    ]
    if hold_lines:
        email_sections.extend([
            f"A. Invoices on Payment Hold ({format_usd(holds_total_cents)})",
            *hold_lines,
            "",
        ])
    if sla_lines:
        email_sections.extend([
            f"B. Service-Level Credit Claims ({format_usd(sla_total_cents)})",
            *sla_lines,
            "",
        ])
    email_sections.extend([
        (
            "Please share corrected invoices, credit notes, or proof-of-delivery documentation "
            "within 5 business days. Section A invoices remain on hold pending resolution; "
            "Section B claims are subject to confirmation against our master service agreement."
        ),
        "",
        "Best regards,",
        "Operations & Accounts Payable",
        "SwiftShip Logistics",
    ])
    carrier_email = "\n".join(email_sections)

    if cust_exc is None:
        customer_email_text = "No active SLA or stalled shipments require customer outreach."
        customer_order_id = ""
    else:
        cdict = dict(cust_exc)
        customer_order_id = cdict["order_id"]
        ev = get_order_evidence(customer_order_id, db_path=target)
        last_ev = ev["tracking_events"][-1] if ev["tracking_events"] else None
        last_scan_desc = (
            f"{last_ev['status']} at {last_ev['location']} on {format_human_utc(last_ev['event_ts_utc'])}"
            if last_ev
            else "no carrier scan recorded yet"
        )
        delay_hrs = f"{cdict['delay_or_stall_hours']:.1f}" if cdict["delay_or_stall_hours"] is not None else "N/A"
        credit_str = format_usd(int(cdict["dollar_impact_cents"]))
        customer_email_text = "\n".join([
            f"To: {cdict['customer_email'] or 'operations@customer.example'}",
            "From: client-success@swiftship.example",
            f"Subject: Proactive Update on Shipment {customer_order_id} — {cdict['customer_name']}",
            "",
            f"Hi {cdict['customer_name']} Team,",
            "",
            (
                f"I'm reaching out directly about shipment {customer_order_id} "
                f"({cdict['origin_city']} to {cdict['dest_city']}), which was promised for delivery by "
                f"{format_human_utc(cdict['promised_delivery_utc'])}. As of {format_human_utc(summary['as_of_utc'])}, "
                f"it is {delay_hrs} hours past that window and has not yet arrived."
            ),
            "",
            f"Latest carrier update: {last_scan_desc}.",
            (
                f"What we're doing now: We have escalated {customer_order_id} with "
                f"{CARRIERS.get(cdict['carrier'], {}).get('name', cdict['carrier'])} operations to confirm "
                f"exact location and expedite delivery. Under your {cdict['customer_tier']} tier, we have "
                f"also logged a provisional service credit of {credit_str} pending final confirmation."
            ),
            "",
            "Next update: We will follow up with a confirmed ETA within 4 hours.",
            "",
            "Best regards,",
            "Client Operations",
            "SwiftShip Logistics",
        ])

    carrier_check = verify_text_grounding(
        carrier_email,
        db_path=target,
        extra_valid_cents={dispute_total_cents, holds_total_cents, sla_total_cents},
    )
    customer_check = verify_text_grounding(customer_email_text, db_path=target)

    return {
        "carrier_code": carrier_code,
        "carrier_name": str(carrier_meta["name"]),
        "dispute_total_cents": dispute_total_cents,
        "dispute_total_usd": format_usd(dispute_total_cents),
        "carrier_email": carrier_email,
        "carrier_grounding": carrier_check,
        "customer_order_id": customer_order_id,
        "customer_email": customer_email_text,
        "customer_grounding": customer_check,
    }


def export_diagnosis_reports(out_dir: Path, *, db_path: Path | str | None = None) -> dict[str, Path]:
    """Write top-3 diagnosis markdown and both ready-to-send emails to reports/."""
    out_dir.mkdir(parents=True, exist_ok=True)
    diag = generate_top_3_diagnoses(db_path=db_path)
    emails = generate_customer_and_carrier_emails(db_path=db_path)

    diag_path = out_dir / "top_3_diagnoses.md"
    carrier_path = out_dir / "email_carrier_dispute.txt"
    customer_path = out_dir / "email_customer_update.txt"

    diag_path.write_text(diag["markdown"], encoding="utf-8")
    carrier_path.write_text(emails["carrier_email"] + "\n", encoding="utf-8")
    customer_path.write_text(emails["customer_email"] + "\n", encoding="utf-8")
    return {
        "top_3_diagnoses": diag_path,
        "email_carrier_dispute": carrier_path,
        "email_customer_update": customer_path,
    }
