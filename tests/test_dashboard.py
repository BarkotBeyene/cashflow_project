import csv
import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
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
from ui.formatting import format_date, format_money
from ui.data_settings import CsvUpload, csv_template, import_csvs


DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard.py"
PAGES = {
    "Dashboard": "ui/pages/dashboard_home.py",
    "Cash forecast": "ui/pages/cash_forecast.py",
    "Invoices": "ui/pages/invoices.py",
    "Expenses": "ui/pages/expenses.py",
    "Data & settings": "ui/pages/data_settings.py",
    "Help": "ui/pages/help.py",
}
REPORT_PAGES = ("Dashboard", "Cash forecast", "Invoices")
pytestmark = pytest.mark.usefixtures("restore_logging")


def _metrics(app):
    return {metric.label: metric.value for metric in app.metric}


def _dashboard_metrics(result):
    aging = result["overdue_invoices"]
    amount = "amount_usd" if "amount_usd" in aging else "amount"
    cash_label = (
        "Cash today" if result["as_of"] == date.today()
        else f"Cash as of {format_date(result['as_of'])}"
    )
    return {
        cash_label: format_money(result["cash"]),
        "Lowest point": (
            f"{format_money(result['summary']['min'])} "
            f"on {format_date(result['summary']['min_date'])}"
        ),
        "Overdue invoices (USD)": format_money(aging[amount].sum()),
        "Net 30-day flow": format_money(
            result["forecast"]["inflow"].sum() - result["forecast"]["outflow"].sum()
        ),
    }


def _draft_downloads(app):
    return [
        button for button in app.get("download_button")
        if button.proto.label == "Download draft (.txt)"
    ]


def _export_data(download, label):
    return next(
        call.kwargs["data"] for call in reversed(download.call_args_list)
        if call.args[0] == label
    )


def _navigate(app, destination):
    app.switch_page(PAGES[destination]).run()
    assert not app.exception


def _set_forecast_inputs(app, **values):
    destination = app.header[0].value
    if destination != "Cash forecast":
        _navigate(app, "Cash forecast")
    for key, value in values.items():
        widget = (
            app.date_input if key == "as_of" else
            app.slider if key == "delay" else
            app.toggle if key == "use_history" else app.number_input
        )
        widget(key=key).set_value(value)
    app.run()
    assert not app.exception
    if destination != "Cash forecast":
        _navigate(app, destination)


def _set_connection(app, *, database=None, offline=None):
    destination = app.header[0].value
    _navigate(app, "Data & settings")
    if database is not None:
        app.text_input(key="db_path").set_value(str(database))
    if offline is not None:
        app.toggle(key="offline").set_value(offline)
    app.run()
    assert not app.exception
    if destination != "Data & settings":
        _navigate(app, destination)


def _import_demo(app):
    destination = app.header[0].value
    _navigate(app, "Data & settings")
    app.button(key="import_demo").click().run()
    assert not app.exception
    if destination != "Data & settings":
        _navigate(app, destination)


def _daily_forecast(app):
    return app.dataframe[1].value


def _invoice_rows(app):
    frame = app.dataframe[0].value.drop(columns="due_status").copy()
    frame["status"] = frame["status"].map(lambda values: values[0])
    return frame


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = AppTest.from_file(str(DASHBOARD), default_timeout=10)
    app.session_state["as_of"] = date(2026, 11, 20)
    return app.run()


@pytest.fixture
def reminder_app(app, fx_report_db):
    with closing(Ledger(fx_report_db)) as ledger:
        ledger.save_items([
            Invoice("GBP-PAST", "Fictional Sterling Supplies", 80, date(2026, 11, 17), currency="GBP"),
            Invoice("SMALL-USD", "Fictional Harbor Co", 0.005, date(2026, 11, 18)),
            Invoice("PAID", "Fictional Customer", 10, date(2026, 11, 1), status="paid"),
            Invoice("TODAY", "Fictional Customer", 10, date(2026, 11, 20)),
        ])
    _set_connection(app, database=fx_report_db, offline=True)
    _navigate(app, "Invoices")
    app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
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
    assert not _draft_downloads(app)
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
    assert f"Due date: {format_date(invoice.get_due_date())}" in preview
    assert "Forecast start date: Nov 20, 2026" in preview
    assert f"Days overdue: {(date(2026, 11, 20) - invoice.get_due_date()).days}" in preview
    app.button(key="generate_reminder").click().run()
    assert not app.exception
    generator.assert_called_once()
    assert [block.value for block in app.code] == [expected.subject, expected.body]
    assert any(DRAFT_NOTICE == caption.value for caption in app.caption)
    assert len(_draft_downloads(app)) == 1
    assert sum(
        call.args[0] == "Download draft (.txt)" for call in download.call_args_list
    ) == 1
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
    _navigate(app, "Dashboard")
    metrics = _metrics(app)
    chart = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    _navigate(app, "Cash forecast")
    forecast = _daily_forecast(app).copy()
    _navigate(app, "Invoices")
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
    _navigate(app, "Dashboard")
    assert _metrics(app) == metrics
    assert json.loads(app.get("vega_lite_chart")[0].proto.spec) == chart
    _navigate(app, "Cash forecast")
    pd.testing.assert_frame_equal(_daily_forecast(app), forecast)
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


def test_reminder_is_independent_of_forecast_assumptions(
    generated_reminder, monkeypatch, no_live_http,
):
    app = generated_reminder
    expected = [block.value for block in app.code]
    generator = Mock(side_effect=AssertionError("Assumptions must not regenerate drafts"))
    monkeypatch.setattr("cashflow.assistant.draft_reminder", generator)
    _set_forecast_inputs(app, delay=14, cash=6000.0, days=10, use_history=False)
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
        _set_forecast_inputs(app, as_of=date(2026, 11, 21))
    elif change == "database":
        other = tmp_path / "other database.db"
        copyfile(fx_report_db, other)
        _set_connection(app, database=other)
    else:
        _set_connection(app, database="missing/ledger.db" if change == "invalid_database" else "")
    app.run()
    assert not app.exception
    assert not app.code
    assert not _draft_downloads(app)
    _set_connection(app, database=fx_report_db)
    app.run()
    _set_forecast_inputs(app, as_of=date(2026, 11, 20))
    app.selectbox(key="reminder_invoice").set_value("FX-PAST").run()
    assert not app.exception
    assert not app.code
    assert not _draft_downloads(app)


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
    assert not _draft_downloads(app)


def test_reminder_source_is_checked_even_when_receivables_is_not_visible(
    generated_reminder, fx_report_db,
):
    app = generated_reminder
    _navigate(app, "Dashboard")
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("UPDATE invoices SET amount = 200 WHERE invoice_id = 'FX-PAST'")
    app.run()
    assert "reminder_draft" not in app.session_state
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("UPDATE invoices SET amount = 100 WHERE invoice_id = 'FX-PAST'")
    _navigate(app, "Invoices")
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
        assert not _draft_downloads(generated_reminder)
    generated_reminder.run()
    assert not generated_reminder.exception
    assert not generated_reminder.code


def test_empty_database_requires_explicit_import(app, tmp_path):
    assert not app.exception
    assert "This database is empty" in app.info[0].value
    assert not any(button.key in {"import_demo", "import_csvs"} for button in app.button)
    assert not app.metric
    for destination in REPORT_PAGES:
        _navigate(app, destination)
        assert "This database is empty" in app.info[0].value
        assert not any(button.key in {"import_demo", "import_csvs"} for button in app.button)
        assert any(link.proto.label == "Open Data & settings" for link in app.get("page_link"))
        assert not app.metric
        assert not app.dataframe
        with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
            assert ledger.is_empty()
    assert any(item.value == "Database file: cashflow.db" for item in app.sidebar.caption)


def test_fresh_session_and_reset_use_today_but_navigation_preserves_explicit_date(app, tmp_path):
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        ledger.save_items([Expense("PAID", "rent", 1, date.today(), status="paid")])
    fresh = AppTest.from_file(str(DASHBOARD), default_timeout=10).run()
    assert not fresh.exception
    assert fresh.session_state["as_of"] == date.today()
    assert _metrics(fresh)["Cash today"] == "$5,000"
    assert any(item.value == f"Data as of {format_date(date.today())}" for item in fresh.sidebar.caption)
    chosen = date.today() - timedelta(days=10)
    _set_forecast_inputs(fresh, as_of=chosen)
    assert "Cash today" not in _metrics(fresh)
    assert _metrics(fresh)[f"Cash as of {format_date(chosen)}"] == "$5,000"
    _navigate(fresh, "Help")
    assert fresh.session_state["as_of"] == chosen
    _navigate(fresh, "Cash forecast")
    fresh.button(key="reset_assumptions").click().run()
    assert fresh.date_input(key="as_of").value == date.today()
    assert fresh.number_input(key="days").value == 30


