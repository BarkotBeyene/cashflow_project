from datetime import date, datetime

import pytest

from cashflow.assistant import ReminderDraft, draft_reminder
from cashflow.forecast import overdue
from cashflow.models import Expense, Invoice


AS_OF = date(2026, 11, 20)


@pytest.mark.parametrize(
    "invoice, expected",
    [
        (
            Invoice("INV-USD-001", "Fictional Harbor Co", 100, date(2026, 11, 19)),
            ReminderDraft(
                "Payment reminder: invoice INV-USD-001",
                "Hello Fictional Harbor Co,\n\n"
                "Our records show invoice INV-USD-001 for USD 100.00, due on "
                "2026-11-19, remains unpaid as of 2026-11-20 (1 day overdue).\n\n"
                "Could you confirm the expected payment date? If payment has "
                "already been made, please disregard this reminder.\n\n"
                "Thank you.",
            ),
        ),
        (
            Invoice(
                "INV-EUR-001", "Fictional Euro Studio", 100,
                date(2026, 11, 18), currency="EUR",
            ),
            ReminderDraft(
                "Payment reminder: invoice INV-EUR-001",
                "Hello Fictional Euro Studio,\n\n"
                "Our records show invoice INV-EUR-001 for EUR 100.00, due on "
                "2026-11-18, remains unpaid as of 2026-11-20 (2 days overdue).\n\n"
                "Could you confirm the expected payment date? If payment has "
                "already been made, please disregard this reminder.\n\n"
                "Thank you.",
            ),
        ),
        (
            Invoice(
                "INV-GBP-001", "Fictional Sterling Supplies", 80,
                date(2026, 11, 17), currency="GBP",
            ),
            ReminderDraft(
                "Payment reminder: invoice INV-GBP-001",
                "Hello Fictional Sterling Supplies,\n\n"
                "Our records show invoice INV-GBP-001 for GBP 80.00, due on "
                "2026-11-17, remains unpaid as of 2026-11-20 (3 days overdue).\n\n"
                "Could you confirm the expected payment date? If payment has "
                "already been made, please disregard this reminder.\n\n"
                "Thank you.",
            ),
        ),
    ],
)
def test_approved_examples_are_exact_repeatable_and_leave_invoice_unchanged(
    invoice, expected, no_live_http,
):
    original = vars(invoice).copy()

    assert draft_reminder(invoice, AS_OF) == expected
    assert draft_reminder(invoice, AS_OF) == expected
    assert vars(invoice) == original
    no_live_http.assert_not_called()


@pytest.mark.parametrize(
    "status, due_date, reason",
    [
        ("paid", date(2026, 11, 19), "paid invoices"),
        ("unpaid", AS_OF, "due before as_of"),
        ("unpaid", date(2026, 11, 21), "due before as_of"),
    ],
)
def test_paid_due_today_and_future_invoices_are_ineligible(status, due_date, reason):
    invoice = Invoice("INV-1", "Fictional Customer", 100, due_date, status=status)

    with pytest.raises(ValueError, match=reason):
        draft_reminder(invoice, AS_OF)


@pytest.mark.parametrize("invoice", [None, "UNKNOWN", Expense("EXP-1", "rent", 100, AS_OF)])
def test_missing_or_non_invoice_selections_fail_explicitly(invoice):
    with pytest.raises(ValueError, match="known Invoice"):
        draft_reminder(invoice, AS_OF)


@pytest.mark.parametrize("as_of", [None, datetime(2026, 11, 20)])
def test_invalid_as_of_dates_fail_explicitly(sample_invoice, as_of):
    with pytest.raises(ValueError, match="as_of must be a Python date"):
        draft_reminder(sample_invoice, as_of)


@pytest.mark.parametrize(
    "invoice_id, customer, currency, reason",
    [
        (" ", "Fictional Customer", "USD", "non-empty text"),
        ("INV-1", " ", "USD", "non-empty text"),
        ("INV-1", "Fictional Customer", "CAD", "currency must be"),
    ],
)
def test_missing_details_and_unsupported_currency_fail_explicitly(
    invoice_id, customer, currency, reason,
):
    invoice = Invoice(invoice_id, customer, 100, date(2026, 11, 19), currency=currency)

    with pytest.raises(ValueError, match=reason):
        draft_reminder(invoice, AS_OF)


@pytest.mark.parametrize(
    "currency, amount, expected",
    [
        ("USD", 0.005, "USD 0.005"),
        (" eUr ", 1e-7, "EUR 0.0000001"),
        ("GBP", 1e20, "GBP 100000000000000000000.00"),
    ],
)
def test_original_amount_precision_is_not_rounded_or_written_in_scientific_notation(
    currency, amount, expected,
):
    invoice = Invoice("INV-1", "Fictional Customer", amount, date(2026, 11, 19), currency=currency)

    draft = draft_reminder(invoice, AS_OF)

    assert f"for {expected}, due on" in draft.body
    assert invoice.get_amount() == amount
    assert invoice.currency == currency


def test_cold_cache_drafting_matches_aging_ignores_receipt_dates_and_preserves_ledger(
    ledger, no_live_http,
):
    invoice = Invoice(
        "INV-EUR-001", "Fictional Euro Studio", 100, date(2026, 11, 18),
        currency="EUR", expected_date=date(2026, 11, 21),
    )
    ledger.save_items([invoice, Expense("EXP-1", "rent", 50, AS_OF)])
    original = list(ledger.conn.iterdump())
    aging = overdue(ledger.invoices_df(), AS_OF)
    stored = next(item for item in ledger.open_items(AS_OF) if isinstance(item, Invoice))

    draft = draft_reminder(stored, AS_OF)
    stored.expected_date = date(2026, 12, 21)
    assert draft_reminder(stored, AS_OF) == draft
    stored.expected_date = date(2026, 11, 17)
    assert draft_reminder(stored, AS_OF) == draft

    assert aging["days_overdue"].tolist() == [2]
    assert "(2 days overdue)" in draft.body
    assert "for EUR 100.00," in draft.body
    assert ledger.conn.execute("SELECT COUNT(*) FROM exchange_rates").fetchone()[0] == 0
    assert list(ledger.conn.iterdump()) == original
    no_live_http.assert_not_called()
