import json
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from shutil import copyfile
from unittest.mock import Mock

import pandas as pd
import pytest
import requests
import streamlit as st
from streamlit.testing.v1 import AppTest

from cashflow.assistant import DRAFT_NOTICE, draft_reminder
from cashflow.controller import run
from cashflow.ledger import Ledger, load_csv
from cashflow.models import Expense, Invoice
from cli import main as cli_main


DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard.py"
pytestmark = pytest.mark.usefixtures("restore_logging")


def _metrics(app):
    return {metric.label: metric.value for metric in app.metric}


def _navigate(app, destination):
    app.radio(key="destination").set_value(destination).run()
    assert not app.exception


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return AppTest.from_file(str(DASHBOARD), default_timeout=10).run()


@pytest.fixture
def reminder_app(app, fx_report_db):
    with closing(Ledger(fx_report_db)) as ledger:
        ledger.save_items([
            Invoice("GBP-PAST", "Fictional Sterling Supplies", 80, date(2026, 11, 17), currency="GBP"),
            Invoice("SMALL-USD", "Fictional Harbor Co", 0.005, date(2026, 11, 18)),
            Invoice("PAID", "Fictional Customer", 10, date(2026, 11, 1), status="paid"),
            Invoice("TODAY", "Fictional Customer", 10, date(2026, 11, 20)),
        ])
    app.text_input(key="db_path").set_value(str(fx_report_db))
    app.toggle(key="offline").set_value(True)
    app.radio(key="destination").set_value("Receivables").run()
    assert not app.exception
    return app


@pytest.fixture
def generated_reminder(reminder_app):
    reminder_app.selectbox(key="reminder_invoice").set_value("FX-PAST").run()
    reminder_app.button(key="generate_reminder").click().run()
    assert not reminder_app.exception
    assert len(reminder_app.code) == 2
    return reminder_app


@pytest.mark.parametrize("invoice_id", ["SMALL-USD", "FX-PAST", "GBP-PAST"])
def test_reminder_selection_preview_and_explicit_generation(
    reminder_app, fx_report_db, invoice_id, monkeypatch, no_live_http,
):
    app = reminder_app
    assert set(app.selectbox(key="reminder_invoice").options) == {
        "FX-PAST", "GBP-PAST", "SMALL-USD", "USD-PAST",
    }
    assert not app.code
    assert not app.get("download_button")
    generator = Mock(wraps=draft_reminder)
    monkeypatch.setattr("cashflow.assistant.draft_reminder", generator)
    download = Mock(wraps=st.download_button)
    monkeypatch.setattr("streamlit.download_button", download)
    before = fx_report_db.read_bytes()
    with closing(Ledger(fx_report_db, read_only=True)) as ledger:
        invoice = ledger.get_invoice(invoice_id)
        assert invoice is not None
        expected = draft_reminder(invoice, date(2026, 11, 20))
    app.selectbox(key="reminder_invoice").set_value(invoice_id).run()
    assert not app.exception
    generator.assert_not_called()
    assert not app.code
    preview = "\n".join(text.value for text in app.text)
    assert f"Invoice ID: {invoice_id}" in preview
    assert f"Customer: {invoice.customer}" in preview
    assert f"Original amount: {invoice.currency} {invoice.get_amount()}" in preview
    assert f"Contractual due date: {invoice.get_due_date().isoformat()}" in preview
    assert "As-of date: 2026-11-20" in preview
    assert f"Days overdue: {(date(2026, 11, 20) - invoice.get_due_date()).days}" in preview
    app.button(key="generate_reminder").click().run()
    assert not app.exception
    generator.assert_called_once()
    assert [block.value for block in app.code] == [expected.subject, expected.body]
    assert any(DRAFT_NOTICE == caption.value for caption in app.caption)
    assert app.get("download_button")[0].proto.label == "Download draft (.txt)"
    download.assert_called_once()
    assert download.call_args.kwargs["data"] == (
        f"{DRAFT_NOTICE}\nSubject: {expected.subject}\n\n{expected.body}\n"
    )
    assert fx_report_db.read_bytes() == before
    no_live_http.assert_not_called()