def test_dashboard_reconciles_four_kpis_day_zero_and_next_fourteen_dates(
    app, fx_report_db, monkeypatch, no_live_http,
):
    with closing(Ledger(fx_report_db)) as ledger:
        ledger.save_items([
            Invoice("DAY0", "Same day", 25, date(2026, 11, 20)),
            Expense("DAY0", "bill", 75, date(2026, 11, 20)),
            Invoice("DAY1", "Tomorrow", 10, date(2026, 11, 21)),
            Invoice("DAY14", "Last upcoming date", 140, date(2026, 12, 4)),
            Invoice("DAY15", "Not upcoming", 150, date(2026, 12, 5)),
        ])
        expected = run(ledger, 1000, date(2026, 11, 20), use_history=False, offline=True)
    original = fx_report_db.read_bytes()
    forecast = Mock(wraps=run)
    monkeypatch.setattr("cashflow.controller.run", forecast)
    _set_connection(app, database=fx_report_db, offline=True)
    _set_forecast_inputs(app, cash=1000.0, days=3, use_history=False)
    forecast.reset_mock()
    app.run()
    assert not app.exception
    forecast.assert_called_once()
    assert forecast.call_args.kwargs["days"] == 30
    assert _metrics(app) == _dashboard_metrics(expected)
    assert len(app.metric) == 4
    net = expected["forecast"]["inflow"].sum() - expected["forecast"]["outflow"].sum()
    assert net != expected["summary"]["end"] - expected["forecast"]["balance"].iloc[0]
    pd.testing.assert_frame_equal(
        app.dataframe[0].value, expected["forecast"].iloc[:1][["date", "inflow", "outflow"]],
    )
    upcoming = app.dataframe[1].value
    pd.testing.assert_frame_equal(
        upcoming, expected["forecast"].iloc[1:15][["date", "inflow", "outflow"]],
    )
    assert upcoming["date"].dt.date.tolist() == [
        date(2026, 11, 20) + timedelta(days=day) for day in range(1, 15)
    ]
    assert upcoming["inflow"].iloc[-1] == 140
    forecast.reset_mock()
    _navigate(app, "Cash forecast")
    forecast.assert_called_once()
    assert forecast.call_args.kwargs["days"] == 3
    assert len(_daily_forecast(app)) == 4
    forecast.reset_mock()
    _navigate(app, "Dashboard")
    forecast.assert_called_once()
    assert forecast.call_args.kwargs["days"] == 30
    assert app.session_state["days"] == 3
    assert _metrics(app) == _dashboard_metrics(expected)
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


@pytest.mark.parametrize("offset", [-31, -30, -10, 0, 10])
def test_chart_marks_actual_today_only_in_window_and_is_shared_with_cash_forecast(
    app, tmp_path, offset,
):
    today = date.today()
    reference = today + timedelta(days=offset)
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        ledger.save_items([Expense("PAID", "rent", 1, reference, status="paid")])
    _set_forecast_inputs(app, as_of=reference)
    assert not app.exception
    spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    markers = spec["layer"][2]["data"]["values"]
    dates = {row["label"]: row["date"] for row in markers}
    expected = {}
    if offset != 0:
        expected["Forecast starts"] = f"{reference.isoformat()}T00:00:00"
    if -30 <= offset <= 0:
        expected["Today"] = f"{today.isoformat()}T00:00:00"
    assert dates == expected
    assert all("T00:00:00" in row["date"] and not row["date"].endswith("Z") for row in markers)
    assert all("cash_sentence" in row for row in spec["layer"][0]["data"]["values"])
    _navigate(app, "Cash forecast")
    assert json.loads(app.get("vega_lite_chart")[0].proto.spec) == spec


def test_dashboard_attention_is_sorted_and_drafts_require_explicit_confirmation(
    reminder_app, fx_report_db, monkeypatch, no_live_http,
):
    generator = Mock(wraps=draft_reminder)
    monkeypatch.setattr("cashflow.assistant.draft_reminder", generator)
    _set_forecast_inputs(reminder_app, cash=12000, days=7, delay=9, use_history=False)
    with closing(Ledger(fx_report_db)) as ledger:
        expected = run(
            ledger, 12000, date(2026, 11, 20), delay=9,
            use_history=False, offline=True,
        )
    original = fx_report_db.read_bytes()
    _navigate(reminder_app, "Dashboard")
    assert _metrics(reminder_app) == _dashboard_metrics(expected)
    buttons = [
        button for button in reminder_app.button
        if button.key and button.key.startswith("dashboard_reminder_")
    ]
    ordered = expected["overdue_invoices"].sort_values(
        ["days_overdue", "invoice_id"], ascending=[False, True], kind="stable",
    )
    assert [button.key for button in buttons] == [
        f"dashboard_reminder_{invoice_id}" for invoice_id in ordered["invoice_id"]
    ]
    assert any("Original invoice: GBP 80" in item.value for item in reminder_app.text)
    reminder_app.button(key="dashboard_reminder_SMALL-USD").click().run()
    assert not reminder_app.exception
    assert not reminder_app.error
    assert reminder_app.header[0].value == "Dashboard"
    assert reminder_app.session_state["db_path"] == str(fx_report_db)
    assert reminder_app.session_state["cash"] == 12000
    assert reminder_app.session_state["days"] == 7
    assert reminder_app.session_state["as_of"] == date(2026, 11, 20)
    assert reminder_app.session_state["delay"] == 9
    assert reminder_app.session_state["delay_preset"] is None
    assert not reminder_app.session_state["use_history"]
    assert reminder_app.session_state["offline"]
    assert reminder_app.selectbox(key="reminder_invoice").value == "SMALL-USD"
    generator.assert_not_called()
    assert not reminder_app.code
    reminder_app.button(key="generate_reminder").click().run()
    generator.assert_called_once()
    assert len(reminder_app.code) == 2
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


@pytest.mark.parametrize("cash, minimum", [(50.0, 0), (51.0, 1), (49.0, -1)])
def test_cash_position_distinguishes_shortfall_from_zero_and_positive_balances(
    app, tmp_path, cash, minimum,
):
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        ledger.save_items([
            Expense("OUTFLOW", "rent", 50, date(2026, 11, 20)),
            Invoice("LATER", "Fictional Customer", 100, date(2026, 11, 21)),
        ])
    _set_forecast_inputs(app, cash=cash, use_history=False)
    assert not app.exception
    assert _metrics(app)["Cash as of Nov 20, 2026"] == format_money(cash)
    assert _metrics(app)["Net 30-day flow"] == "$50"
    assert _metrics(app)["Lowest point"] == f"{format_money(minimum)} on Nov 20, 2026"
    if minimum < 0:
        assert any("You may run short on Nov 20, 2026." in warning.value for warning in app.warning)
        assert not app.success
        _navigate(app, "Cash forecast")
        assert any("You may run short on Nov 20, 2026." in warning.value for warning in app.warning)
    else:
        assert any(
            "No shortfall expected for Nov 20, 2026 to Dec 20, 2026." in message.value
            and "not a guarantee" in message.value
            for message in app.success
        )
        assert not app.warning


@pytest.mark.parametrize(
    "cash, displayed, exact",
    [
        (0.0001, "<$1", "$0.0001"),
        (-0.0001, "-<$1", "-$0.0001"),
        (12000.375, "$12,000", "$12,000.375"),
        (123456789012345.75, "$123,456,789,012,346", "$123,456,789,012,345.75"),
        (1e24, "$1,000,000,000,000,000,000,000,000", "$1,000,000,000,000,000,000,000,000"),
    ],
)
def test_display_formatting_preserves_precise_inputs_tables_and_csv(
    app, tmp_path, monkeypatch, cash, displayed, exact,
):
    database = tmp_path / "cashflow.db"
    with closing(Ledger(database)) as ledger:
        ledger.save_items([Expense("PAID", "rent", 1, date(2026, 11, 20), status="paid")])
    original = database.read_bytes()
    _set_forecast_inputs(app, cash=cash, days=0)
    assert not app.exception
    assert app.session_state["cash"] == cash
    assert _metrics(app)["Cash as of Nov 20, 2026"] == displayed
    assert _metrics(app)["Lowest point"] == f"{displayed} on Nov 20, 2026"
    metric = next(item for item in app.metric if item.label == "Cash as of Nov 20, 2026")
    assert f"Exact amount: {exact}." in metric.proto.help
    if abs(cash) < 0.01:
        chart = json.loads(app.get("vega_lite_chart")[0].proto.spec)
        assert chart["layer"][0]["data"]["values"][0]["balance_exact"] == exact
    download = Mock(wraps=st.download_button)
    monkeypatch.setattr("streamlit.download_button", download)
    _navigate(app, "Cash forecast")
    daily = _daily_forecast(app)
    assert daily.loc[0, "balance"] == cash
    assert pd.api.types.is_numeric_dtype(daily["balance"])
    assert pd.api.types.is_datetime64_any_dtype(daily["date"])
    comparison = app.dataframe[0].value
    assert pd.api.types.is_datetime64_any_dtype(comparison["Minimum date"])
    config = json.loads(app.dataframe[1].proto.columns)
    assert config["balance"]["type_config"]["format"] == "dollar"
    assert config["date"]["type_config"]["format"] == "MMM D, YYYY"
    csv_data = _export_data(download, "Download daily forecast CSV")
    row, = csv.DictReader(StringIO(csv_data))
    assert Decimal(row["balance"]) == Decimal(str(cash))
    if abs(cash) < 0.01:
        assert any(
            f"Exact amount, date Nov 20, 2026, balance: {exact}" == item.value
            for item in app.text
        )
    assert database.read_bytes() == original


