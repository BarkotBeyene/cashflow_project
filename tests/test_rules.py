import csv
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from cashflow.forecast import overdue
from cashflow.ledger import ExchangeRate, Ledger, load_csv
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
        ({"currency": "JPY"}, "unsupported currency"),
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


def test_supported_currency_normalization_and_unsupported_warning(
    tmp_path, invoice_row, caplog,
):
    path = tmp_path / "currencies.csv"
    _write_invoices(path, [
        {**invoice_row, "invoice_id": "EUR", "currency": " eUr ", "amount": "100.25"},
        {**invoice_row, "invoice_id": "GBP", "currency": "gBp", "amount": "75.50"},
        {**invoice_row, "invoice_id": "USD", "currency": "usd", "amount": "42"},
        {**invoice_row, "invoice_id": "JPY", "currency": "jpy"},
    ])

    with caplog.at_level(logging.WARNING, logger="cashflow.ledger"):
        items, warnings = load_csv(path, "invoice")

    assert all(isinstance(item, Invoice) for item in items)
    assert [(item.get_id(), item.get_amount()) for item in items] == [
        ("EUR", 100.25), ("GBP", 75.5), ("USD", 42),
    ]
    assert [item.currency for item in items if isinstance(item, Invoice)] == ["EUR", "GBP", "USD"]
    assert len(warnings) == 1
    assert "row 5 (JPY)" in warnings[0]
    assert "unsupported currency JPY" in warnings[0]
    assert "USD, EUR, GBP" in warnings[0]
    assert [record.getMessage() for record in caplog.records] == warnings


