# SwiftShip Logistics — Operations Handover

**Prepared for:** VP of Operations  
**Date:** December 31, 2026  
**Dashboard:** https://antboxtask-hmfvhtkk7sbwktzqlfuu8g.streamlit.app/

## 1. Quick Overview

Initially, we were expecting monthly losses of around $18,000.00 due to mismatches between ERP records, tracking data and carrier invoices. But after putting everything together and checking the numbers, the actual exposure came out to **$21,233.50**. So we're looking at **$3,233.50 more** than expected.

We found 43 exceptions, along with 10 invalid records that have been moved to quarantine for review. Duplicate entries were also removed so nothing gets counted twice.

A few things that stood out:

- 12 out of 54 active orders missed their delivery deadlines (22.22% SLA breach rate).
- Enterprise accounts make up $13,942.50, which is around 65.7% of the total exposure.
- Apex Freight is currently the biggest concern, with $8,893.00 in exceptions.

## 2. Where Are We Losing Money?

| Issue | Cases | Amount |
|---|---:|---:|
| SLA breaches | 12 | $9,200.00 |
| Billing overcharges | 15 | $6,567.50 |
| Orphans and conflicts | 8 | $4,106.00 |
| Stalled shipments | 8 | $1,360.00 |
| **Total** | **43** | **$21,233.50** |

**Carrier-wise breakdown:**

| Carrier | Cases | Amount |
|---|---:|---:|
| Apex Freight | 13 | $8,893.00 |
| MetroXpress | 12 | $5,300.00 |
| NorthStar Logistics | 10 | $4,743.50 |
| Vortex Courier | 8 | $2,297.00 |

Apex is causing the biggest chunk of the problem, mostly because of late deliveries and billing issues. Metro also has quite a few invoice overcharges that need to be looked into.

## 3. What Should We Focus On?

There are three main things we should probably deal with first:

1. **Late deliveries — $9,200.00:** Most of the serious SLA breaches are coming from Apex. We should set up alerts before shipments actually become overdue and maybe move priority Enterprise shipments to other carriers on routes where delays keep happening.

2. **Incorrect billing — $3,992.50:** We found 8 invoices with charges higher than the agreed rates. Ideally, we should have an automatic check in place so invoices exceeding the contract rate by more than 2% or $5.00 get flagged before payment.

3. **Order and tracking mismatches — $2,830.00:** Some records just don't match across the ERP and tracking systems. For example, `ORD-1052` is marked as cancelled, but NorthStar shows it as delivered. There's also a refund issue with `ORD-1060` and a timestamp mismatch with `ORD-1059`.

Fixing these three areas would cover around **75.5% of the total exposure** ($16,022.50), so these should be our main priorities.

Also, not all the numbers are confirmed invoice differences. $8,373.50 comes from actual billing discrepancies, while the remaining $12,860.00 is made up of $10,760.00 in temporary reserve settings (SLA, stall, and review fees) plus $2,100.00 in unbilled order value (`ORD-1052`). Finance still needs to confirm the final contract rates and exchange rates.

## 4. What Needs to Happen Next?

**Today:**

- Hold Apex's flagged payments and send the prepared dispute email for $8,763.00.
- Contact Northgate Retail about the delayed `ORD-1025` and confirm a new ETA within 4 hours.
- Get signed delivery proof from NorthStar for `ORD-1052`.
- Keep the other high-value billing issues and Vortex's $680.00 refund claim on hold until they're checked.

**Over the next few weeks:**

- **Week 2:** Update the carrier contract settings and clear the 10 quarantined records.
- **Week 3:** Set up delivery alerts and automated invoice checks.
- **Week 4:** Move the dashboard to managed PostgreSQL and connect the live ERP, tracking and billing feeds.

## 5. Daily Dashboard Checks & Runbook

The dashboard is pretty straightforward. These are the main sections we'll need to use:

- **Overview:** Check the exceptions, filter by carrier or customer tier, start with the highest-value issues, and use the side-by-side record view to take action (**Approve Dispute**, **Mark Resolved**, **Escalate**, or **Reopen**).
- **Diagnosis & Emails:** Go through the main problems and use the prepared email drafts.
- **Quarantine:** Fix invalid records and replay them into the pipeline.
- **Audit & Batches:** Review the saved action history log and check recent ingestion batches and auto-mapped columns.

One small thing to remember: each browser session has its own temporary database, so changes made in one session won't show up for other users.

**If a carrier feed goes down:**

- Check **Audit & Batches** for missing or zero-row batches from that carrier.
- Filter **Overview** by that carrier and `Stalled Shipment` so we don't mistake a feed outage for a real delay spike.
- Ask the carrier to replay the missed webhooks once they're back up (replaying is safe; duplicates get skipped automatically).
- Proactively message Enterprise customers whose shipments are due within 24 hours.

**If quarantined records pile up (more than 10 open or older than 24–48 hours):**

- Group the open rows in **Quarantine** by `reason_code` (`MISSING_CARRIER` / `INVALID_DATE` usually means the export format changed, `INVALID_CURRENCY` needs an approved FX rate, and `NEGATIVE_AMOUNT` could be a credit memo).
- Fix simple typos directly in the JSON editor and click **Validate & replay into pipeline**.
- If 5 or more rows from the same batch fail for the same reason, escalate the `batch_id` to IT instead of fixing them one by one.

## 6. Targets for the Next 30 Days

| Metric | Current | Target |
|---|---:|---:|
| SLA breach rate | 22.22% | Below 10% |
| Rate overcharges blocked before payment | 0% | 100% |
| Open quarantined records | 10 | None older than 48 hours |
| Duplicate/cancelled-order payouts | 7 flagged | 0 paid |
| Eligible carrier disputes submitted on time | Draft ready | 100% |
| Unresolved status conflicts | 3 | All closed within 5 business days |

## Final Note

For now, the main focus should be on reducing delivery delays, preventing incorrect payments and sorting out the mismatches between our systems.

All active carrier rules and rates are configured in `src/config.py` (with `data/seed/carrier_contracts.json` exported as a reference snapshot). Once Finance shares the updated contract terms, we can update the config and rerun the reconciliation in under a minute.

Overall, we need to sort out the current **$21,233.50 exposure** and make sure we're not dealing with the exact same issues again next month.