def test_demo_import_and_all_controls_use_shared_controller(app, tmp_path):
    _import_demo(app)
    assert not app.exception
    assert not app.info
    assert not any(button.key == "import_demo" for button in app.button)
    assert _metrics(app)["Net 30-day flow"] == "$2,900"

    _set_forecast_inputs(
        app, cash=6000.0, as_of=date(2026, 11, 21), days=10, delay=14, use_history=False,
    )

    assert not app.exception
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(
            ledger, 6000, date(2026, 11, 21), days=10, delay=14, use_history=False,
        )
        home = run(ledger, 6000, date(2026, 11, 21), days=30, delay=14, use_history=False)
    assert _metrics(app) == _dashboard_metrics(home)
    _navigate(app, "Cash forecast")
    pd.testing.assert_frame_equal(_daily_forecast(app), expected["forecast"])
    app.number_input(key="cash").set_value(-100.0)
    app.number_input(key="days").set_value(0)
    app.run()
    assert not app.exception
    assert len(_daily_forecast(app)) == 1
    _navigate(app, "Dashboard")
    assert _metrics(app)["Cash as of Nov 21, 2026"] == "-$100"


def test_reruns_and_new_sessions_do_not_reimport_or_replace_data(app, tmp_path, monkeypatch):
    _import_demo(app)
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
    restarted = AppTest.from_file(str(DASHBOARD), default_timeout=10)
    restarted.session_state["as_of"] = date(2026, 11, 20)
    restarted.run()

    assert not app.exception
    assert not restarted.exception
    assert not any(button.key == "import_demo" for button in app.button)
    assert not any(button.key == "import_demo" for button in restarted.button)
    assert _metrics(restarted)["Net 30-day flow"] == "$3,077"
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        pd.testing.assert_frame_equal(ledger.invoices_df(), original)
        assert ledger.conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 5


def test_navigation_preserves_inputs_controller_results_and_stored_items(
    app, tmp_path, monkeypatch, no_live_http,
):
    _import_demo(app)
    database = str(tmp_path / "cashflow.db")
    _set_connection(app, database=database, offline=True)
    _set_forecast_inputs(
        app, cash=500.0, as_of=date(2026, 11, 21), days=10, delay=14, use_history=False,
    )
    with closing(Ledger(database)) as ledger:
        original = ledger.invoices_df()
        expenses = ledger.conn.execute("SELECT * FROM expenses").fetchall()
        expected = run(
            ledger, 500, date(2026, 11, 21), days=10, delay=14,
            use_history=False, offline=True,
        )
    forecast = Mock(wraps=run)
    monkeypatch.setattr("cashflow.controller.run", forecast)

    for destination in REPORT_PAGES:
        forecast.reset_mock()
        _navigate(app, destination)
        assert not app.error
        assert app.session_state["db_path"] == database
        assert any(item.value == "Database file: cashflow.db" for item in app.sidebar.caption)
        assert app.session_state["cash"] == 500
        assert app.session_state["as_of"] == date(2026, 11, 21)
        assert app.session_state["days"] == 10
        assert app.session_state["delay"] == 14
        assert not app.session_state["use_history"]
        assert not app.sidebar.number_input
        assert bool(app.number_input) == (destination == "Cash forecast")
        assert app.session_state["offline"]
        assert not any(button.key == "refresh_rates" for button in app.button)
        forecast.assert_called_once()
        assert forecast.call_args.args[1:] == (500.0, date(2026, 11, 21))
        assert forecast.call_args.kwargs == {
            "days": 30 if destination == "Dashboard" else 10,
            "delay": 14, "use_history": False,
            "offline": True, "refresh_rates": False,
        }
        negative_date = expected["summary"]["first_negative_date"]
        assert negative_date is not None
        assert any(format_date(negative_date) in warning.value for warning in app.warning)
        if destination == "Dashboard":
            with closing(Ledger(database)) as ledger:
                home = run(ledger, 500, date(2026, 11, 21), delay=14, use_history=False, offline=True)
            assert _metrics(app) == _dashboard_metrics(home)
            assert len(app.get("vega_lite_chart")) == 1
            assert len(app.dataframe[-1].value) == 14
        else:
            if destination == "Invoices":
                assert set(_metrics(app)) == {
                    "Matching invoices", "Filtered overdue (USD)", "Overall overdue (USD)",
                }
            else:
                assert not app.metric
            assert len(app.get("vega_lite_chart")) == (1 if destination == "Cash forecast" else 0)
            if destination == "Cash forecast":
                assert len(app.dataframe) >= 2
                assert app.dataframe[0].value["Ending cash (USD)"].tolist() == [
                    expected["baseline_summary"]["end"], expected["summary"]["end"],
                ]
                pd.testing.assert_frame_equal(_daily_forecast(app), expected["forecast"])
            elif destination == "Invoices":
                assert len(app.dataframe) == 2
                app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
                pd.testing.assert_frame_equal(_invoice_rows(app), expected["overdue_invoices"])
                pd.testing.assert_frame_equal(app.dataframe[1].value, expected["overdue_by_customer"])
        with closing(Ledger(database)) as ledger:
            pd.testing.assert_frame_equal(ledger.invoices_df(), original)
            assert ledger.conn.execute("SELECT * FROM expenses").fetchall() == expenses
    no_live_http.assert_not_called()


@pytest.mark.parametrize("destination", ["Data & settings", "Help"])
def test_non_report_pages_are_available_without_opening_a_database(
    app, tmp_path, monkeypatch, destination,
):
    database = tmp_path / "missing" / "ledger.db"
    _set_connection(app, database=database)
    with monkeypatch.context() as patch:
        opener = Mock(side_effect=AssertionError("This page must not open a database"))
        forecast = Mock(side_effect=AssertionError("This page must not run a forecast"))
        importer = Mock(side_effect=AssertionError("Navigation must not import data"))
        patch.setattr("cashflow.ledger.Ledger", opener)
        patch.setattr("cashflow.controller.run", forecast)
        patch.setattr("cashflow.ledger.load_csv", importer)
        _navigate(app, destination)
        assert app.header[0].value == destination
        assert app.info
        assert not app.error
        assert not app.metric
        assert not app.dataframe
        assert len(app.get("download_button")) == (2 if destination == "Data & settings" else 0)
        assert not app.radio
        assert not app.sidebar.text_input
        assert not app.sidebar.toggle
        opener.assert_not_called()
        forecast.assert_not_called()
        importer.assert_not_called()
        if destination == "Help":
            help_text = "\n".join(item.value for item in app.markdown)
            for topic in (
                "31 daily rows", "Zero cash is not negative", "current stored payment status",
                "It does **not** mean collected", "**once on day 0**", "seven calendar days",
                "Net flow", "Promised date", "USD equivalent", "Offline rates",
            ):
                assert topic in help_text
    assert not database.exists()
    _navigate(app, "Dashboard")
    assert "Unable to load the forecast" in app.error[0].value
    _navigate(app, destination)
    assert not app.error
    assert app.info


@pytest.mark.parametrize("destination", ["Data & settings", "Help"])
def test_recovery_pages_remain_available_when_logging_fails(app, monkeypatch, destination):
    monkeypatch.setattr(
        "cashflow.logging_config.configure_logging",
        Mock(side_effect=OSError("forced logging failure")),
    )
    _navigate(app, destination)
    assert "Unable to configure logging: forced logging failure" in app.error[0].value
    assert app.info
    assert app.header[0].value == destination


def test_native_navigation_preserves_reminder_selection_draft_filters_and_zoom(
    generated_reminder, fx_report_db, monkeypatch, no_live_http,
):
    app = generated_reminder
    draft = [block.value for block in app.code]
    original = fx_report_db.read_bytes()
    generator = Mock(side_effect=AssertionError("Navigation must not regenerate drafts"))
    monkeypatch.setattr("cashflow.assistant.draft_reminder", generator)
    app.text_input(key="receivables_search_widget").set_value("FX-PAST")
    app.selectbox(key="receivables_bucket_widget").set_value("1-30").run()
    _navigate(app, "Dashboard")
    app.button(key="reset_date_zoom").click().run()
    revision = app.session_state["chart_revision"]
    for destination in PAGES:
        _navigate(app, destination)
        assert app.session_state["chart_revision"] == revision
        assert app.session_state["reminder_selection"] == "FX-PAST"
    _navigate(app, "Invoices")
    assert app.selectbox(key="reminder_invoice").value == "FX-PAST"
    assert app.text_input(key="receivables_search_widget").value == "FX-PAST"
    assert app.selectbox(key="receivables_bucket_widget").value == "1-30"
    assert [block.value for block in app.code] == draft
    assert len(_draft_downloads(app)) == 1
    assert fx_report_db.read_bytes() == original
    generator.assert_not_called()
    no_live_http.assert_not_called()


