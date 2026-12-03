import logging
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from cashflow.logging_config import configure_logging


pytestmark = pytest.mark.usefixtures("restore_logging")


def test_fresh_setup_and_reruns_write_each_message_once(tmp_path, capsys):
    log_dir = tmp_path / "nested" / "logs"

    configure_logging(log_dir)
    configure_logging(log_dir)
    logging.getLogger("cashflow.ledger").warning("visible warning")
    logging.getLogger("cashflow.cli").info("file-only progress")

    captured = capsys.readouterr()
    assert captured.err.count("visible warning") == 1
    assert "file-only progress" not in captured.err
    content = (log_dir / "cashflow.log").read_text(encoding="utf-8")
    assert content.count("visible warning") == 1
    assert content.count("file-only progress") == 1


def test_changing_log_directory_closes_previous_file(tmp_path):
    configure_logging(tmp_path / "first")
    previous = next(
        handler for handler in logging.getLogger().handlers
        if handler.name == "cashflow.file"
    )

    configure_logging(tmp_path / "second")
    logging.getLogger("cashflow.cli").info("new destination")

    assert isinstance(previous, logging.FileHandler)
    assert previous.stream is None
    assert "new destination" not in (tmp_path / "first/cashflow.log").read_text()
    assert "new destination" in (tmp_path / "second/cashflow.log").read_text()


def test_dashboard_logging_bootstrap_is_rerun_safe(tmp_path, monkeypatch, capsys):
    dashboard = Path(__file__).resolve().parents[1] / "dashboard.py"
    monkeypatch.chdir(tmp_path)

    app = AppTest.from_file(str(dashboard), default_timeout=10).run()
    app.run()
    assert not app.exception
    logging.getLogger("cashflow.dashboard").error("dashboard failure")

    assert capsys.readouterr().err.count("dashboard failure") == 1
    assert (tmp_path / "logs/cashflow.log").read_text().count("dashboard failure") == 1
