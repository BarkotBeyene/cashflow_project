import logging
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from cashflow.forecast import (
    _cash_days, _validate_cash, _validate_nonnegative_integer, before_window,
    beyond_window, customer_habits, daily_forecast, expected_dates, overdue_expenses,
    summary,
)
from cashflow.ledger import load_csv
from cashflow.models import Expense, Invoice


@pytest.mark.parametrize(
    "delay, expected_day",
    [(0, -1), (1, 0), (2, 1)],
)
def test_past_receipt_is_retained_and_delay_applied_before_classification(
    delay, expected_day
):
    invoice = Invoice("INV-1", "Customer", 100, date(2026, 11, 19))

    events = _cash_days([invoice], date(2026, 11, 20), delay)

    assert events == [(expected_day, 100, invoice)]


def test_open_expenses_keep_future_date_and_clamp_past_due_to_day_zero():
    past = Expense("EXP-1", "rent", 500, date(2026, 11, 19))
    today = Expense("EXP-2", "rent", 300, date(2026, 11, 20))
    future = Expense("EXP-3", "rent", 200, date(2026, 11, 25))

    events = _cash_days([past, today, future], date(2026, 11, 20), delay=14)

    assert events == [(0, -500, past), (0, -300, today), (5, -200, future)]


def test_expected_date_is_used_and_paid_items_are_excluded():
    invoice = Invoice(
        "INV-1", "Customer", 100, date(2026, 11, 21),
        expected_date=date(2026, 11, 25),
    )
    paid_invoice = Invoice(
        "INV-2", "Customer", 200, date(2026, 11, 25), status="paid", currency="EUR",
    )
    paid_expense = Expense("EXP-1", "rent", 300, date(2026, 11, 25), status="paid")

    events = _cash_days(
        [invoice, paid_invoice, paid_expense], date(2026, 11, 20), delay=2
    )

    assert events == [(7, 100, invoice)]
    assert invoice.cash_date() == date(2026, 11, 25)


@pytest.mark.parametrize("currency", ["EUR", "GBP"])
def test_forecast_rejects_unconverted_foreign_receipts(currency):
    invoice = Invoice("FX", "Fictional Customer", 100, date(2026, 11, 21), currency=currency)

    with pytest.raises(ValueError, match="non-USD invoices require conversion"):
        daily_forecast(1000, [invoice], date(2026, 11, 20))

    assert invoice.get_amount() == 100
    assert invoice.currency == currency


def test_no_items_produces_no_events():
    assert _cash_days([], date(2026, 11, 20)) == []


@pytest.mark.parametrize(
    "cash", [True, False, float("nan"), float("inf"), float("-inf"), "100", None, 10**400]
)
def test_invalid_cash_is_rejected(cash):
    with pytest.raises(ValueError, match="cash must be a finite number"):
        _validate_cash(cash)


@pytest.mark.parametrize("cash", [-100, -0.5, 0, 100.5])
def test_finite_cash_including_negative_is_valid(cash):
    _validate_cash(cash)


@pytest.mark.parametrize("name", ["days", "delay"])
@pytest.mark.parametrize("value", [-1, 1.5, 1.0, True, False, float("nan"), float("inf")])
def test_invalid_horizon_or_delay_is_rejected(name, value):
    with pytest.raises(ValueError, match=f"{name} must be a non-negative integer"):
        _validate_nonnegative_integer(value, name)


@pytest.mark.parametrize("value", [0, 1, 30])
@pytest.mark.parametrize("name", ["days", "delay"])
def test_nonnegative_integer_horizon_or_delay_is_valid(name, value):
    _validate_nonnegative_integer(value, name)


@pytest.mark.parametrize("delay", [-1, 1.5, True, float("nan")])
def test_cash_days_rejects_invalid_delay_even_without_items(delay):
    with pytest.raises(ValueError, match="delay must be a non-negative integer"):
        _cash_days([], date(2026, 11, 20), delay)