@pytest.mark.parametrize("invoice_id", ["SMALL-USD", "FX-PAST", "GBP-PAST"])
def test_reminder_cli_dashboard_parity_preserves_forecast_and_database(
    reminder_app, fx_report_db, invoice_id, capsys, no_live_http,
):
    app = reminder_app
    original = fx_report_db.read_bytes()
    aging = app.dataframe[0].value.copy()
    customer_totals = app.dataframe[1].value.copy()
    _navigate(app, "Overview")
    metrics = _metrics(app)
    chart = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    _navigate(app, "Report Details")
    forecast = app.dataframe[0].value.copy()
    _navigate(app, "Receivables")
    app.selectbox(key="reminder_invoice").set_value(invoice_id).run()
    app.button(key="generate_reminder").click().run()
    assert not app.exception
    subject, body = [block.value for block in app.code]
    capsys.readouterr()

    assert cli_main([
        "--db", str(fx_report_db), "reminder", "--invoice-id", invoice_id,
        "--as-of", "2026-11-20",
    ]) == 0

    output = capsys.readouterr()
    assert output.out == f"{DRAFT_NOTICE}\nSubject: {subject}\n\n{body}\n"
    assert not output.err
    pd.testing.assert_frame_equal(app.dataframe[0].value, aging)
    pd.testing.assert_frame_equal(app.dataframe[1].value, customer_totals)
    _navigate(app, "Overview")
    assert _metrics(app) == metrics
    assert json.loads(app.get("vega_lite_chart")[0].proto.spec) == chart
    _navigate(app, "Report Details")
    pd.testing.assert_frame_equal(app.dataframe[0].value, forecast)
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


def test_reminder_is_independent_of_forecast_assumptions(
    generated_reminder, monkeypatch, no_live_http,
):
    app = generated_reminder
    expected = [block.value for block in app.code]
    generator = Mock(side_effect=AssertionError("Assumptions must not regenerate drafts"))
    monkeypatch.setattr("cashflow.assistant.draft_reminder", generator)
    app.slider(key="delay").set_value(14)
    app.number_input(key="cash").set_value(6000.0)
    app.number_input(key="days").set_value(10)
    app.toggle(key="use_history").set_value(False)
    app.run()
    assert not app.exception
    assert [block.value for block in app.code] == expected
    generator.assert_not_called()
    no_live_http.assert_not_called()


@pytest.mark.parametrize("change", ["invoice", "database", "as_of", "invalid_database", "blank_database"])
def test_changed_reminder_selection_clears_draft_and_download(
    generated_reminder, fx_report_db, tmp_path, change,
):
    app = generated_reminder
    if change == "invoice":
        app.selectbox(key="reminder_invoice").set_value("GBP-PAST")
    elif change == "as_of":
        app.date_input(key="as_of").set_value(date(2026, 11, 21))
    elif change == "database":
        other = tmp_path / "other database.db"
        copyfile(fx_report_db, other)
        app.text_input(key="db_path").set_value(str(other))
    else:
        app.text_input(key="db_path").set_value(
            "missing/ledger.db" if change == "invalid_database" else "",
        )
    app.run()
    assert not app.exception
    assert not app.code
    assert not app.get("download_button")
    app.text_input(key="db_path").set_value(str(fx_report_db))
    app.date_input(key="as_of").set_value(date(2026, 11, 20))
    app.run()
    app.selectbox(key="reminder_invoice").set_value("FX-PAST").run()
    assert not app.exception
    assert not app.code
    assert not app.get("download_button")


