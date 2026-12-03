import logging
from collections.abc import Iterator
from datetime import date

import pytest

from cashflow.ledger import Ledger
from cashflow.models import Expense, Invoice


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
