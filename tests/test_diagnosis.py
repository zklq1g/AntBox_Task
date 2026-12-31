"""Unit and integration tests for diagnosis, emails, grounding checks, and LLM fallback."""

from __future__ import annotations

from pathlib import Path

from src.diagnosis import (
    generate_customer_and_carrier_emails,
    generate_top_3_diagnoses,
    verify_text_grounding,
)
from src.ingest import ingest_all_seed_files
from src.reconcile import run_reconciliation

AS_OF = "2026-12-31T12:00:00Z"


def _setup_seed_db(temp_db: Path, temp_seed_dir: Path) -> None:
    ingest_all_seed_files(
        db_path=temp_db,
        erp_file=temp_seed_dir / "erp_orders.csv",
        tracking_file=temp_seed_dir / "tracking_events.json",
        invoice_file=temp_seed_dir / "billing_invoices.json",
    )
    run_reconciliation(db_path=temp_db, as_of_utc=AS_OF)


def test_top_3_diagnoses_and_emails_pass_grounding(temp_db: Path, temp_seed_dir: Path) -> None:
    _setup_seed_db(temp_db, temp_seed_dir)

    diag = generate_top_3_diagnoses(db_path=temp_db)
    assert len(diag["items"]) == 3
    for item in diag["items"]:
        assert item["grounding_passed"] is True, item["grounding_mismatches"]
        assert item["order_id"] in item["diagnosis"]
        assert item["dollar_impact_usd"] in item["diagnosis"]
        assert item["provider"] == "deterministic_template"

    emails = generate_customer_and_carrier_emails(db_path=temp_db)
    assert emails["carrier_grounding"].passed is True, emails["carrier_grounding"].mismatches
    assert emails["customer_grounding"].passed is True, emails["customer_grounding"].mismatches
    assert emails["carrier_code"] == "APEX"
    assert emails["customer_order_id"] == "ORD-1025"


def test_grounding_checker_catches_hallucinated_ids_and_amounts(temp_db: Path, temp_seed_dir: Path) -> None:
    _setup_seed_db(temp_db, temp_seed_dir)

    tampered = "Order ORD-1023 had an SLA penalty of $1,861.00 and ghost invoice INV-FAKE-99 on order ORD-8888."
    result = verify_text_grounding(tampered, db_path=temp_db)
    assert result.passed is False
    assert any("ORD-8888" in m for m in result.mismatches)
    assert any("INV-FAKE-99" in m for m in result.mismatches)
    assert any("$1,861.00" in m for m in result.mismatches)


def test_grounding_checker_catches_swapped_amounts_between_orders(temp_db: Path, temp_seed_dir: Path) -> None:
    _setup_seed_db(temp_db, temp_seed_dir)

    # Both $1,620.00 and ORD-1023 exist in SQLite, but $1,620.00 belongs to ORD-1024!
    swapped = "Order ORD-1023 incurred a $1,620.00 SLA penalty."
    result = verify_text_grounding(swapped, db_path=temp_db)
    assert result.passed is False
    assert any("does not belong to order ORD-1023" in m for m in result.mismatches)


def test_emails_use_human_formatting_and_no_internal_jargon(temp_db: Path, temp_seed_dir: Path) -> None:
    _setup_seed_db(temp_db, temp_seed_dir)
    emails = generate_customer_and_carrier_emails(db_path=temp_db)

    assert "A. Invoices on Payment Hold" in emails["carrier_email"]
    assert "B. Service-Level Credit Claims" in emails["carrier_email"]
    assert "OVERDUE_UNDELIVERED" not in emails["carrier_email"]
    assert "CANCELLED_ORDER_BILLED" not in emails["carrier_email"]

    assert "EVT-" not in emails["customer_email"]
    assert "T04:00:00Z" not in emails["customer_email"]
    assert "December 29, 2026 at 4:00 AM UTC" in emails["customer_email"]


def test_llm_hallucination_triggers_safe_template_fallback(temp_db: Path, temp_seed_dir: Path) -> None:
    _setup_seed_db(temp_db, temp_seed_dir)

    def bad_llm(_prompt: str) -> str:
        return "Order ORD-9876 incurred a massive $99,999.99 loss."

    diag = generate_top_3_diagnoses(db_path=temp_db, llm_callable=bad_llm)
    first = diag["items"][0]
    assert first["provider"] == "deterministic_template"
    assert "Grounding check failed" in first["fallback_reason"]
    assert first["grounding_passed"] is True
    assert "$99,999.99" not in first["diagnosis"]


def test_llm_exception_triggers_safe_template_fallback(temp_db: Path, temp_seed_dir: Path) -> None:
    _setup_seed_db(temp_db, temp_seed_dir)

    def crashing_llm(_prompt: str) -> str:
        raise RuntimeError("API quota exhausted")

    diag = generate_top_3_diagnoses(db_path=temp_db, llm_callable=crashing_llm)
    assert all(item["provider"] == "deterministic_template" for item in diag["items"])
    assert all("LLM call failed" in item["fallback_reason"] for item in diag["items"])
    assert all(item["grounding_passed"] is True for item in diag["items"])