@pytest.mark.parametrize(
    "field, value",
    [
        ("customer", "Changed Customer"), ("amount", 123.456),
        ("currency", "GBP"), ("due_date", "2026-11-18"),
        ("expected_payment_date", "2026-12-01"), ("status", "paid"),
        ("delete", None),
    ],
)
def test_updated_or_removed_invoice_invalidates_reminder(
    generated_reminder, fx_report_db, field, value,
):
    app = generated_reminder
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            if field == "delete":
                ledger.conn.execute("DELETE FROM invoices WHERE invoice_id = ?", ("FX-PAST",))
            else:
                ledger.conn.execute(
                    f"UPDATE invoices SET {field} = ? WHERE invoice_id = ?", (value, "FX-PAST"),
                )
    app.run()
    assert not app.exception
    assert not app.error
    assert not app.code
    assert not app.get("download_button")


def test_reminder_source_is_checked_even_when_receivables_is_not_visible(
    generated_reminder, fx_report_db,
):
    app = generated_reminder
    _navigate(app, "Overview")
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("UPDATE invoices SET amount = 200 WHERE invoice_id = 'FX-PAST'")
    app.run()
    assert "reminder_draft" not in app.session_state
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("UPDATE invoices SET amount = 100 WHERE invoice_id = 'FX-PAST'")
    _navigate(app, "Receivables")
    app.selectbox(key="reminder_invoice").set_value("FX-PAST").run()
    assert not app.code


@pytest.mark.parametrize("operation", ["drafting", "forecast"])
def test_reminder_operation_failure_clears_previous_draft(
    generated_reminder, monkeypatch, operation,
):
    def fail(*args, **kwargs):
        raise ValueError("forced operation failure")

    target = (
        "cashflow.assistant.draft_reminder" if operation == "drafting"
        else "cashflow.controller.run"
    )
    with monkeypatch.context() as patch:
        patch.setattr(target, fail)
        generated_reminder.button(key="generate_reminder").click().run()
        assert not generated_reminder.exception
        assert "forced operation failure" in generated_reminder.error[0].value
        assert not generated_reminder.code
        assert not generated_reminder.get("download_button")
    generated_reminder.run()
    assert not generated_reminder.exception
    assert not generated_reminder.code


def test_empty_database_requires_explicit_import(app, tmp_path):
    assert not app.exception
    assert "This database is empty" in app.info[0].value
    assert app.button(key="import_demo").label == "Import fictional demo data"
    assert not app.metric
    for destination in ("Scenario Lab", "Receivables", "Report Details", "Overview"):
        _navigate(app, destination)
        assert "This database is empty" in app.info[0].value
        assert app.button(key="import_demo")
        assert not app.metric
        assert not app.dataframe
        with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
            assert ledger.is_empty()
    assert any(str(tmp_path / "cashflow.db") in item.value for item in app.caption)


def test_demo_import_and_all_controls_use_shared_controller(app, tmp_path):
    app.button(key="import_demo").click().run()
    assert not app.exception
    assert app.success[0].value == "Imported 10 invoices and 5 expenses."
    assert not app.info
    assert not any(button.key == "import_demo" for button in app.button)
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
    _navigate(app, "Report Details")
    pd.testing.assert_frame_equal(app.dataframe[0].value, expected["forecast"])
    app.number_input(key="cash").set_value(-100.0)
    app.number_input(key="days").set_value(0)
    app.run()
    assert not app.exception
    assert len(app.dataframe[0].value) == 1
    _navigate(app, "Overview")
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
    assert not any(button.key == "import_demo" for button in app.button)
    assert not any(button.key == "import_demo" for button in restarted.button)
    assert _metrics(restarted)["Ending cash"] == "USD 8,077.00"
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        pd.testing.assert_frame_equal(ledger.invoices_df(), original)
        assert ledger.conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 5


