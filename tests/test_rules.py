import csv
import logging
import sqlite3
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from cashflow.ledger import Ledger, load_csv
from cashflow.models import CashItem, Expense, Invoice


DATA = Path(__file__).resolve().parents[1] / "data"


@pytest.fixture
def invoice_row():
    return {
        "invoice_id": "INV-001",
        "customer": "Harbor Co",
        "amount": "6000",
        "currency": "USD",
        "issue_date": "2026-11-08",
        "due_date": "2026-12-08",
        "status": "unpaid",
        "paid_date": "",
        "expected_payment_date": "2026-12-13",
    }


def _write_invoices(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def test_reference_csvs_load_with_no_warnings():
    invoices, invoice_warnings = load_csv(DATA / "example/invoices.csv", "invoice")
    expenses, expense_warnings = load_csv(DATA / "example/expenses.csv", "expense")

    assert invoice_warnings == expense_warnings == []
    assert len(invoices) == 1
    invoice = invoices[0]
    assert isinstance(invoice, Invoice)
    assert invoice.get_amount() == 6000
    assert invoice.issue_date == date(2026, 11, 8)
    assert invoice.expected_date == date(2026, 12, 8)
    assert invoice.paid_date is None
    assert len(expenses) == 3
    assert all(isinstance(item, Expense) for item in expenses)
    assert [item.signed_amount() for item in expenses] == [-3500, -7500, -2000]


def test_bad_rows_produce_exactly_four_returned_and_logged_warnings(caplog):
    with caplog.at_level(logging.WARNING, logger="cashflow.ledger"):
        items, warnings = load_csv(DATA / "bad_rows.csv", "invoice")

    assert [item.get_id() for item in items] == ["INV-101"]
    assert len(warnings) == 4
    assert [message.split(" (")[0] for message in warnings] == [
        "row 3", "row 4", "row 5", "row 6",
    ]
    assert [record.getMessage() for record in caplog.records] == warnings
    assert "due_date" in warnings[0]
    assert "abc" in warnings[1]
    assert "positive" in warnings[2]
    assert "duplicate" in warnings[3]


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"invoice_id": ""}, "invoice_id"),
        ({"customer": "   "}, "customer"),
        ({"amount": "0"}, "positive"),
        ({"amount": "NaN"}, "finite"),
        ({"amount": "inf"}, "finite"),
        ({"status": "pending"}, "status"),
        ({"currency": "EUR"}, "only USD"),
        ({"due_date": "20261208"}, "YYYY-MM-DD"),
        ({"due_date": "2026-02-30"}, "YYYY-MM-DD"),
        ({"due_date": "2026-11-07"}, "due_date cannot precede"),
        ({"paid_date": "2026-11-07", "status": "paid"}, "paid_date cannot precede"),
        ({"expected_payment_date": "2026-11-07"}, "expected_payment_date cannot precede"),
        ({"status": "paid"}, "require paid_date"),
        ({"paid_date": "2026-12-08"}, "unpaid invoices cannot"),
    ],
)
def test_invalid_invoice_rows_are_skipped(tmp_path, invoice_row, changes, reason):
    invoice_row.update(changes)
    path = tmp_path / "invoices.csv"
    _write_invoices(path, [invoice_row])

    items, warnings = load_csv(path, "invoice")

    assert items == []
    assert len(warnings) == 1
    assert reason in warnings[0]


def test_rejected_id_does_not_prevent_later_valid_row(tmp_path, invoice_row):
    path = tmp_path / "invoices.csv"
    _write_invoices(path, [{**invoice_row, "amount": "-1"}, invoice_row, invoice_row])

    items, warnings = load_csv(path, "invoice")

    assert len(items) == 1
    assert len(warnings) == 2
    assert "row 4" in warnings[1]
    assert "duplicate id INV-001" in warnings[1]


