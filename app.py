"""SwiftShip Logistics — Public Streamlit Reconciliation & Operations Console.

Zero login and zero API keys required. Every dollar figure is calculated in
deterministic Python/SQL code. Each visitor gets a session-isolated sandbox copy
of the canonical SQLite snapshot so demo actions never collide across viewers.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

from src.audit import get_exception_status_map, list_audit_log, record_exception_action
from src.config import CARRIERS, DEFAULT_AS_OF_UTC, DEFAULT_DB_PATH, EXCEPTION_LABELS
from src.db import get_connection
from src.diagnosis import (
    generate_customer_and_carrier_emails,
    generate_top_3_diagnoses,
    get_order_evidence,
    verify_text_grounding,
)
from src.ingest import replay_quarantined_record
from src.parsers import format_usd
from src.pipeline import ensure_db_ready, run_full_pipeline
from src.reconcile import get_reconciliation_summary, run_reconciliation
from src.simulator import simulate_dirty_feed

st.set_page_config(
    page_title="SwiftShip Reconciliation Console",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Responsive CSS: KPI cards use auto-fit CSS grid so values like $21,233.50
# wrap cleanly into 2x2 on narrow/split-screen laptops instead of truncating to "$...".
st.markdown(
    """
    <style>
      .kpi-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(165px, 1fr));
        gap: 12px;
        margin: 0.75rem 0 1.1rem 0;
      }
      @media (max-width: 680px) {
        .kpi-grid { grid-template-columns: repeat(2, 1fr); }
      }
      .kpi-card {
        background: #ffffff;
        border: 1px solid #e2e8f0;
        border-radius: 10px;
        padding: 12px 14px;
        box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
      }
      .kpi-label {
        font-size: 0.78rem;
        font-weight: 600;
        color: #475569;
        margin-bottom: 4px;
      }
      .kpi-value {
        font-size: 1.4rem;
        font-weight: 700;
        color: #0f172a;
        line-height: 1.2;
        white-space: nowrap;
      }
      .kpi-sub {
        display: inline-block;
        margin-top: 6px;
        font-size: 0.76rem;
        font-weight: 600;
        padding: 2px 8px;
        border-radius: 999px;
      }
      .kpi-sub-alert { background: #fee2e2; color: #991b1b; }
      .kpi-sub-neutral { background: #f1f5f9; color: #334155; }
      .fix-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
        gap: 12px;
        margin: 0.5rem 0 1rem 0;
      }
      .fix-card {
        background: #ffffff;
        border: 1px solid #dbe4ef;
        border-left: 4px solid #0F4C81;
        border-radius: 8px;
        padding: 12px 14px;
      }
      .fix-rank {
        font-size: 0.75rem;
        font-weight: 700;
        letter-spacing: 0.04em;
        color: #0F4C81;
        text-transform: uppercase;
      }
      .fix-amount {
        font-size: 1.3rem;
        font-weight: 700;
        color: #0f172a;
        margin: 4px 0;
      }
      .fix-title {
        font-size: 0.88rem;
        color: #334155;
      }
      .fix-meta {
        font-size: 0.76rem;
        color: #64748b;
        margin-top: 6px;
      }
      .badge-pass {
        display: inline-block;
        background: #dcfce7;
        color: #166534;
        padding: 2px 8px;
        border-radius: 999px;
        font-size: 0.74rem;
        font-weight: 700;
      }
      .badge-fail {
        display: inline-block;
        background: #fee2e2;
        color: #991b1b;
        padding: 2px 8px;
        border-radius: 999px;
        font-size: 0.74rem;
        font-weight: 700;
      }
    </style>
    """,
    unsafe_allow_html=True,
)


def _get_session_db_path() -> Path:
    """Return an isolated per-browser-session SQLite copy of the canonical snapshot."""
    canonical = ensure_db_ready(DEFAULT_DB_PATH)
    existing = st.session_state.get("sandbox_db_path")
    if existing and Path(existing).exists():
        return Path(existing)

    sandbox_dir = Path(tempfile.gettempdir()) / "swiftship_sessions"
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    sandbox_path = sandbox_dir / f"swiftship_{uuid.uuid4().hex[:10]}.db"
    shutil.copy2(canonical, sandbox_path)
    st.session_state["sandbox_db_path"] = str(sandbox_path)
    return sandbox_path


def _reset_session_db(sandbox_path: Path) -> None:
    """Restore this session's sandbox DB from the canonical seed snapshot."""
    canonical = ensure_db_ready(DEFAULT_DB_PATH)
    shutil.copy2(canonical, sandbox_path)


def _load_exceptions_df(db_path: Path) -> pd.DataFrame:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT e.*, COALESCE(s.current_status, 'OPEN') AS workflow_status
            FROM exceptions e
            LEFT JOIN exception_status s ON s.exception_id = e.exception_id
            ORDER BY e.dollar_impact_cents DESC, e.exception_id
            """
        ).fetchall()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame([dict(r) for r in rows])
    df["type_label"] = df["exception_type"].map(lambda t: EXCEPTION_LABELS.get(t, t))
    df["carrier_name"] = df["carrier"].map(lambda c: CARRIERS.get(c, {}).get("name", c))
    df["dollar_impact"] = df["dollar_impact_cents"].map(lambda c: format_usd(int(c)))
    return df


def _load_quarantine_df(db_path: Path) -> pd.DataFrame:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM quarantine ORDER BY status ASC, quarantine_id DESC"
        ).fetchall()
    return pd.DataFrame([dict(r) for r in rows]) if rows else pd.DataFrame()


def _load_batches_df(db_path: Path) -> pd.DataFrame:
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM ingest_batches ORDER BY started_at DESC, batch_id DESC"
        ).fetchall()
    return pd.DataFrame([dict(r) for r in rows]) if rows else pd.DataFrame()


def _render_side_by_side_evidence(exc_row: dict[str, Any], db_path: Path) -> None:
    """Render ERP, Tracking, and Billing records side by side for any exception."""
    order_id = str(exc_row["order_id"])
    ev = get_order_evidence(order_id, db_path=db_path)

    st.markdown(
        f"#### Evidence Breakdown: `{order_id}` — {exc_row['type_label']} "
        f"(`{exc_row['sub_type']}`) · **{format_usd(int(exc_row['dollar_impact_cents']))}**"
    )
    st.info(f"**Root Cause:** {exc_row['root_cause_note']}\n\n**Recommended Action:** {exc_row['recommended_fix']}")

    col_erp, col_trk, col_inv = st.columns(3)

    with col_erp:
        st.markdown("##### 1. ERP Order Export")
        erp = ev["erp"]
        if erp is None:
            st.warning("No matching ERP order found (orphan record).")
        else:
            st.markdown(
                f"""
- **Customer:** {erp['customer_name']} (`{erp['customer_tier']}`)
- **Carrier:** `{erp['carrier']}` ({CARRIERS.get(erp['carrier'], {}).get('name', erp['carrier'])})
- **ERP Status:** `{erp['erp_status']}`
- **Route:** {erp['origin_city'] or '—'} → {erp['dest_city'] or '—'}
- **Order Date:** `{erp['order_date_utc']}`
- **Promised By:** `{erp['promised_delivery_utc']}`
- **Order Value:** **{format_usd(int(erp['order_value_cents']))}**
- **Contracted Freight:** **{format_usd(int(erp['contracted_amount_cents']))}**
                """
            )
            with st.expander("View raw ERP JSON"):
                st.code(erp["raw_payload"], language="json")

    with col_trk:
        st.markdown("##### 2. Tracking Webhooks (Sorted by Event Time)")
        events = ev["tracking_events"]
        if not events:
            st.caption("No tracking webhooks recorded for this order.")
        else:
            tdf = pd.DataFrame([
                {
                    "Event ID": e["event_id"],
                    "Status": e["status"],
                    "Event Time (UTC)": e["event_ts_utc"],
                    "Received (UTC)": e["received_ts_utc"],
                    "Location": e["location"],
                }
                for e in events
            ])
            st.dataframe(tdf, width="stretch", hide_index=True)

    with col_inv:
        st.markdown("##### 3. Billing & Invoices")
        invs = ev["invoices"]
        if not invs:
            st.caption("No invoices recorded for this order.")
        else:
            idf = pd.DataFrame([
                {
                    "Invoice ID": i["invoice_id"],
                    "Type": i["charge_type"],
                    "Carrier": i["carrier"],
                    "Original": f"{i['original_currency']} {i['original_amount_raw']}",
                    "FX": i["fx_rate_used"],
                    "USD": format_usd(int(i["invoiced_usd_cents"])),
                    "Date": i["invoice_date_utc"],
                }
                for i in invs
            ])
            st.dataframe(idf, width="stretch", hide_index=True)
            for i in invs:
                if i["notes"]:
                    st.caption(f"`{i['invoice_id']}`: {i['notes']}")

    # Persistent workflow controls (saved to session audit log)
    st.markdown("##### Workflow Decision (Saved to Audit Log)")
    cur_status = get_exception_status_map(db_path=db_path).get(exc_row["exception_id"], "OPEN")
    st.caption(f"Current status: **`{cur_status}`** · Exception ID: `{exc_row['exception_id']}`")

    wcol1, wcol2 = st.columns([1, 2])
    actor = wcol1.text_input("Reviewed by", value="VP Operations", key=f"actor_{exc_row['exception_id']}")
    note = wcol2.text_input(
        "Audit note",
        placeholder="e.g., Confirmed with carrier POD; approved credit claim",
        key=f"note_{exc_row['exception_id']}",
    )

    b1, b2, b3, b4 = st.columns(4)
    if b1.button("Approve Dispute", key=f"btn_disp_{exc_row['exception_id']}", type="primary", width="stretch"):
        record_exception_action(exc_row["exception_id"], "APPROVE_DISPUTE", actor=actor, note=note, db_path=db_path)
        st.toast(f"Dispute approved for {order_id}", icon="✅")
        st.rerun()
    if b2.button("Mark Resolved", key=f"btn_res_{exc_row['exception_id']}", width="stretch"):
        record_exception_action(exc_row["exception_id"], "MARK_RESOLVED", actor=actor, note=note, db_path=db_path)
        st.toast(f"Marked {order_id} resolved", icon="✅")
        st.rerun()
    if b3.button("Escalate", key=f"btn_esc_{exc_row['exception_id']}", width="stretch"):
        record_exception_action(exc_row["exception_id"], "ESCALATE", actor=actor, note=note, db_path=db_path)
        st.toast(f"Escalated {order_id}", icon="⚠️")
        st.rerun()
    if b4.button("Reopen", key=f"btn_open_{exc_row['exception_id']}", width="stretch"):
        record_exception_action(exc_row["exception_id"], "REOPEN", actor=actor, note=note, db_path=db_path)
        st.toast(f"Reopened {order_id}", icon="↩️")
        st.rerun()


def main() -> None:
    db_path = _get_session_db_path()

    with st.sidebar:
        st.title("SwiftShip Ops")
        st.caption("Session-isolated sandbox DB.\nOther visitors' actions won't affect your view.")
        st.divider()

        st.subheader("Live Feed Controls")
        if st.button("Simulate dirty feed", type="primary", width="stretch"):
            sim = simulate_dirty_feed(db_path=db_path, as_of_utc=DEFAULT_AS_OF_UTC)
            st.success(
                f"Batch `{sim['tag']}` processed:\n"
                f"- ERP inserted: **{sim['erp_result'].rows_inserted}**, quarantined: **{sim['erp_result'].rows_quarantined}**\n"
                f"- Tracking inserted: **{sim['tracking_result'].rows_inserted}**, duplicates skipped: **{sim['tracking_result'].rows_duplicate}**\n"
                f"- Invoices inserted: **{sim['invoice_result'].rows_inserted}**"
            )
            if sim["column_mappings"]:
                st.caption("Renamed ERP columns auto-mapped:")
                st.json(sim["column_mappings"])

        if st.button("Re-run seed batch (Idempotency)", width="stretch"):
            out = run_full_pipeline(db_path=db_path, reset_db=False, regenerate_seed=False)
            ins = sum(r.rows_inserted for r in out["ingest_results"])
            dups = sum(r.rows_duplicate for r in out["ingest_results"])
            st.info(f"Re-ingested seed files: **{ins}** new rows, **{dups}** duplicates safely skipped.")

        if st.button("Reset session snapshot", width="stretch"):
            _reset_session_db(db_path)
            st.toast("Session reset to canonical seed snapshot.", icon="🔄")
            st.rerun()

        st.divider()
        llm_state = "Enabled (with per-order grounding)" if os.getenv("OPENAI_API_KEY") else "Deterministic template (no key needed)"
        st.caption(f"**Diagnosis engine:** {llm_state}")
        st.caption(f"**Snapshot clock:** `{DEFAULT_AS_OF_UTC}`")
        st.caption("**Cloud note:** Ephemeral demo storage; production deployment moves SQLite to managed Postgres.")

    summary = get_reconciliation_summary(db_path=db_path)
    exc_df = _load_exceptions_df(db_path)

    st.title("SwiftShip Logistics — Reconciliation Console")
    st.caption(
        f"Connecting {summary['total_orders']} ERP orders, {summary['total_tracking_events']} tracking webhooks, "
        f"and {summary['total_invoices']} invoices · Snapshot `{DEFAULT_AS_OF_UTC}` · "
        "Click **»** (top-left) for live dirty-feed controls."
    )

    # Responsive KPI Grid — never truncates to "$..." on narrow viewports
    est_diff_cents = summary["total_at_risk_cents"] - 1800000
    est_delta = f"{'+' if est_diff_cents >= 0 else ''}{format_usd(est_diff_cents)} vs $18k est."
    kpi_html = (
        '<div class="kpi-grid">'
        f'<div class="kpi-card"><div class="kpi-label">Total $ at Risk</div><div class="kpi-value">{summary["total_at_risk_usd"]}</div><div class="kpi-sub kpi-sub-alert">{est_delta}</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">SLA Breach Rate</div><div class="kpi-value">{summary["sla_breach_rate_pct"]:.2f}%</div><div class="kpi-sub kpi-sub-neutral">{summary["sla_breach_count"]} breached orders</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">Overcharges Found</div><div class="kpi-value">{summary["overcharge_total_usd"]}</div><div class="kpi-sub kpi-sub-neutral">{summary["overcharge_count"]} billing exceptions</div></div>'
        f'<div class="kpi-card"><div class="kpi-label">Quarantined Records</div><div class="kpi-value">{summary["total_quarantined_open"]}</div><div class="kpi-sub kpi-sub-neutral">{summary["total_quarantined_replayed"]} replayed</div></div>'
        '</div>'
    )
    st.markdown(kpi_html, unsafe_allow_html=True)

    with st.expander("Modeling assumptions & demo isolation note"):
        st.markdown(
            "- **Direct billing variances** (rate overcharges, duplicate invoices, cancelled-order charges, and orphan invoices) are exact invoice-vs-contract amounts.\n"
            "- **Modeled exposure rates** (pending Week 2 carrier MSA confirmation): SLA penalty = 15% Enterprise / 8% Standard; 48h stall reserve = 10% Enterprise / 5% Standard; orphan tracking investigation = \\$75; status-conflict audit = \\$50.\n"
            "- **FX rates:** Static snapshot rates effective `2026-12-31` (`EUR 1.08`, `GBP 1.27`, `CAD 0.74`, `INR 0.012`).\n"
            "- **Demo storage:** Each browser session runs against its own sandbox SQLite copy so clicking *Simulate dirty feed* or *Approve Dispute* never alters another visitor's view."
        )

    tab_overview, tab_diagnosis, tab_quarantine, tab_audit = st.tabs([
        "Overview",
        "Diagnosis & Emails",
        f"Quarantine ({summary['total_quarantined_open']})",
        "Audit & Batches",
    ])

    with tab_overview:
        c_left, c_right = st.columns(2)
        with c_left:
            type_chart_df = pd.DataFrame([
                {
                    "Exception Type": row["label"],
                    "USD at Risk": row["dollar_impact_cents"] / 100.0,
                    "Count": row["count"],
                    "Formatted": row["dollar_impact_usd"],
                }
                for row in summary["by_exception_type"]
            ])
            chart_type = (
                alt.Chart(type_chart_df)
                .mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4, color="#0F4C81")
                .encode(
                    x=alt.X("USD at Risk:Q", title="USD at Risk ($)"),
                    y=alt.Y("Exception Type:N", sort="-x", title=""),
                    tooltip=["Exception Type", "Formatted", "Count"],
                )
                .properties(height=210, title="$ at Risk by Exception Type")
            )
            st.altair_chart(chart_type, width="stretch")

        with c_right:
            carrier_chart_df = pd.DataFrame([
                {
                    "Carrier": row["carrier_name"],
                    "USD at Risk": row["dollar_impact_cents"] / 100.0,
                    "Count": row["count"],
                    "Formatted": row["dollar_impact_usd"],
                }
                for row in summary["by_carrier"]
            ])
            chart_carrier = (
                alt.Chart(carrier_chart_df)
                .mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4, color="#D97706")
                .encode(
                    x=alt.X("USD at Risk:Q", title="USD at Risk ($)"),
                    y=alt.Y("Carrier:N", sort="-x", title=""),
                    tooltip=["Carrier", "Formatted", "Count"],
                )
                .properties(height=210, title="$ at Risk by Carrier")
            )
            st.altair_chart(chart_carrier, width="stretch")

        st.markdown("### Top 3 Fixes Ranked by Root-Cause Program")
        cards_html = []
        for fix in summary["top_3_fixes"]:
            carrier_split = " · ".join(
                f"{b['carrier']} {b['dollar_impact_usd']}" for b in fix.get("carrier_breakdown", [])
            )
            cards_html.append(
                f'<div class="fix-card">'
                f'<div class="fix-rank">Priority #{fix["rank"]} · {fix["share_of_total_pct"]}% of total</div>'
                f'<div class="fix-amount">{fix["dollar_impact_usd"]}</div>'
                f'<div class="fix-title">{fix["title"]}</div>'
                f'<div class="fix-meta">{fix["exception_count"]} case(s) · {carrier_split}</div>'
                f'</div>'
            )
        st.markdown(f'<div class="fix-grid">{"".join(cards_html)}</div>', unsafe_allow_html=True)

        st.divider()
        st.markdown("### Exception Explorer (Click Any Row for Side-by-Side Records)")

        if exc_df.empty:
            st.success("Zero exceptions found.")
        else:
            f1, f2, f3, f4, f5 = st.columns([1.1, 1.1, 1.4, 1.2, 1.2])
            sel_carrier = f1.selectbox("Carrier", ["All"] + sorted(exc_df["carrier"].unique().tolist()))
            sel_tier = f2.selectbox("Tier", ["All"] + sorted(exc_df["customer_tier"].unique().tolist()))
            sel_type = f3.selectbox("Exception Type", ["All"] + sorted(exc_df["type_label"].unique().tolist()))
            sel_status = f4.selectbox("Status", ["All"] + sorted(exc_df["workflow_status"].unique().tolist()))
            search_q = f5.text_input("Search Order / ID", placeholder="e.g. ORD-1023")

            filtered = exc_df.copy()
            if sel_carrier != "All":
                filtered = filtered[filtered["carrier"] == sel_carrier]
            if sel_tier != "All":
                filtered = filtered[filtered["customer_tier"] == sel_tier]
            if sel_type != "All":
                filtered = filtered[filtered["type_label"] == sel_type]
            if sel_status != "All":
                filtered = filtered[filtered["workflow_status"] == sel_status]
            if search_q.strip():
                q = search_q.strip().upper()
                filtered = filtered[
                    filtered["order_id"].str.upper().str.contains(q, na=False)
                    | filtered["exception_id"].str.upper().str.contains(q, na=False)
                ]

            filt_total_cents = int(filtered["dollar_impact_cents"].sum())
            st.caption(
                f"Showing **{len(filtered)}** of **{len(exc_df)}** exceptions · "
                f"Filtered exposure: **{format_usd(filt_total_cents)}**"
            )

            if filtered.empty:
                st.info("No exceptions match the selected filters.")
            else:
                display_df = filtered[[
                    "exception_id",
                    "order_id",
                    "type_label",
                    "sub_type",
                    "carrier",
                    "customer_tier",
                    "dollar_impact",
                    "workflow_status",
                    "summary",
                ]].rename(columns={
                    "exception_id": "Exception ID",
                    "order_id": "Order ID",
                    "type_label": "Type",
                    "sub_type": "Sub-Type",
                    "carrier": "Carrier",
                    "customer_tier": "Tier",
                    "dollar_impact": "$ Impact",
                    "workflow_status": "Status",
                    "summary": "Summary",
                }).reset_index(drop=True)

                event = st.dataframe(
                    display_df,
                    width="stretch",
                    hide_index=True,
                    on_select="rerun",
                    selection_mode="single-row",
                )
                selected_idx = 0
                if event and event.selection and event.selection.rows:
                    selected_idx = event.selection.rows[0]
                selected_exc = filtered.reset_index(drop=True).iloc[selected_idx].to_dict()

                st.divider()
                _render_side_by_side_evidence(selected_exc, db_path)

    with tab_diagnosis:
        st.markdown("### Top 3 Exceptions — Plain-English Root Causes")
        diag = generate_top_3_diagnoses(db_path=db_path)
        for item in diag["items"]:
            badge = (
                '<span class="badge-pass">GROUNDING PASS</span>'
                if item["grounding_passed"]
                else '<span class="badge-fail">GROUNDING FAIL</span>'
            )
            st.markdown(
                f"#### #{item['rank']} · `{item['order_id']}` — {item['dollar_impact_usd']} {badge}",
                unsafe_allow_html=True,
            )
            st.write(item["diagnosis"])
            st.caption(
                f"Source: `{item['provider']}` · {item['grounding_bindings']} per-order amount binding(s) verified"
                + (f" · Fallback: {item['fallback_reason']}" if item["fallback_reason"] else "")
            )

        st.divider()
        emails = generate_customer_and_carrier_emails(db_path=db_path)
        ec1, ec2 = st.columns(2)
        with ec1:
            g_badge = '<span class="badge-pass">DB CHECK PASS</span>' if emails["carrier_grounding"].passed else '<span class="badge-fail">MISMATCH</span>'
            st.markdown(f"### Carrier Dispute ({emails['carrier_name']}) {g_badge}", unsafe_allow_html=True)
            st.text_area("Ready-to-send carrier email", emails["carrier_email"], height=360, key="carrier_email_box")
            st.download_button(
                "Download carrier dispute (.txt)",
                data=emails["carrier_email"],
                file_name="email_carrier_dispute.txt",
                mime="text/plain",
            )
            st.caption(
                f"Verified {len(emails['carrier_grounding'].checked_order_ids)} order IDs, "
                f"{len(emails['carrier_grounding'].checked_invoice_ids)} invoice IDs, "
                f"{emails['carrier_grounding'].checked_bindings} order-amount bindings."
            )

        with ec2:
            c_badge = '<span class="badge-pass">DB CHECK PASS</span>' if emails["customer_grounding"].passed else '<span class="badge-fail">MISMATCH</span>'
            st.markdown(f"### Customer Update ({emails['customer_order_id']}) {c_badge}", unsafe_allow_html=True)
            st.text_area("Ready-to-send customer email", emails["customer_email"], height=360, key="customer_email_box")
            st.download_button(
                "Download customer update (.txt)",
                data=emails["customer_email"],
                file_name="email_customer_update.txt",
                mime="text/plain",
            )
            st.caption(
                f"Verified {len(emails['customer_grounding'].checked_order_ids)} order IDs and "
                f"{emails['customer_grounding'].checked_bindings} order-amount bindings."
            )

        with st.expander("Test the per-order grounding checker yourself"):
            sample_bad = "Order ORD-1023 incurred $1,620.00 in SLA penalty (swapped from ORD-1024!)."
            draft = st.text_area("Paste any draft email or diagnosis to verify against SQLite:", value=sample_bad, height=80)
            if st.button("Run grounding check"):
                chk = verify_text_grounding(draft, db_path=db_path)
                if chk.passed:
                    st.success(f"PASS — all IDs, amounts, and {chk.checked_bindings} per-order bindings match SQLite.")
                else:
                    st.error("MISMATCH CAUGHT:\n- " + "\n- ".join(chk.mismatches))

    with tab_quarantine:
        st.markdown("### Quarantine Queue — Edit & Replay Invalid Records")
        st.caption("Unreadable rows and conflicting duplicate ERP updates are held here — never silently dropped.")
        qdf = _load_quarantine_df(db_path)
        if qdf.empty:
            st.success("Quarantine queue is empty.")
        else:
            st.dataframe(
                qdf[[
                    "quarantine_id",
                    "source_type",
                    "record_key",
                    "reason_code",
                    "reason_detail",
                    "status",
                    "created_at",
                ]],
                width="stretch",
                hide_index=True,
            )

            open_rows = qdf[qdf["status"] == "OPEN"]
            if open_rows.empty:
                st.success("All quarantined records have been replayed.")
            else:
                options = {
                    f"#{int(r['quarantine_id'])} · {r['source_type']} · {r['record_key'] or '(no key)'} · {r['reason_code']}": int(r["quarantine_id"])
                    for _, r in open_rows.iterrows()
                }
                picked_label = st.selectbox("Select an OPEN quarantined record to fix & replay", list(options.keys()))
                picked_id = options[picked_label]
                picked_row = open_rows[open_rows["quarantine_id"] == picked_id].iloc[0]

                st.warning(f"**Reason (`{picked_row['reason_code']}`):** {picked_row['reason_detail']}")
                try:
                    pretty_raw = json.dumps(json.loads(picked_row["raw_payload"]), indent=2)
                except Exception:
                    pretty_raw = str(picked_row["raw_payload"])

                edited_text = st.text_area(
                    "Edit raw payload JSON:",
                    value=pretty_raw,
                    height=260,
                    key=f"q_edit_{picked_id}",
                )
                if st.button("Validate & replay into pipeline", type="primary", key=f"q_replay_{picked_id}"):
                    try:
                        corrected = json.loads(edited_text)
                        if not isinstance(corrected, dict):
                            st.error("Payload must be a JSON object.")
                        else:
                            ok, code, msg = replay_quarantined_record(picked_id, corrected, db_path=db_path)
                            if ok:
                                run_reconciliation(db_path=db_path, as_of_utc=DEFAULT_AS_OF_UTC)
                                st.success(f"{msg} Reconciliation refreshed.")
                                st.rerun()
                            else:
                                st.error(f"Still invalid (`{code}`): {msg}")
                    except json.JSONDecodeError as err:
                        st.error(f"Invalid JSON syntax: {err}")

    with tab_audit:
        st.markdown("### Audit Log (Session Sandbox)")
        logs = list_audit_log(limit=200, db_path=db_path)
        if not logs:
            st.caption("No workflow actions recorded in this session yet. Open an exception in Overview to act on it.")
        else:
            st.dataframe(pd.DataFrame(logs), width="stretch", hide_index=True)

        st.divider()
        st.markdown("### Ingestion Batch History, Mapped Columns & Date Warnings")
        bdf = _load_batches_df(db_path)
        if bdf.empty:
            st.caption("No ingestion batches found.")
        else:
            display_cols = [
                c
                for c in [
                    "batch_id",
                    "source_type",
                    "file_name",
                    "rows_seen",
                    "rows_inserted",
                    "rows_duplicate",
                    "rows_quarantined",
                    "column_mappings",
                    "warnings",
                    "started_at",
                ]
                if c in bdf.columns
            ]
            st.dataframe(bdf[display_cols], width="stretch", hide_index=True)


if __name__ == "__main__":
    main()
