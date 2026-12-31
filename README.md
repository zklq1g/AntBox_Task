# SwiftShip Logistics — 3-System Reconciliation & Leakage Console

A deterministic Forward Deployed Engineer (FDE) pipeline and public Streamlit dashboard that connects **ERP orders**, **carrier tracking webhooks**, and **billing invoices** to catch messy data safely, size exact dollar exposure in code, verify customer/carrier communications against SQLite, and hand operations a clear action plan.

> **Live Dashboard:** https://antboxtask-hmfvhtkk7sbwktzqlfuu8g.streamlit.app/ (public — no login or API key required)

---

## Key Results (Snapshot: `2026-12-31T12:00:00Z`)

Every dollar figure is calculated deterministically in Python/SQL using `Decimal` (`ROUND_HALF_UP`) and stored as **integer cents** in SQLite — zero LLM math and zero double-counting.

| Metric | Exact Value |
| :--- | ---: |
| Valid ERP orders ingested | **60** (67 CSV rows: 3 exact duplicates skipped, 4 quarantined) |
| Valid tracking events ingested | **220** (235 JSON events: 12 duplicate webhooks skipped, 3 quarantined) |
| Valid invoices ingested | **64** (72 JSON invoices: 5 exact duplicate IDs skipped, 3 quarantined) |
| Open quarantined records | **10** (all preserved with `reason_code`, plain-English detail, and raw JSON) |
| Total exceptions raised | **43** across all 4 required exception types |
| **Total $ at Risk** | **$21,233.50** (+$3,233.50 vs. SwiftShip's $18,000 estimate) |
| **SLA Breach Rate** | **22.22%** (12 of 54 non-cancelled orders: 6 Enterprise, 6 Standard) |
| **Billing Overcharges Found** | **$6,567.50** (15 billing exceptions) |

### Breakdown by Exception Type (`sum == $21,233.50`)
| Exception Type | Count | $ at Risk |
| :--- | ---: | ---: |
| `SLA_BREACH` | 12 | **$9,200.00** |
| `BILLING_OVERCHARGE` | 15 | **$6,567.50** |
| `ORPHAN_OR_CONFLICT` | 8 | **$4,106.00** |
| `STALLED_SHIPMENT` | 8 | **$1,360.00** |

### Breakdown by Carrier (`sum == $21,233.50`)
| Carrier | Count | $ at Risk |
| :--- | ---: | ---: |
| Apex Freight (`APEX`) | 13 | **$8,893.00** |
| MetroXpress (`METRO`) | 12 | **$5,300.00** |
| NorthStar Logistics (`NORTH`) | 10 | **$4,743.50** |
| Vortex Courier (`VORTEX`) | 8 | **$2,297.00** |

### Top 3 Fixes Ranked by Root-Cause Program (`$16,022.50` — `75.5%` of total exposure)
Every fix uses the same cross-carrier grouping dimension so systemic issues aren't artificially split across carriers (carrier subtotals appear inside each card in the dashboard):
1. **Enforce SLA escalation & backup lane shifts on late carriers** — **$9,200.00** (43.3%, 12 cases — APEX $6,138.00 · METRO $2,310.00 · NORTH $560.00 · VORTEX $192.00)
2. **Automate pre-payment rate-card validation against carrier MSAs** — **$3,992.50** (18.8%, 8 invoices — METRO $1,980.00 · APEX $1,005.00 · NORTH $622.50 · VORTEX $385.00)
3. **Add cross-system status, POD, & clock checks before approving payouts** — **$2,830.00** (13.3%, 3 cases — NORTH $2,150.00 · VORTEX $680.00)

### Modeling Assumptions (Configured vs. Direct Variances)
- **Direct billing variances** (`RATE_OVERCHARGE`, `DUPLICATE_INVOICE`, `CANCELLED_ORDER_BILLED`, `ORPHAN_INVOICE`) are exact invoice-vs-contract dollar differences.
- **Modeled exposure rates** (pending Week 2 Finance / carrier MSA upload): SLA penalty `15%` Enterprise / `8%` Standard (min `$150` / `$50`); 48h stall reserve `10%` Enterprise / `5%` Standard; orphan tracking investigation `$75`; status-conflict audit `$50`.
- **FX rates:** Static snapshot table effective `2026-12-31` (`EUR 1.08`, `GBP 1.27`, `CAD 0.74`, `INR 0.012`).
- **Demo isolation:** Each Streamlit browser session gets its own sandbox SQLite copy (`tempfile`) so one visitor's simulations/actions never alter another visitor's snapshot; production migrates SQLite to managed Postgres.

---

## Architecture & File Map

```text
data/seed/
  carrier_contracts.json      # FX rates, SLA penalties, billing tolerances, stall threshold
  erp_orders.csv              # 67 rows (mixed dates, duplicates, missing carrier, bad values)
  tracking_events.json        # 235 events (shuffled out-of-order, dup event_ids, orphans, bad enums)
  billing_invoices.json       # 72 rows (USD/EUR/GBP/CAD/INR, Euro decimals, dup IDs, orphans)
src/
  config.py                   # Rules, FX rates, tolerances, and ERP column aliases
  db.py                       # SQLite schema with PK/UNIQUE constraints for idempotency
  parsers.py                  # Strict date, currency->USD cents, status, and header normalizers
  generate_seed.py            # Deterministic seeded messy dataset generator
  ingest.py                   # Idempotent ingestion, quarantine routing, and single-record replay
  reconcile.py                # Deterministic reconciliation rules (zero double-counting)
  diagnosis.py                # Top-3 root causes, 2 emails, DB grounding check, optional LLM hook
  simulator.py                # Stretch: live dirty feed simulator with renamed ERP columns
  audit.py                    # Stretch: Approve Dispute / Mark Resolved / Escalate audit log
  pipeline.py                 # Single CLI entrypoint (init -> ingest -> reconcile -> export)
reports/
  reconciliation_summary.json # Exact DB totals, breakdowns, and top-3 fixes
  top_3_diagnoses.md          # Plain-English root causes with timestamps & amounts
  email_carrier_dispute.txt   # Ready-to-send Apex Freight dispute notice ($8,763.00)
  email_customer_update.txt   # Ready-to-send Northgate Retail update (ORD-1025)
tests/                        # 46 unit + integration + end-to-end tests
app.py                        # Public Streamlit dashboard (Must-haves + Stretch features)
CUSTOMER_HANDOVER.md          # VP of Operations handover pack (draft for personal review)
```

---

## Must-Haves & Stretch Features Implemented

### Must-Haves (70/70)
- **Part A — Safe ingestion:** 60+ orders, 220+ events, 64+ invoices; duplicate webhooks, out-of-order delivery, mixed dates & currencies (including European comma decimals), and orphan records. Re-running the same batch inserts **0** duplicate rows in clean or quarantine tables.
- **Part B — Reconciliation & exact money:** All 4 exception types (`SLA_BREACH`, `BILLING_OVERCHARGE`, `STALLED_SHIPMENT`, `ORPHAN_OR_CONFLICT`), Enterprise vs. Standard tier flags, breakdowns by type and carrier, and top-3 ranked fixes.
- **Part C — Diagnosis & emails:** Exact order IDs, timestamps, contracted vs. invoiced amounts, plus ready-to-send Carrier Dispute Notice and Customer Update emails, verified by automated code grounding checks (`src/diagnosis.py:verify_text_grounding`).
- **Part D — Customer handover pack:** `CUSTOMER_HANDOVER.md` written for SwiftShip's VP of Operations (diagnosis, Day 1 vs. Weeks 2–4, ops runbook, 30-day KPIs).
- **Live dashboard:** KPIs, charts, filters by carrier/tier/exception type/status, and side-by-side ERP + Tracking + Invoice inspection on click.

### Stretch Features Included
- **Edit & Replay Quarantined Records:** Fix raw JSON directly inside the *Quarantine & Replay* tab and re-validate into the pipeline with automatic reconciliation refresh.
- **Simulate Dirty Feed Button:** Sidebar button pushes live messy records including **renamed ERP columns** (`OrderID`, `shipper_code`, `sla_due_date`, `order_total`), duplicate webhooks, EUR overcharge, and an orphan invoice.
- **Grounded Optional LLM Hook + Template Fallback:** Automatically uses verified deterministic templates when no `OPENAI_API_KEY` is set, and falls back safely if an LLM call fails or hallucinates any ID/amount.
- **Audit Log Workflow:** *Approve Dispute*, *Mark Resolved*, *Escalate*, and *Reopen* buttons persist across re-reconciliation runs in `audit_log`.
- **Walkthrough Video Script:** See below to record a crisp 2–3 minute Loom/YouTube demo.

---

## Quickstart (Local)

```bash
pip install -r requirements.txt

# 1. Run the full pipeline (regenerates data/swiftship.db and reports/*)
python -m src.pipeline

# 2. Run all 46 unit + integration tests
python -m pytest -v

# 3. Launch the Streamlit dashboard
streamlit run app.py
```

---

## Public Deployment (Streamlit Community Cloud — Free, No Login)

1. Push this repository to a **public GitHub repo** (do not commit `.env` or secrets).
2. Visit https://share.streamlit.io → **New app**.
3. Select your public repo, branch `main`, and main file path `app.py`.
4. Leave Secrets empty — no API key is required.
5. Click **Deploy**, wait ~60 seconds, then open the generated URL in an **incognito window** to confirm it loads with no login.
6. Update the **Live Dashboard** link at the top of this README and `CUSTOMER_HANDOVER.md`.

---

## Interview Debugging Guide (How the Pipeline Works)

- **Money precision:** Stored in SQLite as integer USD cents (`*_cents`). FX conversion uses `Decimal` with `ROUND_HALF_UP` in `src/parsers.py:parse_money_to_usd_cents`.
- **No double-counting:**
  - `STALLED_PAST_SLA` rows emit `$0.00` because the `SLA_BREACH` penalty already covers that order.
  - `PHANTOM_DELIVERY_ON_CANCELLED` emits `$0.00` if already counted under `CANCELLED_ORDER_BILLED`.
  - `ORPHAN_TRACKING` emits `$0.00` if the same unknown `order_id` already has an `ORPHAN_INVOICE`.
- **Idempotency keys:** `PRIMARY KEY (order_id)` on `erp_orders`, `(event_id)` on `tracking_events`, `(invoice_id)` on `billing_invoices`, and `UNIQUE(source_type, raw_hash)` on `quarantine`.
- **Tracing a broken record live:** Look up the record in `quarantine` (by `record_key`, `reason_code`, and `raw_payload`), test its fix with `replay_quarantined_record()`, or inspect `raw_payload` in the side-by-side dashboard panel.

---

## 2–3 Minute Customer Walkthrough Video Script

1. **0:00–0:25 — The Problem:** SwiftShip thought they were losing ~$18k/mo across three disconnected systems. Our exact count is **$21,233.50** across 43 exceptions, plus 10 quarantined rows that used to disappear silently.
2. **0:25–1:00 — Dashboard Tour:** Show the 4 KPIs, carrier/type bar charts, and Top 3 Fixes ($11,278 / 53.1% of total exposure). Filter by `APEX` + `Enterprise` and click `ORD-1023` to show ERP, tracking, and invoice records side by side.
3. **1:00–1:40 — Emails & Grounding Check:** Open *Diagnosis & Emails*, show the Apex Freight dispute ($8,763.00) and Northgate Retail update (`ORD-1025`), then run the tamper-test box with `$1,861.00` to show the code catching a 1-dollar mismatch live.
4. **1:40–2:20 — Live Messy Data & Replay:** Click *Simulate dirty feed* (show auto-mapped renamed columns!), then open *Quarantine & Replay*, fix `ORD-BAD-1`'s missing carrier, and replay it cleanly into the pipeline.
5. **2:20–2:45 — Handover & Next 30 Days:** Close with `Approve Dispute` saving to the Audit Log and highlight the Day 1 vs. Weeks 2–4 plan and 30-day KPIs for the VP of Operations.