def test_paid_invoice_dates_and_whitespace_are_loaded(tmp_path, invoice_row):
    invoice_row.update(
        customer=" Harbor Co ", currency="usd", status="paid",
        paid_date="2026-12-10", expected_payment_date="",
    )
    path = tmp_path / "invoices.csv"
    _write_invoices(path, [invoice_row])

    items, warnings = load_csv(path, "invoice")

    assert warnings == []
    invoice = items[0]
    assert isinstance(invoice, Invoice)
    assert invoice.customer == "Harbor Co"
    assert invoice.currency == "USD"
    assert invoice.is_paid()
    assert invoice.paid_date == date(2026, 12, 10)
    assert invoice.expected_date is None


@pytest.mark.parametrize("kind", ["", "invoices", "other"])
def test_invalid_kind_fails_before_opening_file(tmp_path, kind):
    with pytest.raises(ValueError, match="kind"):
        load_csv(tmp_path / "missing.csv", kind)


def test_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_csv(tmp_path / "missing.csv", "invoice")


@pytest.mark.parametrize(
    "contents, reason",
    [
        ("", "header"),
        ("invoice_id,amount\nINV-001,100\n", "required columns"),
    ],
)
def test_invalid_headers_fail_explicitly(tmp_path, contents, reason):
    path = tmp_path / "invoices.csv"
    path.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match=reason):
        load_csv(path, "invoice")


def test_short_and_extra_value_rows_are_skipped(tmp_path, invoice_row):
    path = tmp_path / "invoices.csv"
    _write_invoices(path, [invoice_row])
    contents = path.read_text(encoding="utf-8")
    header, row = contents.splitlines()
    path.write_text(
        f"{header}\nINV-002,Harbor Co\n{row},extra\n{row}\n", encoding="utf-8"
    )

    items, warnings = load_csv(path, "invoice")

    assert len(items) == 1
    assert len(warnings) == 2
    assert all("number of values" in warning for warning in warnings)


def test_items_survive_database_close_and_reopen(
    tmp_path, sample_invoice, sample_expense
):
    path = tmp_path / "ledger.db"
    sample_invoice.customer = "Harbor's Co"
    original = Ledger(path)
    try:
        original.save_items([sample_invoice, sample_expense])
    finally:
        original.close()

    reopened = Ledger(path)
    try:
        items = reopened.open_items(date(2026, 11, 20))
    finally:
        reopened.close()

    assert len(items) == 2
    invoice, expense = items
    assert isinstance(invoice, Invoice)
    assert invoice.get_id() == sample_invoice.get_id()
    assert invoice.customer == "Harbor's Co"
    assert invoice.currency == sample_invoice.currency
    assert invoice.issue_date == date(2026, 11, 8)
    assert invoice.paid_date is None
    assert invoice.expected_date == date(2026, 12, 13)
    assert invoice.get_due_date() == date(2026, 12, 8)
    assert invoice.signed_amount() == 6000
    assert isinstance(expense, Expense)
    assert expense.get_id() == sample_expense.get_id()
    assert expense.category == "rent"
    assert expense.description == "Office rent"
    assert expense.cash_date() == date(2026, 11, 25)
    assert expense.signed_amount() == -3500


def test_reimport_replaces_existing_records_without_duplicates(
    ledger, sample_invoice, sample_expense
):
    ledger.save_items([sample_invoice, sample_expense])
    invoice = Invoice(
        sample_invoice.get_id(), "Updated customer", 7000, date(2026, 12, 10),
        currency="USD", issue_date=date(2026, 11, 9),
    )
    expense = Expense(
        sample_expense.get_id(), "supplier", 250, date(2026, 12, 1),
        description="Replacement bill",
    )

    ledger.save_items([invoice, expense])
    items = ledger.open_items(date(2026, 11, 20))

    assert len(items) == 2
    reloaded_invoice, reloaded_expense = items
    assert isinstance(reloaded_invoice, Invoice)
    assert reloaded_invoice.customer == "Updated customer"
    assert reloaded_invoice.get_amount() == 7000
    assert reloaded_invoice.get_due_date() == date(2026, 12, 10)
    assert reloaded_invoice.issue_date == date(2026, 11, 9)
    assert reloaded_invoice.expected_date is None
    assert isinstance(reloaded_expense, Expense)
    assert reloaded_expense.category == "supplier"
    assert reloaded_expense.get_amount() == 250
    assert reloaded_expense.get_due_date() == date(2026, 12, 1)
    assert reloaded_expense.description == "Replacement bill"
    assert len(ledger.invoices_df()) == 1