def test_navigation_preserves_inputs_controller_results_and_stored_items(
    app, tmp_path, monkeypatch, no_live_http,
):
    app.button(key="import_demo").click().run()
    database = str(tmp_path / "cashflow.db")
    app.text_input(key="db_path").set_value(database)
    app.number_input(key="cash").set_value(500.0)
    app.date_input(key="as_of").set_value(date(2026, 11, 21))
    app.number_input(key="days").set_value(10)
    app.slider(key="delay").set_value(14)
    app.toggle(key="use_history").set_value(False)
    app.toggle(key="offline").set_value(True)
    app.run()
    with closing(Ledger(database)) as ledger:
        original = ledger.invoices_df()
        expenses = ledger.conn.execute("SELECT * FROM expenses").fetchall()
        expected = run(
            ledger, 500, date(2026, 11, 21), days=10, delay=14,
            use_history=False, offline=True,
        )
    forecast = Mock(wraps=run)
    monkeypatch.setattr("cashflow.controller.run", forecast)

    for destination in ("Scenario Lab", "Receivables", "Report Details", "Overview"):
        forecast.reset_mock()
        _navigate(app, destination)
        assert not app.error
        assert app.sidebar.text_input(key="db_path").value == database
        assert app.sidebar.number_input(key="cash").value == 500
        assert app.sidebar.date_input(key="as_of").value == date(2026, 11, 21)
        assert app.sidebar.number_input(key="days").value == 10
        assert app.sidebar.slider(key="delay").value == 14
        assert not app.sidebar.toggle(key="use_history").value
        assert app.sidebar.toggle(key="offline").value
        assert app.button(key="refresh_rates").disabled
        forecast.assert_called_once()
        assert forecast.call_args.args[1:] == (500.0, date(2026, 11, 21))
        assert forecast.call_args.kwargs == {
            "days": 10, "delay": 14, "use_history": False,
            "offline": True, "refresh_rates": False,
        }
        negative_date = expected["summary"]["first_negative_date"]
        assert negative_date is not None
        assert any(negative_date.isoformat() in warning.value for warning in app.warning)
        if destination == "Overview":
            assert _metrics(app)["Ending cash"] == f"USD {expected['summary']['end']:,.2f}"
            assert len(app.get("vega_lite_chart")) == 1
            assert not app.dataframe
        else:
            assert not app.metric
            assert not app.get("vega_lite_chart")
            if destination == "Scenario Lab":
                assert len(app.dataframe) == 1
                assert app.dataframe[0].value["Ending cash (USD)"].tolist() == [
                    expected["baseline_summary"]["end"], expected["summary"]["end"],
                ]
            elif destination == "Receivables":
                assert len(app.dataframe) == 2
                pd.testing.assert_frame_equal(app.dataframe[0].value, expected["overdue_invoices"])
                pd.testing.assert_frame_equal(app.dataframe[1].value, expected["overdue_by_customer"])
            else:
                pd.testing.assert_frame_equal(app.dataframe[0].value, expected["forecast"])
        with closing(Ledger(database)) as ledger:
            pd.testing.assert_frame_equal(ledger.invoices_df(), original)
            assert ledger.conn.execute("SELECT * FROM expenses").fetchall() == expenses
    no_live_http.assert_not_called()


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
    assert not any(button.key == "import_demo" for button in app.button)
    assert _metrics(app)["Ending cash"] == "USD 5,000.00"
    _navigate(app, "Receivables")
    assert app.info[0].value == "No overdue invoices as of 2026-11-20."
    assert not any(button.key == "import_demo" for button in app.button)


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


