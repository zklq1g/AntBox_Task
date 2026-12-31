"""Deterministic SQL/Python reconciliation engine for SwiftShip Logistics.

Every single dollar figure is calculated in Python using Decimal / integer cents
with ROUND_HALF_UP. Zero LLM involvement. Zero double-counting across exception
categories: sum(by_exception_type) == sum(by_carrier) == total_at_risk_cents.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.config import (
    CARRIERS,
    DEFAULT_AS_OF_UTC,
    DEFAULT_DB_PATH,
    EXCEPTION_LABELS,
    IN_TRANSIT_STATUSES,
    ORPHAN_TRACKING_INVESTIGATION_CENTS,
    SLA_PENALTY_MIN_CENTS,
    SLA_PENALTY_RATES,
    STALL_RESERVE_RATES,
    STALL_THRESHOLD_HOURS,
    STATUS_CONFLICT_DISPUTE_CENTS,
)
from src.db import get_connection, init_db
from src.parsers import format_usd, iso_to_datetime


def _mul_rate_cents(base_cents: int, rate: Decimal) -> int:
    """Multiply integer cents by Decimal rate using ROUND_HALF_UP."""
    return int((Decimal(base_cents) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _sla_penalty_cents(order_value_cents: int, customer_tier: str) -> int:
    rate = SLA_PENALTY_RATES[customer_tier]
    minimum = SLA_PENALTY_MIN_CENTS[customer_tier]
    raw = _mul_rate_cents(order_value_cents, rate)
    return min(order_value_cents, max(minimum, raw))


def _stall_reserve_cents(order_value_cents: int, customer_tier: str) -> int:
    return _mul_rate_cents(order_value_cents, STALL_RESERVE_RATES[customer_tier])


def _billing_tolerance_cents(contracted_cents: int, carrier: str) -> int:
    meta = CARRIERS.get(carrier, {"billing_tolerance_pct": 0.02, "billing_tolerance_min_cents": 500})
    pct_tol = _mul_rate_cents(contracted_cents, Decimal(str(meta["billing_tolerance_pct"])))
    min_tol = int(meta["billing_tolerance_min_cents"])
    return max(min_tol, pct_tol)


def _severity_for(dollar_impact_cents: int, customer_tier: str, exception_type: str) -> str:
    if dollar_impact_cents >= 100000 or (customer_tier == "Enterprise" and dollar_impact_cents >= 50000):
        return "HIGH"
    if dollar_impact_cents >= 25000 or exception_type == "ORPHAN_OR_CONFLICT":
        return "MEDIUM"
    return "LOW"


def _fix_bucket_for_exception(exc: dict[str, Any]) -> tuple[str, str]:
    """Map each exception consistently into a cross-carrier root-cause fix program.

    Every bucket uses the same grouping dimension (root-cause fix program) so
    systemic issues like rate-card overcharges aren't artificially split out of
    the Top 3 ranking. Carrier subtotals remain visible inside each fix card.
    """
    etype = exc["exception_type"]
    sub = exc["sub_type"]

    if etype == "SLA_BREACH":
        return (
            "SLA_RECOVERY_PROGRAM",
            "Enforce SLA escalation & backup lane shifts on late carriers",
        )
    if etype == "BILLING_OVERCHARGE" and sub == "RATE_OVERCHARGE":
        return (
            "RATE_CARD_VALIDATION",
            "Automate pre-payment rate-card validation against carrier MSAs",
        )
    if etype == "BILLING_OVERCHARGE" and sub == "DUPLICATE_INVOICE":
        return (
            "DUP_INVOICE_BLOCK",
            "Block duplicate freight invoices per order_id before AP payment",
        )
    if etype == "BILLING_OVERCHARGE" and sub == "CANCELLED_ORDER_BILLED":
        return (
            "CANCELLED_CUTOFF",
            "Sync ERP cancellations to carrier billing feed to halt cancelled charges",
        )
    if etype == "STALLED_SHIPMENT":
        return (
            "STALL_48H_ALERTS",
            "Enable 48-hour silent-shipment alerts for proactive carrier recovery",
        )
    if sub in {"ORPHAN_INVOICE", "ORPHAN_TRACKING"}:
        return (
            "ORPHAN_ORDER_GATE",
            "Require validated ERP order_id match before accepting invoices or scans",
        )
    return (
        "STATUS_CONFLICT_AUDIT",
        "Add cross-system status, POD, & clock checks before approving payouts",
    )


def run_reconciliation(
    *,
    db_path: Path | str | None = None,
    as_of_utc: str = DEFAULT_AS_OF_UTC,
) -> dict[str, Any]:
    """Reconcile all ingested ERP, tracking, and billing rows and persist results.

    Returns the complete, exact reconciliation summary dictionary.
    """
    target = init_db(db_path or DEFAULT_DB_PATH)
    as_of_dt = iso_to_datetime(as_of_utc)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_id = f"RUN-{as_of_dt.strftime('%Y%m%d%H%M')}"

    with get_connection(target) as conn:
        erp_rows = [dict(r) for r in conn.execute("SELECT * FROM erp_orders ORDER BY order_id").fetchall()]
        trk_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM tracking_events ORDER BY order_id, event_ts_utc, event_id"
            ).fetchall()
        ]
        inv_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM billing_invoices ORDER BY order_id, invoice_date_utc, invoice_id"
            ).fetchall()
        ]
        open_quarantine = conn.execute(
            "SELECT COUNT(*) FROM quarantine WHERE status = 'OPEN'"
        ).fetchone()[0]

    erp_by_order = {r["order_id"]: r for r in erp_rows}
    trk_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in trk_rows:
        trk_by_order[ev["order_id"]].append(ev)
    inv_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for inv in inv_rows:
        inv_by_order[inv["order_id"]].append(inv)

    exceptions: list[dict[str, Any]] = []
    sla_eligible_orders = 0
    sla_breach_orders = 0

    def add_exception(
        *,
        exception_id: str,
        order_id: str,
        exception_type: str,
        sub_type: str,
        carrier: str,
        customer_tier: str,
        customer_name: str,
        dollar_impact_cents: int,
        contracted_amount_cents: int | None,
        invoiced_amount_cents: int | None,
        promised_delivery_utc: str | None,
        actual_or_latest_ts_utc: str | None,
        delay_or_stall_hours: float | None,
        related_record_id: str,
        summary: str,
        root_cause_note: str,
        recommended_fix: str,
    ) -> None:
        exceptions.append({
            "exception_id": exception_id,
            "run_id": run_id,
            "order_id": order_id,
            "exception_type": exception_type,
            "sub_type": sub_type,
            "carrier": carrier,
            "customer_tier": customer_tier,
            "customer_name": customer_name,
            "severity": _severity_for(dollar_impact_cents, customer_tier, exception_type),
            "dollar_impact_cents": int(dollar_impact_cents),
            "contracted_amount_cents": contracted_amount_cents,
            "invoiced_amount_cents": invoiced_amount_cents,
            "promised_delivery_utc": promised_delivery_utc,
            "actual_or_latest_ts_utc": actual_or_latest_ts_utc,
            "delay_or_stall_hours": round(delay_or_stall_hours, 2) if delay_or_stall_hours is not None else None,
            "related_record_id": related_record_id,
            "summary": summary,
            "root_cause_note": root_cause_note,
            "recommended_fix": recommended_fix,
            "created_at": now_iso,
        })

    # ------------------------------------------------------------------
    # Reconcile every valid ERP order
    # ------------------------------------------------------------------
    for order in erp_rows:
        oid = order["order_id"]
        carrier = order["carrier"]
        tier = order["customer_tier"]
        cust_name = order["customer_name"]
        order_val_cents = int(order["order_value_cents"])
        contracted_cents = int(order["contracted_amount_cents"])
        erp_status = order["erp_status"]
        promised_iso = order["promised_delivery_utc"]
        promised_dt = iso_to_datetime(promised_iso)

        events = trk_by_order.get(oid, [])
        invoices = inv_by_order.get(oid, [])

        # Chronologically sorted events (never trust arrival order!)
        delivered_events = [e for e in events if e["status"] == "Delivered"]
        pickup_events = [e for e in events if e["status"] == "PickedUp"]
        delivered_ts_iso = delivered_events[0]["event_ts_utc"] if delivered_events else None
        delivered_dt = iso_to_datetime(delivered_ts_iso) if delivered_ts_iso else None
        latest_event = events[-1] if events else None
        latest_ts_iso = latest_event["event_ts_utc"] if latest_event else None
        latest_dt = iso_to_datetime(latest_ts_iso) if latest_ts_iso else None

        primary_inv = next((i for i in invoices if i["charge_type"] == "FREIGHT"), invoices[0] if invoices else None)
        primary_inv_cents = int(primary_inv["invoiced_usd_cents"]) if primary_inv else None

        order_has_sla_breach = False
        order_has_cancelled_bill = False

        # --- Rule 2a: Cancelled order billed ---
        if erp_status == "CANCELLED":
            billed_invoices = [i for i in invoices if i["charge_type"] in {"FREIGHT", "SURCHARGE"}]
            for inv in billed_invoices:
                order_has_cancelled_bill = True
                amt = int(inv["invoiced_usd_cents"])
                add_exception(
                    exception_id=f"EXC-BILL-{oid}-{inv['invoice_id']}",
                    order_id=oid,
                    exception_type="BILLING_OVERCHARGE",
                    sub_type="CANCELLED_ORDER_BILLED",
                    carrier=inv["carrier"],
                    customer_tier=tier,
                    customer_name=cust_name,
                    dollar_impact_cents=amt,
                    contracted_amount_cents=0,
                    invoiced_amount_cents=amt,
                    promised_delivery_utc=promised_iso,
                    actual_or_latest_ts_utc=inv["invoice_date_utc"],
                    delay_or_stall_hours=None,
                    related_record_id=inv["invoice_id"],
                    summary=f"Cancelled order {oid} billed {format_usd(amt)} on {inv['invoice_id']}.",
                    root_cause_note=(
                        f"ERP shows order {oid} as CANCELLED, yet invoice {inv['invoice_id']} "
                        f"billed {format_usd(amt)} ({inv['original_currency']} {inv['original_amount_raw']}) "
                        f"on {inv['invoice_date_utc']}. Note: {inv['notes'] or 'Cancellation did not sync to billing.'}"
                    ),
                    recommended_fix="Dispute full invoice and automate ERP cancellation cutoff webhook to AP.",
                )

            # Conflict: cancelled order actually got delivered!
            if delivered_events:
                impact = 0 if order_has_cancelled_bill else order_val_cents
                note_suffix = (
                    " Already sized under CANCELLED_ORDER_BILLED; no extra dollar impact added."
                    if order_has_cancelled_bill
                    else f" Unbilled phantom shipment exposure equals order value {format_usd(order_val_cents)}."
                )
                add_exception(
                    exception_id=f"EXC-CONF-{oid}-PHANTOM",
                    order_id=oid,
                    exception_type="ORPHAN_OR_CONFLICT",
                    sub_type="PHANTOM_DELIVERY_ON_CANCELLED",
                    carrier=carrier,
                    customer_tier=tier,
                    customer_name=cust_name,
                    dollar_impact_cents=impact,
                    contracted_amount_cents=contracted_cents,
                    invoiced_amount_cents=primary_inv_cents,
                    promised_delivery_utc=promised_iso,
                    actual_or_latest_ts_utc=delivered_ts_iso,
                    delay_or_stall_hours=None,
                    related_record_id=delivered_events[0]["event_id"],
                    summary=f"Order {oid} is CANCELLED in ERP but Delivered at {delivered_ts_iso}.",
                    root_cause_note=(
                        f"ERP marks {oid} CANCELLED, contradicting carrier webhook "
                        f"{delivered_events[0]['event_id']} reporting Delivered at {delivered_ts_iso}.{note_suffix}"
                    ),
                    recommended_fix="Verify signed proof of delivery with customer and confirm whether shipment should be reinvoiced or recovered.",
                )
            continue  # Cancelled orders are excluded from SLA & stalled rules.

        # --- Rule 1: SLA Breach (non-cancelled orders) ---
        sla_eligible_orders += 1
        if delivered_dt is not None and delivered_dt > promised_dt:
            late_hours = (delivered_dt - promised_dt).total_seconds() / 3600.0
            penalty = _sla_penalty_cents(order_val_cents, tier)
            order_has_sla_breach = True
            sla_breach_orders += 1
            add_exception(
                exception_id=f"EXC-SLA-{oid}",
                order_id=oid,
                exception_type="SLA_BREACH",
                sub_type="LATE_DELIVERY",
                carrier=carrier,
                customer_tier=tier,
                customer_name=cust_name,
                dollar_impact_cents=penalty,
                contracted_amount_cents=contracted_cents,
                invoiced_amount_cents=primary_inv_cents,
                promised_delivery_utc=promised_iso,
                actual_or_latest_ts_utc=delivered_ts_iso,
                delay_or_stall_hours=late_hours,
                related_record_id=delivered_events[0]["event_id"],
                summary=f"{tier} order {oid} delivered {late_hours:.1f}h late ({format_usd(penalty)} SLA risk).",
                root_cause_note=(
                    f"Order {oid} ({tier}, value {format_usd(order_val_cents)}) promised delivery by "
                    f"{promised_iso} via {carrier}, but Delivered event {delivered_events[0]['event_id']} "
                    f"logged {delivered_ts_iso} ({late_hours:.1f} hours past SLA). "
                    f"Contracted freight: {format_usd(contracted_cents)}; "
                    f"invoiced: {format_usd(primary_inv_cents) if primary_inv_cents is not None else 'Not yet invoiced'}."
                ),
                recommended_fix=f"File SLA credit claim with {CARRIERS.get(carrier, {}).get('name', carrier)} and shift {tier} volume to backup carrier.",
            )
        elif delivered_dt is None and as_of_dt > promised_dt:
            overdue_hours = (as_of_dt - promised_dt).total_seconds() / 3600.0
            penalty = _sla_penalty_cents(order_val_cents, tier)
            order_has_sla_breach = True
            sla_breach_orders += 1
            add_exception(
                exception_id=f"EXC-SLA-{oid}",
                order_id=oid,
                exception_type="SLA_BREACH",
                sub_type="OVERDUE_UNDELIVERED",
                carrier=carrier,
                customer_tier=tier,
                customer_name=cust_name,
                dollar_impact_cents=penalty,
                contracted_amount_cents=contracted_cents,
                invoiced_amount_cents=primary_inv_cents,
                promised_delivery_utc=promised_iso,
                actual_or_latest_ts_utc=latest_ts_iso or as_of_utc,
                delay_or_stall_hours=overdue_hours,
                related_record_id=latest_event["event_id"] if latest_event else "",
                summary=f"{tier} order {oid} overdue {overdue_hours:.1f}h and still undelivered.",
                root_cause_note=(
                    f"Order {oid} ({tier}, value {format_usd(order_val_cents)}) missed its {promised_iso} "
                    f"window and remains undelivered as of {as_of_utc} ({overdue_hours:.1f} hours overdue). "
                    f"Latest tracking scan: {latest_event['status'] if latest_event else 'None'} at {latest_ts_iso or 'N/A'}."
                ),
                recommended_fix=f"Escalate immediately to {CARRIERS.get(carrier, {}).get('name', carrier)} operations and notify {cust_name}.",
            )

        # --- Rule 2b & 2c: Rate overcharges & Duplicate distinct invoices ---
        freight_invoices = [i for i in invoices if i["charge_type"] == "FREIGHT"]
        tolerance = _billing_tolerance_cents(contracted_cents, carrier)
        freight_total_cents = sum(int(i["invoiced_usd_cents"]) for i in freight_invoices)
        # Treat legitimate partial/split invoices (summing to contracted rate within tolerance)
        # cleanly instead of falsely flagging the second invoice as a duplicate!
        is_valid_split_billing = (
            len(freight_invoices) > 1
            and int(freight_invoices[0]["invoiced_usd_cents"]) < contracted_cents
            and freight_total_cents <= contracted_cents + tolerance
        )
        if not is_valid_split_billing:
            for idx, inv in enumerate(freight_invoices):
                inv_amt = int(inv["invoiced_usd_cents"])
                if idx == 0:
                    if inv_amt > contracted_cents + tolerance:
                        overcharge = inv_amt - contracted_cents
                        add_exception(
                            exception_id=f"EXC-BILL-{oid}-{inv['invoice_id']}",
                            order_id=oid,
                            exception_type="BILLING_OVERCHARGE",
                            sub_type="RATE_OVERCHARGE",
                            carrier=inv["carrier"],
                            customer_tier=tier,
                            customer_name=cust_name,
                            dollar_impact_cents=overcharge,
                            contracted_amount_cents=contracted_cents,
                            invoiced_amount_cents=inv_amt,
                            promised_delivery_utc=promised_iso,
                            actual_or_latest_ts_utc=inv["invoice_date_utc"],
                            delay_or_stall_hours=None,
                            related_record_id=inv["invoice_id"],
                            summary=f"Invoice {inv['invoice_id']} overcharged {format_usd(overcharge)} above contracted rate.",
                            root_cause_note=(
                                f"Order {oid} contracted at {format_usd(contracted_cents)} (tolerance {format_usd(tolerance)}), "
                                f"but invoice {inv['invoice_id']} ({inv['invoice_date_utc']}) billed {format_usd(inv_amt)} "
                                f"({inv['original_currency']} {inv['original_amount_raw']} @ FX {inv['fx_rate_used']}). "
                                f"Reason noted: {inv['notes'] or 'Outside contracted rate card.'}"
                            ),
                            recommended_fix=f"Dispute {format_usd(overcharge)} delta with {CARRIERS.get(inv['carrier'], {}).get('name', inv['carrier'])} and block unapproved accessorials.",
                        )
                else:
                    baseline_id = freight_invoices[0]["invoice_id"]
                    add_exception(
                        exception_id=f"EXC-DUP-{oid}-{inv['invoice_id']}",
                        order_id=oid,
                        exception_type="BILLING_OVERCHARGE",
                        sub_type="DUPLICATE_INVOICE",
                        carrier=inv["carrier"],
                        customer_tier=tier,
                        customer_name=cust_name,
                        dollar_impact_cents=inv_amt,
                        contracted_amount_cents=contracted_cents,
                        invoiced_amount_cents=inv_amt,
                        promised_delivery_utc=promised_iso,
                        actual_or_latest_ts_utc=inv["invoice_date_utc"],
                        delay_or_stall_hours=None,
                        related_record_id=inv["invoice_id"],
                        summary=f"Duplicate invoice {inv['invoice_id']} ({format_usd(inv_amt)}) for already-billed {oid}.",
                        root_cause_note=(
                            f"Order {oid} was already billed on {baseline_id} "
                            f"({format_usd(int(freight_invoices[0]['invoiced_usd_cents']))} on {freight_invoices[0]['invoice_date_utc']}), "
                            f"then billed again under distinct invoice {inv['invoice_id']} ({format_usd(inv_amt)}) on {inv['invoice_date_utc']}."
                        ),
                        recommended_fix=f"Reject {inv['invoice_id']} before payout and enforce unique (order_id, charge_type) AP check.",
                    )

        # --- Rule 3: Stalled Shipment (>48h without tracking update while in transit) ---
        if delivered_dt is None and latest_event is not None and latest_event["status"] in IN_TRANSIT_STATUSES:
            silent_hours = (as_of_dt - latest_dt).total_seconds() / 3600.0
            if silent_hours > STALL_THRESHOLD_HOURS:
                if order_has_sla_breach:
                    sub_type = "STALLED_PAST_SLA"
                    reserve = 0
                    extra_note = " Operational flag only: SLA breach penalty already sized on this order (no double-count)."
                else:
                    sub_type = "STALLED_IN_WINDOW"
                    reserve = _stall_reserve_cents(order_val_cents, tier)
                    extra_note = f" Recovery/expedite reserve ({int(STALL_RESERVE_RATES[tier] * 100)}% of order value): {format_usd(reserve)}."
                add_exception(
                    exception_id=f"EXC-STALL-{oid}",
                    order_id=oid,
                    exception_type="STALLED_SHIPMENT",
                    sub_type=sub_type,
                    carrier=carrier,
                    customer_tier=tier,
                    customer_name=cust_name,
                    dollar_impact_cents=reserve,
                    contracted_amount_cents=contracted_cents,
                    invoiced_amount_cents=primary_inv_cents,
                    promised_delivery_utc=promised_iso,
                    actual_or_latest_ts_utc=latest_ts_iso,
                    delay_or_stall_hours=silent_hours,
                    related_record_id=latest_event["event_id"],
                    summary=f"Shipment {oid} stalled {silent_hours:.1f}h at {latest_event['status']}.",
                    root_cause_note=(
                        f"Order {oid} ({tier}) has had no tracking scan for {silent_hours:.1f} hours "
                        f"(threshold: {STALL_THRESHOLD_HOURS}h). Last event {latest_event['event_id']} "
                        f"was {latest_event['status']} at {latest_ts_iso} ({latest_event['location']}).{extra_note}"
                    ),
                    recommended_fix=f"Open trace ticket with {CARRIERS.get(carrier, {}).get('name', carrier)} before promised window {promised_iso}.",
                )

        # --- Rule 4b: Cross-system conflicts on valid ERP orders ---
        if delivered_events and pickup_events:
            earliest_delivered = iso_to_datetime(delivered_events[0]["event_ts_utc"])
            earliest_pickup = iso_to_datetime(pickup_events[0]["event_ts_utc"])
            if earliest_delivered < earliest_pickup:
                add_exception(
                    exception_id=f"EXC-CONF-{oid}-CLOCK",
                    order_id=oid,
                    exception_type="ORPHAN_OR_CONFLICT",
                    sub_type="CLOCK_SEQUENCE_CONFLICT",
                    carrier=carrier,
                    customer_tier=tier,
                    customer_name=cust_name,
                    dollar_impact_cents=STATUS_CONFLICT_DISPUTE_CENTS,
                    contracted_amount_cents=contracted_cents,
                    invoiced_amount_cents=primary_inv_cents,
                    promised_delivery_utc=promised_iso,
                    actual_or_latest_ts_utc=delivered_events[0]["event_ts_utc"],
                    delay_or_stall_hours=None,
                    related_record_id=delivered_events[0]["event_id"],
                    summary=f"Impossible scan sequence on {oid}: Delivered precedes PickedUp.",
                    root_cause_note=(
                        f"After chronological sorting, {oid} shows Delivered ({delivered_events[0]['event_ts_utc']}, "
                        f"{delivered_events[0]['event_id']}) before PickedUp ({pickup_events[0]['event_ts_utc']}, "
                        f"{pickup_events[0]['event_id']}), indicating carrier device clock skew."
                    ),
                    recommended_fix="Request carrier timestamp correction and verify proof-of-delivery signature.",
                )

        if delivered_events:
            for claim in (i for i in invoices if i["charge_type"] == "REFUND_CLAIM"):
                claim_amt = int(claim["invoiced_usd_cents"])
                add_exception(
                    exception_id=f"EXC-CONF-{oid}-{claim['invoice_id']}",
                    order_id=oid,
                    exception_type="ORPHAN_OR_CONFLICT",
                    sub_type="DELIVERED_REFUND_CLAIM",
                    carrier=claim["carrier"],
                    customer_tier=tier,
                    customer_name=cust_name,
                    dollar_impact_cents=claim_amt,
                    contracted_amount_cents=contracted_cents,
                    invoiced_amount_cents=claim_amt,
                    promised_delivery_utc=promised_iso,
                    actual_or_latest_ts_utc=delivered_ts_iso,
                    delay_or_stall_hours=None,
                    related_record_id=claim["invoice_id"],
                    summary=f"Refund claim {claim['invoice_id']} ({format_usd(claim_amt)}) conflicts with Delivered scan.",
                    root_cause_note=(
                        f"Order {oid} shows Delivered at {delivered_ts_iso} ({delivered_events[0]['event_id']}), "
                        f"yet refund claim {claim['invoice_id']} requests {format_usd(claim_amt)} "
                        f"({claim['notes'] or 'Lost in transit claim'})."
                    ),
                    recommended_fix="Hold refund payout until POD signature is reviewed with the customer.",
                )

        for inv in invoices:
            if inv["carrier"] != carrier:
                add_exception(
                    exception_id=f"EXC-CONF-{oid}-CARRIER-{inv['invoice_id']}",
                    order_id=oid,
                    exception_type="ORPHAN_OR_CONFLICT",
                    sub_type="CARRIER_MISMATCH",
                    carrier=inv["carrier"],
                    customer_tier=tier,
                    customer_name=cust_name,
                    dollar_impact_cents=STATUS_CONFLICT_DISPUTE_CENTS,
                    contracted_amount_cents=contracted_cents,
                    invoiced_amount_cents=int(inv["invoiced_usd_cents"]),
                    promised_delivery_utc=promised_iso,
                    actual_or_latest_ts_utc=inv["invoice_date_utc"],
                    delay_or_stall_hours=None,
                    related_record_id=inv["invoice_id"],
                    summary=f"Carrier mismatch on {oid}: ERP says {carrier}, invoice {inv['invoice_id']} says {inv['carrier']}.",
                    root_cause_note=(
                        f"ERP assigned {oid} to {carrier}, but invoice {inv['invoice_id']} arrived from {inv['carrier']} "
                        f"for {format_usd(int(inv['invoiced_usd_cents']))}."
                    ),
                    recommended_fix="Confirm subcontracting or mis-keyed order reference before paying invoice.",
                )

    # ------------------------------------------------------------------
    # Rule 4a: Orphans (records referencing unknown ERP order_ids)
    # ------------------------------------------------------------------
    orphan_invoice_orders: set[str] = set()
    for oid, invoices in sorted(inv_by_order.items()):
        if oid in erp_by_order:
            continue
        orphan_invoice_orders.add(oid)
        for inv in invoices:
            amt = int(inv["invoiced_usd_cents"])
            add_exception(
                exception_id=f"EXC-ORPH-{oid}-{inv['invoice_id']}",
                order_id=oid,
                exception_type="ORPHAN_OR_CONFLICT",
                sub_type="ORPHAN_INVOICE",
                carrier=inv["carrier"],
                customer_tier="Unknown",
                customer_name="Unmatched ERP Order",
                dollar_impact_cents=amt,
                contracted_amount_cents=None,
                invoiced_amount_cents=amt,
                promised_delivery_utc=None,
                actual_or_latest_ts_utc=inv["invoice_date_utc"],
                delay_or_stall_hours=None,
                related_record_id=inv["invoice_id"],
                summary=f"Orphan invoice {inv['invoice_id']} ({format_usd(amt)}) has no matching ERP order {oid}.",
                root_cause_note=(
                    f"Invoice {inv['invoice_id']} from {inv['carrier']} ({inv['invoice_date_utc']}) billed "
                    f"{format_usd(amt)} ({inv['original_currency']} {inv['original_amount_raw']}) against "
                    f"unknown order ID {oid}, which does not exist in ERP."
                ),
                recommended_fix="Place invoice on payment hold until carrier supplies valid SwiftShip PO / order ID.",
            )

    for oid, events in sorted(trk_by_order.items()):
        if oid in erp_by_order:
            continue
        latest_ev = events[-1]
        has_orphan_inv = oid in orphan_invoice_orders
        impact = 0 if has_orphan_inv else ORPHAN_TRACKING_INVESTIGATION_CENTS
        extra = (
            " Matching orphan invoice already holds full dollar exposure (no double-count)."
            if has_orphan_inv
            else f" Flat {format_usd(impact)} investigation reserve applied."
        )
        add_exception(
            exception_id=f"EXC-ORPH-TRK-{oid}",
            order_id=oid,
            exception_type="ORPHAN_OR_CONFLICT",
            sub_type="ORPHAN_TRACKING",
            carrier=latest_ev["carrier"],
            customer_tier="Unknown",
            customer_name="Unmatched ERP Order",
            dollar_impact_cents=impact,
            contracted_amount_cents=None,
            invoiced_amount_cents=None,
            promised_delivery_utc=None,
            actual_or_latest_ts_utc=latest_ev["event_ts_utc"],
            delay_or_stall_hours=None,
            related_record_id=latest_ev["event_id"],
            summary=f"Orphan tracking for unknown order {oid} ({len(events)} event(s)).",
            root_cause_note=(
                f"Carrier {latest_ev['carrier']} sent {len(events)} tracking event(s) referencing unknown "
                f"order ID {oid} (latest: {latest_ev['status']} at {latest_ev['event_ts_utc']}).{extra}"
            ),
            recommended_fix="Verify whether ERP failed to export the order or carrier webhook mapped the wrong reference ID.",
        )

    # ------------------------------------------------------------------
    # Aggregate exact totals & rankings in Python + SQLite
    # ------------------------------------------------------------------
    total_at_risk_cents = sum(e["dollar_impact_cents"] for e in exceptions)
    sla_breach_rate_pct = round((sla_breach_orders / sla_eligible_orders) * 100.0, 2) if sla_eligible_orders else 0.0
    overcharge_rows = [e for e in exceptions if e["exception_type"] == "BILLING_OVERCHARGE"]
    overcharge_total_cents = sum(e["dollar_impact_cents"] for e in overcharge_rows)
    stalled_rows = [e for e in exceptions if e["exception_type"] == "STALLED_SHIPMENT"]
    orphan_rows = [e for e in exceptions if e["exception_type"] == "ORPHAN_OR_CONFLICT"]

    # Persist run & exceptions atomically while preserving audit workflow state.
    with get_connection(target) as conn:
        conn.execute("DELETE FROM reconciliation_runs")
        conn.execute("DELETE FROM exceptions")
        conn.execute(
            """
            INSERT INTO reconciliation_runs (
                run_id, as_of_utc, created_at,
                total_orders, total_tracking_events, total_invoices,
                total_quarantined_open, total_exceptions, total_at_risk_cents,
                sla_breach_count, sla_breach_rate_pct,
                overcharge_count, overcharge_total_cents,
                stalled_count, orphan_conflict_count
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                as_of_utc,
                now_iso,
                len(erp_rows),
                len(trk_rows),
                len(inv_rows),
                open_quarantine,
                len(exceptions),
                total_at_risk_cents,
                sla_breach_orders,
                sla_breach_rate_pct,
                len(overcharge_rows),
                overcharge_total_cents,
                len(stalled_rows),
                len(orphan_rows),
            ),
        )
        conn.executemany(
            """
            INSERT INTO exceptions (
                exception_id, run_id, order_id, exception_type, sub_type,
                carrier, customer_tier, customer_name, severity,
                dollar_impact_cents, contracted_amount_cents, invoiced_amount_cents,
                promised_delivery_utc, actual_or_latest_ts_utc, delay_or_stall_hours,
                related_record_id, summary, root_cause_note, recommended_fix, created_at
            )
            VALUES (
                :exception_id, :run_id, :order_id, :exception_type, :sub_type,
                :carrier, :customer_tier, :customer_name, :severity,
                :dollar_impact_cents, :contracted_amount_cents, :invoiced_amount_cents,
                :promised_delivery_utc, :actual_or_latest_ts_utc, :delay_or_stall_hours,
                :related_record_id, :summary, :root_cause_note, :recommended_fix, :created_at
            )
            """,
            exceptions,
        )
        # Initialize workflow status only for brand-new exceptions so existing
        # user audit actions persist cleanly across re-reconciliation runs.
        for exc in exceptions:
            conn.execute(
                """
                INSERT OR IGNORE INTO exception_status (
                    exception_id, current_status, updated_at, updated_by, last_note
                )
                VALUES (?, 'OPEN', ?, 'system', '')
                """,
                (exc["exception_id"], now_iso),
            )
        conn.commit()

    return get_reconciliation_summary(db_path=target)


