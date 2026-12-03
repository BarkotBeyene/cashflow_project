import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from cashflow.controller import run
from cashflow.ledger import Ledger, load_csv
from cashflow.models import Expense, Invoice


DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard.py"
pytestmark = pytest.mark.usefixtures("restore_logging")


def _metrics(app):
    return {metric.label: metric.value for metric in app.metric}


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return AppTest.from_file(str(DASHBOARD), default_timeout=10).run()


def test_empty_database_requires_explicit_import(app, tmp_path):
    assert not app.exception
    assert "This database is empty" in app.info[0].value
    assert app.button(key="import_demo").label == "Import fictional demo data"
    assert not app.metric
    app.run()
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        assert ledger.is_empty()
    assert any(str(tmp_path / "cashflow.db") in item.value for item in app.caption)


def test_demo_import_and_all_controls_use_shared_controller(app, tmp_path):
    app.button(key="import_demo").click().run()
    assert not app.exception
    assert app.success[0].value == "Imported 10 invoices and 5 expenses."
    assert not app.info
    assert not app.button
    assert _metrics(app)["Ending cash"] == "USD 7,900.00"

    app.number_input(key="cash").set_value(6000.0)
    app.date_input(key="as_of").set_value(date(2026, 11, 21))
    app.number_input(key="days").set_value(10)
    app.slider(key="delay").set_value(14)
    app.toggle(key="use_history").set_value(False)
    app.run()

    assert not app.exception
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(
            ledger, 6000, date(2026, 11, 21), days=10, delay=14, use_history=False,
        )
    assert _metrics(app) == {
        "Ending cash": f"USD {expected['summary']['end']:,.2f}",
        "Minimum cash": f"USD {expected['summary']['min']:,.2f}",
        "Minimum date": expected["summary"]["min_date"].isoformat(),
        "First negative date": "None within forecast",
    }
    pd.testing.assert_frame_equal(app.dataframe[0].value, expected["forecast"])
    app.number_input(key="cash").set_value(-100.0)
    app.number_input(key="days").set_value(0)
    app.run()
    assert not app.exception
    assert len(app.dataframe[0].value) == 1
    assert _metrics(app)["Ending cash"] == "USD -1,100.00"


def test_reruns_and_new_sessions_do_not_reimport_or_replace_data(app, tmp_path, monkeypatch):
    app.button(key="import_demo").click().run()
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        with ledger.conn:
            ledger.conn.execute(
                "UPDATE invoices SET amount = ? WHERE invoice_id = ?",
                (1777, "DEMO-NEW"),
            )
        original = ledger.invoices_df()

    def unexpected_import(*args, **kwargs):
        raise AssertionError("Demo data must not be reimported")

    monkeypatch.setattr("cashflow.ledger.load_csv", unexpected_import)
    app.run()
    restarted = AppTest.from_file(str(DASHBOARD), default_timeout=10).run()

    assert not app.exception
    assert not restarted.exception
    assert not app.button
    assert not restarted.button
    assert _metrics(restarted)["Ending cash"] == "USD 8,077.00"
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        pd.testing.assert_frame_equal(ledger.invoices_df(), original)
        assert ledger.conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 5


@pytest.mark.parametrize("kind", ["invoice", "expense"])
def test_paid_only_data_is_not_treated_as_an_empty_database(app, tmp_path, kind):
    if kind == "invoice":
        item = Invoice(
            "PAID", "Fictional Customer", 100, date(2026, 11, 1),
            status="paid", paid_date=date(2026, 11, 2),
        )
    else:
        item = Expense("PAID", "rent", 100, date(2026, 11, 1), status="paid")
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        ledger.save_items([item])

    app.run()

    assert not app.exception
    assert not app.button
    assert _metrics(app)["Ending cash"] == "USD 5,000.00"


def test_bad_database_path_is_visible_without_a_fake_result(app):
    app.text_input(key="db_path").set_value("missing/ledger.db").run()

    assert not app.exception
    assert "Unable to load the forecast" in app.error[0].value
    assert not app.metric
    assert not app.dataframe


def test_logging_failure_is_visible(app, monkeypatch):
    def fail():
        raise OSError("forced logging failure")

    monkeypatch.setattr("cashflow.logging_config.configure_logging", fail)
    app.run()

    assert not app.exception
    assert "Unable to configure logging: forced logging failure" in app.error[0].value
    assert not app.metric


