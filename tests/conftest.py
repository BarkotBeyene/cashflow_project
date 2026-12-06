import logging
from collections.abc import Iterator
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
import requests

from cashflow.ledger import ExchangeRate, Ledger
from cashflow.models import Expense, Invoice


@pytest.fixture(autouse=True)
def no_live_http(monkeypatch):
    request = Mock(side_effect=AssertionError("HTTP must be mocked in tests"))
    monkeypatch.setattr("requests.sessions.Session.request", request)
    return request


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    yield
    for handler in list(root.handlers):
        if handler not in original_handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(original_level)


@pytest.fixture
def ledger() -> Iterator[Ledger]:
    instance = Ledger(":memory:")
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def sample_invoice() -> Invoice:
    return Invoice(
        "INV-001",
        "Harbor Co",
        6000,
        date(2026, 12, 8),
        currency="USD",
        issue_date=date(2026, 11, 8),
        expected_date=date(2026, 12, 13),
    )


@pytest.fixture
def sample_expense() -> Expense:
    return Expense(
        "EXP-001",
        "rent",
        3500,
        date(2026, 11, 25),
        description="Office rent",
    )


@pytest.fixture
def fx_report_db(tmp_path):
    path = tmp_path / "fx-report.db"
    as_of = date(2026, 11, 20)
    with closing(Ledger(path)) as ledger:
        ledger.save_exchange_rates([
            ExchangeRate(
                currency, "USD", as_of, Decimal(rate), "Frankfurter v2 / ECB",
                datetime(2026, 11, 20, tzinfo=timezone.utc),
            )
            for currency, rate in (("EUR", "1.10"), ("GBP", "1.25"))
        ])
        ledger.save_items([
            Invoice("FX-PAST", "Fictional Customer", 100, date(2026, 11, 19), currency="EUR"),
            Invoice("USD-PAST", "Fictional Customer", 10, date(2026, 11, 19)),
            Invoice("FX-FUTURE", "Fictional Customer", 80, date(2026, 12, 21), currency="GBP"),
            Expense("FX-FUTURE", "rent", 50, date(2026, 12, 21)),
        ])
    return path


@pytest.fixture
def fx_rate_request(monkeypatch):
    def response(*_args, **kwargs):
        currency = kwargs["params"]["base"].upper()
        rates = {"EUR": "1.100000000000000001", "GBP": "1.25"}
        result = requests.Response()
        result.status_code = 200
        result._content = (
            f'[{{"date":"2026-11-19","base":"{currency}","quote":"USD",'
            f'"rate":{rates[currency]}}}]'
        ).encode("utf-8")
        result._content_consumed = True
        return result

    request = Mock(side_effect=response)
    monkeypatch.setattr("requests.sessions.Session.request", request)
    return request


@pytest.fixture
def fx_calculation_db(tmp_path):
    path = tmp_path / "fx-calculation.db"
    as_of = date(2026, 11, 20)
    with closing(Ledger(path)) as ledger:
        ledger.save_exchange_rates([
            ExchangeRate(
                "EUR", "USD", as_of, Decimal("1.10"), "Frankfurter v2 / ECB",
                datetime(2026, 11, 20, tzinfo=timezone.utc),
            ),
        ])
        ledger.save_items([
            Invoice(
                "FX-EUR", "Fictional Customer", 100, date(2026, 11, 19),
                currency="EUR", expected_date=date(2026, 11, 21),
            ),
            Expense("USD-EXPENSE", "rent", 50, as_of),
        ])
    return path


@pytest.fixture
def fx_calculation_request(monkeypatch):
    response = requests.Response()
    response.status_code = 200
    response._content = (
        b'[{"date":"2026-11-20","base":"EUR","quote":"USD","rate":1.10}]'
    )
    response._content_consumed = True
    request = Mock(return_value=response)
    monkeypatch.setattr("requests.sessions.Session.request", request)
    return request
