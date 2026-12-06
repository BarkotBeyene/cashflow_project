from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, call

import pandas as pd
import pytest
import requests

from cashflow.controller import item_disclosures, overdue_report, run
from cashflow.fetchers import ExchangeRateUnavailableError, resolve_exchange_rate
from cashflow.ledger import ExchangeRate, Ledger, load_csv
from cashflow.models import Expense, Invoice


@pytest.mark.parametrize(
    "delay, end, minimum, min_date, beyond_ids",
    [
        (0, 3000, -1000, date(2026, 12, 5), []),
        (14, -3000, -3000, date(2026, 12, 18), ["INV-001"]),
    ],
)
def test_reference_run_returns_scenario_baseline_and_inputs(
    ledger, delay, end, minimum, min_date, beyond_ids, no_live_http,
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
    no_live_http.assert_not_called()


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


@pytest.fixture
def fx_rates(ledger, monkeypatch):
    as_of = date(2026, 11, 20)
    ledger.save_exchange_rates([
        ExchangeRate(
            currency, "USD", as_of, Decimal(rate), "Frankfurter v2 / ECB",
            datetime(2026, 11, 20, tzinfo=timezone.utc),
        )
        for currency, rate in (("EUR", "1.10"), ("GBP", "1.25"))
    ])
    request = Mock(side_effect=AssertionError("cached/offline forecasts must not request HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    return request


def test_fx_baseline_and_scenario_share_snapshot_without_mutating_or_double_converting(
    ledger, monkeypatch, fx_rates,
):
    as_of = date(2026, 11, 20)
    invoice = Invoice("SHARED", "Fictional Customer", 100, date(2026, 11, 21), currency="EUR")
    expense = Expense("SHARED", "rent", 50, as_of)
    ledger.save_items([invoice, expense])
    original = ledger.invoices_df()
    source = Mock(spec=Ledger, wraps=ledger)
    source.open_items.return_value = [invoice, expense]
    resolve = Mock(wraps=resolve_exchange_rate)
    monkeypatch.setattr("cashflow.controller.resolve_exchange_rate", resolve)

    result = run(source, 1000, as_of, delay=30, use_history=False, offline=True)
    repeated = run(source, 1000, as_of, delay=30, use_history=False, offline=True)

    assert result["baseline_summary"]["end"] == 1060
    assert result["summary"]["end"] == 950
    assert result["forecast"]["outflow"].sum() == 50
    excluded = result["beyond_window"][0]
    assert isinstance(excluded, Invoice)
    assert excluded.currency == "USD"
    assert excluded.get_amount() == 110
    assert result["invoice_conversions"]["SHARED"].original_currency == "EUR"
    assert result["invoice_conversions"]["SHARED"].original_amount == 100
    assert result["invoice_conversions"]["SHARED"].amount_usd == 110
    assert result["rate_snapshot"]["EUR"].rate.rate_to_usd == Decimal("1.10")
    assert result["reporting_currency"] == "USD"
    assert result["warnings"] == []
    assert resolve.call_args_list == [
        call(source, "EUR", as_of, offline=True, refresh=False),
        call(source, "EUR", as_of, offline=True, refresh=False),
    ]
    pd.testing.assert_frame_equal(result["forecast"], repeated["forecast"])
    pd.testing.assert_frame_equal(result["baseline"], repeated["baseline"])
    pd.testing.assert_frame_equal(ledger.invoices_df(), original)
    assert invoice.get_amount() == 100
    assert invoice.currency == "EUR"
    assert invoice.expected_date is None
    assert expense.cash_date() == as_of
    assert expense.get_amount() == 50
    source.close.assert_not_called()
    fx_rates.assert_not_called()


def test_fx_history_and_per_invoice_rounding_preserve_usd_precision_and_paid_history(
    ledger, monkeypatch,
):
    as_of = date(2026, 11, 20)
    ledger.save_exchange_rates([
        ExchangeRate("EUR", "USD", as_of, Decimal("1.005"), "Frankfurter v2 / ECB",
                     datetime(2026, 11, 20, tzinfo=timezone.utc)),
    ])
    ledger.save_items([
        Invoice("E1", "Fictional Customer", 1, as_of, currency="EUR"),
        Invoice("E2", "Fictional Customer", 1, as_of, currency="EUR"),
        Invoice("U1", "Other Customer", 0.005, as_of, expected_date=as_of),
        Invoice("H1", "Fictional Customer", 10, date(2026, 11, 1),
                status="paid", currency="GBP", paid_date=date(2026, 11, 4)),
        Invoice("H2", "Fictional Customer", 10, date(2026, 11, 10),
                status="paid", currency="GBP", paid_date=date(2026, 11, 13)),
    ])
    original = ledger.invoices_df()
    resolve = Mock(wraps=resolve_exchange_rate)
    monkeypatch.setattr("cashflow.controller.resolve_exchange_rate", resolve)

    result = run(ledger, 0, as_of, days=3, delay=1, offline=True)

    assert result["baseline"].loc[3, "inflow"] == 2.02
    assert result["baseline_summary"]["end"] == pytest.approx(2.025)
    assert result["summary"]["end"] == 0.005
    assert result["invoice_conversions"]["E1"].amount_usd == 1.01
    assert result["invoice_conversions"]["E2"].amount_usd == 1.01
    assert result["invoice_conversions"]["U1"].amount_usd == 0.005
    assert set(result["rate_snapshot"]) == {"EUR", "USD"}
    assert resolve.call_count == 2
    assert all(item.cash_date() == date(2026, 11, 23) for item in result["beyond_window"])
    pd.testing.assert_frame_equal(ledger.invoices_df(), original)


def test_conversion_does_not_round_rate_precision_at_the_cent_boundary(ledger):
    as_of = date(2026, 11, 20)
    rate = Decimal("1.00499999999999999999999999999")
    ledger.save_exchange_rates([
        ExchangeRate("EUR", "USD", as_of, rate, "Frankfurter v2 / ECB",
                     datetime(2026, 11, 20, tzinfo=timezone.utc)),
    ])
    ledger.save_items([Invoice("E1", "Fictional Customer", 1, as_of, currency="EUR")])

    result = run(ledger, 0, as_of, days=0, use_history=False, offline=True)

    assert result["summary"]["end"] == 1
    assert result["invoice_conversions"]["E1"].amount_usd == 1
    assert result["rate_snapshot"]["EUR"].rate.rate_to_usd == rate


def test_fx_aging_customer_totals_and_disclosures_use_the_same_usd_amounts(ledger, fx_rates):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice("E1", "Customer A", 100, date(2026, 11, 19), currency="EUR"),
        Invoice("G1", "Customer A", 80, date(2026, 11, 19), currency="GBP"),
        Invoice("U1", "Customer A", 10, date(2026, 11, 19)),
        Invoice("G2", "Customer B", 200, date(2026, 11, 19), currency="GBP"),
        Invoice("FUTURE", "Customer A", 100, date(2026, 12, 21), currency="GBP"),
    ])
    original = ledger.invoices_df()

    result = run(ledger, 1000, as_of, use_history=False, offline=True)

    assert result["summary"]["end"] == 1000
    assert result["overdue_by_customer"].to_dict("records") == [
        {"customer": "Customer B", "open_invoices": 1, "owed": 250},
        {"customer": "Customer A", "open_invoices": 3, "owed": 220},
    ]
    aging = result["overdue_invoices"].set_index("invoice_id")
    assert aging["amount_usd"].to_dict() == {"E1": 110, "G1": 100, "G2": 250, "U1": 10}
    assert aging["original_amount"].to_dict() == {"E1": 100, "G1": 80, "G2": 200, "U1": 10}
    assert aging["original_currency"].to_dict() == {
        "E1": "EUR", "G1": "GBP", "G2": "GBP", "U1": "USD",
    }
    assert sum(item.get_amount() for item in result["before_window"]) == 470
    assert result["beyond_window"][0].get_amount() == 125
    assert result["invoice_conversions"]["FUTURE"].original_amount == 100
    assert result["invoice_conversions"]["FUTURE"].original_currency == "GBP"
    pd.testing.assert_frame_equal(ledger.invoices_df(), original)
    fx_rates.assert_not_called()


@pytest.mark.usefixtures("fx_rates")
def test_controller_returns_refresh_fallback_warning(ledger, monkeypatch):
    as_of = date(2026, 11, 20)
    ledger.save_items([Invoice("E1", "Fictional Customer", 100, as_of, currency="EUR")])
    request = Mock(side_effect=requests.Timeout("forced timeout"))
    monkeypatch.setattr("requests.sessions.Session.request", request)

    result = run(ledger, 1000, as_of, use_history=False, refresh_rates=True)

    assert result["summary"]["end"] == 1110
    assert result["rate_snapshot"]["EUR"].origin == "cache"
    assert result["warnings"] == [result["rate_snapshot"]["EUR"].warning]
    assert "forced timeout" in result["warnings"][0]
    request.assert_called_once()


def test_missing_currency_rate_stops_report_without_modifying_invoices(ledger, fx_rates):
    as_of = date(2026, 11, 20)
    ledger.save_items([Invoice("E1", "Fictional Customer", 100, as_of, currency="EUR")])
    with ledger.conn:
        ledger.conn.execute("DELETE FROM exchange_rates WHERE source_currency = 'EUR'")
    original = ledger.invoices_df()

    with pytest.raises(ExchangeRateUnavailableError, match="Offline mode"):
        run(ledger, 1000, as_of, offline=True)

    pd.testing.assert_frame_equal(ledger.invoices_df(), original)
    fx_rates.assert_not_called()


@pytest.mark.parametrize("rate_text", ["0.0049", "1E400"])
def test_unreportable_converted_amount_fails_without_changing_invoice(ledger, rate_text):
    as_of = date(2026, 11, 20)
    ledger.save_exchange_rates([
        ExchangeRate("EUR", "USD", as_of, Decimal(rate_text), "Frankfurter v2 / ECB",
                     datetime(2026, 11, 20, tzinfo=timezone.utc)),
    ])
    ledger.save_items([Invoice("E1", "Fictional Customer", 1, as_of, currency="EUR")])
    original = ledger.invoices_df()

    with pytest.raises(ValueError, match="conversion"):
        run(ledger, 1000, as_of, offline=True)

    pd.testing.assert_frame_equal(ledger.invoices_df(), original)


def test_request_error_is_reported_as_an_interface_compatible_failure(
    ledger, monkeypatch,
):
    ledger.save_items([
        Invoice("E1", "Fictional Customer", 1, date(2026, 11, 20), currency="EUR"),
    ])
    resolve = Mock(side_effect=requests.HTTPError("invalid provider request"))
    monkeypatch.setattr("cashflow.controller.resolve_exchange_rate", resolve)

    with pytest.raises(ValueError, match="Unable to resolve EUR/USD") as error:
        run(ledger, 1000, date(2026, 11, 20))

    assert isinstance(error.value.__cause__, requests.HTTPError)


def test_overdue_report_resolves_only_overdue_currencies_and_preserves_raw_ledger_guard(
    ledger, monkeypatch, fx_rates,
):
    as_of = date(2026, 11, 20)
    ledger.save_items([
        Invoice("E1", "Fictional Customer", 100, date(2026, 11, 19), currency="EUR"),
        Invoice("FUTURE", "Fictional Customer", 100, date(2026, 11, 21), currency="GBP"),
        Invoice("TODAY", "Fictional Customer", 100, as_of, currency="GBP"),
        Invoice("PAID", "Fictional Customer", 100, date(2026, 11, 19),
                currency="GBP", status="paid", paid_date=as_of),
    ])
    with ledger.conn:
        ledger.conn.execute("DELETE FROM exchange_rates WHERE source_currency = 'GBP'")
    original = ledger.invoices_df()
    resolve = Mock(wraps=resolve_exchange_rate)
    monkeypatch.setattr("cashflow.controller.resolve_exchange_rate", resolve)

    result = overdue_report(ledger, as_of, offline=True)

    assert result["overdue_invoices"]["invoice_id"].tolist() == ["E1"]
    assert result["overdue_invoices"]["original_currency"].tolist() == ["EUR"]
    assert result["overdue_invoices"]["original_amount"].tolist() == [100]
    assert result["overdue_invoices"]["amount_usd"].tolist() == [110]
    assert result["overdue_by_customer"].to_dict("records") == [
        {"customer": "Fictional Customer", "open_invoices": 1, "owed": 110},
    ]
    resolve.assert_called_once_with(ledger, "EUR", as_of, offline=True, refresh=False)
    with pytest.raises(ValueError, match="non-USD invoices require conversion"):
        ledger.overdue_by_customer(as_of)
    pd.testing.assert_frame_equal(ledger.invoices_df(), original)
    fx_rates.assert_not_called()


def test_shared_disclosures_keep_expense_ids_separate_and_reject_unconverted_invoices(
    ledger, fx_rates,
):
    as_of = date(2026, 11, 20)
    original_invoice = Invoice("SHARED", "Fictional Customer", 100, date(2026, 11, 19), currency="EUR")
    ledger.save_items([
        original_invoice, Expense("SHARED", "rent", 50, date(2026, 12, 21)),
    ])
    result = run(ledger, 1000, as_of, use_history=False, offline=True)

    before = item_disclosures(result["before_window"], result["invoice_conversions"])
    beyond = item_disclosures(result["beyond_window"], result["invoice_conversions"])

    assert before[0].original_currency == "EUR"
    assert before[0].original_amount == 100
    assert before[0].amount_usd == 110
    assert beyond[0].item_type == "Expense"
    assert beyond[0].original_currency == "USD"
    assert beyond[0].original_amount == beyond[0].amount_usd == 50
    assert beyond[0].signed_amount_usd == -50
    with pytest.raises(ValueError, match="normalized USD"):
        item_disclosures([original_invoice], result["invoice_conversions"])
    fx_rates.assert_not_called()


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("delay, expected_end", [(0, 1060), (30, 950)])
def test_exact_fx_calculation_online_and_offline_survives_reopen(
    fx_calculation_db, fx_calculation_request, offline, delay, expected_end,
):
    as_of = date(2026, 11, 20)
    if offline:
        fx_calculation_request.side_effect = AssertionError("offline must not attempt HTTP")
    with closing(Ledger(fx_calculation_db)) as ledger:
        original = ledger.invoices_df()
        if not offline:
            with ledger.conn:
                ledger.conn.execute("DELETE FROM exchange_rates")
        result = run(
            ledger, 1000, as_of, days=30, delay=delay,
            use_history=False, offline=offline,
        )
        pd.testing.assert_frame_equal(ledger.invoices_df(), original)

    assert result["summary"]["end"] == expected_end
    assert result["baseline_summary"]["end"] == 1060
    assert result["forecast"]["outflow"].sum() == 50
    assert result["forecast"]["inflow"].sum() == (110 if delay == 0 else 0)
    assert result["baseline"]["inflow"].sum() == 110
    resolution = result["rate_snapshot"]["EUR"]
    assert resolution.origin == ("cache" if offline else "network")
    assert resolution.rate.rate_to_usd == Decimal("1.10")
    assert result["overdue_invoices"]["original_amount"].tolist() == [100]
    assert result["overdue_invoices"]["original_currency"].tolist() == ["EUR"]
    assert result["overdue_invoices"]["amount_usd"].tolist() == [110]
    assert result["overdue_by_customer"]["owed"].tolist() == [110]
    disclosures = item_disclosures(result["beyond_window"], result["invoice_conversions"])
    if delay == 30:
        assert len(disclosures) == 1
        assert disclosures[0].item_id == "FX-EUR"
        assert disclosures[0].original_currency == "EUR"
        assert disclosures[0].original_amount == 100
        assert disclosures[0].amount_usd == 110
    else:
        assert not disclosures
    assert result["warnings"] == []
    assert fx_calculation_request.call_count == (0 if offline else 1)

    fx_calculation_request.side_effect = AssertionError("reopened report must use saved rates")
    with closing(Ledger(fx_calculation_db)) as reopened:
        repeated = run(
            reopened, 1000, as_of, days=30, delay=delay,
            use_history=False, offline=True,
        )
        pd.testing.assert_frame_equal(reopened.invoices_df(), original)
    pd.testing.assert_frame_equal(repeated["forecast"], result["forecast"])
    assert repeated["rate_snapshot"]["EUR"].rate == resolution.rate
    assert repeated["rate_snapshot"]["EUR"].origin == "cache"
    assert fx_calculation_request.call_count == (0 if offline else 1)