def test_failed_demo_import_is_visible_and_leaves_database_empty(app, tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("invalid demo header")

    monkeypatch.setattr("cashflow.ledger.load_csv", fail)
    app.button(key="import_demo").click().run()

    assert not app.exception
    assert "invalid demo header" in app.error[0].value
    assert not app.metric
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        assert ledger.is_empty()


def test_forecast_failure_closes_connection_and_removes_previous_result(app, monkeypatch):
    app.button(key="import_demo").click().run()
    assert app.metric
    opened = []
    closed = []

    def open_ledger(path):
        ledger = Ledger(path)
        opened.append(ledger)
        close = ledger.close

        def close_and_check():
            close()
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                ledger.conn.execute("SELECT 1")
            closed.append(True)

        monkeypatch.setattr(ledger, "close", close_and_check)
        return ledger

    def fail(*args, **kwargs):
        raise ValueError("forced forecast failure")

    monkeypatch.setattr("cashflow.ledger.Ledger", open_ledger)
    monkeypatch.setattr("cashflow.controller.run", fail)
    app.run()

    assert not app.exception
    assert "forced forecast failure" in app.error[0].value
    assert not app.metric
    assert not app.dataframe
    assert len(opened) == 1
    assert closed == [True]


@pytest.mark.parametrize(
    "cash, initial_end, initial_minimum, initial_negative, delayed_end, delayed_negative",
    [
        (10000, 3000, -1000, "2026-12-05", -3000, "2026-12-05"),
        (12000, 5000, 1000, "None within forecast", -1000, "2026-12-18"),
    ],
)
def test_delay_slider_updates_chart_metrics_comparison_and_disclosures(
    app, tmp_path, cash, initial_end, initial_minimum, initial_negative,
    delayed_end, delayed_negative,
):
    data = DASHBOARD.parent / "data" / "example"
    invoices, _ = load_csv(data / "invoices.csv", "invoice")
    expenses, _ = load_csv(data / "expenses.csv", "expense")
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        ledger.save_items(invoices + expenses)
    app.number_input(key="cash").set_value(float(cash))
    app.date_input(key="as_of").set_value(date(2026, 11, 20))
    app.number_input(key="days").set_value(30)
    app.slider(key="delay").set_value(0)
    app.toggle(key="use_history").set_value(False)
    app.run()

    assert not app.exception
    assert _metrics(app) == {
        "Ending cash": f"USD {initial_end:,.2f}",
        "Minimum cash": f"USD {initial_minimum:,.2f}",
        "Minimum date": "2026-12-05",
        "First negative date": initial_negative,
    }
    if initial_negative == "None within forecast":
        assert not app.warning
    else:
        assert initial_negative in app.warning[0].value
    assert len(app.dataframe[0].value) == 31
    assert app.dataframe[0].value["date"].iloc[-1].date() == date(2026, 12, 20)
    assert len(app.dataframe) == 4
    baseline_before = app.dataframe[1].value.iloc[0].copy()
    before_spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert before_spec["layer"][1]["mark"]["type"] == "rule"
    assert before_spec["layer"][1]["data"]["values"] == [{"balance": 0}]
    before_points = before_spec["layer"][0]["data"]["values"]
    assert before_points[0]["date"] == "2026-11-20T00:00:00"

    app.slider(key="delay").set_value(14).run()

    assert not app.exception
    assert _metrics(app) == {
        "Ending cash": f"USD {delayed_end:,.2f}",
        "Minimum cash": f"USD {delayed_end:,.2f}",
        "Minimum date": "2026-12-18",
        "First negative date": delayed_negative,
    }
    assert delayed_negative in app.warning[0].value
    comparison = app.dataframe[1].value
    pd.testing.assert_series_equal(comparison.iloc[0], baseline_before)
    assert comparison.iloc[1]["Forecast"] == "Selected scenario (delay 14)"
    assert comparison.iloc[1]["Ending cash (USD)"] == delayed_end
    assert app.dataframe[4].value["ID"].tolist() == ["INV-001"]

    after_spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert after_spec["layer"][1] == before_spec["layer"][1]
    after_points = after_spec["layer"][0]["data"]["values"]
    assert after_points != before_points
    assert [row for row in after_points if row["series"] == "Baseline (delay 0)"] == [
        row for row in before_points if row["series"] == "Baseline (delay 0)"
    ]
    selected_points = pd.DataFrame([
        row for row in after_points if row["series"] == "Selected scenario (delay 14)"
    ])
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(
            ledger, cash, date(2026, 11, 20), delay=14, use_history=False,
        )
    assert selected_points["date"].tolist() == (
        expected["forecast"]["date"].dt.strftime("%Y-%m-%dT00:00:00").tolist()
    )
    assert selected_points["balance"].tolist() == expected["forecast"]["balance"].tolist()


def test_aging_totals_and_disclosures_use_controller_results(app, tmp_path):
    app.button(key="import_demo").click().run()
    app.toggle(key="use_history").set_value(False).run()

    assert not app.exception
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), use_history=False)
    pd.testing.assert_frame_equal(app.dataframe[2].value, expected["overdue_invoices"])
    pd.testing.assert_frame_equal(app.dataframe[3].value, expected["overdue_by_customer"])
    for index, key in enumerate(("before_window", "beyond_window", "overdue_expenses"), 4):
        assert app.dataframe[index].value["ID"].tolist() == [
            item.get_id() for item in expected[key]
        ]
    assert any("already included on day 0" in heading.value for heading in app.subheader)
    assert app.dataframe[0].value.loc[0, "outflow"] == 1000