def test_reminder_reference_changes_clear_the_draft_after_help(generated_reminder):
    app = generated_reminder
    _navigate(app, "Help")
    _set_forecast_inputs(app, as_of=date(2026, 11, 21))
    assert not app.exception
    assert "reminder_draft" not in app.session_state
    _navigate(app, "Invoices")
    assert app.selectbox(key="reminder_invoice").value == "FX-PAST"
    assert not app.code
    assert not _draft_downloads(app)


def test_reminder_source_is_rechecked_after_leaving_help(generated_reminder, fx_report_db):
    app = generated_reminder
    _navigate(app, "Help")
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute(
                "UPDATE invoices SET amount = 200 WHERE invoice_id = 'FX-PAST'",
            )
    _navigate(app, "Invoices")
    assert app.selectbox(key="reminder_invoice").value == "FX-PAST"
    assert not app.code
    assert not _draft_downloads(app)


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
    assert _metrics(app)["Cash as of Nov 20, 2026"] == "$5,000"
    assert _metrics(app)["Net 30-day flow"] == "$0"
    _navigate(app, "Invoices")
    assert app.info[0].value == "No unpaid invoices as of Nov 20, 2026."
    assert not any(button.key == "import_demo" for button in app.button)


def test_bad_database_path_is_visible_without_a_fake_result(app):
    _set_connection(app, database="missing/ledger.db")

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
    _navigate(app, "Data & settings")
    app.button(key="import_demo").click().run()

    assert not app.exception
    assert "invalid demo header" in app.error[0].value
    assert not app.metric
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        assert ledger.is_empty()


@pytest.mark.parametrize("destination", REPORT_PAGES)
def test_forecast_failure_closes_connection_and_removes_previous_result(app, monkeypatch, destination):
    _import_demo(app)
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


@pytest.mark.parametrize("delay", [0, 7, 14, 30])
def test_delay_presets_synchronize_metrics_tooltips_and_controller(
    app, tmp_path, delay, no_live_http,
):
    _import_demo(app)
    database = tmp_path / "cashflow.db"
    original = database.read_bytes()
    _navigate(app, "Cash forecast")
    app.button_group(key="delay_preset").set_value(delay).run()
    assert not app.exception
    assert app.slider(key="delay").value == delay
    assert app.button_group(key="delay_preset").value == delay
    _navigate(app, "Dashboard")
    with closing(Ledger(database, read_only=True)) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), delay=delay)
    ending_delta = expected["summary"]["end"] - expected["baseline_summary"]["end"]
    minimum_delta = expected["summary"]["min"] - expected["baseline_summary"]["min"]
    assert _metrics(app) == _dashboard_metrics(expected)
    assert _metrics(app)["Lowest point"] == (
        f"{format_money(expected['summary']['min'])} "
        f"on {format_date(expected['summary']['min_date'])}"
    )
    spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    zoom = next(param for param in spec["params"] if param["name"].startswith("date_zoom_"))
    assert zoom["select"]["encodings"] == ["x"]
    assert zoom["bind"] == "scales"
    points = pd.DataFrame(spec["layer"][0]["data"]["values"])
    label = (
        f"If customers pay {delay} days later than expected"
        if delay else "If customers pay as expected"
    )
    selected = points[points["series"] == label]
    assert points["series"].nunique() == (2 if delay else 1)
    assert selected["balance"].tolist() == expected["forecast"]["balance"].tolist()
    assert selected["baseline_cash"].tolist() == expected["baseline"]["balance"].tolist()
    assert selected["scenario_cash"].tolist() == expected["forecast"]["balance"].tolist()
    assert selected["cash_difference"].tolist() == (
        expected["forecast"]["balance"] - expected["baseline"]["balance"]
    ).tolist()
    assert ({"date", "baseline_cash", "scenario_cash", "cash_difference"} if delay else {"date"}) <= {
        entry["field"] for entry in spec["layer"][0]["encoding"]["tooltip"]
    }
    _navigate(app, "Cash forecast")
    comparison = app.dataframe[0].value
    assert comparison["Ending-cash difference (USD)"].tolist() == (
        [0, ending_delta] if delay else [0]
    )
    assert comparison["Minimum-cash difference (USD)"].tolist() == (
        [0, minimum_delta] if delay else [0]
    )
    _navigate(app, "Cash forecast")
    pd.testing.assert_frame_equal(_daily_forecast(app), expected["forecast"])
    assert database.read_bytes() == original
    no_live_http.assert_not_called()


def test_custom_delay_and_presets_remain_synchronized_across_navigation(app):
    _import_demo(app)
    _navigate(app, "Cash forecast")
    app.slider(key="delay").set_value(11).run()
    assert not app.exception
    assert app.button_group(key="delay_preset").value is None
    for destination in PAGES:
        _navigate(app, destination)
        assert app.session_state["delay"] == 11
        assert app.session_state["delay_preset"] is None
    _navigate(app, "Cash forecast")
    app.button_group(key="delay_preset").set_value(7).run()
    assert not app.exception
    assert app.slider(key="delay").value == 7
    app.button_group(key="delay_preset").set_value(None).run()
    assert not app.exception
    assert app.slider(key="delay").value == 7
    assert app.button_group(key="delay_preset").value == 7
    app.slider(key="delay").set_value(14).run()
    assert not app.exception
    assert app.button_group(key="delay_preset").value == 14


@pytest.mark.parametrize("use_history", [False, True])
@pytest.mark.parametrize("promised", [None, date(2026, 11, 25)])
def test_comparison_labels_follow_history_without_discarding_promises(
    app, tmp_path, use_history, promised, no_live_http,
):
    database = tmp_path / "cashflow.db"
    with closing(Ledger(database)) as ledger:
        ledger.save_items([
            Invoice("OPEN", "Customer", 100, date(2026, 11, 21), expected_date=promised),
            Invoice(
                "PAID-1", "Customer", 100, date(2026, 11, 1),
                status="paid", paid_date=date(2026, 11, 3),
            ),
            Invoice(
                "PAID-2", "Customer", 100, date(2026, 11, 2),
                status="paid", paid_date=date(2026, 11, 4),
            ),
        ])
    original = database.read_bytes()
    _set_forecast_inputs(app, use_history=use_history, delay=3)
    labels = (
        ["If customers pay as expected", "If customers pay 3 days later than expected"]
        if use_history else [
            "If customers pay on due or promised dates",
            "If customers pay 3 days after due or promised dates",
        ]
    )
    spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert list(dict.fromkeys(row["series"] for row in spec["layer"][0]["data"]["values"])) == labels
    assert spec["layer"][0]["encoding"]["tooltip"][0]["title"] == "Cash outlook"
    assert spec["layer"][2]["encoding"]["tooltip"][0]["title"] == "Reference date"
    assert not any("on time" in label for label in labels)
    _navigate(app, "Cash forecast")
    assert app.dataframe[0].value["Forecast"].tolist() == labels
    daily = _daily_forecast(app)
    receipt_day = daily.loc[daily["inflow"] > 0, "date"].dt.day.tolist()
    assert receipt_day == [28 if promised else 26 if use_history else 24]
    assert database.read_bytes() == original
    no_live_http.assert_not_called()


def test_date_zoom_reset_keeps_assumptions_chart_data_and_metrics_unchanged(app):
    _import_demo(app)
    _set_forecast_inputs(app, delay=14)
    metrics = _metrics(app)
    chart = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    app.button(key="reset_date_zoom").click().run()
    assert not app.exception
    assert app.session_state["delay"] == 14
    assert app.session_state["delay_preset"] == 14
    assert _metrics(app) == metrics
    reset_chart = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert reset_chart.pop("params")[0]["name"] != chart.pop("params")[0]["name"]
    assert reset_chart == chart


def test_reset_restores_forecast_defaults_but_preserves_connection_settings(
    app, fx_calculation_db, no_live_http,
):
    original = fx_calculation_db.read_bytes()
    _set_connection(app, database=fx_calculation_db, offline=True)
    _navigate(app, "Cash forecast")
    app.number_input(key="cash").set_value(6000.0)
    app.date_input(key="as_of").set_value(date(2026, 11, 21))
    app.number_input(key="days").set_value(10)
    app.slider(key="delay").set_value(14)
    app.toggle(key="use_history").set_value(False)
    _navigate(app, "Cash forecast")
    assert not app.exception
    app.button(key="reset_assumptions").click().run()
    assert not app.exception
    assert app.header[0].value == "Cash forecast"
    assert app.session_state["db_path"] == str(fx_calculation_db)
    assert app.session_state["offline"]
    assert not any(button.key == "refresh_rates" for button in app.button)
    assert app.number_input(key="cash").value == 5000.0
    assert app.date_input(key="as_of").value == date.today()
    assert app.number_input(key="days").value == 30
    assert app.slider(key="delay").value == 0
    assert app.button_group(key="delay_preset").value == 0
    assert app.toggle(key="use_history").value
    app.date_input(key="as_of").set_value(date(2026, 11, 20)).run()
    assert not app.error
    with closing(Ledger(fx_calculation_db, read_only=True)) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), offline=True)
    _navigate(app, "Dashboard")
    assert _metrics(app) == _dashboard_metrics(expected)
    _navigate(app, "Cash forecast")
    pd.testing.assert_frame_equal(_daily_forecast(app), expected["forecast"])
    assert fx_calculation_db.read_bytes() == original
    no_live_http.assert_not_called()


