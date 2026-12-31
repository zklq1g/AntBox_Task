# Top 3 Exceptions — Plain-English Root Cause Diagnosis

Snapshot: December 31, 2026 at 12:00 PM UTC | Total at risk: **$21,233.50**

## #1 — ORD-1052 ($2,100.00)

Order ORD-1052 (Cedar & Co., Standard) is marked cancelled in the ERP, yet NorthStar Logistics confirmed delivery on December 23, 2026 at 2:00 AM UTC (picked up December 20, 2026 at 6:00 PM UTC). Because the cancellation stayed in the ERP while goods shipped unbilled (no invoice on file), the full order value of $2,100.00 is at risk (contracted freight: $180.00). Next step: Verify signed proof of delivery with customer and confirm whether shipment should be reinvoiced or recovered.

*Source: `deterministic_template` | Grounding check: `PASS` (2 order-amount bindings verified)*

## #2 — ORD-1023 ($1,860.00)

Order ORD-1023 (Meridian Industrial, Enterprise) carries $1,860.00 in modeled SLA penalty exposure after Apex Freight delivered it 42.0 hours past deadline (ordered December 22, 2026 at 12:00 AM UTC; promised by December 26, 2026 at 11:59 PM UTC; delivered December 28, 2026 at 5:59 PM UTC). Freight billed matched the contracted rate: $480.00 vs. $480.00 (INV-0023 ($480.00 on December 29, 2026 at 12:00 AM UTC)). Next step: File SLA credit claim with Apex Freight and shift Enterprise volume to backup carrier.

*Source: `deterministic_template` | Grounding check: `PASS` (3 order-amount bindings verified)*

## #3 — ORD-1024 ($1,620.00)

Order ORD-1024 (ApexBio Labs, Enterprise) carries $1,620.00 in modeled SLA penalty exposure after Apex Freight delivered it 31.0 hours past deadline (ordered December 23, 2026 at 12:00 AM UTC; promised by December 27, 2026 at 11:59 PM UTC; delivered December 29, 2026 at 6:59 AM UTC). Freight billed matched the contracted rate: $440.00 vs. $440.00 (INV-0024 ($440.00 on December 29, 2026 at 12:00 AM UTC)). Next step: File SLA credit claim with Apex Freight and shift Enterprise volume to backup carrier.

*Source: `deterministic_template` | Grounding check: `PASS` (3 order-amount bindings verified)*
