import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
import pandas as pd
import requests
from streamlit.testing.v1 import AppTest

import cli
from cashflow.assistant import DRAFT_NOTICE, draft_reminder
from cashflow.controller import overdue_report, run
from cashflow.ledger import Ledger
from ui.formatting import format_date, format_money
from cashflow.models import Expense, Invoice


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"


def _cli(
    db: Path, *args: str, cwd: Path = ROOT,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "cli.py"), "--db", str(db), *args],
        capture_output=True, text=True, cwd=cwd, timeout=15,
    )


def test_terminal_import_reopen_forecast_and_overdue(tmp_path):
    db = tmp_path / "demo.db"
    imported = _cli(
        db, "import", "--invoices", str(DATA / "example/invoices.csv"),
        "--expenses", str(DATA / "example/expenses.csv"),
    )

    assert imported.returncode == 0, imported.stderr
    assert "Invoice import: 1 accepted, 0 rejected" in imported.stdout
    assert "Expense import: 3 accepted, 0 rejected" in imported.stdout

    for cash, delay, expected_end, expected_minimum, first_negative, baseline_end in (
        ("10000", "0", "3,000.00", "-1,000.00", "2026-12-05", "3,000.00"),
        ("10000", "14", "-3,000.00", "-3,000.00", "2026-12-05", "3,000.00"),
        ("12000", "0", "5,000.00", "1,000.00", "None within forecast", "5,000.00"),
        ("12000", "14", "-1,000.00", "-1,000.00", "2026-12-18", "5,000.00"),
    ):
        forecast = _cli(
            db, "forecast", "--as-of", "2026-11-20", "--cash", cash,
            "--days", "30", "--delay", delay, "--no-history",
        )
        assert forecast.returncode == 0, forecast.stderr
        selected, baseline = forecast.stdout.split("Baseline (delay 0")
        baseline = baseline.split("\nDaily forecast")[0]
        assert f"Ending cash: USD {expected_end}" in selected
        assert f"Minimum cash: USD {expected_minimum}" in selected
        assert f"First negative date: {first_negative}" in selected
        assert f"Ending cash: USD {baseline_end}" in baseline
        min_date = "2026-12-05" if delay == "0" else "2026-12-18"
        assert f"Minimum cash: USD {expected_minimum} on {min_date}" in selected
        assert "history off" in selected
        beyond = forecast.stdout.split("Beyond-window items (excluded)\n")[1]
        assert beyond.startswith("INV-001: USD 6,000.00" if delay == "14" else "None")

    aging = _cli(db, "overdue", "--as-of", "2026-12-09")
    assert aging.returncode == 0, aging.stderr
    assert "INV-001" in aging.stdout
    assert "1-30" in aging.stdout
    assert "Harbor Co" in aging.stdout
    assert "6,000.00" in aging.stdout


def test_import_rejections_are_counted_and_warned_once(tmp_path):
    db = tmp_path / "partial.db"

    result = _cli(db, "import", "--invoices", str(DATA / "bad_rows.csv"))

    assert result.returncode == 0
    assert "1 accepted, 4 rejected" in result.stdout
    assert result.stderr.count("WARNING:") == 4
    for row in range(3, 7):
        assert f"row {row} " in result.stderr
    ledger = Ledger(db)
    try:
        assert ledger.invoices_df()["invoice_id"].tolist() == ["INV-101"]
    finally:
        ledger.close()


@pytest.mark.parametrize("failure", ["missing", "headers", "database", "malformed"])
def test_operational_errors_return_nonzero_without_success_message(tmp_path, failure):
    db = tmp_path / "failed.db"
    path = tmp_path / "input.csv"
    if failure == "headers":
        path.write_text("invoice_id,amount\nINV-1,100\n", encoding="utf-8")
    elif failure == "database":
        path = DATA / "example/invoices.csv"
        db = tmp_path / "missing-directory" / "ledger.db"
    elif failure == "malformed":
        header = (DATA / "example/invoices.csv").read_text().splitlines()[0]
        path.write_text(f'{header}\n"unterminated', encoding="utf-8")

    result = _cli(db, "import", "--invoices", str(path))

    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert "accepted" not in result.stdout
    assert not db.exists()