@pytest.mark.parametrize(
    "delay, end, minimum",
    [(0, 3000, -1000), (14, -3000, -3000)],
)
def test_reference_csvs_produce_expected_daily_balances(delay, end, minimum):
    data = Path(__file__).resolve().parents[1] / "data" / "example"
    invoices, invoice_warnings = load_csv(data / "invoices.csv", "invoice")
    expenses, expense_warnings = load_csv(data / "expenses.csv", "expense")

    frame = daily_forecast(10000, invoices + expenses, date(2026, 11, 20), delay=delay)

    assert invoice_warnings == expense_warnings == []
    assert list(frame.columns) == ["date", "inflow", "outflow", "balance"]
    assert len(frame) == 31
    assert frame["date"].iloc[0].date() == date(2026, 11, 20)
    assert frame["date"].iloc[-1].date() == date(2026, 12, 20)
    assert frame["balance"].iloc[-1] == end
    assert frame["balance"].min() == minimum


def test_same_day_events_accumulate_and_paid_items_are_excluded():
    day = date(2026, 11, 25)
    items = [
        Invoice("I1", "A", 500, day),
        Invoice("I2", "B", 300, day),
        Expense("E1", "rent", 200, day),
        Expense("E2", "rent", 100, day),
        Invoice("I3", "C", 1000, day, status="paid"),
        Expense("E3", "rent", 1000, day, status="paid"),
    ]

    frame = daily_forecast(1000, items, date(2026, 11, 20))

    assert frame.loc[5, "inflow"] == 800
    assert frame.loc[5, "outflow"] == 300
    assert frame.loc[5, "balance"] == 1500
    assert frame["balance"].iloc[-1] == 1500


def test_window_includes_days_zero_and_30_but_not_31_or_before():
    items = [
        Invoice("BEFORE", "A", 1000, date(2026, 11, 19)),
        Invoice("ZERO", "A", 100, date(2026, 11, 20)),
        Invoice("THIRTY", "A", 200, date(2026, 12, 20)),
        Invoice("THIRTYONE", "A", 400, date(2026, 12, 21)),
        Expense("PAST", "rent", 50, date(2026, 11, 19)),
    ]

    frame = daily_forecast(1000, items, date(2026, 11, 20))

    assert frame.loc[0, "inflow"] == 100
    assert frame.loc[0, "outflow"] == 50
    assert frame.loc[0, "balance"] == 1050
    assert frame.loc[30, "inflow"] == 200
    assert frame.loc[30, "balance"] == 1250
    assert frame["inflow"].sum() == 300
    assert [item.get_id() for item in beyond_window(items, date(2026, 11, 20))] == [
        "THIRTYONE",
    ]


@pytest.mark.parametrize("days, expected_rows", [(0, 1), (30, 31)])
def test_empty_forecast_has_constant_negative_balance(days, expected_rows):
    frame = daily_forecast(-100, [], date(2026, 11, 20), days=days)

    assert len(frame) == expected_rows
    assert frame["balance"].tolist() == [-100] * expected_rows
    assert frame["inflow"].sum() == frame["outflow"].sum() == 0


@pytest.mark.parametrize(
    "delay, expected_inflow, expected_disclosed",
    [(0, [0, 0], True), (1, [100, 0], False), (2, [0, 100], False)],
)
def test_past_receipt_disclosure_and_forecast_follow_delayed_date(
    delay, expected_inflow, expected_disclosed
):
    as_of = date(2026, 11, 20)
    invoice = Invoice("PAST", "Customer", 100, date(2026, 11, 19))
    items = [invoice]

    frame = daily_forecast(1000, items, as_of, days=1, delay=delay)

    assert frame["inflow"].tolist() == expected_inflow
    assert before_window(items, as_of, delay) == ([invoice] if expected_disclosed else [])


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"cash": float("nan")}, "cash"),
        ({"cash": float("inf")}, "cash"),
        ({"cash": True}, "cash"),
        ({"cash": "100"}, "cash"),
        ({"days": -1}, "days"),
        ({"days": 1.5}, "days"),
        ({"days": False}, "days"),
        ({"delay": -1}, "delay"),
        ({"delay": 1.5}, "delay"),
        ({"delay": True}, "delay"),
    ],
)
def test_daily_forecast_validates_public_inputs(kwargs, message):
    args = {"cash": 1000, "items": [], "as_of": date(2026, 11, 20)}
    args.update(kwargs)

    with pytest.raises(ValueError, match=message):
        daily_forecast(**args)