@pytest.mark.parametrize(
    "cash, initial_end, initial_minimum, initial_negative, delayed_end, delayed_negative",
    [
        (10000, 3000, -1000, "Dec 5, 2026", -3000, "Dec 5, 2026"),
        (12000, 5000, 1000, "None within forecast", -1000, "Dec 18, 2026"),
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
    _set_forecast_inputs(
        app, cash=float(cash), as_of=date(2026, 11, 20), days=30, delay=0, use_history=False,
    )

    assert not app.exception
    assert _metrics(app)["Cash as of Nov 20, 2026"] == format_money(cash)
    assert _metrics(app)["Net 30-day flow"] == format_money(initial_end - cash)
    assert _metrics(app)["Lowest point"] == f"{format_money(initial_minimum)} on Dec 5, 2026"
    if initial_negative == "None within forecast":
        assert not app.warning
    else:
        assert initial_negative in app.warning[0].value
    before_spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert before_spec["layer"][1]["mark"]["type"] == "rule"
    assert before_spec["layer"][1]["data"]["values"] == [{"balance": 0}]
    before_points = before_spec["layer"][0]["data"]["values"]
    assert before_points[0]["date"] == "2026-11-20T00:00:00"

    _navigate(app, "Cash forecast")
    assert len(_daily_forecast(app)) == 31
    assert _daily_forecast(app)["date"].iloc[-1].date() == date(2026, 12, 20)
    assert len(app.dataframe) == 2
    baseline_before = app.dataframe[0].value.iloc[0].copy()
    _navigate(app, "Dashboard")
    _set_forecast_inputs(app, delay=14)

    assert not app.exception
    assert _metrics(app)["Cash as of Nov 20, 2026"] == format_money(cash)
    assert _metrics(app)["Net 30-day flow"] == format_money(delayed_end - cash)
    assert _metrics(app)["Lowest point"] == f"{format_money(delayed_end)} on Dec 18, 2026"
    assert delayed_negative in app.warning[0].value
    after_spec = json.loads(app.get("vega_lite_chart")[0].proto.spec)
    assert after_spec["layer"][1] == before_spec["layer"][1]
    after_points = after_spec["layer"][0]["data"]["values"]
    assert after_points != before_points
    pd.testing.assert_frame_equal(
        pd.DataFrame([
            row for row in after_points if row["series"] == "If customers pay on due or promised dates"
        ])[["date", "balance"]],
        pd.DataFrame([
            row for row in before_points if row["series"] == "If customers pay on due or promised dates"
        ])[["date", "balance"]],
    )
    selected_points = pd.DataFrame([
        row for row in after_points
        if row["series"] == "If customers pay 14 days after due or promised dates"
    ])
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(
            ledger, cash, date(2026, 11, 20), delay=14, use_history=False,
        )
    assert selected_points["date"].tolist() == (
        expected["forecast"]["date"].dt.strftime("%Y-%m-%dT00:00:00").tolist()
    )
    assert selected_points["balance"].tolist() == expected["forecast"]["balance"].tolist()
    _navigate(app, "Cash forecast")
    comparison = app.dataframe[0].value
    pd.testing.assert_series_equal(comparison.iloc[0], baseline_before)
    assert comparison.iloc[1]["Forecast"] == "If customers pay 14 days after due or promised dates"
    assert comparison.iloc[1]["Ending cash (USD)"] == delayed_end
    assert app.dataframe[2].value["ID"].tolist() == ["INV-001"]


@pytest.mark.parametrize(
    "search, bucket, invoice_ids",
    [
        (" fx-past ", "All aging buckets", {"FX-PAST"}),
        ("FICTIONAL CUSTOMER", "All aging buckets", {"FX-PAST", "USD-PAST"}),
        ("[team],", "31-60", {"OLDER[31]", "SIXTY"}),
        ("", "61+", {"OLDEST"}),
        ("", "1-30", {"GBP-PAST", "SMALL-USD", "FX-PAST", "USD-PAST"}),
        ("small-usd", "All aging buckets", {"SMALL-USD"}),
    ],
)
def test_receivables_filters_export_displayed_rows_without_changing_data(
    reminder_app, fx_report_db, monkeypatch, no_live_http, search, bucket, invoice_ids,
):
    with closing(Ledger(fx_report_db)) as ledger:
        ledger.save_items([
            Invoice("OLDER[31]", "Fictional [Team], Inc.", 200, date(2026, 10, 20)),
            Invoice("SIXTY", "Fictional [Team], Inc.", 300, date(2026, 9, 21)),
            Invoice("OLDEST", "Fictional Euro", 40, date(2026, 9, 20), currency="EUR"),
        ])
        expected = run(ledger, 5000, date(2026, 11, 20), offline=True)
    original = fx_report_db.read_bytes()
    download = Mock(wraps=st.download_button)
    monkeypatch.setattr("streamlit.download_button", download)
    app = reminder_app.run()
    app.text_input(key="receivables_search_widget").set_value(search)
    app.selectbox(key="receivables_bucket_widget").set_value(bucket).run()

    assert not app.exception
    displayed = _invoice_rows(app)
    assert set(displayed["invoice_id"]) == invoice_ids
    assert all(list(value) == ["unpaid"] for value in app.dataframe[0].value["status"])
    if "SMALL-USD" in invoice_ids:
        assert any(
            item.value == "Exact amount, invoice_id SMALL-USD, amount_usd: $0.005"
            for item in app.text
        )
    columns = json.loads(app.dataframe[0].proto.columns)
    assert columns["status"]["type_config"]["type"] == "multiselect"
    aging = expected["overdue_invoices"]
    pd.testing.assert_frame_equal(displayed, aging.loc[aging["invoice_id"].isin(invoice_ids)])
    metrics = _metrics(app)
    assert metrics["Matching invoices"] == str(len(invoice_ids))
    assert metrics["Filtered overdue (USD)"] == format_money(displayed["amount_usd"].sum())
    assert metrics["Overall overdue (USD)"] == format_money(aging["amount_usd"].sum())
    pd.testing.assert_frame_equal(app.dataframe[1].value, expected["overdue_by_customer"])
    exported = pd.read_csv(StringIO(_export_data(download, "Download overdue invoices CSV")))
    pd.testing.assert_frame_equal(
        exported, pd.read_csv(StringIO(displayed.assign(reporting_currency="USD").to_csv(index=False))),
    )
    assert exported["original_currency"].tolist() == displayed["original_currency"].tolist()
    assert exported["original_amount"].tolist() == displayed["original_amount"].tolist()

    _navigate(app, "Dashboard")
    assert _metrics(app) == _dashboard_metrics(expected)
    _navigate(app, "Cash forecast")
    pd.testing.assert_frame_equal(_daily_forecast(app), expected["forecast"])
    _navigate(app, "Invoices")
    assert app.text_input(key="receivables_search_widget").value == search
    assert app.selectbox(key="receivables_bucket_widget").value == bucket
    pd.testing.assert_frame_equal(_invoice_rows(app), displayed)
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


@pytest.mark.parametrize("search, bucket", [("not-found", "All aging buckets"), ("FX-PAST", "31-60")])
def test_no_matching_receivables_disable_csv_without_affecting_reminders(
    generated_reminder, fx_report_db, search, bucket,
):
    app = generated_reminder
    original = fx_report_db.read_bytes()
    draft = [block.value for block in app.code]
    app.text_input(key="receivables_search_widget").set_value(search)
    app.selectbox(key="receivables_bucket_widget").set_value(bucket).run()
    assert not app.exception
    assert app.dataframe[0].value.empty
    assert _metrics(app)["Matching invoices"] == "0"
    assert _metrics(app)["Filtered overdue (USD)"] == "$0"
    assert any("No unpaid invoices match these filters" in notice.value for notice in app.info)
    csv_button = next(
        button for button in app.get("download_button")
        if button.proto.label == "Download overdue invoices CSV"
    )
    assert csv_button.proto.disabled
    assert [block.value for block in app.code] == draft
    app.text_input(key="receivables_search_widget").set_value("")
    app.selectbox(key="receivables_bucket_widget").set_value("All aging buckets").run()
    assert not app.exception
    assert len(app.dataframe[0].value) == 4
    assert _metrics(app)["Matching invoices"] == "4"
    assert not app.get("download_button")[0].proto.disabled
    assert fx_report_db.read_bytes() == original


def test_all_unpaid_invoice_status_filters_keep_overdue_csv_contract_and_snapshot(
    reminder_app, fx_report_db, monkeypatch, no_live_http,
):
    app = reminder_app
    with closing(Ledger(fx_report_db)) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), offline=True)
        originals = ledger.invoices_df().query("status == 'unpaid'")
    original = fx_report_db.read_bytes()
    download = Mock(wraps=st.download_button)
    monkeypatch.setattr(st, "download_button", download)
    eligible = set(app.selectbox(key="reminder_invoice").options)
    for status in ("All unpaid", "Due today", "Upcoming", "Overdue"):
        app.selectbox(key="receivables_status_widget").set_value(status).run()
        assert not app.exception
        assert not app.error
        rows = app.dataframe[0].value
        dates = originals["due_date"]
        mask = (
            pd.Series(True, index=originals.index) if status == "All unpaid" else
            dates == pd.Timestamp("2026-11-20") if status == "Due today" else
            dates > pd.Timestamp("2026-11-20") if status == "Upcoming" else
            dates < pd.Timestamp("2026-11-20")
        )
        assert rows["invoice_id"].tolist() == originals.loc[mask].sort_values(
            "due_date", kind="stable",
        )["invoice_id"].tolist()
        assert set(app.selectbox(key="reminder_invoice").options) == eligible
        for invoice_id, amount in rows[["invoice_id", "amount_usd"]].itertuples(index=False, name=None):
            assert amount == expected["invoice_conversions"][invoice_id].amount_usd
        aging = expected["overdue_invoices"]
        matching = aging.loc[aging["invoice_id"].isin(rows["invoice_id"])]
        assert _export_data(download, "Download overdue invoices CSV") == matching.assign(
            reporting_currency="USD",
        ).to_csv(index=False)
        assert _metrics(app)["Filtered overdue (USD)"] == format_money(matching["amount_usd"].sum())
        assert _metrics(app)["Overall overdue (USD)"] == format_money(aging["amount_usd"].sum())
        pd.testing.assert_frame_equal(app.dataframe[1].value, expected["overdue_by_customer"])
        if status in ("Due today", "Upcoming"):
            assert all(value == [status] for value in rows["due_status"])
            assert matching.empty
            assert next(
                item for item in app.get("download_button")
                if item.proto.label == "Download overdue invoices CSV"
            ).proto.disabled
        if status == "All unpaid":
            future = rows.set_index("invoice_id").loc["FX-FUTURE"]
            assert future["original_currency"] == "GBP"
            assert future["original_amount"] == 80
            assert future["amount_usd"] == 100
            assert rows["invoice_id"].isin(["TODAY"]).any()
            assert "PAID" not in set(rows["invoice_id"])
    app.selectbox(key="receivables_status_widget").set_value("Upcoming").run()
    for destination in ("Cash forecast", "Expenses", "Dashboard", "Invoices"):
        _navigate(app, destination)
    assert app.selectbox(key="receivables_status_widget").value == "Upcoming"
    assert all(value == ["Upcoming"] for value in app.dataframe[0].value["due_status"])
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


