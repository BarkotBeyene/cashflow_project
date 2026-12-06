"""Shared application results for the CLI and dashboard.

The caller owns the ledger connection. Cash items remain unchanged; rate
resolution may populate the cache. Payment-history estimates and USD conversion
affect invoice copies only. Baseline and scenario share prepared items and one
rate snapshot. Overdue expenses are already included in scenario outflows.
"""

import math
from collections.abc import Iterable, Mapping, Sequence
from copy import copy
from dataclasses import dataclass
from datetime import date, timezone
from decimal import Decimal, DecimalException, ROUND_HALF_UP, localcontext
from typing import Literal, TypedDict

import pandas as pd
import requests

from cashflow import forecast
from cashflow.fetchers import RateResolution, resolve_exchange_rate
from cashflow.forecast import ForecastSummary
from cashflow.ledger import Ledger
from cashflow.models import CashItem, Expense, Invoice


@dataclass(frozen=True)
class InvoiceConversion:
    """Original face value and the single USD amount used throughout a report."""

    original_currency: str
    original_amount: float
    amount_usd: float


class OverdueResult(TypedDict):
    as_of: date
    overdue_invoices: pd.DataFrame
    overdue_by_customer: pd.DataFrame
    reporting_currency: Literal["USD"]
    offline: bool
    refresh_rates: bool
    rate_snapshot: dict[str, RateResolution]
    invoice_conversions: dict[str, InvoiceConversion]
    warnings: list[str]


class ForecastResult(OverdueResult):
    cash: float
    days: int
    delay: int
    use_history: bool
    forecast: pd.DataFrame
    summary: ForecastSummary
    baseline: pd.DataFrame
    baseline_summary: ForecastSummary
    before_window: list[CashItem]
    beyond_window: list[CashItem]
    overdue_expenses: list[Expense]


@dataclass(frozen=True)
class ItemDisclosure:
    item_id: str
    item_type: str
    due_date: date
    original_currency: str
    original_amount: float
    amount_usd: float
    signed_amount_usd: float


def _amount_usd(invoice: Invoice, resolution: RateResolution) -> float:
    if resolution.rate.source_currency == "USD":
        return invoice.get_amount()
    original = Decimal(str(invoice.get_amount()))
    rate = resolution.rate.rate_to_usd
    try:
        with localcontext() as context:
            context.prec = max(
                context.prec, len(original.as_tuple().digits) + len(rate.as_tuple().digits),
            )
            product = original * rate
            if not math.isfinite(float(product)):
                raise ValueError(f"{invoice.get_id()}: USD conversion must be finite")
            context.prec = max(context.prec, product.adjusted() + 3)
            rounded = product.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except DecimalException as exc:
        raise ValueError(f"{invoice.get_id()}: unable to calculate USD conversion") from exc
    amount = float(rounded)
    if amount <= 0:
        raise ValueError(f"{invoice.get_id()}: conversion rounds to USD 0.00; cannot report invoice")
    return amount


def _resolve_rates(
    ledger: Ledger, items: Sequence[CashItem], as_of: date,
    offline: bool, refresh_rates: bool,
) -> dict[str, RateResolution]:
    if not isinstance(offline, bool) or not isinstance(refresh_rates, bool):
        raise ValueError("offline and refresh_rates must be booleans")
    currencies = sorted({
        item.currency.strip().upper() for item in items
        if isinstance(item, Invoice) and not item.is_paid()
    })
    snapshot: dict[str, RateResolution] = {}
    for currency in currencies:
        try:
            snapshot[currency] = resolve_exchange_rate(
                ledger, currency, as_of, offline=offline, refresh=refresh_rates,
            )
        except requests.RequestException as exc:
            raise ValueError(
                f"Unable to resolve {currency}/USD for {as_of.isoformat()}: {exc}"
            ) from exc
    return snapshot


def _invoice_conversions(
    items: Sequence[CashItem], snapshot: dict[str, RateResolution],
) -> dict[str, InvoiceConversion]:
    return {
        item.get_id(): InvoiceConversion(
            item.currency, item.get_amount(),
            _amount_usd(item, snapshot[item.currency.strip().upper()]),
        )
        for item in items if isinstance(item, Invoice) and not item.is_paid()
    }


def _overdue_result(
    ledger: Ledger, invoices: pd.DataFrame, as_of: date,
    snapshot: dict[str, RateResolution], conversions: dict[str, InvoiceConversion],
    offline: bool, refresh_rates: bool,
) -> OverdueResult:
    aging = forecast.overdue(invoices, as_of)
    if any(currency != "USD" for currency in snapshot):
        usd_amounts = aging["invoice_id"].map({
            invoice_id: conversion.amount_usd for invoice_id, conversion in conversions.items()
        })
        if usd_amounts.isna().any():
            raise ValueError("overdue invoice rows do not match the ledger's open items")
        aging = aging.rename(columns={"amount": "original_amount", "currency": "original_currency"})
        aging["amount_usd"] = usd_amounts
        customer_totals = aging.groupby("customer", as_index=False).agg(
            open_invoices=("invoice_id", "count"), owed=("amount_usd", "sum"),
        ).sort_values(
            ["owed", "customer"], ascending=[False, True], kind="stable",
        ).reset_index(drop=True)
    else:
        customer_totals = ledger.overdue_by_customer(as_of)
    return {
        "as_of": as_of,
        "overdue_invoices": aging,
        "overdue_by_customer": customer_totals,
        "reporting_currency": "USD",
        "offline": offline,
        "refresh_rates": refresh_rates,
        "rate_snapshot": snapshot,
        "invoice_conversions": conversions,
        "warnings": [
            resolution.warning for resolution in snapshot.values()
            if resolution.warning is not None
        ],
    }