@pytest.mark.parametrize(
    "delay, end, minimum, min_date, beyond_ids",
    [
        (0, 3000, -1000, date(2026, 12, 5), []),
        (14, -3000, -3000, date(2026, 12, 18), ["INV-001"]),
    ],
)
def test_reference_summary_and_beyond_window(delay, end, minimum, min_date, beyond_ids):
    data = Path(__file__).resolve().parents[1] / "data" / "example"
    invoices, _ = load_csv(data / "invoices.csv", "invoice")
    expenses, _ = load_csv(data / "expenses.csv", "expense")
    items = invoices + expenses
    as_of = date(2026, 11, 20)

    result = summary(daily_forecast(10000, items, as_of, delay=delay))

    assert result == {
        "end": end,
        "min": minimum,
        "min_date": min_date,
        "first_negative_date": date(2026, 12, 5),
    }
    assert type(result["min_date"]) is date
    assert type(result["first_negative_date"]) is date
    assert [item.get_id() for item in beyond_window(items, as_of, 30, delay)] == beyond_ids


def test_summary_uses_earliest_tied_minimum_and_does_not_treat_zero_as_negative():
    items = [
        Expense("ZERO", "rent", 100, date(2026, 11, 21)),
        Expense("NEG", "rent", 50, date(2026, 11, 23)),
    ]
    frame = daily_forecast(100, items, date(2026, 11, 20), days=5)

    result = summary(frame.iloc[::-1])

    assert result == {
        "end": -50,
        "min": -50,
        "min_date": date(2026, 11, 23),
        "first_negative_date": date(2026, 11, 23),
    }


def test_summary_zero_balance_is_not_negative():
    expense = Expense("E", "rent", 100, date(2026, 11, 21))

    result = summary(daily_forecast(100, [expense], date(2026, 11, 20)))

    assert result["min"] == 0
    assert result["min_date"] == date(2026, 11, 21)
    assert result["first_negative_date"] is None


def test_summary_rejects_empty_or_nonfinite_forecasts():
    frame = daily_forecast(100, [], date(2026, 11, 20))
    with pytest.raises(ValueError, match="at least one row"):
        summary(frame.iloc[0:0])
    frame.loc[0, "balance"] = float("nan")
    with pytest.raises(ValueError, match="valid and finite"):
        summary(frame)


@pytest.mark.parametrize("delay, disclosed", [(0, True), (1, False), (2, False)])
def test_before_window_disclosure_applies_delay_first(delay, disclosed):
    as_of = date(2026, 11, 20)
    past = Invoice("PAST", "A", 100, date(2026, 11, 19))
    paid = Invoice("PAID", "A", 200, date(2026, 11, 19), status="paid")

    assert before_window([past, paid], as_of, delay) == ([past] if disclosed else [])


def test_beyond_window_discloses_both_future_item_types_but_not_paid():
    as_of = date(2026, 11, 20)
    day_30 = Invoice("IN", "A", 100, date(2026, 12, 20))
    day_31 = Invoice("OUT", "A", 200, date(2026, 12, 21))
    future_expense = Expense("EXP", "rent", 300, date(2026, 12, 21))
    paid = Expense("PAID", "rent", 400, date(2026, 12, 21), status="paid")

    assert beyond_window([day_30, day_31, future_expense, paid], as_of, 30) == [
        day_31, future_expense,
    ]