def test_fatal_second_file_error_does_not_save_first_file(tmp_path):
    db = tmp_path / "atomic.db"

    result = _cli(
        db, "import", "--invoices", str(DATA / "example/invoices.csv"),
        "--expenses", str(tmp_path / "missing.csv"),
    )

    assert result.returncode == 1
    assert not db.exists()


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("import",),
        ("overdue", "--as-of", "2026-02-30"),
        ("overdue", "--as-of", "20261120"),
        ("forecast", "--as-of", "2026-11-20"),
        ("forecast", "--as-of", "2026-11-20", "--cash", "abc"),
        ("reminder", "--as-of", "2026-11-20"),
        ("reminder", "--invoice-id", "INV-1"),
        ("reminder", "--invoice-id", "INV-1", "--as-of", "2026-02-30"),
    ],
)
def test_usage_errors_exit_with_two(tmp_path, args):
    result = _cli(tmp_path / "unused.db", *args)

    assert result.returncode == 2
    assert "error:" in result.stderr


@pytest.mark.parametrize("option, value", [("--cash", "nan"), ("--days", "-1"), ("--delay", "-1")])
def test_invalid_forecast_values_are_not_reported_as_success(tmp_path, option, value):
    args = ["forecast", "--as-of", "2026-11-20", "--cash", "1000"]
    if option == "--cash":
        args[-1] = value
    else:
        args.extend([option, value])

    result = _cli(tmp_path / "invalid.db", *args)

    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert "Ending cash" not in result.stdout


def test_empty_forecast_and_history_toggle(tmp_path):
    db = tmp_path / "history.db"
    empty = _cli(db, "forecast", "--as-of", "2026-11-20", "--cash", "0")
    assert empty.returncode == 0, empty.stderr
    assert "First negative date: None within forecast" in empty.stdout
    assert "history on" in empty.stdout

    imported = _cli(db, "import", "--invoices", str(DATA / "bad_rows.csv"))
    assert imported.returncode == 0
    args = ("forecast", "--as-of", "2026-11-20", "--cash", "0", "--days", "12")
    with_history = _cli(db, *args)
    without_history = _cli(db, *args, "--no-history")
    assert with_history.returncode == without_history.returncode == 0
    assert "Ending cash: USD 0.00" in with_history.stdout
    assert "Ending cash: USD 1,200.00" in without_history.stdout