@pytest.mark.usefixtures("restore_logging")
def test_fictional_fx_cli_import_reloads_original_values_offline(
    tmp_path, monkeypatch, capsys,
):
    import cli

    monkeypatch.chdir(tmp_path)
    request = Mock(side_effect=AssertionError("invoice imports must not request HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    path = tmp_path / "fx.db"

    result = cli.main([
        "--db", str(path), "import",
        "--invoices", str(DATA / "fx/invoices.csv"),
        "--expenses", str(DATA / "fx/expenses.csv"),
    ])

    assert result == 0
    output = capsys.readouterr()
    assert "Invoice import: 2 accepted, 0 rejected" in output.out
    assert "Expense import: 1 accepted, 0 rejected" in output.out
    assert not output.err
    with closing(Ledger(path)) as reopened:
        invoices = reopened.invoices_df()
        assert invoices["currency"].tolist() == ["EUR", "GBP"]
        assert invoices["amount"].tolist() == [100.25, 75.5]
        items = reopened.open_items(date(2026, 11, 20))
        euro, sterling, expense = items
        assert isinstance(euro, Invoice)
        assert isinstance(sterling, Invoice)
        assert isinstance(expense, Expense)
        assert euro.customer == "Fictional Euro Studio"
        assert euro.issue_date == date(2026, 11, 1)
        assert euro.get_due_date() == date(2026, 12, 8)
        assert euro.expected_date == date(2026, 12, 9)
        assert euro.paid_date is None
        assert sterling.customer == "Fictional Sterling Supplies"
        assert sterling.issue_date == date(2026, 11, 2)
        assert sterling.get_due_date() == date(2026, 12, 10)
        assert sterling.expected_date is None
        assert sterling.paid_date is None
        assert expense.get_amount() == 50
        assert reopened.conn.execute("SELECT COUNT(*) FROM exchange_rates").fetchone()[0] == 0
    request.assert_not_called()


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


@pytest.fixture
def exchange_rate():
    return ExchangeRate(
        "EUR", "USD", date(2026, 11, 20), Decimal("1.0991234567890123456789"),
        "Frankfurter v2 / ECB",
        datetime(2026, 12, 4, 19, 0, tzinfo=timezone(timedelta(hours=-5))),
    )


def test_read_only_lookup_preserves_paid_invoice_details_and_prevents_writes(tmp_path):
    path = tmp_path / "ledger #1?.db"
    invoice = Invoice(
        "PAID'1", "Fictional Customer", 100.25, date(2026, 11, 19),
        status="paid", currency="EUR", issue_date=date(2026, 11, 1),
        paid_date=date(2026, 11, 20), expected_date=date(2026, 11, 18),
    )
    with closing(Ledger(path)) as ledger:
        ledger.save_items([invoice])
    original = path.read_bytes()

    with closing(Ledger(path, read_only=True)) as ledger:
        loaded = ledger.get_invoice("PAID'1")
        assert loaded is not None
        assert vars(loaded) == vars(invoice)
        assert ledger.get_invoice("PAID'1' OR 1=1 --") is None
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ledger.save_items([Expense("EXP-1", "rent", 50, date(2026, 11, 20))])

    assert path.read_bytes() == original


def test_exchange_rates_survive_reopen_and_upgrade_existing_database(
    tmp_path, sample_invoice, sample_expense, exchange_rate
):
    path = tmp_path / "existing.db"
    with closing(Ledger(path)) as ledger:
        ledger.save_items([sample_invoice, sample_expense])
        original_invoices = ledger.invoices_df()
        # Recreate the pre-Day-4 database layout without the additive table.
        with ledger.conn:
            ledger.conn.execute("DROP TABLE exchange_rates")

    with closing(Ledger(path)) as upgraded:
        pd.testing.assert_frame_equal(upgraded.invoices_df(), original_invoices)
        assert [item.get_amount() for item in upgraded.open_items(date(2026, 11, 20))] == [
            6000, 3500,
        ]
        upgraded.save_exchange_rates([exchange_rate])

    with closing(Ledger(path)) as reopened:
        stored = reopened.read_exchange_rates(
            "EUR", "USD", exchange_rate.provider, date(2026, 11, 20), date(2026, 11, 20),
        )
        assert stored == [exchange_rate]
        assert str(stored[0].rate_to_usd) == "1.0991234567890123456789"
        assert stored[0].retrieved_at.isoformat() == "2026-12-05T00:00:00+00:00"
        pd.testing.assert_frame_equal(reopened.invoices_df(), original_invoices)


def test_exchange_rate_upsert_and_bounded_reads_isolate_pair_and_provider(
    ledger, exchange_rate
):
    older = replace(exchange_rate, effective_date=date(2026, 11, 13))
    newer = replace(exchange_rate, effective_date=date(2026, 11, 21))
    revised = replace(
        exchange_rate, rate_to_usd=Decimal("1.10"),
        retrieved_at=exchange_rate.retrieved_at + timedelta(hours=1),
    )
    ledger.save_exchange_rates([
        exchange_rate, older, newer,
        replace(exchange_rate, source_currency="GBP", rate_to_usd=Decimal("1.3125")),
        replace(exchange_rate, provider="Other provider"),
    ])
    ledger.save_exchange_rates([revised])

    assert ledger.read_exchange_rates(
        "EUR", "USD", exchange_rate.provider, date(2026, 11, 13), date(2026, 11, 20),
    ) == [revised, older]
    assert ledger.conn.execute("SELECT COUNT(*) FROM exchange_rates").fetchone()[0] == 5
    assert ledger.read_exchange_rates(
        "EUR", "USD", exchange_rate.provider, date(2026, 11, 22), date(2026, 11, 23),
    ) == []
    with pytest.raises(ValueError, match="start_date"):
        ledger.read_exchange_rates(
            "EUR", "USD", exchange_rate.provider, date(2026, 11, 21), date(2026, 11, 20),
        )


def test_failed_exchange_rate_write_rolls_back_revisions_and_new_rows(
    ledger, exchange_rate
):
    ledger.save_exchange_rates([exchange_rate])
    ledger.conn.executescript("""
        CREATE TRIGGER reject_gbp BEFORE INSERT ON exchange_rates
        WHEN NEW.source_currency = 'GBP'
        BEGIN SELECT RAISE(ABORT, 'forced cache write failure'); END;
    """)

    with pytest.raises(sqlite3.IntegrityError, match="forced cache write failure"):
        ledger.save_exchange_rates([
            replace(exchange_rate, rate_to_usd=Decimal("1.20")),
            replace(exchange_rate, effective_date=date(2026, 11, 19)),
            replace(exchange_rate, source_currency="GBP"),
        ])

    assert ledger.read_exchange_rates(
        "EUR", "USD", exchange_rate.provider, date(2026, 11, 13), date(2026, 11, 20),
    ) == [exchange_rate]
    assert ledger.conn.execute("SELECT COUNT(*) FROM exchange_rates").fetchone()[0] == 1


@pytest.mark.parametrize("rate_text", ["0", "-1", "NaN", "sNaN", "Infinity", "-Infinity", "bad"])
def test_database_rejects_invalid_decimal_rates_without_corrupting_cache(
    ledger, exchange_rate, rate_text
):
    ledger.save_exchange_rates([exchange_rate])

    with pytest.raises(sqlite3.IntegrityError), ledger.conn:
        ledger.conn.execute("UPDATE exchange_rates SET rate_to_usd = ?", (rate_text,))

    assert ledger.read_exchange_rates(
        "EUR", "USD", exchange_rate.provider, exchange_rate.effective_date,
        exchange_rate.effective_date,
    ) == [exchange_rate]


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"rate_to_usd": Decimal("NaN")}, "finite positive Decimal"),
        ({"rate_to_usd": Decimal("0")}, "finite positive Decimal"),
        ({"source_currency": "JPY"}, "source"),
        ({"target_currency": "EUR"}, "target"),
        ({"source_currency": "USD"}, "must equal 1"),
        ({"provider": " "}, "provider"),
        ({"effective_date": datetime(2026, 11, 20)}, "Python date"),
        ({"retrieved_at": datetime(2026, 12, 4)}, "timezone-aware"),
    ],
)
def test_exchange_rate_rejects_invalid_observation(exchange_rate, changes, reason):
    with pytest.raises(ValueError, match=reason):
        replace(exchange_rate, **changes)