def test_overdue_expense_disclosure_does_not_change_forecast_balance():
    as_of = date(2026, 11, 20)
    past = Expense("PAST", "rent", 300, date(2026, 11, 19))
    today = Expense("TODAY", "rent", 100, as_of)
    paid = Expense("PAID", "rent", 400, date(2026, 11, 19), status="paid")
    past_invoice = Invoice("INV", "A", 200, date(2026, 11, 19))
    items = [past, today, paid, past_invoice]

    frame = daily_forecast(1000, items, as_of, days=0)

    assert overdue_expenses(items, as_of) == [past]
    assert before_window(items, as_of) == [past_invoice]
    assert frame.loc[0, "outflow"] == 400
    assert frame.loc[0, "balance"] == 600


@pytest.mark.parametrize("days", [-1, True, 1.5])
def test_beyond_window_validates_horizon(days):
    with pytest.raises(ValueError, match="days"):
        beyond_window([], date(2026, 11, 20), days)


@pytest.mark.parametrize("delay", [-1, True, 1.5])
def test_disclosures_validate_delay(delay):
    with pytest.raises(ValueError, match="delay"):
        before_window([], date(2026, 11, 20), delay)
    with pytest.raises(ValueError, match="delay"):
        beyond_window([], date(2026, 11, 20), 30, delay)


def test_customer_habits_use_only_paid_history_through_as_of(ledger):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice("A1", "Harbor", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 11)),
        Invoice("A2", "Harbor", 100, date(2026, 11, 6),
                status="paid", paid_date=as_of),
        Invoice("A3", "Harbor", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 11, 21)),
        Invoice("A4", "Harbor", 100, date(2026, 11, 1)),
        Invoice("B1", "Early", 100, date(2026, 11, 10),
                status="paid", paid_date=date(2026, 11, 5)),
    ])
    invoices = ledger.invoices_df()
    original = invoices.copy(deep=True)

    habits = customer_habits(invoices, as_of)

    assert habits.index.name == "customer"
    assert list(habits.columns) == ["avg_days_late", "n_paid"]
    assert habits.loc["Harbor", "avg_days_late"] == 12
    assert habits.loc["Harbor", "n_paid"] == 2
    assert habits.loc["Early", "avg_days_late"] == -5
    assert habits.loc["Early", "n_paid"] == 1
    pd.testing.assert_frame_equal(invoices, original)


def test_customer_habits_logs_and_excludes_missing_history_dates(caplog):
    invoices = pd.DataFrame({
        "customer": ["Harbor", "Harbor", "Harbor"],
        "status": ["paid", "paid", "paid"],
        "due_date": ["2026-11-01", "2026-11-01", None],
        "paid_date": ["2026-11-11", None, "2026-11-12"],
    })

    with caplog.at_level(logging.WARNING, logger="cashflow.forecast"):
        habits = customer_habits(invoices, date(2026, 11, 20))

    assert habits.loc["Harbor", "avg_days_late"] == 10
    assert habits.loc["Harbor", "n_paid"] == 1
    assert len(caplog.records) == 2
    assert "without a payment date" in caplog.text
    assert "without a due date" in caplog.text


@pytest.mark.parametrize("with_unpaid_invoice", [False, True])
def test_customer_habits_empty_history_has_expected_schema(ledger, with_unpaid_invoice):
    if with_unpaid_invoice:
        ledger.save_items([Invoice("I1", "Harbor", 100, date(2026, 11, 20))])

    habits = customer_habits(ledger.invoices_df(), date(2026, 11, 20))

    assert habits.empty
    assert habits.index.name == "customer"
    assert list(habits.columns) == ["avg_days_late", "n_paid"]