def test_open_items_excludes_paid_but_keeps_past_and_future_items(
    ledger, sample_invoice
):
    past_expense = Expense("PAST", "rent", 500, date(2026, 11, 1))
    paid_invoice = Invoice(
        "PAID-INV", "Harbor Co", 100, date(2026, 11, 15),
        status="paid", paid_date=date(2026, 11, 16),
    )
    paid_expense = Expense(
        "PAID-EXP", "rent", 100, date(2026, 12, 1), status="paid",
    )
    ledger.save_items([sample_invoice, past_expense, paid_invoice, paid_expense])

    items = ledger.open_items(date(2026, 11, 20))

    assert [item.get_id() for item in items] == ["INV-001", "PAST"]
    assert all(not item.is_paid() for item in items)
    history = ledger.invoices_df().set_index("invoice_id")
    assert history.loc["PAID-INV", "status"] == "paid"
    assert history.loc["PAID-INV", "paid_date"] == pd.Timestamp("2026-11-16")


@pytest.mark.parametrize("populated", [False, True])
def test_invoices_dataframe_has_schema_and_parsed_dates(
    ledger, sample_invoice, populated
):
    if populated:
        ledger.save_items([sample_invoice])

    frame = ledger.invoices_df()

    assert list(frame.columns) == [
        "invoice_id", "customer", "amount", "currency", "issue_date", "due_date",
        "status", "paid_date", "expected_payment_date",
    ]
    assert len(frame) == int(populated)
    for column in ("issue_date", "due_date", "paid_date", "expected_payment_date"):
        assert pd.api.types.is_datetime64_any_dtype(frame[column])
    if populated:
        assert frame.loc[0, "due_date"] == pd.Timestamp("2026-12-08")
        assert frame.loc[0, "expected_payment_date"] == pd.Timestamp("2026-12-13")
        assert pd.isna(frame.loc[0, "paid_date"])


def test_invoice_without_optional_dates_round_trips(ledger):
    ledger.save_items([Invoice("MINIMAL", "Harbor Co", 100, date(2026, 12, 1))])

    invoice = ledger.open_items(date(2026, 11, 20))[0]

    assert isinstance(invoice, Invoice)
    assert invoice.issue_date is None
    assert invoice.paid_date is None
    assert invoice.expected_date is None
    assert invoice.cash_date() == date(2026, 12, 1)


def test_failed_batch_rolls_back_replacements_and_new_records(
    ledger, sample_invoice, sample_expense
):
    ledger.save_items([sample_invoice])
    replacement = Invoice("INV-001", "Changed", 1, date(2026, 12, 1))
    unsupported = CashItem("BASE", 100, date(2026, 12, 1))

    with pytest.raises(TypeError, match="Invoice or Expense"):
        ledger.save_items([replacement, sample_expense, unsupported])

    items = ledger.open_items(date(2026, 11, 20))
    assert len(items) == 1
    assert isinstance(items[0], Invoice)
    assert items[0].customer == "Harbor Co"
    assert items[0].get_amount() == 6000


@pytest.mark.parametrize("table", ["invoices", "expenses"])
@pytest.mark.parametrize("amount", [0, -1])
def test_database_rejects_nonpositive_amounts(
    ledger, sample_invoice, sample_expense, table, amount
):
    ledger.save_items([sample_invoice, sample_expense])

    with pytest.raises(sqlite3.IntegrityError), ledger.conn:
        if table == "invoices":
            ledger.conn.execute("UPDATE invoices SET amount = ?", (amount,))
        else:
            ledger.conn.execute("UPDATE expenses SET amount = ?", (amount,))

    assert [item.get_amount() for item in ledger.open_items(date(2026, 11, 20))] == [
        6000, 3500,
    ]
