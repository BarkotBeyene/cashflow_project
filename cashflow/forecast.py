"""
Forecast rules.

Exclude paid items. With payment history off, use the stored expected date
for an invoice if present, otherwise its due date. With history on, a promised
date takes precedence over an estimate; move a date before as-of to as-of plus
seven days. Round average lateness to the nearest whole day, ties to even.

Apply scenario delay to receipts before classifying them by window. Include
receipts moved into the window, and exclude and disclose any still before it.
Include past-due unpaid expenses as day-0 outflows and disclose them as overdue
without counting them twice. The window includes day 0 through day 30 for a
30-day forecast; disclose later items. A zero balance is not negative.
"""

import logging
import math
from collections.abc import Iterable
from datetime import date
from typing import TypedDict

import numpy as np
import pandas as pd

from cashflow.models import CashItem, Expense, Invoice


logger = logging.getLogger(__name__)


def _validate_cash(cash: float) -> None:
    if isinstance(cash, bool) or not isinstance(cash, (int, float)):
        raise ValueError("cash must be a finite number")
    try:
        finite = math.isfinite(cash)
    except OverflowError as exc:
        raise ValueError("cash must be a finite number") from exc
    if not finite:
        raise ValueError("cash must be a finite number")


def _validate_nonnegative_integer(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _cash_days(
    items: Iterable[CashItem], as_of: date, delay: int = 0
) -> list[tuple[int, float, CashItem]]:
    """Return open cash events, retaining receipts before the forecast window."""
    _validate_nonnegative_integer(delay, "delay")
    events: list[tuple[int, float, CashItem]] = []
    for item in items:
        if item.is_paid():
            continue
        if isinstance(item, Invoice) and item.currency.upper() != "USD":
            raise ValueError("non-USD invoices require conversion before forecasting")
        amount = item.signed_amount()
        day = (item.cash_date() - as_of).days
        if amount > 0:
            day += delay
        else:
            day = max(day, 0)
        events.append((day, amount, item))
    return events


def daily_forecast(
    cash: float,
    items: Iterable[CashItem],
    as_of: date,
    days: int = 30,
    delay: int = 0,
) -> pd.DataFrame:
    """Forecast daily cash from day 0 through days, inclusive.

    Out-of-window events are not included in the balances. Callers must also
    use the disclosure functions with the same items and inputs. Materialize
    a one-shot iterable first if it will be used for multiple calls.
    Unpaid invoices must already be normalized to USD.
    """
    _validate_cash(cash)
    _validate_nonnegative_integer(days, "days")
    events = _cash_days(items, as_of, delay)
    placed = [(day, amount) for day, amount, _ in events if 0 <= day <= days]
    indices = np.array([day for day, _ in placed], dtype=int)
    amounts = np.array([amount for _, amount in placed], dtype=float)

    inflow = np.zeros(days + 1)
    outflow = np.zeros(days + 1)
    np.add.at(inflow, indices[amounts > 0], amounts[amounts > 0])
    np.add.at(outflow, indices[amounts < 0], -amounts[amounts < 0])
    balance = cash + np.cumsum(inflow - outflow)

    return pd.DataFrame(
        {
            "date": pd.date_range(as_of, periods=days + 1, freq="D"),
            "inflow": inflow,
            "outflow": outflow,
            "balance": balance,
        }
    )


class ForecastSummary(TypedDict):
    end: float
    min: float
    min_date: date
    first_negative_date: date | None


def summary(df: pd.DataFrame) -> ForecastSummary:
    """Summarize a forecast in chronological order, using Python dates."""
    if df.empty:
        raise ValueError("forecast must contain at least one row")
    dates = pd.to_datetime(df["date"], errors="raise")
    balances = df["balance"].to_numpy(dtype=float)
    if dates.isna().any() or not np.isfinite(balances).all():
        raise ValueError("forecast dates and balances must be valid and finite")

    order = np.argsort(dates.to_numpy(), kind="stable")
    balances = balances[order]
    dates = dates.iloc[order].reset_index(drop=True)
    minimum_index = int(np.argmin(balances))
    negative_indices = np.flatnonzero(balances < 0)
    return {
        "end": float(balances[-1]),
        "min": float(balances[minimum_index]),
        "min_date": dates.iloc[minimum_index].date(),
        "first_negative_date": (
            dates.iloc[int(negative_indices[0])].date()
            if negative_indices.size else None
        ),
    }


def beyond_window(
    items: Iterable[CashItem], as_of: date, days: int = 30, delay: int = 0
) -> list[CashItem]:
    """Return unpaid items scheduled after the inclusive forecast window."""
    _validate_nonnegative_integer(days, "days")
    return [
        item for day, _, item in _cash_days(items, as_of, delay)
        if day > days
    ]


def before_window(
    items: Iterable[CashItem], as_of: date, delay: int = 0
) -> list[CashItem]:
    """Return unpaid receipts still before day 0 after applying delay."""
    return [
        item for day, amount, item in _cash_days(items, as_of, delay)
        if day < 0 and amount > 0
    ]


def overdue_expenses(items: Iterable[CashItem], as_of: date) -> list[Expense]:
    """Return unpaid expenses due before as-of; already counted on day 0."""
    return [
        item for item in items
        if isinstance(item, Expense) and not item.is_paid()
        and item.get_due_date() < as_of
    ]


def overdue(invoices: pd.DataFrame, as_of: date) -> pd.DataFrame:
    """Return unpaid invoices due before as-of, with age and aging bucket.

    The input is not modified. The stored invoice status is used as-is; this
    does not reconstruct historical status as of an earlier date.
    """
    due_dates = pd.to_datetime(invoices["due_date"], errors="raise")
    if due_dates.isna().any():
        raise ValueError("invoices must have valid due dates")

    as_of_timestamp = pd.Timestamp(as_of)
    mask = (invoices["status"] == "unpaid") & (due_dates < as_of_timestamp)
    selected = invoices.loc[mask].copy()
    selected["days_overdue"] = (as_of_timestamp - due_dates.loc[mask]).dt.days
    selected["bucket"] = pd.cut(
        selected["days_overdue"],
        bins=[0, 30, 60, np.inf],
        labels=["1-30", "31-60", "61+"],
    )
    return selected.sort_values("days_overdue", ascending=False, kind="stable")


def customer_habits(invoices: pd.DataFrame, as_of: date) -> pd.DataFrame:
    """Return mean signed days late and paid count indexed by customer.

    Only paid invoices with usable due/payment dates and payment on or before
    as-of contribute. Missing dates are logged and excluded. Invoice status is
    the current stored status, not a reconstruction of past ledger state.
    """
    paid = invoices.loc[invoices["status"] == "paid"].copy()
    paid["paid_date"] = pd.to_datetime(paid["paid_date"], errors="raise")
    paid["due_date"] = pd.to_datetime(paid["due_date"], errors="raise")

    missing_payment = paid["paid_date"].isna()
    if missing_payment.any():
        logger.warning(
            "Excluding %d paid invoice(s) without a payment date from history",
            int(missing_payment.sum()),
        )
    eligible = paid.loc[
        ~missing_payment & (paid["paid_date"] <= pd.Timestamp(as_of))
    ].copy()
    missing_due = eligible["due_date"].isna()
    if missing_due.any():
        logger.warning(
            "Excluding %d paid invoice(s) without a due date from history",
            int(missing_due.sum()),
        )
    eligible = eligible.loc[~missing_due].copy()
    if eligible["customer"].isna().any() or (eligible["customer"].str.strip() == "").any():
        raise ValueError("usable paid invoices must have a customer")

    eligible["days_late"] = (eligible["paid_date"] - eligible["due_date"]).dt.days
    return eligible.groupby("customer").agg(
        avg_days_late=("days_late", "mean"), n_paid=("days_late", "count")
    )


def expected_dates(
    invoices: pd.DataFrame,
    habits: pd.DataFrame,
    as_of: date,
    default_lag: int = 7,
) -> pd.Series:
    """Return expected dates indexed by unpaid invoice ID.

    Promised dates take precedence; otherwise, use rounded customer history
    with at least two payments, or the default lag. Stale dates are moved to
    as-of plus the default lag. Averages round to the nearest day, ties to even.
    """
    _validate_nonnegative_integer(default_lag, "default_lag")
    open_invoices = invoices.loc[invoices["status"] == "unpaid"].copy()
    if open_invoices["invoice_id"].isna().any() or open_invoices["invoice_id"].duplicated().any():
        raise ValueError("unpaid invoices must have unique, non-missing IDs")
    if open_invoices["customer"].isna().any():
        raise ValueError("unpaid invoices must have a customer")
    open_invoices["due_date"] = pd.to_datetime(open_invoices["due_date"], errors="raise")
    open_invoices["expected_payment_date"] = pd.to_datetime(
        open_invoices["expected_payment_date"], errors="raise"
    )
    if open_invoices["due_date"].isna().any():
        raise ValueError("unpaid invoices must have valid due dates")

    joined = open_invoices.merge(
        habits, left_on="customer", right_index=True, how="left", validate="many_to_one"
    )
    use_history = joined["n_paid"] >= 2
    history = pd.to_numeric(joined.loc[use_history, "avg_days_late"], errors="raise")
    if history.isna().any() or not np.isfinite(history.to_numpy(dtype=float)).all():
        raise ValueError("payment history with at least two invoices needs a finite average")

    lag = joined["avg_days_late"].where(use_history, default_lag)
    estimated = joined["due_date"] + pd.to_timedelta(lag.round(), unit="D")
    expected = joined["expected_payment_date"].fillna(estimated)
    as_of_timestamp = pd.Timestamp(as_of)
    expected = expected.where(
        expected >= as_of_timestamp, as_of_timestamp + pd.Timedelta(days=default_lag)
    )
    return pd.Series(
        expected.to_numpy(), index=pd.Index(joined["invoice_id"], name="invoice_id"),
        name="expected_date",
    )