@pytest.mark.parametrize("days", [0, 7])
def test_expenses_are_read_only_sorted_and_independent_of_forecast_and_rates(
    app, tmp_path, monkeypatch, no_live_http, days,
):
    as_of = date(2026, 11, 20)
    database = tmp_path / "cashflow.db"
    with closing(Ledger(database)) as ledger:
        ledger.save_items([
            Expense("LATER", "supplies", 40.125, as_of + timedelta(days=8), description="Outside"),
            Expense("PAST", "rent", 75, as_of - timedelta(days=1), description="Past due"),
            Expense("TODAY", "utilities", 25, as_of, description="Due today"),
            Expense("END", "rent", 50, as_of + timedelta(days=7), description="Horizon edge"),
            Expense("PAID", "rent", 1, as_of, status="paid"),
            Invoice("NO-RATE", "Customer", 100, as_of, currency="JPY"),
        ])
    original = database.read_bytes()
    app.session_state["days"] = days
    app.session_state["cash"] = None
    forecast = Mock(side_effect=AssertionError("Bills must not run a forecast"))
    monkeypatch.setattr("cashflow.controller.run", forecast)
    opened = []
    closed = []

    def open_read_only(path, **kwargs):
        assert kwargs == {"read_only": True}
        ledger = Ledger(path, **kwargs)
        opened.append(ledger)
        close = ledger.close

        def close_and_check():
            close()
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                ledger.conn.execute("SELECT 1")
            closed.append(True)

        monkeypatch.setattr(ledger, "close", close_and_check)
        return ledger

    monkeypatch.setattr("cashflow.ledger.Ledger", open_read_only)
    _navigate(app, "Expenses")
    assert not app.error
    rows = app.dataframe[0].value
    assert rows["expense_id"].tolist() == ["PAST", "TODAY", "END", "LATER"]
    assert rows["due_status"].tolist() == [["Overdue"], ["Due today"], ["Upcoming"], ["Upcoming"]]
    assert rows["description"].tolist() == ["Past due", "Due today", "Horizon edge", "Outside"]
    assert rows["amount"].tolist() == [75, 25, 50, 40.125]
    assert rows["forecast_window"].tolist() == [
        "Day 0 (past due)", "Within detailed forecast",
        "After detailed forecast" if days == 0 else "Within detailed forecast",
        "After detailed forecast",
    ]
    assert pd.api.types.is_numeric_dtype(rows["amount"])
    assert pd.api.types.is_datetime64_any_dtype(rows["due_date"])
    assert any("already count once on forecast day 0" in item.value for item in app.info)
    assert not app.get("download_button")
    assert not app.metric
    assert not app.get("vega_lite_chart")
    assert len(opened) == 1
    assert closed == [True]
    assert database.read_bytes() == original
    forecast.assert_not_called()
    no_live_http.assert_not_called()


def test_dashboard_and_invoices_share_explicit_reminder_panel(
    generated_reminder, fx_report_db, monkeypatch,
):
    app = generated_reminder
    original = fx_report_db.read_bytes()
    generator = Mock(wraps=draft_reminder)
    monkeypatch.setattr("cashflow.assistant.draft_reminder", generator)
    _navigate(app, "Dashboard")
    assert len(app.code) == 2
    app.button(key="dashboard_reminder_GBP-PAST").click().run()
    assert not app.exception
    assert app.selectbox(key="reminder_invoice").value == "GBP-PAST"
    assert not app.code
    assert not _draft_downloads(app)
    generator.assert_not_called()
    app.button(key="generate_reminder").click().run()
    generator.assert_called_once()
    with closing(Ledger(fx_report_db, read_only=True)) as ledger:
        invoice = ledger.get_invoice("GBP-PAST")
        assert invoice is not None
        expected = draft_reminder(invoice, date(2026, 11, 20))
    assert [block.value for block in app.code] == [expected.subject, expected.body]
    _navigate(app, "Invoices")
    app.selectbox(key="receivables_status_widget").set_value("Upcoming").run()
    assert app.selectbox(key="reminder_invoice").value == "GBP-PAST"
    assert [block.value for block in app.code] == [expected.subject, expected.body]
    assert fx_report_db.read_bytes() == original


@pytest.mark.parametrize("delay", [0, 14])
def test_daily_csv_matches_forecast_and_preserves_original_currency_snapshot(
    reminder_app, fx_report_db, monkeypatch, no_live_http, delay,
):
    app = reminder_app
    original = fx_report_db.read_bytes()
    download = Mock(wraps=st.download_button)
    monkeypatch.setattr("streamlit.download_button", download)
    app.text_input(key="receivables_search_widget").set_value("FX-PAST").run()
    _navigate(app, "Cash forecast")
    app.slider(key="delay").set_value(delay).run()
    assert not app.exception
    with closing(Ledger(fx_report_db, read_only=True)) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), delay=delay, offline=True)
    displayed = _daily_forecast(app)
    pd.testing.assert_frame_equal(displayed, expected["forecast"])
    csv_data = _export_data(download, "Download daily forecast CSV")
    exported = pd.read_csv(StringIO(csv_data))
    pd.testing.assert_frame_equal(
        exported[displayed.columns], pd.read_csv(StringIO(displayed.to_csv(index=False))),
    )
    assert exported["reporting_currency"].eq("USD").all()
    disclosures = exported.loc[0, "invoice_currency_disclosures"]
    assert isinstance(disclosures, str)
    originals = json.loads(disclosures)
    assert {row["original_currency"] for row in originals} == {"USD", "EUR", "GBP"}
    assert originals == [
        {
            "invoice_id": invoice_id, "original_amount": conversion.original_amount,
            "original_currency": conversion.original_currency, "amount_usd": conversion.amount_usd,
        }
        for invoice_id, conversion in expected["invoice_conversions"].items()
    ]
    assert next(row for row in originals if row["invoice_id"] == "FX-FUTURE") == {
        "invoice_id": "FX-FUTURE", "original_amount": 80,
        "original_currency": "GBP", "amount_usd": 100,
    }
    assert exported["invoice_currency_disclosures"].nunique() == 1
    assert exported["applied_exchange_rates"].nunique() == 1
    rates = exported.loc[0, "applied_exchange_rates"]
    assert isinstance(rates, str)
    assert "EUR/USD: 1 EUR = USD 1.10" in rates
    assert "GBP/USD: 1 GBP = USD 1.25" in rates
    assert "Source: cache" in rates
    assert fx_report_db.read_bytes() == original
    no_live_http.assert_not_called()


