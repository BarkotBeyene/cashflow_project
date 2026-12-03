import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

import cli
from cashflow.ledger import Ledger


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
    app.text_input(key="db_path").set_value(str(db))
    app.number_input(key="cash").set_value(5000.0)
    app.date_input(key="as_of").set_value(date(2026, 11, 20))
    app.number_input(key="days").set_value(30)
    app.slider(key="delay").set_value(delay)
    app.toggle(key="use_history").set_value(use_history)
    app.run()

    assert not app.exception
    assert not app.button
    metrics = {metric.label: metric.value for metric in app.metric}
    selected, remainder = terminal.stdout.split("\nBaseline (delay 0", 1)
    assert f"Ending cash: {metrics['Ending cash']}" in selected
    assert (
        f"Minimum cash: {metrics['Minimum cash']} on {metrics['Minimum date']}"
    ) in selected
    assert f"First negative date: {metrics['First negative date']}" in selected
    baseline_text = remainder.split("\nDaily forecast (USD)\n", 1)[0]
    baseline = app.dataframe[1].value.iloc[0]
    assert f"Ending cash: USD {baseline['Ending cash (USD)']:,.2f}" in baseline_text
    assert (
        f"Minimum cash: USD {baseline['Minimum cash (USD)']:,.2f} "
        f"on {baseline['Minimum date']}"
    ) in baseline_text
    assert f"First negative date: {baseline['First negative date']}" in baseline_text

    for index, title, following in (
        (0, "Daily forecast (USD)", "Overdue invoices"),
        (2, "Overdue invoices", "Overdue totals by customer (USD)"),
        (3, "Overdue totals by customer (USD)", "Before-window receipts (excluded)"),
    ):
        table = terminal.stdout.split(f"\n{title}\n", 1)[1].split(
            f"\n{following}\n", 1
        )[0].strip()
        displayed = app.dataframe[index].value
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


@pytest.mark.parametrize("command", ["import", "overdue", "forecast"])
@pytest.mark.parametrize("fails", [False, True])
def test_owned_connections_close_on_success_and_operation_failure(
    tmp_path, monkeypatch, capsys, command, fails
):
    opened = []
    monkeypatch.setattr(cli, "configure_logging", lambda: None)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("forced database failure")

    def open_ledger(path):
        ledger = Ledger(path)
        opened.append(ledger)
        if fails:
            monkeypatch.setattr(
                ledger, "save_items" if command == "import" else "invoices_df", fail,
            )
        return ledger

    monkeypatch.setattr(cli, "Ledger", open_ledger)
    args = ["--db", str(tmp_path / "owned.db"), command]
    if command == "import":
        args.extend(["--invoices", str(DATA / "example/invoices.csv")])
    else:
        args.extend(["--as-of", "2026-11-20"])
        if command == "forecast":
            args.extend(["--cash", "1000"])

    assert cli.main(args) == (1 if fails else 0)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].conn.execute("SELECT 1")
    if fails:
        output = capsys.readouterr().out
        assert "Ending cash" not in output
        assert "accepted" not in output
