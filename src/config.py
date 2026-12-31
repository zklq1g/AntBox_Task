"""Central configuration, constants, column aliases, and reference data."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
SEED_DIR = DATA_DIR / "seed"
REPORTS_DIR = ROOT_DIR / "reports"
DEFAULT_DB_PATH = DATA_DIR / "swiftship.db"

ERP_SEED_FILE = SEED_DIR / "erp_orders.csv"
TRACKING_SEED_FILE = SEED_DIR / "tracking_events.json"
INVOICE_SEED_FILE = SEED_DIR / "billing_invoices.json"
CONTRACTS_SEED_FILE = SEED_DIR / "carrier_contracts.json"

# Fixed reference clock so stalled-shipment and SLA metrics are 100% deterministic
# across reruns, tests, and public dashboard visits.
DEFAULT_AS_OF_UTC = "2026-12-31T12:00:00Z"

# Currency FX rates to USD (static, auditable table for reconciliation).
# Effective snapshot date below; replace with date-effective Finance FX feed in production.
FX_RATES_EFFECTIVE_DATE = "2026-12-31"
DEFAULT_FX_RATES_TO_USD: dict[str, Decimal] = {
    "USD": Decimal("1.00"),
    "EUR": Decimal("1.08"),
    "GBP": Decimal("1.27"),
    "CAD": Decimal("0.74"),
    "INR": Decimal("0.012"),
}

CURRENCY_SYMBOLS: dict[str, str] = {
    "$": "USD",
    "US$": "USD",
    "USD": "USD",
    "€": "EUR",
    "EUR": "EUR",
    "£": "GBP",
    "GBP": "GBP",
    "CA$": "CAD",
    "C$": "CAD",
    "CAD": "CAD",
    "₹": "INR",
    "RS": "INR",
    "RS.": "INR",
    "INR": "INR",
}

CARRIERS: dict[str, dict[str, object]] = {
    "APEX": {
        "name": "Apex Freight",
        "contact_email": "billing-disputes@apexfreight.example",
        "sla_tolerance_hours": 0,
        "billing_tolerance_pct": 0.02,
        "billing_tolerance_min_cents": 500,  # $5.00
    },
    "METRO": {
        "name": "MetroXpress",
        "contact_email": "claims@metroxpress.example",
        "sla_tolerance_hours": 0,
        "billing_tolerance_pct": 0.02,
        "billing_tolerance_min_cents": 500,
    },
    "NORTH": {
        "name": "NorthStar Logistics",
        "contact_email": "ar-team@northstarlogistics.example",
        "sla_tolerance_hours": 0,
        "billing_tolerance_pct": 0.02,
        "billing_tolerance_min_cents": 500,
    },
    "VORTEX": {
        "name": "Vortex Courier",
        "contact_email": "disputes@vortexcourier.example",
        "sla_tolerance_hours": 0,
        "billing_tolerance_pct": 0.02,
        "billing_tolerance_min_cents": 500,
    },
}

VALID_TIERS = {"Enterprise", "Standard"}
VALID_ERP_STATUSES = {"OPEN", "IN_TRANSIT", "DELIVERED", "CANCELLED"}
VALID_TRACKING_STATUSES = {
    "PickedUp",
    "InTransit",
    "Delayed",
    "OutForDelivery",
    "Delivered",
}
VALID_CHARGE_TYPES = {"FREIGHT", "REFUND_CLAIM", "SURCHARGE"}

IN_TRANSIT_STATUSES = {"PickedUp", "InTransit", "Delayed", "OutForDelivery"}

# Business rule parameters (all calculations run deterministically in code).
STALL_THRESHOLD_HOURS = 48
SLA_PENALTY_RATES: dict[str, Decimal] = {
    "Enterprise": Decimal("0.15"),
    "Standard": Decimal("0.08"),
}
SLA_PENALTY_MIN_CENTS: dict[str, int] = {
    "Enterprise": 15000,  # $150.00
    "Standard": 5000,     # $50.00
}
STALL_RESERVE_RATES: dict[str, Decimal] = {
    "Enterprise": Decimal("0.10"),
    "Standard": Decimal("0.05"),
}
ORPHAN_TRACKING_INVESTIGATION_CENTS = 7500   # $75.00 per unknown shipment
STATUS_CONFLICT_DISPUTE_CENTS = 5000         # $50.00 audit/handling reserve

# Canonical ERP column aliases so renamed-column feeds map safely without crashing.
ERP_COLUMN_ALIASES: dict[str, str] = {
    "order_id": "order_id",
    "orderid": "order_id",
    "order_ref": "order_id",
    "shipment_id": "order_id",
    "id": "order_id",
    "customer_name": "customer_name",
    "customer": "customer_name",
    "client_name": "customer_name",
    "customer_email": "customer_email",
    "email": "customer_email",
    "customer_tier": "customer_tier",
    "tier": "customer_tier",
    "account_tier": "customer_tier",
    "carrier": "carrier",
    "carrier_code": "carrier",
    "shipper": "carrier",
    "shipper_code": "carrier",
    "order_date": "order_date",
    "created_at": "order_date",
    "ship_date": "order_date",
    "promised_delivery_date": "promised_delivery_date",
    "promised_date": "promised_delivery_date",
    "sla_due_date": "promised_delivery_date",
    "due_date": "promised_delivery_date",
    "order_value": "order_value",
    "order_value_usd": "order_value",
    "order_total": "order_value",
    "value": "order_value",
    "contracted_amount": "contracted_amount",
    "contracted_rate": "contracted_amount",
    "contract_freight": "contracted_amount",
    "rate_usd": "contracted_amount",
    "erp_status": "erp_status",
    "status": "erp_status",
    "order_status": "erp_status",
    "origin_city": "origin_city",
    "origin": "origin_city",
    "dest_city": "dest_city",
    "destination": "dest_city",
}

REQUIRED_ERP_FIELDS = (
    "order_id",
    "customer_name",
    "customer_tier",
    "carrier",
    "order_date",
    "promised_delivery_date",
    "order_value",
    "contracted_amount",
    "erp_status",
)

CARRIER_NAME_TO_CODE: dict[str, str] = {
    code: code for code in CARRIERS
} | {
    str(meta["name"]).upper(): code for code, meta in CARRIERS.items()
} | {
    "APEX FREIGHT": "APEX",
    "APEX_FREIGHT": "APEX",
    "MET": "METRO",
    "METROXPRESS": "METRO",
    "METRO XPRESS": "METRO",
    "NORTHSTAR": "NORTH",
    "NORTHSTAR LOGISTICS": "NORTH",
    "VORTEX COURIER": "VORTEX",
}

EXCEPTION_LABELS: dict[str, str] = {
    "SLA_BREACH": "SLA Breach",
    "BILLING_OVERCHARGE": "Billing Overcharge",
    "STALLED_SHIPMENT": "Stalled Shipment",
    "ORPHAN_OR_CONFLICT": "Orphan or Conflict",
}

AUDIT_ACTIONS = {"APPROVE_DISPUTE", "MARK_RESOLVED", "ESCALATE", "REOPEN"}
