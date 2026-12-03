"""Shared application results for the CLI and dashboard.

The caller owns the ledger connection. Runs are read-only: payment-history
estimates affect invoice copies, never stored dates. Baseline uses the same
inputs and history setting with zero additional receipt delay. Disclosures
describe the selected scenario; overdue expenses are already in its outflows.
"""

from copy import copy
from datetime import date
from typing import TypedDict

import pandas as pd

from cashflow import forecast
from cashflow.forecast import ForecastSummary
from cashflow.ledger import Ledger
from cashflow.models import CashItem, Expense, Invoice


class ForecastResult(TypedDict):
    cash: float
    as_of: date
    days: int
    delay: int
    use_history: bool
    forecast: pd.DataFrame
    summary: ForecastSummary
    baseline: pd.DataFrame
    baseline_summary: ForecastSummary
    overdue_invoices: pd.DataFrame
    overdue_by_customer: pd.DataFrame
    before_window: list[CashItem]
    beyond_window: list[CashItem]
    overdue_expenses: list[Expense]


def run(
    ledger: Ledger,
    cash: float,
    as_of: date,
    days: int = 30,
    delay: int = 0,
    use_history: bool = True,
) -> ForecastResult:
    """Return display-ready calculations without printing or writing data.

    With history disabled, invoices retain their stored expected date or due
    date. Errors propagate to the interface; this function never closes the
    caller's ledger. Dates in summaries are Python dates.
    """
    invoices = ledger.invoices_df()
    items = ledger.open_items(as_of)
    if use_history:
        habits = forecast.customer_habits(invoices, as_of)
        dates = forecast.expected_dates(invoices, habits, as_of)
        prepared: list[CashItem] = []
        for item in items:
            if isinstance(item, Invoice):
                item = copy(item)
                item.expected_date = pd.Timestamp(dates.loc[item.get_id()]).date()
            prepared.append(item)
        items = prepared

    selected = forecast.daily_forecast(cash, items, as_of, days, delay)
    baseline = forecast.daily_forecast(cash, items, as_of, days, delay=0)
    return {
        "cash": cash,
        "as_of": as_of,
        "days": days,
        "delay": delay,
        "use_history": use_history,
        "forecast": selected,
        "summary": forecast.summary(selected),
        "baseline": baseline,
        "baseline_summary": forecast.summary(baseline),
        "overdue_invoices": forecast.overdue(invoices, as_of),
        "overdue_by_customer": ledger.overdue_by_customer(as_of),
        "before_window": forecast.before_window(items, as_of, delay),
        "beyond_window": forecast.beyond_window(items, as_of, days, delay),
        "overdue_expenses": forecast.overdue_expenses(items, as_of),
    }