def test_usd_receivables_csv_retains_original_amount_and_currency(app, tmp_path, monkeypatch):
    _import_demo(app)
    original = (tmp_path / "cashflow.db").read_bytes()
    download = Mock(wraps=st.download_button)
    monkeypatch.setattr("streamlit.download_button", download)
    _navigate(app, "Invoices")
    app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
    displayed = _invoice_rows(app)
    exported = pd.read_csv(StringIO(_export_data(download, "Download overdue invoices CSV")))
    assert not exported.empty
    assert exported["currency"].eq("USD").all()
    pd.testing.assert_frame_equal(
        exported[displayed.columns], pd.read_csv(StringIO(displayed.to_csv(index=False))),
    )
    assert (tmp_path / "cashflow.db").read_bytes() == original


@pytest.mark.parametrize("destination", ["Invoices", "Cash forecast"])
def test_failed_report_removes_previous_csv_downloads(reminder_app, destination):
    app = reminder_app
    _navigate(app, destination)
    assert app.get("download_button")
    _set_connection(app, database="missing/ledger.db")
    assert not app.exception
    assert app.error
    assert not app.dataframe
    assert not app.get("download_button")


def test_aging_totals_and_disclosures_use_controller_results(app, tmp_path):
    _import_demo(app)
    _set_forecast_inputs(app, use_history=False)

    assert not app.exception
    with closing(Ledger(tmp_path / "cashflow.db")) as ledger:
        expected = run(ledger, 5000, date(2026, 11, 20), use_history=False)
    _navigate(app, "Invoices")
    app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
    pd.testing.assert_frame_equal(_invoice_rows(app), expected["overdue_invoices"])
    pd.testing.assert_frame_equal(app.dataframe[1].value, expected["overdue_by_customer"])
    _navigate(app, "Cash forecast")
    for index, key in enumerate(("before_window", "beyond_window", "overdue_expenses"), 2):
        assert app.dataframe[index].value["ID"].tolist() == [
            item.get_id() for item in expected[key]
        ]
    assert any("already counted on the first day" in heading.value for heading in app.subheader)
    assert _daily_forecast(app).loc[0, "outflow"] == 1000


