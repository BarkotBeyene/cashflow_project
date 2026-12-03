from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from cashflow.controller import run
from cashflow.ledger import Ledger, load_csv
from cashflow.models import Expense, Invoice


@pytest.mark.parametrize(
    "delay, end, minimum, min_date, beyond_ids",
    [
        (0, 3000, -1000, date(2026, 12, 5), []),
        (14, -3000, -3000, date(2026, 12, 18), ["INV-001"]),
    ],
)
def test_reference_run_returns_scenario_baseline_and_inputs(
    ledger, delay, end, minimum, min_date, beyond_ids
):
    data = Path(__file__).resolve().parents[1] / "data" / "example"
    invoices, _ = load_csv(data / "invoices.csv", "invoice")
    expenses, _ = load_csv(data / "expenses.csv", "expense")
    ledger.save_items(invoices + expenses)
    as_of = date(2026, 11, 20)

    result = run(ledger, 10000, as_of, delay=delay, use_history=False)

    assert result["summary"] == {
        "end": end,
        "min": minimum,
        "min_date": min_date,
        "first_negative_date": date(2026, 12, 5),
    }
    assert result["baseline_summary"] == {
        "end": 3000,
        "min": -1000,
        "min_date": date(2026, 12, 5),
        "first_negative_date": date(2026, 12, 5),
    }
    assert list(result["forecast"].columns) == ["date", "inflow", "outflow", "balance"]
    assert len(result["forecast"]) == len(result["baseline"]) == 31
    assert result["cash"] == 10000
    assert result["as_of"] == as_of
    assert result["days"] == 30
    assert result["delay"] == delay
    assert result["use_history"] is False
    assert [item.get_id() for item in result["beyond_window"]] == beyond_ids
    assert result["before_window"] == result["overdue_expenses"] == []
    assert result["overdue_invoices"].empty
    assert result["overdue_by_customer"].empty


@pytest.mark.parametrize("use_history", [False, True])
def test_empty_ledger_returns_complete_result(ledger, use_history):
    result = run(ledger, 1000, date(2026, 11, 20), use_history=use_history)

    assert result["summary"] == result["baseline_summary"] == {
        "end": 1000,
        "min": 1000,
        "min_date": date(2026, 11, 20),
        "first_negative_date": None,
    }
    assert result["forecast"]["balance"].tolist() == [1000] * 31
    assert result["overdue_invoices"].empty
    assert result["overdue_by_customer"].empty
    assert result["before_window"] == result["beyond_window"] == []
    assert result["overdue_expenses"] == []


def test_history_changes_only_invoice_copies_and_baseline_uses_same_history(ledger):
    as_of = date(2026, 11, 20)
    invoice = Invoice("SHARED", "Harbor", 100, as_of)
    expense = Expense("SHARED", "rent", 40, as_of)
    ledger.save_items([
        invoice, expense,
        Invoice("H1", "Harbor", 100, date(2026, 10, 1),
                status="paid", paid_date=date(2026, 10, 3)),
        Invoice("H2", "Harbor", 100, date(2026, 10, 10),
                status="paid", paid_date=date(2026, 10, 14)),
    ])
    original = ledger.invoices_df()
    source = Mock(spec=Ledger, wraps=ledger)
    source.open_items.return_value = [invoice, expense]

    result = run(source, 0, as_of, days=4, delay=2)
    repeated = run(source, 0, as_of, days=4, delay=2)
    without_history = run(ledger, 0, as_of, days=4, use_history=False)

    assert result["use_history"] is True
    assert result["forecast"]["outflow"].tolist() == [40, 0, 0, 0, 0]
    assert result["forecast"]["inflow"].sum() == 0
    assert result["baseline"]["inflow"].tolist() == [0, 0, 0, 100, 0]
    assert result["summary"]["end"] == -40
    assert result["baseline_summary"]["end"] == 60
    assert without_history["forecast"].loc[0, "inflow"] == 100
    predicted = result["beyond_window"][0]
    assert isinstance(predicted, Invoice)
    assert type(predicted.expected_date) is date
    assert predicted.expected_date == date(2026, 11, 23)
    assert invoice.expected_date is None
    assert expense.cash_date() == as_of
    pd.testing.assert_frame_equal(result["forecast"], repeated["forecast"])
    pd.testing.assert_frame_equal(ledger.invoices_df(), original)
    source.close.assert_not_called()


