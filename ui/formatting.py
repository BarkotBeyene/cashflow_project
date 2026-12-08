"""Display-only money, date, and typed table formatting."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal

import pandas as pd
import streamlit as st


TABLE_DATE_FORMAT = "MMM D, YYYY"
TABLE_LABELS = {
    "date": "Date", "inflow": "Cash in (USD)", "outflow": "Cash out (USD)",
    "balance": "Cash balance (USD)", "invoice_id": "Invoice", "customer": "Customer",
    "amount": "Amount (USD)", "currency": "Currency", "issue_date": "Invoice date",
    "due_date": "Due date", "paid_date": "Date paid", "expected_payment_date": "Promised date",
    "days_overdue": "Days overdue", "bucket": "Days overdue group",
    "original_amount": "Original amount", "original_currency": "Original currency",
    "amount_usd": "Amount (USD)", "open_invoices": "Unpaid invoices", "owed": "Total owed (USD)",
    "Ending cash (USD)": "Cash at end (USD)", "Minimum cash (USD)": "Lowest point (USD)",
    "Ending-cash difference (USD)": "Change in ending cash (USD)",
    "Minimum-cash difference (USD)": "Change in lowest cash (USD)",
    "Minimum date": "Date of lowest point", "First negative date": "May run short on",
    "expense_id": "Bill", "category": "Category", "description": "Description",
    "forecast_window": "Forecast timing", "due_status": "Due status",
}


def format_money(value: float, *, signed: bool = False) -> str:
    amount = Decimal(str(value))
    sign = "-" if amount < 0 else "+" if signed else ""
    magnitude = abs(amount)
    if 0 < magnitude < 1:
        return f"{sign}<$1"
    return f"{sign}${magnitude:,.0f}"


def exact_money(value: float, *, signed: bool = False) -> str:
    amount = Decimal(str(value))
    sign = "-" if amount < 0 else "+" if signed else ""
    return f"{sign}${abs(amount):,f}"


def format_date(value: date | None) -> str:
    return f"{value:%b} {value.day}, {value.year}" if value is not None else "None within forecast"


def has_subcent_precision(value: float) -> bool:
    exponent = Decimal(str(value)).as_tuple().exponent
    return isinstance(exponent, int) and exponent < -2


def show_table(
    frame: pd.DataFrame, *, usd_columns: Sequence[str] = (),
    amount_columns: Sequence[str] = (), date_columns: Sequence[str] = (),
) -> None:
    display = frame.copy()
    columns = {
        column: st.column_config.Column(label)
        for column, label in TABLE_LABELS.items() if column in display
    }
    columns.update({
        column: st.column_config.NumberColumn(
            TABLE_LABELS.get(column, column),
            format="dollar",
            help="USD, shown to two decimal places. Any finer precision is noted below the table.",
        )
        for column in usd_columns
    })
    columns.update({
        column: st.column_config.NumberColumn(
            TABLE_LABELS.get(column, column),
            format="accounting",
            help="Original currency, shown to two decimal places; see the currency column.",
        )
        for column in amount_columns
    })
    for column in date_columns:
        if not pd.api.types.is_datetime64_any_dtype(display[column]):
            display[column] = pd.to_datetime(display[column])
        columns[column] = st.column_config.DateColumn(
            TABLE_LABELS.get(column, column),
            format=TABLE_DATE_FORMAT,
            help=(
                "A blank date means no shortfall is expected within the displayed forecast window."
                if column == "First negative date" else None
            ),
        )
    if "status" in display:
        display["status"] = display["status"].map(lambda value: [value])
        columns["status"] = st.column_config.MultiselectColumn(
            "Payment status", options=["unpaid", "paid"], color=["#475569", "#15803d"],
            format_func=str.capitalize, disabled=True,
        )
    if "due_status" in display:
        display["due_status"] = display["due_status"].map(lambda value: [value])
        columns["due_status"] = st.column_config.MultiselectColumn(
            "Due status", options=["Overdue", "Due today", "Upcoming"],
            color=["#b91c1c", "#92400e", "#475569"], disabled=True,
        )
    st.dataframe(display, column_config=columns, hide_index=True)

    identity_column = next(
        (column for column in ("invoice_id", "expense_id", "ID", "date", "Forecast", "customer")
         if column in frame),
        None,
    )
    for row_number, row in enumerate(
        frame[[*usd_columns, *amount_columns]].itertuples(index=False, name=None), start=1,
    ):
        for column, value in zip([*usd_columns, *amount_columns], row):
            if pd.notna(value) and has_subcent_precision(value):
                exact = exact_money(value) if column in usd_columns else f"{Decimal(str(value)):,f}"
                identity = f"row {row_number}"
                if identity_column is not None:
                    value_id = frame.iloc[row_number - 1][identity_column]
                    label = format_date(value_id) if isinstance(value_id, date) else str(value_id)
                    identity = f"{identity_column} {label}"
                    if identity_column == "ID" and "Type" in frame:
                        identity = f"{frame.iloc[row_number - 1]['Type']} {identity}"
                st.text(f"Exact amount, {identity}, {column}: {exact}")
