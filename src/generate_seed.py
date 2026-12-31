"""Deterministic generator for SwiftShip Logistics messy seed datasets.

Produces:
- data/seed/carrier_contracts.json
- data/seed/erp_orders.csv          (67 rows: 60 valid, 3 exact dups, 4 bad/quarantined)
- data/seed/tracking_events.json    (215+ events: out-of-order, dup event_ids, orphans, bad/quarantined)
- data/seed/billing_invoices.json   (70+ invoices: mixed currencies, rounding, dup IDs,
                                     distinct dup invoices, overcharges, cancelled bills,
                                     orphans, bad/quarantined)
"""

from __future__ import annotations

import csv
import json
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.config import (
    CARRIERS,
    CONTRACTS_SEED_FILE,
    DEFAULT_AS_OF_UTC,
    DEFAULT_FX_RATES_TO_USD,
    ERP_SEED_FILE,
    INVOICE_SEED_FILE,
    SEED_DIR,
    STALL_RESERVE_RATES,
    STALL_THRESHOLD_HOURS,
    SLA_PENALTY_MIN_CENTS,
    SLA_PENALTY_RATES,
    TRACKING_SEED_FILE,
)

CUSTOMERS = [
    ("Meridian Industrial", "ops@meridian-ind.example", "Enterprise"),
    ("ApexBio Labs", "supply@apexbio.example", "Enterprise"),
    ("Northgate Retail", "logistics@northgate.example", "Enterprise"),
    ("Solis MedTech", "receiving@solismed.example", "Enterprise"),
    ("Harborline Parts", "orders@harborline.example", "Enterprise"),
    ("Cedar & Co.", "team@cedarco.example", "Standard"),
    ("BrightPath Office", "buyer@brightpath.example", "Standard"),
    ("Redwood Apparel", "ops@redwoodapparel.example", "Standard"),
    ("Keystone Hardware", "shipping@keystonehw.example", "Standard"),
    ("Bluefin Foods", "dock@bluefinfoods.example", "Standard"),
    ("Granite Goods", "dispatch@granitegoods.example", "Standard"),
    ("Prairie Supply", "hello@prairiesupply.example", "Standard"),
]

ROUTES = [
    ("Chicago, IL", "Newark, NJ"),
    ("Dallas, TX", "Atlanta, GA"),
    ("Los Angeles, CA", "Seattle, WA"),
    ("Houston, TX", "Miami, FL"),
    ("Denver, CO", "Phoenix, AZ"),
    ("Boston, MA", "Detroit, MI"),
    ("Memphis, TN", "Columbus, OH"),
    ("Portland, OR", "Salt Lake City, UT"),
]


def _fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_mixed_date(dt: datetime, style_idx: int) -> str:
    """Format a datetime across realistic mixed ERP date styles."""
    style = style_idx % 5
    if style == 0:
        return dt.strftime("%Y-%m-%d")
    if style == 1:
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    if style == 2:
        return dt.strftime("%d/%m/%Y")
    if style == 3:
        return dt.strftime("%b %d, %Y")
    return dt.strftime("%Y/%m/%d")


def _usd_from_cents(cents: int) -> str:
    dollars = Decimal(cents) / Decimal(100)
    return f"{dollars.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"


def _foreign_amount(usd_cents: int, currency: str) -> str:
    rate = DEFAULT_FX_RATES_TO_USD[currency]
    local_val = (Decimal(usd_cents) / Decimal(100)) / rate
    return f"{local_val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"