def test_exchange_rate_only_database_remains_empty_for_demo_import(ledger, exchange_rate):
    ledger.save_exchange_rates([exchange_rate])

    assert ledger.is_empty()


def test_overdue_by_customer_groups_unpaid_and_excludes_due_today_or_paid(ledger):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice("A1", "Harbor Co", 100, date(2026, 11, 1)),
        Invoice("A2", "Harbor Co", 250, date(2026, 11, 19)),
        Invoice("B1", "Lumen Labs", 500, date(2026, 10, 1)),
        Invoice("C1", "Today", 1000, as_of),
        Invoice("D1", "Future", 1000, date(2026, 11, 21)),
        Invoice("A3", "Harbor Co", 1000, date(2026, 11, 1), status="paid"),
        Expense("E1", "rent", 1000, date(2026, 11, 1)),
    ])

    result = ledger.overdue_by_customer(as_of)

    assert list(result.columns) == ["customer", "open_invoices", "owed"]
    assert result.to_dict("records") == [
        {"customer": "Lumen Labs", "open_invoices": 1, "owed": 500},
        {"customer": "Harbor Co", "open_invoices": 2, "owed": 350},
    ]


def test_overdue_by_customer_returns_empty_dataframe_with_expected_columns(ledger):
    ledger.save_items([Invoice("I1", "Harbor Co", 100, date(2026, 11, 20))])

    result = ledger.overdue_by_customer(date(2026, 11, 20))

    assert result.empty
    assert list(result.columns) == ["customer", "open_invoices", "owed"]


def test_overdue_by_customer_rejects_foreign_currency_without_conversion(ledger):
    ledger.save_items([
        Invoice("USD", "Harbor Co", 100, date(2026, 11, 1)),
        Invoice("EUR", "Harbor Co", 100, date(2026, 11, 1), currency="EUR"),
    ])

    with pytest.raises(ValueError, match="non-USD invoices require conversion"):
        ledger.overdue_by_customer(date(2026, 11, 20))


@pytest.mark.parametrize(
    "offset, expected_overdue",
    [(-1, True), (0, False), (1, False)],
)
def test_overdue_boundary_yesterday_today_tomorrow(ledger, offset, expected_overdue):
    as_of = date(2026, 11, 20)
    ledger.save_items([Invoice("I1", "Harbor Co", 100, as_of + timedelta(days=offset))])

    result = overdue(ledger.invoices_df(), as_of)

    assert (len(result) == 1) is expected_overdue
    if expected_overdue:
        assert result.iloc[0]["days_overdue"] == 1
        assert result.iloc[0]["bucket"] == "1-30"


def test_overdue_aging_boundaries_sort_and_exclude_paid(ledger):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice(f"I{days}", "Harbor Co", 100, as_of - timedelta(days=days))
        for days in (30, 31, 60, 61)
    ] + [
        Invoice("PAID", "Harbor Co", 500, as_of - timedelta(days=90), status="paid"),
    ])
    invoices = ledger.invoices_df()
    original = invoices.copy(deep=True)

    result = overdue(invoices, as_of)

    assert result["invoice_id"].tolist() == ["I61", "I60", "I31", "I30"]
    assert result["days_overdue"].tolist() == [61, 60, 31, 30]
    assert result["bucket"].tolist() == ["61+", "31-60", "31-60", "1-30"]
    pd.testing.assert_frame_equal(invoices, original)


def test_overdue_empty_ledger_returns_expected_columns(ledger):
    invoices = ledger.invoices_df()

    result = overdue(invoices, date(2026, 11, 20))

    assert result.empty
    assert list(result.columns) == list(invoices.columns) + ["days_overdue", "bucket"]


def test_overdue_rejects_missing_due_date_instead_of_silently_excluding_it():
    invoices = pd.DataFrame({"status": ["unpaid"], "due_date": [None]})

    with pytest.raises(ValueError, match="valid due dates"):
        overdue(invoices, date(2026, 11, 20))