@pytest.mark.parametrize("destination", ["Overview", "Scenario Lab", "Receivables", "Report Details"])
def test_forecast_failure_closes_connection_and_removes_previous_result(app, monkeypatch, destination):
    app.button(key="import_demo").click().run()
    assert app.metric
    _navigate(app, destination)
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
    assert not app.get("vega_lite_chart")
    assert not app.text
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
    before_spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert before_spec["layer"][1]["mark"]["type"] == "rule"
    assert before_spec["layer"][1]["data"]["values"] == [{"balance": 0}]
    before_points = before_spec["layer"][0]["data"]["values"]
    assert before_points[0]["date"] == "2026-11-20T00:00:00"

    _navigate(app, "Report Details")
    assert len(app.dataframe[0].value) == 31
    assert app.dataframe[0].value["date"].iloc[-1].date() == date(2026, 12, 20)
    assert len(app.dataframe) == 1
    _navigate(app, "Scenario Lab")
    baseline_before = app.dataframe[0].value.iloc[0].copy()
    _navigate(app, "Overview")
    app.slider(key="delay").set_value(14).run()

    assert not app.exception
    assert _metrics(app) == {
        "Ending cash": f"USD {delayed_end:,.2f}",
        "Minimum cash": f"USD {delayed_end:,.2f}",
        "Minimum date": "2026-12-18",
        "First negative date": delayed_negative,
    }
    assert delayed_negative in app.warning[0].value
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
    _navigate(app, "Scenario Lab")
    comparison = app.dataframe[0].value
    pd.testing.assert_series_equal(comparison.iloc[0], baseline_before)
    assert comparison.iloc[1]["Forecast"] == "Selected scenario (delay 14)"
    assert comparison.iloc[1]["Ending cash (USD)"] == delayed_end
    _navigate(app, "Report Details")
    assert app.dataframe[1].value["ID"].tolist() == ["INV-001"]


def test_aging_totals_and_disclosures_use_controller_results(app, tmp_path):
    app.button(key="import_demo").click().run()
    app.toggle(key="use_history").set_value(False).run()

    assert not app.exception
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), use_history=False)
    _navigate(app, "Receivables")
    pd.testing.assert_frame_equal(app.dataframe[0].value, expected["overdue_invoices"])
    pd.testing.assert_frame_equal(app.dataframe[1].value, expected["overdue_by_customer"])
    _navigate(app, "Report Details")
    for index, key in enumerate(("before_window", "beyond_window", "overdue_expenses"), 1):
        assert app.dataframe[index].value["ID"].tolist() == [
            item.get_id() for item in expected[key]
        ]
    assert any("already included on day 0" in heading.value for heading in app.subheader)
    assert app.dataframe[0].value.loc[0, "outflow"] == 1000