def overdue_report(
    ledger: Ledger, as_of: date, *, offline: bool = False, refresh_rates: bool = False,
) -> OverdueResult:
    """Return currency-safe aging/totals, resolving only overdue invoice currencies."""
    invoices = ledger.invoices_df()
    items = [
        item for item in ledger.open_items(as_of)
        if isinstance(item, Invoice) and not item.is_paid() and item.get_due_date() < as_of
    ]
    snapshot = _resolve_rates(ledger, items, as_of, offline, refresh_rates)
    conversions = _invoice_conversions(items, snapshot)
    return _overdue_result(
        ledger, invoices, as_of, snapshot, conversions, offline, refresh_rates,
    )


def rate_descriptions(snapshot: Mapping[str, RateResolution]) -> list[str]:
    """Describe applied rates exactly; USD identity has no HTTP retrieval time."""
    descriptions: list[str] = []
    for currency, resolution in sorted(snapshot.items()):
        rate = resolution.rate
        description = (
            f"{currency}/USD: 1 {currency} = USD {rate.rate_to_usd} | "
            f"Effective: {rate.effective_date.isoformat()} | "
            f"Provider: {rate.provider} | Source: {resolution.origin}"
        )
        if resolution.origin == "identity":
            description += " (no HTTP; effective date is identity as-of, not publication)"
        else:
            description += (
                f" | Retrieved (UTC): {rate.retrieved_at.astimezone(timezone.utc).isoformat()}"
            )
        descriptions.append(description)
    return descriptions


def item_disclosures(
    items: Iterable[CashItem], conversions: dict[str, InvoiceConversion],
) -> list[ItemDisclosure]:
    """Describe normalized items using original invoice values, never expense IDs.

    USD labels require an already normalized invoice matching its conversion
    metadata. This helper formats no money and performs no currency conversion.
    """
    rows: list[ItemDisclosure] = []
    for item in items:
        if isinstance(item, Invoice):
            if item.currency.strip().upper() != "USD":
                raise ValueError("invoice disclosures require normalized USD items")
            conversion = conversions.get(item.get_id())
            if conversion is None or conversion.amount_usd != item.get_amount():
                raise ValueError(f"{item.get_id()}: disclosure does not match its USD conversion")
            original_currency = conversion.original_currency
            original_amount = conversion.original_amount
        elif isinstance(item, Expense):
            original_currency = "USD"
            original_amount = item.get_amount()
        else:
            raise TypeError("item disclosures require Invoice or Expense objects")
        rows.append(ItemDisclosure(
            item.get_id(), type(item).__name__, item.get_due_date(),
            original_currency, original_amount, item.get_amount(), item.signed_amount(),
        ))
    return rows


def run(
    ledger: Ledger,
    cash: float,
    as_of: date,
    days: int = 30,
    delay: int = 0,
    use_history: bool = True,
    *,
    offline: bool = False,
    refresh_rates: bool = False,
) -> ForecastResult:
    """Return display-ready calculations without printing or changing cash items.

    With history disabled, invoices retain their stored expected date or due
    date. Errors propagate to the interface; this function never closes the
    caller's ledger. Dates in summaries are Python dates. Each required currency
    is resolved once; originals and warnings are returned for display/auditing.
    USD amounts pass through unchanged; foreign amounts round once to cents.
    """
    forecast._validate_cash(cash)
    forecast._validate_nonnegative_integer(days, "days")
    forecast._validate_nonnegative_integer(delay, "delay")
    invoices = ledger.invoices_df()
    items = ledger.open_items(as_of)
    rate_snapshot = _resolve_rates(ledger, items, as_of, offline, refresh_rates)

    dates = None
    if use_history:
        habits = forecast.customer_habits(invoices, as_of)
        dates = forecast.expected_dates(invoices, habits, as_of)
    prepared: list[CashItem] = []
    conversions = _invoice_conversions(items, rate_snapshot)
    for item in items:
        if isinstance(item, Invoice) and not item.is_paid():
            currency = item.currency.strip().upper()
            amount = conversions[item.get_id()].amount_usd
            item = copy(item)
            if dates is not None:
                item.expected_date = pd.Timestamp(dates.loc[item.get_id()]).date()
            if currency != "USD" and not item.set_amount(amount):
                raise ValueError(f"{item.get_id()}: unable to set converted USD amount")
            item.currency = "USD"
        prepared.append(item)

    aging = _overdue_result(
        ledger, invoices, as_of, rate_snapshot, conversions, offline, refresh_rates,
    )

    selected = forecast.daily_forecast(cash, prepared, as_of, days, delay)
    baseline = forecast.daily_forecast(cash, prepared, as_of, days, delay=0)
    return {
        **aging,
        "cash": cash,
        "days": days,
        "delay": delay,
        "use_history": use_history,
        "forecast": selected,
        "summary": forecast.summary(selected),
        "baseline": baseline,
        "baseline_summary": forecast.summary(baseline),
        "before_window": forecast.before_window(prepared, as_of, delay),
        "beyond_window": forecast.beyond_window(prepared, as_of, days, delay),
        "overdue_expenses": forecast.overdue_expenses(prepared, as_of),
    }