def test_expected_dates_use_history_fallback_promises_and_stale_dates(ledger):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice("H1", "History", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 11)),
        Invoice("H2", "History", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 15)),
        Invoice("H3", "History", 100, date(2026, 12, 1)),
        Invoice("ONE1", "One", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 11)),
        Invoice("ONE2", "One", 100, date(2026, 12, 1)),
        Invoice("NEW", "New", 100, date(2026, 12, 1)),
        Invoice("OLD", "New", 100, date(2026, 9, 1)),
        Invoice("PROMISE", "History", 100, date(2026, 12, 1),
                expected_date=date(2026, 12, 3)),
        Invoice("STALE", "New", 100, date(2026, 11, 1),
                expected_date=date(2026, 11, 19)),
        Invoice("TODAY", "New", 100, date(2026, 11, 1), expected_date=as_of),
        Invoice("ROUND1", "Rounding", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 11)),
        Invoice("ROUND2", "Rounding", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 16)),
        Invoice("ROUND3", "Rounding", 100, date(2026, 12, 1)),
    ])
    invoices = ledger.invoices_df()
    original = invoices.copy(deep=True)
    habits = customer_habits(invoices, as_of)

    result = expected_dates(invoices, habits, as_of)

    assert result.index.name == "invoice_id"
    assert result.name == "expected_date"
    assert result.to_dict() == {
        "H3": pd.Timestamp("2026-12-13"),
        "NEW": pd.Timestamp("2026-12-08"),
        "OLD": pd.Timestamp("2026-11-27"),
        "ONE2": pd.Timestamp("2026-12-08"),
        "PROMISE": pd.Timestamp("2026-12-03"),
        "ROUND3": pd.Timestamp("2026-12-13"),
        "STALE": pd.Timestamp("2026-11-27"),
        "TODAY": pd.Timestamp("2026-11-20"),
    }
    pd.testing.assert_frame_equal(invoices, original)


@pytest.mark.parametrize("with_unpaid", [False, True])
def test_expected_dates_handle_empty_history_and_empty_invoices(ledger, with_unpaid):
    if with_unpaid:
        ledger.save_items([Invoice("NEW", "New", 100, date(2026, 12, 1))])
    invoices = ledger.invoices_df()
    habits = customer_habits(invoices, date(2026, 11, 20))

    result = expected_dates(invoices, habits, date(2026, 11, 20))

    assert result.index.name == "invoice_id"
    assert pd.api.types.is_datetime64_any_dtype(result)
    assert result.to_dict() == ({"NEW": pd.Timestamp("2026-12-08")} if with_unpaid else {})


def test_expected_dates_apply_configured_lag_to_stale_and_new_estimates(ledger):
    ledger.save_items([
        Invoice("STALE", "New", 100, date(2026, 9, 1)),
        Invoice("FUTURE", "New", 100, date(2026, 12, 1)),
    ])
    invoices = ledger.invoices_df()
    habits = customer_habits(invoices, date(2026, 11, 20))

    result = expected_dates(invoices, habits, date(2026, 11, 20), default_lag=3)

    assert result.to_dict() == {
        "FUTURE": pd.Timestamp("2026-12-04"),
        "STALE": pd.Timestamp("2026-11-23"),
    }


@pytest.mark.parametrize("default_lag", [-1, 1.5, True])
def test_expected_dates_reject_invalid_default_lag(ledger, default_lag):
    invoices = ledger.invoices_df()
    habits = customer_habits(invoices, date(2026, 11, 20))

    with pytest.raises(ValueError, match="default_lag"):
        expected_dates(invoices, habits, date(2026, 11, 20), default_lag)


def test_expected_dates_reject_duplicate_open_invoice_ids(ledger):
    ledger.save_items([Invoice("I1", "New", 100, date(2026, 12, 1))])
    invoices = ledger.invoices_df()
    duplicate = pd.concat([invoices, invoices], ignore_index=True)
    habits = customer_habits(invoices, date(2026, 11, 20))

    with pytest.raises(ValueError, match="unique"):
        expected_dates(duplicate, habits, date(2026, 11, 20))