def test_fx_aging_and_disclosures_distinguish_native_values_from_usd(
    app, fx_report_db, monkeypatch,
):
    request = Mock(side_effect=AssertionError("saved rates must avoid HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    app.text_input(key="db_path").set_value(str(fx_report_db))
    app.number_input(key="cash").set_value(1000.0)
    app.toggle(key="use_history").set_value(False)
    app.toggle(key="offline").set_value(True)

    app.run()

    assert not app.exception
    assert _metrics(app)["Ending cash"] == "USD 1,000.00"
    _navigate(app, "Receivables")
    aging = app.dataframe[0].value
    assert aging["original_currency"].tolist() == ["EUR", "USD"]
    assert aging["original_amount"].tolist() == [100, 10]
    assert aging["amount_usd"].tolist() == [110, 10]
    assert app.dataframe[1].value["owed"].tolist() == [120]
    _navigate(app, "Report Details")
    before = app.dataframe[1].value
    assert before["Original currency"].tolist() == ["EUR", "USD"]
    assert before["Original amount"].tolist() == [100, 10]
    assert before["Amount (USD)"].tolist() == [110, 10]
    beyond = app.dataframe[2].value
    assert beyond["Type"].tolist() == ["Invoice", "Expense"]
    assert beyond["ID"].tolist() == ["FX-FUTURE", "FX-FUTURE"]
    assert beyond["Original currency"].tolist() == ["GBP", "USD"]
    assert beyond["Original amount"].tolist() == [80, 50]
    assert beyond["Amount (USD)"].tolist() == [100, 50]
    with closing(Ledger(fx_report_db)) as ledger:
        assert ledger.invoices_df()["currency"].tolist() == ["GBP", "EUR", "USD"]
        assert ledger.invoices_df()["amount"].tolist() == [80, 100, 10]
    request.assert_not_called()


def test_dashboard_fetches_once_then_reuses_rates_for_sliders_and_offline_restart(
    app, fx_report_db, fx_rate_request,
):
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("DELETE FROM exchange_rates")
    app.text_input(key="db_path").set_value(str(fx_report_db))
    app.number_input(key="cash").set_value(1000.0)
    app.toggle(key="use_history").set_value(False)
    app.radio(key="destination").set_value("Report Details")
    app.run()

    assert not app.exception
    assert not app.error
    assert fx_rate_request.call_count == 2
    assert app.dataframe[0].value["balance"].iloc[-1] == 1000
    descriptions = "\n".join(item.value for item in app.text)
    assert (
        "EUR/USD: 1 EUR = USD 1.100000000000000001 | Effective: 2026-11-19 | "
        "Provider: Frankfurter v2 / ECB | Source: network | Retrieved (UTC): "
    ) in descriptions
    assert any("Rate snapshot as-of: 2026-11-20" in item.value for item in app.caption)

    app.slider(key="delay").set_value(14).run()
    assert not app.exception
    assert not app.error
    assert fx_rate_request.call_count == 2
    assert "Source: cache" in "\n".join(item.value for item in app.text)
    for destination in ("Overview", "Scenario Lab", "Receivables", "Report Details"):
        _navigate(app, destination)
        assert not app.error
        assert fx_rate_request.call_count == 2
    restarted = AppTest.from_file(str(DASHBOARD), default_timeout=10).run()
    restarted.text_input(key="db_path").set_value(str(fx_report_db))
    restarted.toggle(key="offline").set_value(True)
    restarted.run()
    assert not restarted.exception
    assert not restarted.error
    assert restarted.metric
    assert fx_rate_request.call_count == 2
    assert any("Rate mode: offline (HTTP disabled)" in item.value for item in restarted.caption)
    assert restarted.button(key="refresh_rates").disabled


@pytest.mark.parametrize("destination", ["Overview", "Scenario Lab", "Receivables", "Report Details"])
def test_dashboard_refresh_warns_on_older_cache_and_is_not_repeated_by_slider(
    app, fx_report_db, monkeypatch, destination,
):
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute(
                "UPDATE exchange_rates SET effective_date = '2026-11-19' "
                "WHERE source_currency = 'EUR'",
            )
    request = Mock(side_effect=requests.ConnectionError("forced rate failure"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    app.radio(key="destination").set_value(destination)
    app.text_input(key="db_path").set_value(str(fx_report_db)).run()
    assert not app.exception
    request.assert_not_called()

    app.button(key="refresh_rates").click().run()
    assert not app.exception
    assert not app.error
    assert app.metric if destination == "Overview" else app.dataframe
    assert request.call_count == 2
    assert any(
        "using cached EUR/USD rate effective 2026-11-19" in warning.value
        and "age 1 calendar days" in warning.value
        for warning in app.warning
    )
    _navigate(app, "Report Details")
    assert any("Source: cache" in item.value for item in app.text)
    app.slider(key="delay").set_value(14).run()
    assert not app.exception
    assert not app.error
    assert request.call_count == 2
    assert not any("fetch failed" in warning.value for warning in app.warning)


def test_dashboard_offline_missing_rate_removes_previous_report_without_http(
    app, fx_report_db, monkeypatch,
):
    request = Mock(side_effect=AssertionError("offline must never attempt HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    app.text_input(key="db_path").set_value(str(fx_report_db)).run()
    assert app.metric
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("DELETE FROM exchange_rates WHERE source_currency = 'EUR'")

    app.toggle(key="offline").set_value(True)
    for destination in ("Report Details", "Receivables", "Scenario Lab", "Overview"):
        _navigate(app, destination)
        assert "Offline mode: no eligible EUR/USD rate in cache" in app.error[0].value
        assert not app.metric
        assert not app.dataframe
        assert not app.text
        assert not app.get("vega_lite_chart")
    request.assert_not_called()