def test_fx_aging_and_disclosures_distinguish_native_values_from_usd(
    app, fx_report_db, monkeypatch,
):
    request = Mock(side_effect=AssertionError("saved rates must avoid HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    _set_connection(app, database=fx_report_db, offline=True)
    _set_forecast_inputs(app, cash=1000.0, use_history=False)

    assert not app.exception
    assert _metrics(app)["Cash as of Nov 20, 2026"] == "$1,000"
    _navigate(app, "Invoices")
    app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
    aging = app.dataframe[0].value
    assert aging["original_currency"].tolist() == ["EUR", "USD"]
    assert aging["original_amount"].tolist() == [100, 10]
    assert aging["amount_usd"].tolist() == [110, 10]
    assert app.dataframe[1].value["owed"].tolist() == [120]
    _navigate(app, "Cash forecast")
    before = app.dataframe[2].value
    details = next(item for item in app.expander if item.label == "Details: downloads and exclusions")
    assert [item.value for item in details.subheader] == [
        "Expected earlier (already past)", "Expected after this forecast",
        "Overdue bills (already counted on the first day)",
    ]
    assert any("still unpaid, not collected" in item.value for item in details.caption)
    assert any("counted once on day 0" in item.value for item in details.caption)
    assert before["Original currency"].tolist() == ["EUR", "USD"]
    assert before["Original amount"].tolist() == [100, 10]
    assert before["Amount (USD)"].tolist() == [110, 10]
    beyond = app.dataframe[3].value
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
    _navigate(app, "Cash forecast")
    app.number_input(key="cash").set_value(1000.0)
    app.toggle(key="use_history").set_value(False)
    app.run()
    _set_connection(app, database=fx_report_db)

    assert not app.exception
    assert not app.error
    assert fx_rate_request.call_count == 2
    assert _daily_forecast(app)["balance"].iloc[-1] == 1000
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
    for destination in PAGES:
        _navigate(app, destination)
        assert not app.error
        assert fx_rate_request.call_count == 2
    restarted = AppTest.from_file(str(DASHBOARD), default_timeout=10)
    restarted.session_state["as_of"] = date(2026, 11, 20)
    restarted.run()
    _set_connection(restarted, database=fx_report_db, offline=True)
    restarted.run()
    assert not restarted.exception
    assert not restarted.error
    assert restarted.metric
    assert fx_rate_request.call_count == 2
    assert restarted.session_state["offline"]
    _navigate(restarted, "Data & settings")
    assert restarted.button(key="refresh_rates").disabled


@pytest.mark.parametrize("destination", REPORT_PAGES)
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
    _set_connection(app, database=fx_report_db)
    _navigate(app, destination)
    assert not app.exception
    request.assert_not_called()

    _navigate(app, "Data & settings")
    app.button(key="refresh_rates").click().run()
    assert not app.exception
    assert not app.error
    assert app.success
    assert request.call_count == 2
    assert any(
        "using cached EUR/USD rate effective 2026-11-19" in warning.value
        and "age 1 calendar days" in warning.value
        for warning in app.warning
    )
    assert all(not expander.warning for expander in app.expander)
    app.run()
    assert request.call_count == 2
    assert not app.success
    _navigate(app, "Cash forecast")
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
    _set_connection(app, database=fx_report_db)
    assert app.metric
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("DELETE FROM exchange_rates WHERE source_currency = 'EUR'")

    _set_connection(app, offline=True)
    for destination in REPORT_PAGES:
        _navigate(app, destination)
        assert "Offline mode: no eligible EUR/USD rate in cache" in app.error[0].value
        assert not app.metric
        assert not app.dataframe
        assert not app.text
        assert not app.get("vega_lite_chart")
    request.assert_not_called()


def _csv_uploads():
    from cashflow.ledger import INVOICE_COLUMNS, EXPENSE_COLUMNS

    invoices = csv_template(INVOICE_COLUMNS) + (
        "REPLACE,Fictional Buyer,-1,EUR,2026-11-01,2026-11-10,unpaid,,\n"
        "REPLACE,Fictional Buyer,1.23456789012345,eur,2026-11-01,2026-11-10,unpaid,,\n"
        "REPLACE,Later Duplicate,99,USD,2026-11-01,2026-11-10,unpaid,,\n"
        "BAD,Fictional Buyer,10,JPY,2026-11-01,2026-11-10,unpaid,,\n"
        "PAID,Fictional Buyer,10,GBP,2026-11-01,2026-11-10,paid,2026-11-10,\n"
    )
    expenses = csv_template(EXPENSE_COLUMNS) + (
        "REPLACE,rent,15.125,2026-11-20,unpaid,\n"
        "BAD,rent,0,2026-11-20,unpaid,\n"
        "REPLACE,rent,100,2026-11-20,unpaid,duplicate\n"
    )
    return (
        CsvUpload("invoice", "../../invoices.csv", b"\xef\xbb\xbf" + invoices.encode()),
        CsvUpload("expense", "expenses.csv", expenses.encode()),
    )


def test_browser_import_matches_cli_rows_replacements_precision_and_restart(
    app, tmp_path, monkeypatch, capsys, no_live_http,
):
    uploads = _csv_uploads()
    browser_db, cli_db = tmp_path / "browser.db", tmp_path / "cli.db"
    for database in (browser_db, cli_db):
        with closing(Ledger(database)) as ledger:
            ledger.save_items([
                Invoice("REPLACE", "Old Customer", 99, date(2026, 11, 10)),
                Invoice("UNRELATED", "Keep Me", 50, date(2026, 11, 10)),
                Expense("REPLACE", "old", 99, date(2026, 11, 10)),
            ])
    loaded_paths = []
    real_loader = load_csv

    def tracking_loader(path, kind):
        loaded_paths.append(Path(path))
        assert Path(path).name in {"0.csv", "1.csv"}
        return real_loader(path, kind)

    with monkeypatch.context() as patch:
        patch.setattr("cashflow.ledger.load_csv", tracking_loader)
        summary = import_csvs(browser_db, uploads)
    assert all(not path.exists() and not path.parent.exists() for path in loaded_paths)
    assert [(count.accepted, len(count.warnings)) for count in summary.files] == [(2, 3), (1, 2)]
    assert "row 2 (REPLACE): amount must be a finite positive number" in summary.files[0].warnings
    assert "row 4 (REPLACE): duplicate id REPLACE" in summary.files[0].warnings
    assert "row 5 (BAD): unsupported currency JPY" in summary.files[0].warnings[2]
    for upload in uploads:
        (tmp_path / f"{upload.kind}.csv").write_bytes(upload.content)
    assert cli_main([
        "--db", str(cli_db), "import",
        "--invoices", str(tmp_path / "invoice.csv"),
        "--expenses", str(tmp_path / "expense.csv"),
    ]) == 0
    output = capsys.readouterr().out
    assert "Invoice import: 2 accepted, 3 rejected" in output
    assert "Expense import: 1 accepted, 2 rejected" in output
    with closing(Ledger(browser_db, read_only=True)) as browser, closing(Ledger(cli_db, read_only=True)) as cli:
        pd.testing.assert_frame_equal(browser.invoices_df(), cli.invoices_df())
        replaced = browser.get_invoice("REPLACE")
        assert replaced is not None
        assert replaced.get_amount() == 1.23456789012345
        assert browser.get_invoice("UNRELATED") is not None
        assert [tuple(row) for row in browser.conn.execute("SELECT * FROM expenses")] == [
            tuple(row) for row in cli.conn.execute("SELECT * FROM expenses")
        ]
    restarted = AppTest.from_file(str(DASHBOARD), default_timeout=10)
    restarted.session_state["db_path"] = str(browser_db)
    restarted.session_state["offline"] = True
    restarted.session_state["as_of"] = date(2026, 11, 20)
    stored = browser_db.read_bytes()
    importer = Mock(side_effect=AssertionError("A new session must not repeat an upload import"))
    monkeypatch.setattr("cashflow.ledger.load_csv", importer)
    restarted.run()
    assert "Offline mode: no eligible EUR/USD rate" in restarted.error[0].value
    _navigate(restarted, "Data & settings")
    assert not restarted.error
    assert len(restarted.get("download_button")) == 2
    importer.assert_not_called()
    assert browser_db.read_bytes() == stored
    no_live_http.assert_not_called()


@pytest.mark.parametrize("broken", [
    b"wrong,headers\n1,2\n",
    b"\xff\xfeinvalid encoding",
    b'expense_id,category,amount,due_date,status,description\n"unterminated',
])
def test_file_errors_abort_both_files_before_opening_database_and_clean_temps(
    tmp_path, monkeypatch, broken,
):
    uploads = (_csv_uploads()[0], CsvUpload("expense", "/do/not/write.csv", broken))
    paths = []
    loader = load_csv

    def track(path, kind):
        paths.append(Path(path))
        return loader(path, kind)

    opener = Mock(side_effect=AssertionError("Must parse every file before opening database"))
    monkeypatch.setattr("cashflow.ledger.Ledger", opener)
    monkeypatch.setattr("cashflow.ledger.load_csv", track)
    with pytest.raises((ValueError, UnicodeError, csv.Error)):
        import_csvs(tmp_path / "new.db", uploads)
    opener.assert_not_called()
    assert len(paths) == 2
    assert all(not path.exists() and not path.parent.exists() for path in paths)
    assert not (tmp_path / "new.db").exists()


def test_database_failure_rolls_back_replacement_and_mixed_file_insert(tmp_path, monkeypatch):
    database = tmp_path / "rollback.db"
    with closing(Ledger(database)) as ledger:
        ledger.save_items([Invoice("REPLACE", "Original", 99, date(2026, 11, 10))])
        with ledger.conn:
            ledger.conn.execute("""
                CREATE TRIGGER reject_expense BEFORE INSERT ON expenses
                BEGIN SELECT RAISE(ABORT, 'forced write failure'); END
            """)
        before = ledger.invoices_df()
    save = Ledger.save_items
    calls = []

    def track_save(self, items):
        calls.append(len(items))
        return save(self, items)

    monkeypatch.setattr("cashflow.ledger.Ledger.save_items", track_save)
    with pytest.raises(sqlite3.IntegrityError, match="forced write failure"):
        import_csvs(database, _csv_uploads())
    assert calls == [3]
    with closing(Ledger(database, read_only=True)) as ledger:
        pd.testing.assert_frame_equal(ledger.invoices_df(), before)
        assert ledger.conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 0


def _mock_uploads(monkeypatch, uploads):
    def uploader(label, **kwargs):
        kind = "invoice" if label == "Invoice CSV" else "expense"
        upload = next((value for value in uploads if value.kind == kind), None)
        return (
            SimpleNamespace(name=upload.name, getvalue=lambda: upload.content)
            if upload is not None else None
        )
    monkeypatch.setattr("streamlit.file_uploader", uploader)


def test_explicit_upload_invalidates_draft_and_zoom_without_repeat_writes(
    generated_reminder, fx_report_db, monkeypatch, no_live_http,
):
    app = generated_reminder
    revision = app.session_state["chart_revision"]
    _navigate(app, "Data & settings")
    uploads = _csv_uploads()
    _mock_uploads(monkeypatch, uploads)
    importer = Mock(wraps=import_csvs)
    forecast = Mock(side_effect=AssertionError("Import must not forecast or resolve rates"))
    monkeypatch.setattr("ui.data_settings.import_csvs", importer)
    monkeypatch.setattr("cashflow.controller.run", forecast)
    original = fx_report_db.read_bytes()
    app.run()
    assert app.button(key="import_demo").disabled
    assert fx_report_db.read_bytes() == original
    importer.assert_not_called()
    app.button(key="import_csvs").click().run()
    assert not app.exception
    assert app.success[0].value == "Import completed. Accepted rows were saved."
    assert "Imported (accepted): 2 | Skipped: 3" in "\n".join(item.value for item in app.text)
    assert "row 4 (REPLACE): duplicate id REPLACE" in "\n".join(item.value for item in app.warning)
    assert "reminder_draft" not in app.session_state
    assert app.session_state["reminder_selection"] is None
    assert app.session_state["chart_revision"] == revision + 1
    importer.assert_called_once()
    assert importer.call_args.args[0] == fx_report_db.resolve()
    app.run()
    _navigate(app, "Help")
    _navigate(app, "Data & settings")
    importer.assert_called_once()
    forecast.assert_not_called()
    no_live_http.assert_not_called()
    _mock_uploads(monkeypatch, (CsvUpload("invoice", uploads[0].name, b"changed content"),))
    app.run()
    assert not app.success
    assert "import_summary" not in app.session_state


@pytest.mark.parametrize("failure", ["header", "database"])
def test_failed_browser_import_never_keeps_old_success(app, tmp_path, monkeypatch, failure):
    _navigate(app, "Data & settings")
    _mock_uploads(monkeypatch, _csv_uploads())
    app.run()
    app.button(key="import_csvs").click().run()
    assert app.success
    before = (tmp_path / "cashflow.db").read_bytes()
    monkeypatch.setattr(
        "ui.data_settings.import_csvs",
        Mock(side_effect=ValueError("invalid header") if failure == "header"
             else sqlite3.OperationalError("database is locked")),
    )
    app.button(key="import_csvs").click().run()
    assert not app.exception
    assert "Import failed; no rows were saved:" in app.error[0].value
    assert not app.success
    assert "import_summary" not in app.session_state
    assert (tmp_path / "cashflow.db").read_bytes() == before


def test_import_summary_is_bound_to_resolved_database(app, tmp_path, monkeypatch):
    _navigate(app, "Data & settings")
    _mock_uploads(monkeypatch, _csv_uploads())
    app.run()
    app.button(key="import_csvs").click().run()
    assert app.success
    app.text_input(key="db_path").set_value(str(tmp_path / "different.db")).run()
    assert not app.success
    assert "import_summary" not in app.session_state
    assert not (tmp_path / "different.db").exists()


def test_zero_accepted_rows_show_warnings_not_a_saved_success(app, monkeypatch):
    from cashflow.ledger import EXPENSE_COLUMNS
    _navigate(app, "Data & settings")
    _mock_uploads(monkeypatch, (
        CsvUpload("expense", "rejected.csv", (
            csv_template(EXPENSE_COLUMNS) + "BAD,rent,-1,2026-11-20,unpaid,\n"
        ).encode()),
    ))
    app.run()
    app.button(key="import_csvs").click().run()
    assert not app.exception
    assert not app.success
    assert any("no accepted rows" in item.value for item in app.warning)
    assert "Imported (accepted): 0 | Skipped: 1" in "\n".join(item.value for item in app.text)


def test_settings_refresh_failure_is_consumed_and_cannot_block_upload(app, monkeypatch):
    _navigate(app, "Data & settings")
    runner = Mock(side_effect=ValueError("no eligible EUR/USD rate"))
    monkeypatch.setattr("cashflow.controller.run", runner)
    app.button(key="refresh_rates").click().run()
    assert not app.exception
    assert "Unable to refresh exchange rates: no eligible EUR/USD rate" in app.error[0].value
    assert not app.success
    runner.assert_called_once()
    assert runner.call_args.kwargs["refresh_rates"] is True
    app.run()
    _navigate(app, "Help")
    _navigate(app, "Data & settings")
    runner.assert_called_once()
    _mock_uploads(monkeypatch, _csv_uploads())
    app.toggle(key="offline").set_value(True).run()
    assert app.button(key="refresh_rates").disabled
    app.button(key="import_csvs").click().run()
    assert app.success
    assert not app.error
    runner.assert_called_once()


def test_settings_downloads_are_header_only_cli_compatible_templates(app, tmp_path, monkeypatch):
    from cashflow.ledger import INVOICE_COLUMNS, EXPENSE_COLUMNS

    download = Mock(wraps=st.download_button)
    monkeypatch.setattr("streamlit.download_button", download)
    _navigate(app, "Data & settings")
    for kind, columns in (("invoice", INVOICE_COLUMNS), ("expense", EXPENSE_COLUMNS)):
        content = next(
            call.args[1] for call in download.call_args_list
            if call.args[0] == f"Download {kind} template"
        )
        assert list(csv.reader(StringIO(content))) == [list(columns)]
        path = tmp_path / f"{kind}_template.csv"
        path.write_text(content, encoding="utf-8")
        assert load_csv(path, kind) == ([], [])
