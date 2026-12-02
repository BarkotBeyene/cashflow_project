import logging
from datetime import date, datetime

import pytest

from cashflow.models import CashItem, Expense, Invoice


@pytest.mark.parametrize(
    "invalid_amount",
    [0, -5, float("nan"), float("inf"), float("-inf"), "100", None, True, 10**400],
)
def test_invalid_amount_rejects_construction_and_preserves_updates(
    invalid_amount, caplog
):
    item = CashItem("INV-001", 100, date(2026, 12, 8))

    with pytest.raises(ValueError, match="finite positive number"):
        CashItem("INVALID", invalid_amount, date(2026, 12, 8))

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="cashflow.models"):
        accepted = item.set_amount(invalid_amount)

    assert accepted is False
    assert item.get_amount() == 100
    assert len(caplog.records) == 1
    assert "INV-001" in caplog.text
    assert "update rejected" in caplog.text


def test_valid_update_changes_amount():
    item = CashItem("INV-001", 100, date(2026, 12, 8))

    assert item.set_amount(125.50) is True
    assert item.get_amount() == 125.50


@pytest.mark.parametrize("invalid_date", ["2026-12-08", None, datetime(2026, 12, 8)])
def test_due_date_requires_date_without_time(invalid_date):
    with pytest.raises(ValueError, match="Python date"):
        CashItem("INV-001", 100, invalid_date)


def test_invalid_status_is_rejected():
    with pytest.raises(ValueError, match="status"):
        CashItem("INV-001", 100, date(2026, 12, 8), status="pending")


def test_cash_item_leaves_signed_amount_to_subclasses():
    item = CashItem("INV-001", 100, date(2026, 12, 8))

    with pytest.raises(NotImplementedError):
        item.signed_amount()


@pytest.mark.parametrize("expected_date", [None, date(2026, 12, 13)])
def test_invoice_uses_expected_date_or_due_date(expected_date):
    due = date(2026, 12, 8)
    invoice = Invoice(
        "INV-001", "Harbor Co", 6000, due, expected_date=expected_date
    )

    assert invoice.cash_date() == (expected_date or due)
    assert invoice.get_due_date() == due
    assert invoice.signed_amount() == 6000


@pytest.mark.parametrize("field", ["issue_date", "paid_date", "expected_date"])
@pytest.mark.parametrize("invalid_date", ["2026-12-08", datetime(2026, 12, 8)])
def test_invoice_optional_dates_reject_strings_and_datetimes(field, invalid_date):
    with pytest.raises(ValueError, match=field):
        Invoice(
            "INV-001", "Harbor Co", 6000, date(2026, 12, 8),
            **{field: invalid_date},
        )


def test_valid_invoice_and_expense_construction(sample_invoice, sample_expense):
    assert sample_invoice.get_id() == "INV-001"
    assert sample_invoice.customer == "Harbor Co"
    assert sample_invoice.currency == "USD"
    assert sample_invoice.issue_date == date(2026, 11, 8)
    assert sample_invoice.paid_date is None
    assert sample_invoice.get_due_date() == date(2026, 12, 8)
    assert sample_invoice.cash_date() == date(2026, 12, 13)
    assert sample_invoice.signed_amount() == 6000
    assert sample_invoice.get_status() == "unpaid"

    assert sample_expense.get_id() == "EXP-001"
    assert sample_expense.category == "rent"
    assert sample_expense.description == "Office rent"
    assert sample_expense.cash_date() == date(2026, 11, 25)
    assert sample_expense.signed_amount() == -3500
    assert sample_expense.get_status() == "unpaid"


def test_mixed_cash_items_use_current_amounts_and_correct_signs(
    sample_invoice, sample_expense
):
    sample_invoice.set_amount(5000)
    sample_expense.set_amount(3000)

    items = (sample_invoice, sample_expense)
    assert [item.signed_amount() for item in items] == [5000, -3000]


@pytest.mark.parametrize("item_class", [Invoice, Expense])
@pytest.mark.parametrize("status, expected_paid", [("paid", True), ("unpaid", False)])
def test_paid_status_is_reported_correctly(item_class, status, expected_paid):
    item = item_class("X", "Example", 100, date(2026, 12, 8), status=status)

    assert item.is_paid() is expected_paid
    assert item.get_status() == status


@pytest.mark.parametrize("item_class", [Invoice, Expense])
def test_subclasses_inherit_amount_and_status_validation(item_class):
    with pytest.raises(ValueError, match="finite positive number"):
        item_class("X", "Example", -1, date(2026, 12, 8))

    with pytest.raises(ValueError, match="status"):
        item_class("X", "Example", 100, date(2026, 12, 8), status="pending")