@pytest.mark.parametrize("use_history", [False, True])
@pytest.mark.parametrize("delay", [0, 14])
@pytest.mark.usefixtures("restore_logging")
def test_cli_and_dashboard_render_same_persisted_forecast(
    tmp_path, monkeypatch, use_history, delay
):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "cashflow.db"
    imported = _cli(
        db, "import", "--invoices", str(DATA / "invoices.csv"),
        "--expenses", str(DATA / "expenses.csv"), cwd=tmp_path,
    )
    assert imported.returncode == 0, imported.stderr
    args = [
        "forecast", "--as-of", "2026-11-20", "--cash", "5000",
        "--days", "30", "--delay", str(delay),
    ]
    if not use_history:
        args.append("--no-history")
    terminal = _cli(db, *args, cwd=tmp_path)
    assert terminal.returncode == 0, terminal.stderr

    app = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=10).run()
    app.switch_page("ui/pages/data_settings.py").run()
    app.text_input(key="db_path").set_value(str(db))
    app.run()
    app.switch_page("ui/pages/cash_forecast.py").run()
    app.number_input(key="cash").set_value(5000.0)
    app.date_input(key="as_of").set_value(date(2026, 11, 20))
    app.number_input(key="days").set_value(30)
    app.slider(key="delay").set_value(delay)
    app.toggle(key="use_history").set_value(use_history)
    app.run()
    app.switch_page("ui/pages/dashboard_home.py").run()

    assert not app.exception
    assert not any(button.key == "import_demo" for button in app.button)
    metrics = {metric.label: metric.value for metric in app.metric}
    with closing(Ledger(db, read_only=True)) as ledger:
        summary = run(
            ledger, 5000, date(2026, 11, 20), days=30, delay=delay,
            use_history=use_history,
        )["summary"]
    selected, remainder = terminal.stdout.split("\nBaseline (delay 0", 1)
    assert metrics["Cash as of Nov 20, 2026"] == "$5,000"
    assert metrics["Net 30-day flow"] == format_money(summary["end"] - 5000)
    assert metrics["Lowest point"] == (
        f"{format_money(summary['min'])} on {format_date(summary['min_date'])}"
    )
    negative = summary["first_negative_date"]
    if negative is not None:
        assert any(
            f"You may run short on {format_date(negative)}" in item.value for item in app.warning
        )
    else:
        assert any("No shortfall expected" in item.value for item in app.success)
    assert f"Ending cash: USD {summary['end']:,.2f}" in selected
    assert (
        f"Minimum cash: USD {summary['min']:,.2f} on {summary['min_date'].isoformat()}"
    ) in selected
    negative = summary["first_negative_date"]
    assert (
        f"First negative date: {negative.isoformat() if negative else 'None within forecast'}"
    ) in selected
    baseline_text = remainder.split("\nDaily forecast (USD)\n", 1)[0]
    app.switch_page("ui/pages/cash_forecast.py").run()
    assert not app.exception
    baseline = app.dataframe[0].value.iloc[0]
    assert f"Ending cash: USD {baseline['Ending cash (USD)']:,.2f}" in baseline_text
    assert (
        f"Minimum cash: USD {baseline['Minimum cash (USD)']:,.2f} "
        f"on {baseline['Minimum date'].date().isoformat()}"
    ) in baseline_text
    negative = baseline["First negative date"]
    assert (
        f"First negative date: {negative.date().isoformat() if pd.notna(negative) else 'None within forecast'}"
    ) in baseline_text

    for page_path, index, title, following in (
        ("ui/pages/cash_forecast.py", 1, "Daily forecast (USD)", "Overdue invoices"),
        ("ui/pages/invoices.py", 0, "Overdue invoices", "Overdue totals by customer (USD)"),
        ("ui/pages/invoices.py", 1, "Overdue totals by customer (USD)", "Before-window receipts (excluded)"),
    ):
        app.switch_page(page_path).run()
        if page_path == "ui/pages/invoices.py":
            app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
        assert not app.exception
        table = terminal.stdout.split(f"\n{title}\n", 1)[1].split(
            f"\n{following}\n", 1
        )[0].strip()
        displayed = app.dataframe[index].value
        if "status" in displayed:
            displayed = displayed.drop(columns="due_status").assign(
                status=displayed["status"].map(lambda values: values[0]),
            )
        assert table == displayed.to_string(
            index=False, float_format=lambda value: f"{value:,.2f}"
        ).strip()

    reopened = _cli(db, *args, cwd=tmp_path)
    assert reopened.returncode == 0, reopened.stderr
    assert reopened.stdout == terminal.stdout


def test_fresh_launch_creates_log_directory_and_logs_failures(tmp_path):
    result = _cli(
        tmp_path / "fresh.db", "forecast", "--as-of", "2026-11-20",
        "--cash", "nan", cwd=tmp_path,
    )

    assert result.returncode == 1
    assert result.stderr.count("Error:") == 1
    assert "Ending cash" not in result.stdout
    content = (tmp_path / "logs/cashflow.log").read_text(encoding="utf-8")
    assert "Starting forecast command" in content
    assert "cash must be a finite number" in content
    assert "command completed" not in content


def test_logging_setup_failure_is_visible_before_database_is_opened(tmp_path):
    (tmp_path / "logs").write_text("not a directory", encoding="utf-8")
    db = tmp_path / "unopened.db"

    result = _cli(
        db, "forecast", "--as-of", "2026-11-20", "--cash", "1000", cwd=tmp_path,
    )

    assert result.returncode == 1
    assert "Error: cannot configure logging:" in result.stderr
    assert "Ending cash" not in result.stdout
    assert not db.exists()