def build_seed_payloads(seed: int = 20261231) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Build deterministic messy payloads in memory without mutating disk."""
    rng = random.Random(seed)
    as_of = datetime.fromisoformat(DEFAULT_AS_OF_UTC.replace("Z", "+00:00"))

    contracts = {
        "as_of_utc": DEFAULT_AS_OF_UTC,
        "fx_rates_effective_date": "2026-12-31",
        "assumptions_note": (
            "SLA penalty %, stall reserve %, and flat conflict/investigation fees are "
            "illustrative configured assumptions pending Week 2 carrier MSA confirmation."
        ),
        "stall_threshold_hours": STALL_THRESHOLD_HOURS,
        "fx_rates_to_usd": {k: str(v) for k, v in DEFAULT_FX_RATES_TO_USD.items()},
        "sla_penalty_rates": {k: str(v) for k, v in SLA_PENALTY_RATES.items()},
        "sla_penalty_min_usd": {k: _usd_from_cents(v) for k, v in SLA_PENALTY_MIN_CENTS.items()},
        "stall_reserve_rates": {k: str(v) for k, v in STALL_RESERVE_RATES.items()},
        "carriers": CARRIERS,
    }

    erp_rows: list[dict[str, Any]] = []
    tracking_events: list[dict[str, Any]] = []
    invoices: list[dict[str, Any]] = []

    evt_seq = 1
    inv_seq = 1

    def next_evt_id() -> str:
        nonlocal evt_seq
        val = f"EVT-{evt_seq:04d}"
        evt_seq += 1
        return val

    def next_inv_id(suffix: str = "") -> str:
        nonlocal inv_seq
        val = f"INV-{inv_seq:04d}{suffix}"
        inv_seq += 1
        return val

    def add_tracking_chain(
        order_id: str,
        carrier: str,
        pickup_dt: datetime,
        origin: str,
        dest: str,
        *,
        delivered_dt: datetime | None = None,
        stop_at_status: str | None = None,
        delayed: bool = False,
        last_update_dt: datetime | None = None,
        invert_clock: bool = False,
    ) -> None:
        if invert_clock:
            # Corrupt carrier clock: Delivered timestamp occurs before PickedUp!
            t_deliv = pickup_dt - timedelta(hours=6)
            tracking_events.append({
                "event_id": next_evt_id(),
                "order_id": order_id,
                "carrier": carrier,
                "status": "PickedUp",
                "event_ts": _fmt_iso(pickup_dt),
                "received_ts": _fmt_iso(pickup_dt + timedelta(minutes=15)),
                "location": origin,
                "notes": "Carrier scan picked up",
            })
            tracking_events.append({
                "event_id": next_evt_id(),
                "order_id": order_id,
                "carrier": carrier,
                "status": "Delivered",
                "event_ts": _fmt_iso(t_deliv),
                "received_ts": _fmt_iso(pickup_dt + timedelta(hours=10)),
                "location": dest,
                "notes": "Device clock skew suspected",
            })
            return

        if delivered_dt is not None:
            total_hrs = max(12.0, (delivered_dt - pickup_dt).total_seconds() / 3600.0)
            steps = [
                ("PickedUp", pickup_dt, origin, "Shipment picked up"),
                ("InTransit", pickup_dt + timedelta(hours=total_hrs * 0.35), "Regional Hub", "Departed sort facility"),
            ]
            if delayed:
                steps.append(
                    ("Delayed", pickup_dt + timedelta(hours=total_hrs * 0.62), "Transfer Hub", "Hub backlog delay")
                )
            steps.extend([
                ("OutForDelivery", pickup_dt + timedelta(hours=total_hrs * 0.85), dest, "Loaded on local van"),
                ("Delivered", delivered_dt, dest, "Signed proof of delivery"),
            ])
            for st, ts, loc, note in steps:
                lag = timedelta(minutes=rng.randint(5, 180))
                tracking_events.append({
                    "event_id": next_evt_id(),
                    "order_id": order_id,
                    "carrier": carrier,
                    "status": st,
                    "event_ts": _fmt_iso(ts),
                    "received_ts": _fmt_iso(ts + lag),
                    "location": loc,
                    "notes": note,
                })
            return

        # Still in transit (either stalled or overdue undelivered)
        last_ts = last_update_dt or (pickup_dt + timedelta(hours=18))
        mid_ts = pickup_dt + (last_ts - pickup_dt) * 0.5
        final_status = stop_at_status or "InTransit"
        tracking_events.append({
            "event_id": next_evt_id(),
            "order_id": order_id,
            "carrier": carrier,
            "status": "PickedUp",
            "event_ts": _fmt_iso(pickup_dt),
            "received_ts": _fmt_iso(pickup_dt + timedelta(minutes=20)),
            "location": origin,
            "notes": "Shipment picked up",
        })
        if final_status != "PickedUp":
            tracking_events.append({
                "event_id": next_evt_id(),
                "order_id": order_id,
                "carrier": carrier,
                "status": "InTransit",
                "event_ts": _fmt_iso(mid_ts),
                "received_ts": _fmt_iso(mid_ts + timedelta(minutes=30)),
                "location": "Midwest Sort Center",
                "notes": "In transit scan",
            })
        if final_status in {"Delayed", "OutForDelivery"}:
            tracking_events.append({
                "event_id": next_evt_id(),
                "order_id": order_id,
                "carrier": carrier,
                "status": final_status,
                "event_ts": _fmt_iso(last_ts),
                "received_ts": _fmt_iso(last_ts + timedelta(minutes=45)),
                "location": "Regional Transfer Hub",
                "notes": "Awaiting carrier scan" if final_status == "Delayed" else "Out for local delivery",
            })

    def add_erp_order(
        order_id: str,
        cust_idx: int,
        carrier: str,
        order_dt: datetime,
        promised_dt: datetime,
        order_val_usd: int,
        contracted_usd: int,
        erp_status: str,
        style_idx: int,
        route_idx: int,
    ) -> dict[str, Any]:
        cust_name, cust_email, tier = CUSTOMERS[cust_idx % len(CUSTOMERS)]
        origin, dest = ROUTES[route_idx % len(ROUTES)]
        row = {
            "order_id": order_id,
            "customer_name": cust_name,
            "customer_email": cust_email,
            "customer_tier": tier,
            "carrier": carrier,
            "order_date": _fmt_mixed_date(order_dt, style_idx),
            "promised_delivery_date": _fmt_mixed_date(promised_dt, style_idx + 1),
            "order_value": f"${order_val_usd:,.2f}" if style_idx % 3 == 0 else f"{order_val_usd:.2f}",
            "contracted_amount": f"{contracted_usd:.2f}",
            "erp_status": erp_status,
            "origin_city": origin,
            "dest_city": dest,
        }
        erp_rows.append(row)
        return row

    def add_invoice(
        order_id: str,
        carrier: str,
        amount_usd_cents: int,
        inv_dt: datetime,
        *,
        charge_type: str = "FREIGHT",
        currency: str = "USD",
        inline_symbol: bool = False,
        euro_decimal: bool = False,
        notes: str = "",
        suffix: str = "",
    ) -> dict[str, Any]:
        if currency == "USD":
            raw_amt = f"${_usd_from_cents(amount_usd_cents)}" if inline_symbol else _usd_from_cents(amount_usd_cents)
            cur_field = "" if inline_symbol else "USD"
        else:
            local = _foreign_amount(amount_usd_cents, currency)
            if euro_decimal and currency == "EUR":
                sym = "€"
                raw_amt = f"{sym}{local.replace('.', ',')}" if inline_symbol else local.replace(".", ",")
                cur_field = "" if inline_symbol else "EUR"
            else:
                sym_map = {"EUR": "€", "GBP": "£", "CAD": "CA$", "INR": "₹"}
                raw_amt = f"{sym_map[currency]}{local}" if inline_symbol else local
                cur_field = "" if inline_symbol else currency
        inv = {
            "invoice_id": next_inv_id(suffix),
            "order_id": order_id,
            "carrier": carrier,
            "charge_type": charge_type,
            "invoice_date": _fmt_mixed_date(inv_dt, inv_seq),
            "currency": cur_field,
            "amount": raw_amt,
            "notes": notes,
        }
        invoices.append(inv)
        return inv

    # ------------------------------------------------------------------
    # Group 1: 22 Healthy on-time delivered orders (ORD-1001 .. ORD-1022)
    # Include slight rounding differences (<= $4.00) to verify tolerance.
    # ------------------------------------------------------------------
    carrier_cycle = ["APEX", "METRO", "NORTH", "VORTEX"]
    for i in range(1, 23):
        oid = f"ORD-{1000 + i}"
        carrier = carrier_cycle[(i - 1) % 4]
        order_dt = as_of - timedelta(days=20 - (i % 10), hours=10)
        promised_dt = order_dt + timedelta(days=4, hours=13, minutes=59)
        delivered_dt = order_dt + timedelta(days=3, hours=rng.randint(2, 16))
        val_usd = 1800 + i * 190
        contracted = 180 + (i % 6) * 35
        row = add_erp_order(oid, i, carrier, order_dt, promised_dt, val_usd, contracted, "DELIVERED", i, i)
        origin, dest = row["origin_city"], row["dest_city"]
        add_tracking_chain(oid, carrier, order_dt + timedelta(hours=6), origin, dest, delivered_dt=delivered_dt)

        rounding_cents = [0, 125, 290, 0, 380, 0][i % 6]
        ccy = ["USD", "USD", "USD", "EUR", "CAD", "GBP"][i % 6]
        add_invoice(
            oid,
            carrier,
            contracted * 100 + rounding_cents,
            delivered_dt + timedelta(days=1),
            currency=ccy,
            inline_symbol=(i % 2 == 0),
            euro_decimal=(ccy == "EUR" and i % 3 == 0),
            notes="Standard freight billing" + (" (minor FX rounding)" if rounding_cents else ""),
        )

    # ------------------------------------------------------------------
    # Group 2: 12 SLA breach orders (ORD-1023 .. ORD-1034)
    # Heavy concentration on APEX (Enterprise) & METRO to make top 3 clear.
    # ------------------------------------------------------------------
    sla_specs = [
        # (cust_idx, carrier, order_val_usd, contracted, late_hours, still_undelivered)
        (0, "APEX", 12400, 480, 42, False),     # Enterprise: $1,860.00 penalty!
        (1, "APEX", 10800, 440, 31, False),     # Enterprise: $1,620.00 penalty!
        (2, "APEX", 8600, 390, 56, True),       # Enterprise overdue & still undelivered: $1,290.00!
        (3, "APEX", 7200, 360, 29, False),      # Enterprise: $1,080.00
        (4, "METRO", 6800, 310, 38, False),     # Enterprise: $1,020.00
        (0, "METRO", 5400, 290, 24, False),     # Enterprise: $810.00
        (5, "METRO", 3200, 240, 36, True),      # Standard overdue & undelivered: $256.00
        (6, "NORTH", 2900, 210, 19, False),     # Standard: $232.00
        (7, "NORTH", 4100, 250, 27, False),     # Standard: $328.00
        (8, "VORTEX", 2400, 195, 16, False),    # Standard: $192.00
        (9, "APEX", 3600, 230, 33, False),      # Standard: $288.00
        (10, "METRO", 2800, 200, 21, False),    # Standard: $224.00
    ]
    for offset, (cidx, carrier, val_usd, contracted, late_hrs, undelivered) in enumerate(sla_specs, start=23):
        oid = f"ORD-{1000 + offset}"
        # Keep promised date cleanly at end-of-day UTC for predictable breach hours
        promised_dt = (as_of - timedelta(days=4 - (offset % 3))).replace(hour=23, minute=59, second=59, microsecond=0)
        if undelivered:
            promised_dt = (as_of - timedelta(hours=late_hrs)).replace(minute=0, second=0, microsecond=0)
        order_dt = promised_dt - timedelta(days=4)
        row = add_erp_order(
            oid,
            cidx,
            carrier,
            order_dt,
            promised_dt,
            val_usd,
            contracted,
            "IN_TRANSIT" if undelivered else "DELIVERED",
            offset,
            offset,
        )
        # Note: ERP mixed dates without time default to end-of-day (23:59:59Z) for promised_delivery_date.
        # Use ISO timestamp for undelivered exact breach hour parity.
        if undelivered:
            row["promised_delivery_date"] = _fmt_iso(promised_dt)
            add_tracking_chain(
                oid,
                carrier,
                order_dt + timedelta(hours=5),
                row["origin_city"],
                row["dest_city"],
                stop_at_status="Delayed",
                last_update_dt=as_of - timedelta(hours=60),  # Also stalled operationally!
            )
            add_invoice(oid, carrier, contracted * 100, order_dt + timedelta(days=1), notes="Freight billed upfront")
        else:
            delivered_dt = promised_dt + timedelta(hours=late_hrs)
            # Ensure date is before as_of; if not, shift earlier.
            if delivered_dt > as_of:
                shift = timedelta(days=3)
                order_dt -= shift
                promised_dt -= shift
                delivered_dt -= shift
                row["order_date"] = _fmt_mixed_date(order_dt, offset)
                row["promised_delivery_date"] = _fmt_iso(promised_dt)
            else:
                row["promised_delivery_date"] = _fmt_iso(promised_dt)
            add_tracking_chain(
                oid,
                carrier,
                order_dt + timedelta(hours=6),
                row["origin_city"],
                row["dest_city"],
                delivered_dt=delivered_dt,
                delayed=True,
            )
            add_invoice(oid, carrier, contracted * 100, delivered_dt + timedelta(hours=12), notes="Late delivery freight")

    # ------------------------------------------------------------------
    # Group 3: 6 Stalled-in-transit orders STILL before promised window
    # (ORD-1035 .. ORD-1040) -> pure STALLED_SHIPMENT (>48h silent).
    # ------------------------------------------------------------------
    stall_specs = [
        (0, "NORTH", 4800, 260, 74, "InTransit"),   # Ent: $480.00 reserve
        (1, "VORTEX", 3900, 230, 62, "Delayed"),    # Ent: $390.00 reserve
        (5, "APEX", 2600, 210, 58, "InTransit"),    # Std: $130.00 reserve
        (6, "METRO", 2200, 195, 81, "Delayed"),     # Std: $110.00 reserve
        (7, "NORTH", 3100, 220, 55, "InTransit"),   # Std: $155.00 reserve
        (8, "VORTEX", 1900, 175, 96, "InTransit"),  # Std: $95.00 reserve
    ]
    for offset, (cidx, carrier, val_usd, contracted, silent_hrs, st) in enumerate(stall_specs, start=35):
        oid = f"ORD-{1000 + offset}"
        last_update = as_of - timedelta(hours=silent_hrs)
        order_dt = last_update - timedelta(days=2)
        promised_dt = as_of + timedelta(days=2)  # Still within promised window!
        row = add_erp_order(oid, cidx, carrier, order_dt, promised_dt, val_usd, contracted, "IN_TRANSIT", offset, offset)
        row["promised_delivery_date"] = _fmt_iso(promised_dt)
        add_tracking_chain(
            oid,
            carrier,
            order_dt + timedelta(hours=4),
            row["origin_city"],
            row["dest_city"],
            stop_at_status=st,
            last_update_dt=last_update,
        )
        add_invoice(oid, carrier, contracted * 100, order_dt + timedelta(days=1), notes="Pre-billed in-transit freight")

    # ------------------------------------------------------------------
    # Group 4: 8 Rate overcharge orders (ORD-1041 .. ORD-1048)
    # Including mixed currencies (EUR, GBP, INR, CAD) & European decimals.
    # ------------------------------------------------------------------
    overcharge_specs = [
        # (cidx, carrier, val_usd, contracted_usd, invoiced_usd_cents, ccy, inline, euro_dec, note)
        (0, "METRO", 6200, 320, 129500, "USD", True, False, "Unapproved peak-season surcharge"),
        (1, "METRO", 5400, 280, 96500, "EUR", True, True, "Dimensional weight miscalculation"),
        (2, "APEX", 7800, 410, 118000, "GBP", False, False, "Cross-dock handling billed twice on same line"),
        (3, "NORTH", 4600, 260, 74250, "CAD", True, False, "Wrong zone tariff applied"),
        (4, "VORTEX", 3800, 225, 61000, "INR", False, False, "Uncontracted fuel multiplier"),
        (5, "METRO", 3100, 240, 56000, "USD", False, False, "Re-delivery fee with no failed attempt"),
        (6, "APEX", 2700, 190, 42500, "EUR", False, True, "Accessorial fee outside MSA"),
        (7, "NORTH", 2500, 175, 31500, "USD", True, False, "Manual rate-card override"),
    ]
    for offset, (cidx, carrier, val_usd, contracted, inv_cents, ccy, inline, euro_dec, note) in enumerate(overcharge_specs, start=41):
        oid = f"ORD-{1000 + offset}"
        order_dt = as_of - timedelta(days=15 - (offset % 5))
        promised_dt = order_dt + timedelta(days=4)
        delivered_dt = order_dt + timedelta(days=3)
        row = add_erp_order(oid, cidx, carrier, order_dt, promised_dt, val_usd, contracted, "DELIVERED", offset, offset)
        add_tracking_chain(oid, carrier, order_dt + timedelta(hours=5), row["origin_city"], row["dest_city"], delivered_dt=delivered_dt)
        add_invoice(
            oid,
            carrier,
            inv_cents,
            delivered_dt + timedelta(days=1),
            currency=ccy,
            inline_symbol=inline,
            euro_decimal=euro_dec,
            notes=note,
        )

    # ------------------------------------------------------------------
    # Group 5: 3 Cancelled orders STILL billed (ORD-1049 .. ORD-1051)
    # ------------------------------------------------------------------
    cancelled_billed_specs = [
        (0, "METRO", 5200, 390, 48500, "Cancelled before pickup; billed anyway"),
        (2, "APEX", 6100, 440, 56000, "Order cancelled in ERP; carrier invoiced full lane"),
        (6, "VORTEX", 2400, 210, 24500, "Customer cancelled; billing feed never reversed"),
    ]
    for offset, (cidx, carrier, val_usd, contracted, inv_cents, note) in enumerate(cancelled_billed_specs, start=49):
        oid = f"ORD-{1000 + offset}"
        order_dt = as_of - timedelta(days=12 - (offset % 3))
        promised_dt = order_dt + timedelta(days=4)
        add_erp_order(oid, cidx, carrier, order_dt, promised_dt, val_usd, contracted, "CANCELLED", offset, offset)
        add_invoice(oid, carrier, inv_cents, order_dt + timedelta(days=2), notes=note)

    # ------------------------------------------------------------------
    # Group 6: 3 Cancelled orders unbilled (ORD-1052 .. ORD-1054)
    # ORD-1052 has a Delivered tracking scan -> STATUS_CONFLICT!
    # ------------------------------------------------------------------
    for offset, (cidx, carrier, val_usd, contracted) in enumerate(
        [(5, "NORTH", 2100, 180), (7, "APEX", 1950, 165), (8, "METRO", 1600, 150)], start=52
    ):
        oid = f"ORD-{1000 + offset}"
        order_dt = as_of - timedelta(days=11)
        promised_dt = order_dt + timedelta(days=4)
        row = add_erp_order(oid, cidx, carrier, order_dt, promised_dt, val_usd, contracted, "CANCELLED", offset, offset)
        if oid == "ORD-1052":
            add_tracking_chain(
                oid,
                carrier,
                order_dt + timedelta(hours=6),
                row["origin_city"],
                row["dest_city"],
                delivered_dt=order_dt + timedelta(days=2, hours=14),
            )

    # ------------------------------------------------------------------
    # Group 7: 4 Orders with DISTINCT duplicate invoices (ORD-1055 .. ORD-1058)
    # Different invoice_id billing the same order_id for FREIGHT!
    # ------------------------------------------------------------------
    dup_inv_specs = [
        (0, "APEX", 6500, 420),
        (1, "METRO", 4900, 340),
        (4, "NORTH", 3700, 290),
        (5, "VORTEX", 2800, 235),
    ]
    for offset, (cidx, carrier, val_usd, contracted) in enumerate(dup_inv_specs, start=55):
        oid = f"ORD-{1000 + offset}"
        order_dt = as_of - timedelta(days=14)
        promised_dt = order_dt + timedelta(days=4)
        delivered_dt = order_dt + timedelta(days=3)
        row = add_erp_order(oid, cidx, carrier, order_dt, promised_dt, val_usd, contracted, "DELIVERED", offset, offset)
        add_tracking_chain(oid, carrier, order_dt + timedelta(hours=4), row["origin_city"], row["dest_city"], delivered_dt=delivered_dt)
        add_invoice(oid, carrier, contracted * 100, delivered_dt + timedelta(days=1), notes="Original freight invoice")
        add_invoice(
            oid,
            carrier,
            contracted * 100,
            delivered_dt + timedelta(days=2),
            notes="Duplicate re-billing under new invoice ID",
            suffix="B",
        )

    # ------------------------------------------------------------------
    # Group 8: 2 Status-conflict orders (ORD-1059, ORD-1060)
    # ORD-1059: Delivered timestamp earlier than PickedUp (clock skew)
    # ORD-1060: Delivered cleanly, yet billed a REFUND_CLAIM ("Lost in transit")
    # ------------------------------------------------------------------
    oid_59 = "ORD-1059"
    dt_59 = as_of - timedelta(days=8)
    r59 = add_erp_order(oid_59, 9, "NORTH", dt_59, dt_59 + timedelta(days=4), 3100, 240, "DELIVERED", 59, 1)
    add_tracking_chain(oid_59, "NORTH", dt_59 + timedelta(hours=10), r59["origin_city"], r59["dest_city"], invert_clock=True)
    add_invoice(oid_59, "NORTH", 24000, dt_59 + timedelta(days=3), notes="Standard invoice (carrier clock skewed)")

    oid_60 = "ORD-1060"
    dt_60 = as_of - timedelta(days=9)
    r60 = add_erp_order(oid_60, 11, "VORTEX", dt_60, dt_60 + timedelta(days=4), 2750, 215, "DELIVERED", 60, 2)
    add_tracking_chain(
        oid_60, "VORTEX", dt_60 + timedelta(hours=6), r60["origin_city"], r60["dest_city"], delivered_dt=dt_60 + timedelta(days=3)
    )
    add_invoice(oid_60, "VORTEX", 21500, dt_60 + timedelta(days=3, hours=12), notes="Original freight invoice")
    add_invoice(
        oid_60,
        "VORTEX",
        68000,
        dt_60 + timedelta(days=5),
        charge_type="REFUND_CLAIM",
        notes="Customer refund claim filed as lost-in-transit despite POD",
    )

    # ------------------------------------------------------------------
    # Inject messy Part A faults across all 3 sources
    # ------------------------------------------------------------------
    # 1) ERP exact duplicate rows (3 rows -> deduplicated at ingest)
    erp_rows.extend([dict(erp_rows[0]), dict(erp_rows[10]), dict(erp_rows[25])])

    # 2) ERP malformed rows (4 rows -> quarantined at ingest)
    erp_rows.extend([
        {
            "order_id": "ORD-BAD-1",
            "customer_name": "TestCorrupt Logistics",
            "customer_email": "bad@example.com",
            "customer_tier": "Enterprise",
            "carrier": "",  # Missing carrier code
            "order_date": "2026-12-18",
            "promised_delivery_date": "2026-12-22",
            "order_value": "4500.00",
            "contracted_amount": "320.00",
            "erp_status": "IN_TRANSIT",
            "origin_city": "Chicago, IL",
            "dest_city": "Boston, MA",
        },
        {
            "order_id": "ORD-BAD-2",
            "customer_name": "BrokenDate Corp",
            "customer_email": "bd@example.com",
            "customer_tier": "Standard",
            "carrier": "METRO",
            "order_date": "2026-12-19",
            "promised_delivery_date": "TBD",  # Unreadable date
            "order_value": "1900.00",
            "contracted_amount": "175.00",
            "erp_status": "OPEN",
            "origin_city": "Dallas, TX",
            "dest_city": "Denver, CO",
        },
        {
            "order_id": "ORD-BAD-3",
            "customer_name": "NegVal Supply",
            "customer_email": "nv@example.com",
            "customer_tier": "Standard",
            "carrier": "NORTH",
            "order_date": "2026-12-17",
            "promised_delivery_date": "2026-12-21",
            "order_value": "-450.00",  # Negative amount
            "contracted_amount": "150.00",
            "erp_status": "OPEN",
            "origin_city": "Austin, TX",
            "dest_city": "Miami, FL",
        },
        {
            "order_id": "",  # Missing order_id
            "customer_name": "Ghost Row LLC",
            "customer_email": "ghost@example.com",
            "customer_tier": "Standard",
            "carrier": "VORTEX",
            "order_date": "2026-12-16",
            "promised_delivery_date": "2026-12-20",
            "order_value": "980.00",
            "contracted_amount": "120.00",
            "erp_status": "OPEN",
            "origin_city": "Seattle, WA",
            "dest_city": "Boise, ID",
        },
    ])

    # 3) Tracking orphan events (3 unknown order IDs -> ORPHAN_TRACKING)
    orphan_tracking_specs = [
        ("ORD-9901", "APEX", "InTransit", as_of - timedelta(days=3)),
        ("ORD-9901", "APEX", "Delivered", as_of - timedelta(days=2)),
        ("ORD-9902", "METRO", "PickedUp", as_of - timedelta(days=4)),
        ("ORD-9903", "VORTEX", "Delayed", as_of - timedelta(days=1, hours=12)),
    ]
    for oid, carrier, status, ts in orphan_tracking_specs:
        tracking_events.append({
            "event_id": next_evt_id(),
            "order_id": oid,
            "carrier": carrier,
            "status": status,
            "event_ts": _fmt_iso(ts),
            "received_ts": _fmt_iso(ts + timedelta(minutes=25)),
            "location": "Unmapped Hub",
            "notes": "No matching ERP order found",
        })

    # 4) Duplicate webhook deliveries (12 exact same event_ids)
    dup_indices = [0, 5, 11, 20, 32, 45, 58, 70, 84, 99, 115, 130]
    for idx in dup_indices:
        if idx < len(tracking_events):
            dup_evt = dict(tracking_events[idx])
            dup_evt["received_ts"] = _fmt_iso(as_of - timedelta(hours=1))
            tracking_events.append(dup_evt)

    # 5) Shuffle webhook events so they arrive out of chronological order!
    rng.shuffle(tracking_events)

    # 6) Corrupt tracking events (3 quarantined)
    tracking_events.extend([
        {
            "event_id": "EVT-BAD-01",
            "order_id": "ORD-1002",
            "carrier": "METRO",
            "status": "Teleported",  # Invalid tracking status
            "event_ts": _fmt_iso(as_of - timedelta(days=5)),
            "received_ts": _fmt_iso(as_of - timedelta(days=5)),
            "location": "Unknown",
            "notes": "Corrupt webhook enum",
        },
        {
            "event_id": "EVT-BAD-02",
            "order_id": "ORD-1005",
            "carrier": "APEX",
            "status": "InTransit",
            "event_ts": "not-a-timestamp",  # Unreadable timestamp
            "received_ts": _fmt_iso(as_of - timedelta(days=4)),
            "location": "Chicago, IL",
            "notes": "Malformed date payload",
        },
        {
            "event_id": "",  # Missing event_id
            "order_id": "ORD-1008",
            "carrier": "VORTEX",
            "status": "Delivered",
            "event_ts": _fmt_iso(as_of - timedelta(days=3)),
            "received_ts": _fmt_iso(as_of - timedelta(days=3)),
            "location": "Seattle, WA",
            "notes": "Webhook omitted event_id",
        },
    ])

    # 7) Orphan invoices (2 invoices referencing unknown ERP orders)
    invoices.extend([
        {
            "invoice_id": next_inv_id(),
            "order_id": "ORD-9901",
            "carrier": "APEX",
            "charge_type": "FREIGHT",
            "invoice_date": "2026-12-28",
            "currency": "USD",
            "amount": "$640.00",
            "notes": "Unmatched carrier charge (no ERP order)",
        },
        {
            "invoice_id": next_inv_id(),
            "order_id": "ORD-9999",
            "carrier": "NORTH",
            "charge_type": "FREIGHT",
            "invoice_date": "29/12/2026",
            "currency": "EUR",
            "amount": "450,00",
            "notes": "Foreign-currency invoice with missing ERP order",
        },
    ])

    # 8) Exact duplicate invoice rows (same invoice_id -> deduplicated at ingest)
    for idx in [1, 8, 17, 29, 37]:
        if idx < len(invoices):
            invoices.append(dict(invoices[idx]))

    # 9) Corrupt invoices (3 quarantined)
    invoices.extend([
        {
            "invoice_id": "INV-BAD-01",
            "order_id": "ORD-1003",
            "carrier": "NORTH",
            "charge_type": "FREIGHT",
            "invoice_date": "2026-12-25",
            "currency": "JPY",  # Unsupported currency
            "amount": "54000",
            "notes": "No FX rate configured for JPY",
        },
        {
            "invoice_id": "INV-BAD-02",
            "order_id": "ORD-1004",
            "carrier": "VORTEX",
            "charge_type": "FREIGHT",
            "invoice_date": "2026-12-26",
            "currency": "USD",
            "amount": "-120.00",  # Negative invoice amount
            "notes": "Negative amount without credit-note type",
        },
        {
            "invoice_id": "INV-BAD-03",
            "order_id": "ORD-1006",
            "carrier": "METRO",
            "charge_type": "FREIGHT",
            "invoice_date": "2026-12-27",
            "currency": "USD",
            "amount": "N/A",  # Unreadable monetary value
            "notes": "OCR extraction failed",
        },
    ])

    return contracts, erp_rows, tracking_events, invoices


def write_seed_files(out_dir: Path | None = None, seed: int = 20261231) -> dict[str, int]:
    """Write seed CSV/JSON files to disk and return row counts."""
    target = out_dir or SEED_DIR
    target.mkdir(parents=True, exist_ok=True)
    contracts, erp_rows, tracking_events, invoices = build_seed_payloads(seed=seed)

    contracts_path = target / CONTRACTS_SEED_FILE.name
    erp_path = target / ERP_SEED_FILE.name
    tracking_path = target / TRACKING_SEED_FILE.name
    invoice_path = target / INVOICE_SEED_FILE.name

    contracts_path.write_text(json.dumps(contracts, indent=2), encoding="utf-8")

    fieldnames = [
        "order_id",
        "customer_name",
        "customer_email",
        "customer_tier",
        "carrier",
        "order_date",
        "promised_delivery_date",
        "order_value",
        "contracted_amount",
        "erp_status",
        "origin_city",
        "dest_city",
    ]
    with erp_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(erp_rows)

    tracking_path.write_text(json.dumps(tracking_events, indent=2), encoding="utf-8")
    invoice_path.write_text(json.dumps(invoices, indent=2), encoding="utf-8")

    return {
        "erp_rows": len(erp_rows),
        "tracking_events": len(tracking_events),
        "invoices": len(invoices),
    }


if __name__ == "__main__":
    counts = write_seed_files()
    print(f"Seed files written to {SEED_DIR}: {counts}")