@pytest.mark.parametrize("delay, before_ids", [(0, ["PAST"]), (1, [])])
def test_disclosures_follow_scenario_and_overdue_expense_counts_once(
    ledger, delay, before_ids
):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice("PAST", "Harbor", 100, date(2026, 11, 19)),
        Expense("OVERDUE", "rent", 30, date(2026, 11, 19)),
        Expense("FUTURE", "rent", 50, date(2026, 11, 22)),
    ])
    source = Mock(spec=Ledger, wraps=ledger)

    result = run(source, 1000, as_of, days=1, delay=delay, use_history=False)

    assert [item.get_id() for item in result["before_window"]] == before_ids
    assert [item.get_id() for item in result["beyond_window"]] == ["FUTURE"]
    assert [item.get_id() for item in result["overdue_expenses"]] == ["OVERDUE"]
    assert result["forecast"]["outflow"].sum() == 30
    assert result["summary"]["end"] == (970 if delay == 0 else 1070)
    assert result["overdue_invoices"]["invoice_id"].tolist() == ["PAST"]
    assert result["overdue_invoices"]["bucket"].tolist() == ["1-30"]
    assert result["overdue_by_customer"].to_dict("records") == [
        {"customer": "Harbor", "open_invoices": 1, "owed": 100},
    ]
    source.open_items.assert_called_once_with(as_of)
    source.invoices_df.assert_called_once_with()
    source.overdue_by_customer.assert_called_once_with(as_of)


@pytest.mark.parametrize(
    "delay, end, beyond_ids",
    [
        (0, 100, ["AFTER_LIMIT"]),
        (1, 0, ["AFTER_LIMIT", "AT_LIMIT"]),
    ],
)
def test_summary_and_disclosures_share_inclusive_window_and_scenario(
    ledger, delay, end, beyond_ids
):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Expense("ZERO", "rent", 100, as_of),
        Invoice("AT_LIMIT", "Harbor", 100, date(2026, 12, 20)),
        Invoice("AFTER_LIMIT", "Harbor", 200, date(2026, 12, 21)),
    ])

    result = run(ledger, 100, as_of, days=30, delay=delay, use_history=False)

    assert result["forecast"]["date"].iloc[-1].date() == date(2026, 12, 20)
    assert result["forecast"].loc[30, "inflow"] == end
    assert result["summary"] == {
        "end": end,
        "min": 0,
        "min_date": as_of,
        "first_negative_date": None,
    }
    assert [item.get_id() for item in result["beyond_window"]] == beyond_ids
    assert result["before_window"] == []
    assert result["baseline"].loc[30, "inflow"] == 100
    assert result["baseline_summary"] == {
        "end": 100,
        "min": 0,
        "min_date": as_of,
        "first_negative_date": None,
    }


@pytest.mark.parametrize(
    "use_history, end, minimum, min_date, history_date, new_date",
    [
        (False, 5300, 4900, date(2026, 11, 20), "2026-11-25", "2026-11-28"),
        (True, 7900, 3300, date(2026, 11, 25), "2026-12-07", "2026-12-05"),
    ],
)
def test_richer_demo_exercises_history_aging_and_disclosures(
    ledger, use_history, end, minimum, min_date, history_date, new_date
):
    data = Path(__file__).resolve().parents[1] / "data"
    invoices, invoice_warnings = load_csv(data / "invoices.csv", "invoice")
    expenses, expense_warnings = load_csv(data / "expenses.csv", "expense")
    assert invoice_warnings == expense_warnings == []
    assert len(invoices) == 10
    assert len(expenses) == 5
    ledger.save_items(invoices + expenses)

    result = run(ledger, 5000, date(2026, 11, 20), use_history=use_history)

    assert result["summary"] == {
        "end": end,
        "min": minimum,
        "min_date": min_date,
        "first_negative_date": None,
    }
    daily = result["forecast"].set_index("date")
    assert daily.loc[history_date, "inflow"] == 2000
    assert daily.loc[new_date, "inflow"] == 1600
    assert daily.loc["2026-12-02", "inflow"] == 1800
    assert daily.loc["2026-11-20", "outflow"] == 1000
    assert daily.loc["2026-11-22", "inflow"] == (800 if use_history else 0)
    assert daily.loc["2026-11-27", "inflow"] == (2700 if use_history else 0)
    aging = result["overdue_invoices"].set_index("invoice_id")
    assert aging["days_overdue"].to_dict() == {
        "DEMO-AGE-75": 75, "DEMO-AGE-45": 45, "DEMO-AGE-10": 10,
    }
    assert aging["bucket"].to_dict() == {
        "DEMO-AGE-75": "61+", "DEMO-AGE-45": "31-60", "DEMO-AGE-10": "1-30",
    }
    assert [item.get_id() for item in result["before_window"]] == (
        [] if use_history else ["DEMO-AGE-10", "DEMO-AGE-45", "DEMO-AGE-75"]
    )
    assert [item.get_id() for item in result["overdue_expenses"]] == [
        "DEMO-EXP-OVERDUE",
    ]
    assert [item.get_id() for item in result["beyond_window"]] == [
        "DEMO-BEYOND", "DEMO-EXP-BEYOND",
    ]


def test_ledger_errors_propagate_without_closing_callers_connection():
    ledger = Mock(spec=Ledger)
    ledger.invoices_df.side_effect = RuntimeError("ledger read failed")

    with pytest.raises(RuntimeError, match="ledger read failed"):
        run(ledger, 1000, date(2026, 11, 20))

    ledger.close.assert_not_called()