@pytest.mark.parametrize("command", ["import", "overdue", "forecast", "reminder"])
@pytest.mark.parametrize("fails", [False, True])
def test_owned_connections_close_on_success_and_operation_failure(
    tmp_path, monkeypatch, capsys, command, fails
):
    opened = []
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    db = tmp_path / "owned.db"
    if command == "reminder":
        with closing(Ledger(db)) as ledger:
            ledger.save_items([Invoice("INV-1", "Fictional Customer", 100, date(2026, 11, 19))])

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("forced database failure")

    def open_ledger(path, **kwargs):
        ledger = Ledger(path, **kwargs)
        opened.append(ledger)
        if fails:
            monkeypatch.setattr(
                ledger,
                "save_items" if command == "import" else
                "get_invoice" if command == "reminder" else "invoices_df",
                fail,
            )
        return ledger

    monkeypatch.setattr(cli, "Ledger", open_ledger)
    args = ["--db", str(db), command]
    if command == "import":
        args.extend(["--invoices", str(DATA / "example/invoices.csv")])
    else:
        args.extend(["--as-of", "2026-11-20"])
        if command == "forecast":
            args.extend(["--cash", "1000"])
        elif command == "reminder":
            args.extend(["--invoice-id", "INV-1"])

    assert cli.main(args) == (1 if fails else 0)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].conn.execute("SELECT 1")
    if fails:
        output = capsys.readouterr().out
        assert "Ending cash" not in output
        assert "accepted" not in output
        assert DRAFT_NOTICE not in output


@pytest.mark.parametrize("currency, amount", [("USD", 100), ("EUR", 100), ("GBP", 80)])
@pytest.mark.usefixtures("restore_logging")
def test_reminder_cli_uses_shared_drafts_without_http_cache_or_database_writes(
    tmp_path, monkeypatch, capsys, no_live_http, currency, amount,
):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "reminders #1?.db"
    invoice = Invoice(
        "INV'1", "Fictional Customer", amount, date(2026, 11, 19),
        currency=currency, expected_date=date(2026, 12, 21),
    )
    with closing(Ledger(db)) as ledger:
        ledger.save_items([invoice, Expense("INV'1", "rent", 50, date(2026, 11, 19))])
        with ledger.conn:
            ledger.conn.execute("DROP TABLE exchange_rates")
    original = db.read_bytes()
    expected = draft_reminder(invoice, date(2026, 11, 20))
    args = [
        "--db", str(db), "reminder", "--invoice-id", "INV'1", "--as-of", "2026-11-20",
    ]

    for _ in range(2):
        assert cli.main(args) == 0
        output = capsys.readouterr()
        assert output.out == f"{DRAFT_NOTICE}\nSubject: {expected.subject}\n\n{expected.body}\n"
        assert not output.err
        assert db.read_bytes() == original
    no_live_http.assert_not_called()