def get_reconciliation_summary(db_path: Path | str | None = None) -> dict[str, Any]:
    """Read exact aggregated metrics directly from SQLite."""
    target = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    with get_connection(target) as conn:
        run_row = conn.execute("SELECT * FROM reconciliation_runs LIMIT 1").fetchone()
        if run_row is None:
            raise RuntimeError("No reconciliation run found. Execute run_reconciliation() first.")
        run = dict(run_row)

        by_type_rows = conn.execute(
            """
            SELECT exception_type,
                   COUNT(*) AS exception_count,
                   SUM(dollar_impact_cents) AS total_cents
            FROM exceptions
            GROUP BY exception_type
            ORDER BY total_cents DESC, exception_type
            """
        ).fetchall()

        by_carrier_rows = conn.execute(
            """
            SELECT carrier,
                   COUNT(*) AS exception_count,
                   SUM(dollar_impact_cents) AS total_cents
            FROM exceptions
            GROUP BY carrier
            ORDER BY total_cents DESC, carrier
            """
        ).fetchall()

        by_tier_rows = conn.execute(
            """
            SELECT customer_tier,
                   COUNT(*) AS exception_count,
                   SUM(CASE WHEN exception_type = 'SLA_BREACH' THEN 1 ELSE 0 END) AS sla_breaches,
                   SUM(dollar_impact_cents) AS total_cents
            FROM exceptions
            GROUP BY customer_tier
            ORDER BY total_cents DESC, customer_tier
            """
        ).fetchall()

        all_exc = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exceptions ORDER BY dollar_impact_cents DESC, exception_id"
            ).fetchall()
        ]

        q_count_open = conn.execute(
            "SELECT COUNT(*) FROM quarantine WHERE status = 'OPEN'"
        ).fetchone()[0]
        q_count_replayed = conn.execute(
            "SELECT COUNT(*) FROM quarantine WHERE status = 'REPLAYED'"
        ).fetchone()[0]

    # Build top-3 fixes ranked purely by exact SUM(dollar_impact_cents).
    fix_buckets: dict[str, dict[str, Any]] = {}
    for exc in all_exc:
        fix_id, fix_title = _fix_bucket_for_exception(exc)
        bucket = fix_buckets.setdefault(
            fix_id,
            {
                "fix_id": fix_id,
                "title": fix_title,
                "exception_count": 0,
                "dollar_impact_cents": 0,
                "carriers": set(),
                "carrier_cents": defaultdict(int),
                "order_ids": [],
            },
        )
        bucket["exception_count"] += 1
        bucket["dollar_impact_cents"] += int(exc["dollar_impact_cents"])
        bucket["carriers"].add(exc["carrier"])
        bucket["carrier_cents"][exc["carrier"]] += int(exc["dollar_impact_cents"])
        if exc["order_id"] not in bucket["order_ids"]:
            bucket["order_ids"].append(exc["order_id"])

    ranked_fixes = sorted(
        fix_buckets.values(),
        key=lambda item: (-item["dollar_impact_cents"], -item["exception_count"], item["fix_id"]),
    )
    top_3_fixes = [
        {
            "rank": idx + 1,
            "fix_id": f["fix_id"],
            "title": f["title"],
            "exception_count": f["exception_count"],
            "dollar_impact_cents": f["dollar_impact_cents"],
            "dollar_impact_usd": format_usd(f["dollar_impact_cents"]),
            "share_of_total_pct": round(
                (f["dollar_impact_cents"] / run["total_at_risk_cents"]) * 100.0, 1
            )
            if run["total_at_risk_cents"]
            else 0.0,
            "carriers": sorted(f["carriers"]),
            "carrier_breakdown": [
                {
                    "carrier": c,
                    "dollar_impact_cents": int(val),
                    "dollar_impact_usd": format_usd(int(val)),
                }
                for c, val in sorted(f["carrier_cents"].items(), key=lambda kv: (-kv[1], kv[0]))
            ],
            "sample_order_ids": f["order_ids"][:5],
        }
        for idx, f in enumerate(ranked_fixes[:3])
    ]

    by_exception_type = [
        {
            "exception_type": r["exception_type"],
            "label": EXCEPTION_LABELS.get(r["exception_type"], r["exception_type"]),
            "count": int(r["exception_count"]),
            "dollar_impact_cents": int(r["total_cents"]),
            "dollar_impact_usd": format_usd(int(r["total_cents"])),
        }
        for r in by_type_rows
    ]
    by_carrier = [
        {
            "carrier": r["carrier"],
            "carrier_name": CARRIERS.get(r["carrier"], {}).get("name", r["carrier"]),
            "count": int(r["exception_count"]),
            "dollar_impact_cents": int(r["total_cents"]),
            "dollar_impact_usd": format_usd(int(r["total_cents"])),
        }
        for r in by_carrier_rows
    ]
    by_tier = [
        {
            "customer_tier": r["customer_tier"],
            "count": int(r["exception_count"]),
            "sla_breaches": int(r["sla_breaches"]),
            "dollar_impact_cents": int(r["total_cents"]),
            "dollar_impact_usd": format_usd(int(r["total_cents"])),
        }
        for r in by_tier_rows
    ]

    return {
        "run_id": run["run_id"],
        "as_of_utc": run["as_of_utc"],
        "total_orders": int(run["total_orders"]),
        "total_tracking_events": int(run["total_tracking_events"]),
        "total_invoices": int(run["total_invoices"]),
        "total_quarantined_open": int(q_count_open),
        "total_quarantined_replayed": int(q_count_replayed),
        "total_exceptions": int(run["total_exceptions"]),
        "total_at_risk_cents": int(run["total_at_risk_cents"]),
        "total_at_risk_usd": format_usd(int(run["total_at_risk_cents"])),
        "sla_breach_count": int(run["sla_breach_count"]),
        "sla_breach_rate_pct": float(run["sla_breach_rate_pct"]),
        "overcharge_count": int(run["overcharge_count"]),
        "overcharge_total_cents": int(run["overcharge_total_cents"]),
        "overcharge_total_usd": format_usd(int(run["overcharge_total_cents"])),
        "stalled_count": int(run["stalled_count"]),
        "orphan_conflict_count": int(run["orphan_conflict_count"]),
        "by_exception_type": by_exception_type,
        "by_carrier": by_carrier,
        "by_tier": by_tier,
        "top_3_fixes": top_3_fixes,
        "top_3_exceptions": all_exc[:3],
    }


def export_summary_json(summary: dict[str, Any], out_path: Path) -> Path:
    """Write reconciliation summary JSON to reports directory."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return out_path