def test_reminder_command_works_in_a_fresh_process_with_original_foreign_values(
    fx_calculation_db, tmp_path,
):
    with closing(Ledger(fx_calculation_db)) as ledger:
        invoice = ledger.get_invoice("FX-EUR")
        assert invoice is not None
        with ledger.conn:
            ledger.conn.execute("DROP TABLE exchange_rates")
    original = fx_calculation_db.read_bytes()

    result = _cli(
        fx_calculation_db, "reminder", "--invoice-id", "FX-EUR",
        "--as-of", "2026-11-20", cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    expected = draft_reminder(invoice, date(2026, 11, 20))
    assert result.stdout == f"{DRAFT_NOTICE}\nSubject: {expected.subject}\n\n{expected.body}\n"
    assert "for EUR 100.00," in result.stdout
    assert not result.stderr
    assert fx_calculation_db.read_bytes() == original


@pytest.mark.parametrize(
    "selected_id, status, due_date, reason",
    [
        ("UNKNOWN", "unpaid", date(2026, 11, 19), "Unknown invoice ID"),
        ("INV-1", "paid", date(2026, 11, 19), "paid invoices"),
        ("INV-1", "unpaid", date(2026, 11, 20), "due before as_of"),
        ("INV-1", "unpaid", date(2026, 11, 21), "due before as_of"),
    ],
)
def test_reminder_invalid_selections_fail_without_partial_drafts(
    tmp_path, selected_id, status, due_date, reason,
):
    db = tmp_path / "reminders.db"
    with closing(Ledger(db)) as ledger:
        ledger.save_items([
            Invoice(
                "INV-1", "Fictional Customer", 100, due_date, status=status,
                currency="EUR", paid_date=date(2026, 11, 20) if status == "paid" else None,
            ),
        ])
    original = db.read_bytes()

    result = _cli(
        db, "reminder", "--invoice-id", selected_id, "--as-of", "2026-11-20", cwd=tmp_path,
    )

    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert reason in result.stderr
    assert not result.stdout
    assert db.read_bytes() == original


def test_reminder_missing_database_fails_without_creating_it(tmp_path):
    db = tmp_path / "missing.db"

    result = _cli(
        db, "reminder", "--invoice-id", "INV-1", "--as-of", "2026-11-20", cwd=tmp_path,
    )

    assert result.returncode == 1
    assert "Error:" in result.stderr
    assert not result.stdout
    assert not db.exists()


@pytest.mark.parametrize("command", ["forecast", "overdue"])
@pytest.mark.usefixtures("restore_logging")
def test_fx_reports_show_original_amounts_and_shared_usd_totals_offline(
    fx_report_db, tmp_path, monkeypatch, capsys, command,
):
    monkeypatch.chdir(tmp_path)
    request = Mock(side_effect=AssertionError("saved rates must avoid HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    args = ["--db", str(fx_report_db), command, "--as-of", "2026-11-20"]
    if command == "forecast":
        args.extend(["--cash", "1000", "--no-history"])

    assert cli.main(args) == 0
    output = capsys.readouterr()
    with closing(Ledger(fx_report_db)) as ledger:
        expected = (
            run(ledger, 1000, date(2026, 11, 20), use_history=False, offline=True)
            if command == "forecast" else overdue_report(ledger, date(2026, 11, 20), offline=True)
        )
    title = "Overdue invoices" if command == "forecast" else "Invoice aging"
    following = "Overdue totals by customer (USD)" if command == "forecast" else "Totals by customer (USD)"
    aging_text = output.out.split(f"\n{title}\n", 1)[1].split(f"\n{following}\n", 1)[0].strip()
    assert aging_text == expected["overdue_invoices"].to_string(
        index=False, float_format=lambda value: f"{value:,.2f}",
    ).strip()
    totals_text = output.out.split(f"\n{following}\n", 1)[1].split("\nBefore-window", 1)[0].strip()
    assert totals_text == expected["overdue_by_customer"].to_string(
        index=False, float_format=lambda value: f"{value:,.2f}",
    ).strip()
    assert expected["overdue_by_customer"]["owed"].tolist() == [120]
    if command == "forecast":
        assert "FX-PAST: EUR 100.00 (USD 110.00)" in output.out
        assert "FX-FUTURE: GBP 80.00 (USD 100.00)" in output.out
        assert "FX-FUTURE: USD -50.00" in output.out
        assert "Ending cash: USD 1,000.00" in output.out
    assert not output.err
    request.assert_not_called()


@pytest.mark.usefixtures("restore_logging")
def test_fx_overdue_rate_failure_does_not_print_partial_usd_totals(
    fx_report_db, tmp_path, monkeypatch, capsys,
):
    monkeypatch.chdir(tmp_path)
    with closing(Ledger(fx_report_db)) as ledger:
        original = ledger.invoices_df()
        with ledger.conn:
            ledger.conn.execute("DELETE FROM exchange_rates WHERE source_currency = 'EUR'")
    request = Mock(side_effect=requests.ConnectionError("forced rate failure"))
    monkeypatch.setattr("requests.sessions.Session.request", request)

    result = cli.main([
        "--db", str(fx_report_db), "overdue", "--as-of", "2026-11-20",
    ])

    output = capsys.readouterr()
    assert result == 1
    assert not output.out
    assert "no eligible cached rate" in output.err
    with closing(Ledger(fx_report_db)) as reopened:
        assert reopened.invoices_df().equals(original)
    request.assert_called_once()


@pytest.mark.parametrize("command", ["forecast", "overdue"])
@pytest.mark.usefixtures("restore_logging")
def test_fx_rate_provenance_survives_online_to_offline_reports(
    fx_report_db, fx_rate_request, tmp_path, monkeypatch, capsys, command,
):
    monkeypatch.chdir(tmp_path)
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("DELETE FROM exchange_rates")
    args = ["--db", str(fx_report_db), command, "--as-of", "2026-11-20"]
    if command == "forecast":
        args.extend(["--cash", "1000", "--no-history"])

    assert cli.main(args) == 0
    online = capsys.readouterr()
    assert "Reporting currency: USD | Rate mode: online (cache-first)" in online.out
    assert "Rate snapshot as-of: 2026-11-20" in online.out
    rate_line = (
        "EUR/USD: 1 EUR = USD 1.100000000000000001 | Effective: 2026-11-19 | "
        "Provider: Frankfurter v2 / ECB | Source: network | Retrieved (UTC): "
    )
    assert rate_line in online.out
    assert "USD/USD: 1 USD = USD 1" in online.out
    identity = next(line for line in online.out.splitlines() if line.startswith("USD/USD:"))
    assert "no HTTP" in identity
    assert "Retrieved" not in identity
    assert not online.err
    expected_requests = 2 if command == "forecast" else 1
    assert fx_rate_request.call_count == expected_requests

    assert cli.main(args + ["--offline", "--refresh-rates"]) == 0
    offline = capsys.readouterr()
    assert "Rate mode: offline (HTTP disabled)" in offline.out
    assert rate_line.replace("Source: network", "Source: cache") in offline.out
    assert not offline.err
    assert fx_rate_request.call_count == expected_requests


@pytest.mark.parametrize("command", ["forecast", "overdue"])
@pytest.mark.usefixtures("restore_logging")
def test_explicit_offline_missing_rate_stops_cli_without_http(
    fx_report_db, tmp_path, monkeypatch, capsys, command,
):
    monkeypatch.chdir(tmp_path)
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute("DELETE FROM exchange_rates WHERE source_currency = 'EUR'")
    request = Mock(side_effect=AssertionError("offline must never attempt HTTP"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    args = [
        "--db", str(fx_report_db), command, "--as-of", "2026-11-20",
        "--offline", "--refresh-rates",
    ]
    if command == "forecast":
        args.extend(["--cash", "1000"])

    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "Offline mode: no eligible EUR/USD rate in cache" in output.err
    request.assert_not_called()


@pytest.mark.parametrize("command", ["forecast", "overdue"])
@pytest.mark.usefixtures("restore_logging")
def test_cli_refresh_discloses_older_cache_fallback(
    fx_report_db, tmp_path, monkeypatch, capsys, command,
):
    monkeypatch.chdir(tmp_path)
    with closing(Ledger(fx_report_db)) as ledger:
        with ledger.conn:
            ledger.conn.execute(
                "UPDATE exchange_rates SET effective_date = '2026-11-19' "
                "WHERE source_currency = 'EUR'",
            )
    request = Mock(side_effect=requests.ConnectionError("forced rate failure"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    args = [
        "--db", str(fx_report_db), command, "--as-of", "2026-11-20", "--refresh-rates",
    ]
    if command == "forecast":
        args.extend(["--cash", "1000", "--no-history"])

    assert cli.main(args) == 0
    output = capsys.readouterr()
    assert "Rate mode: online (refresh requested)" in output.out
    assert "EUR/USD: 1 EUR = USD 1.10 | Effective: 2026-11-19" in output.out
    assert "Warning: Exchange-rate fetch failed; using cached EUR/USD rate effective 2026-11-19" in output.out
    assert "age 1 calendar days" in output.out
    assert "Source: cache" in output.out
    assert "Exchange-rate fetch failed" in output.err
    assert "120.00" in output.out
    assert request.call_count == (2 if command == "forecast" else 1)


@pytest.mark.parametrize("online_seed", [False, True])
@pytest.mark.usefixtures("restore_logging")
def test_exact_fx_cli_dashboard_parity_with_same_persisted_snapshot(
    fx_calculation_db, fx_calculation_request, tmp_path, monkeypatch, capsys, online_seed,
):
    monkeypatch.chdir(tmp_path)
    with closing(Ledger(fx_calculation_db)) as ledger:
        original = ledger.invoices_df()
        if online_seed:
            with ledger.conn:
                ledger.conn.execute("DELETE FROM exchange_rates")
        seeded = run(
            ledger, 1000, date(2026, 11, 20), use_history=False, offline=not online_seed,
        )
    assert seeded["summary"]["end"] == 1060
    assert seeded["rate_snapshot"]["EUR"].origin == ("network" if online_seed else "cache")
    assert seeded["rate_snapshot"]["EUR"].rate.rate_to_usd == Decimal("1.10")
    assert fx_calculation_request.call_count == (1 if online_seed else 0)
    fx_calculation_request.side_effect = AssertionError("both interfaces must reuse saved rates")
    app = AppTest.from_file(str(ROOT / "dashboard.py"), default_timeout=10).run()
    app.switch_page("ui/pages/data_settings.py").run()
    app.text_input(key="db_path").set_value(str(fx_calculation_db))
    app.toggle(key="offline").set_value(True)
    app.run()
    app.switch_page("ui/pages/cash_forecast.py").run()
    app.date_input(key="as_of").set_value(date(2026, 11, 20))
    app.number_input(key="cash").set_value(1000.0)
    app.toggle(key="use_history").set_value(False)
    app.run()
    capsys.readouterr()

    for delay, expected_end in ((0, 1060), (30, 950)):
        assert cli.main([
            "--db", str(fx_calculation_db), "forecast", "--as-of", "2026-11-20",
            "--cash", "1000", "--days", "30", "--delay", str(delay),
            "--no-history", "--offline",
        ]) == 0
        terminal = capsys.readouterr()
        assert not terminal.err
        app.switch_page("ui/pages/cash_forecast.py").run()
        app.slider(key="delay").set_value(delay).run()
        app.switch_page("ui/pages/dashboard_home.py").run()
        assert not app.exception
        assert not app.error
        metrics = {metric.label: metric.value for metric in app.metric}
        assert metrics["Cash as of Nov 20, 2026"] == "$1,000"
        assert metrics["Net 30-day flow"] == format_money(expected_end - 1000)
        selected, remainder = terminal.out.split("\nBaseline (delay 0", 1)
        assert f"Ending cash: USD {expected_end:,.2f}" in selected
        assert "Ending cash: USD 1,060.00" in remainder.split("\nDaily forecast", 1)[0]
        app.switch_page("ui/pages/cash_forecast.py").run()
        assert not app.exception
        assert app.dataframe[0].value.iloc[0]["Ending cash (USD)"] == 1060
        app.switch_page("ui/pages/invoices.py").run()
        app.selectbox(key="receivables_status_widget").set_value("Overdue").run()
        assert not app.exception
        assert app.dataframe[0].value["amount_usd"].tolist() == [110]
        assert app.dataframe[1].value["owed"].tolist() == [110]
        for page_path, index, title, following in (
            ("ui/pages/cash_forecast.py", 1, "Daily forecast (USD)", "Overdue invoices"),
            ("ui/pages/invoices.py", 0, "Overdue invoices", "Overdue totals by customer (USD)"),
            ("ui/pages/invoices.py", 1, "Overdue totals by customer (USD)", "Before-window receipts (excluded)"),
        ):
            app.switch_page(page_path).run()
            assert not app.exception
            table = terminal.out.split(f"\n{title}\n", 1)[1].split(f"\n{following}\n", 1)[0].strip()
            displayed = app.dataframe[index].value
            if "status" in displayed:
                displayed = displayed.drop(columns="due_status").assign(
                    status=displayed["status"].map(lambda values: values[0]),
                )
            assert table == displayed.to_string(
                index=False, float_format=lambda value: f"{value:,.2f}",
            ).strip()
        app.switch_page("ui/pages/cash_forecast.py").run()
        assert not app.exception
        descriptions = [item.value for item in app.text if item.value.startswith("EUR/USD:")]
        assert len(descriptions) == 1
        assert descriptions[0] in terminal.out
        assert "Source: cache" in descriptions[0]
        if delay == 30:
            assert "FX-EUR: EUR 100.00 (USD 110.00)" in terminal.out
            assert app.dataframe[2].value[[
                "ID", "Original currency", "Original amount", "Amount (USD)",
            ]].to_dict("records") == [{
                "ID": "FX-EUR", "Original currency": "EUR",
                "Original amount": 100, "Amount (USD)": 110,
            }]
        else:
            assert terminal.out.split("\nBeyond-window items (excluded)\n", 1)[1].startswith("None")
        with closing(Ledger(fx_calculation_db)) as reopened:
            pd.testing.assert_frame_equal(reopened.invoices_df(), original)
        assert fx_calculation_request.call_count == (1 if online_seed else 0)
