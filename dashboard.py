"""Streamlit controls and initialization for the shared cash forecast."""

import csv
import logging
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import date
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from cashflow.controller import ForecastResult, run
from cashflow.ledger import Ledger, load_csv
from cashflow.logging_config import configure_logging
from cashflow.models import CashItem


logger = logging.getLogger(__name__)


def _display_date(value: date | None) -> str:
    return value.isoformat() if value is not None else "None within forecast"


def _show_items(title: str, items: Iterable[CashItem]) -> None:
    st.subheader(title)
    rows = [
        {
            "ID": item.get_id(),
            "Type": type(item).__name__,
            "Amount (USD)": item.get_amount(),
            "Due date": item.get_due_date().isoformat(),
        }
        for item in items
    ]
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True)
    else:
        st.caption("None.")


def _show_result(result: ForecastResult) -> None:
    st.subheader(f"Selected scenario (delay {result['delay']} days)")
    st.caption(
        f"As of {result['as_of'].isoformat()} | horizon {result['days']} days "
        f"(inclusive) | delay {result['delay']} days | "
        f"history {'on' if result['use_history'] else 'off'}"
    )
    summary = result["summary"]
    metrics = st.columns(2)
    metrics[0].metric("Ending cash", f"USD {summary['end']:,.2f}")
    metrics[1].metric("Minimum cash", f"USD {summary['min']:,.2f}")
    dates = st.columns(2)
    dates[0].metric("Minimum date", _display_date(summary["min_date"]))
    dates[1].metric("First negative date", _display_date(summary["first_negative_date"]))
    if summary["first_negative_date"] is not None:
        st.warning(
            f"Cash first turns negative on {summary['first_negative_date'].isoformat()}. "
            "A zero balance is not negative."
        )

    baseline_label = "Baseline (delay 0)"
    scenario_label = f"Selected scenario (delay {result['delay']})"
    balances = pd.concat(
        [
            result["baseline"][["date", "balance"]].assign(series=baseline_label),
            result["forecast"][["date", "balance"]].assign(series=scenario_label),
        ],
        ignore_index=True,
    )
    # Browser parsing treats date-only ISO strings as UTC, shifting some labels back a day.
    balances["date"] = balances["date"].dt.strftime("%Y-%m-%dT00:00:00")
    lines = alt.Chart(
        alt.Data(values=balances.to_dict(orient="records"))
    ).mark_line(point=True).encode(
        x=alt.X("date:T", title="Date"),
        y=alt.Y("balance:Q", title="Cash balance (USD)", scale=alt.Scale(zero=True)),
        color=alt.Color("series:N", title="Forecast", legend=alt.Legend(orient="bottom")),
        strokeDash=alt.StrokeDash(
            "series:N", title="Forecast", legend=alt.Legend(orient="bottom"),
        ),
        tooltip=[
            alt.Tooltip("series:N", title="Forecast"),
            alt.Tooltip("date:T", title="Date", format="%Y-%m-%d"),
            alt.Tooltip("balance:Q", title="Cash (USD)", format=",.2f"),
        ],
    )
    zero = alt.Chart(alt.Data(values=[{"balance": 0}])).mark_rule(
        color="#dc2626", strokeDash=[6, 4], strokeWidth=2,
    ).encode(y="balance:Q")
    st.altair_chart(
        (lines + zero).properties(height=340), width="stretch", key="balance_chart",
    )
    st.caption(
        "The red dashed line marks zero cash. Both forecasts use the same starting "
        "cash, as-of date, horizon, and history setting; only receipt delay differs."
    )

    st.subheader("Daily forecast (USD)")
    st.dataframe(result["forecast"], hide_index=True)
    st.subheader("Baseline/scenario comparison")
    comparison = [
        {
            "Forecast": label,
            "Ending cash (USD)": values["end"],
            "Minimum cash (USD)": values["min"],
            "Minimum date": _display_date(values["min_date"]),
            "First negative date": _display_date(values["first_negative_date"]),
        }
        for label, values in (
            (baseline_label, result["baseline_summary"]),
            (scenario_label, result["summary"]),
        )
    ]
    st.dataframe(pd.DataFrame(comparison), hide_index=True)

    st.subheader("Overdue invoice aging")
    st.caption(
        "Unpaid invoices due before as-of; due today is not overdue. Aging and "
        "customer totals use stored status, not historical status reconstruction."
    )
    st.dataframe(result["overdue_invoices"], hide_index=True)
    st.subheader("Overdue totals by customer (USD)")
    st.dataframe(result["overdue_by_customer"], hide_index=True)

    st.header("Selected-scenario disclosures")
    st.caption(
        "Membership reflects the selected history setting and receipt delay. "
        "Amounts below are positive face values; expenses are outflows. Due dates "
        "are contractual, not scenario receipt dates."
    )
    _show_items("Before-window receipts (excluded)", result["before_window"])
    _show_items("Beyond-window items (excluded)", result["beyond_window"])
    _show_items(
        "Overdue expenses (already included on day 0)", result["overdue_expenses"],
    )
    st.caption("Disclosed overdue expenses must not be subtracted a second time.")


def main() -> None:
    st.set_page_config(page_title="Cash Flow Clarity", layout="wide")
    st.title("Cash Flow Clarity")
    try:
        configure_logging()
    except OSError as exc:
        st.error(f"Unable to configure logging: {exc}")
        return

    st.caption("USD only. Initial controls match the fictional November 20, 2026 demo.")
    with st.sidebar:
        st.header("Forecast inputs")
        db_path = st.text_input("Database path", value="cashflow.db", key="db_path")
        cash = st.number_input("Starting cash (USD)", value=5000.0, step=100.0, key="cash")
        as_of = st.date_input("As-of date", value=date(2026, 11, 20), key="as_of")
        days = st.number_input(
            "Forecast horizon (days)", min_value=0, value=30, step=1, key="days",
            help="Includes day 0 through the selected day.",
        )
        delay = st.slider("Receipt delay (days)", 0, 30, value=0, key="delay")
        use_history = st.toggle("Use payment history", value=True, key="use_history")

    if not db_path.strip():
        st.error("Enter a database path.")
        return
    if cash is None or days is None or not isinstance(as_of, date):
        st.error("Enter starting cash, an as-of date, and a forecast horizon.")
        return

    database = Path(db_path.strip()).expanduser()
    st.caption(f"SQLite database: {database.resolve()}")
    try:
        with closing(Ledger(database)) as ledger:
            if ledger.is_empty():
                empty_state = st.empty()
                with empty_state.container():
                    st.info(
                        "This database is empty. Import the fictional USD demo below, "
                        "or use the CLI to import your CSVs into the database shown above."
                    )
                    st.caption(
                        "Demo import is optional and only runs when you click the button. "
                        "It does not change your forecast inputs."
                    )
                    import_demo = st.button("Import fictional demo data", key="import_demo")
                if not import_demo:
                    return
                data = Path(__file__).resolve().parent / "data"
                invoices, invoice_warnings = load_csv(data / "invoices.csv", "invoice")
                expenses, expense_warnings = load_csv(data / "expenses.csv", "expense")
                for warning in invoice_warnings + expense_warnings:
                    st.warning(warning)
                if not invoices and not expenses:
                    raise ValueError("Demo import contained no valid items")
                ledger.save_items(invoices + expenses)
                empty_state.empty()
                logger.info("Imported fictional demo data")
                st.success(f"Imported {len(invoices)} invoices and {len(expenses)} expenses.")
            result = run(
                ledger, float(cash), as_of, days=int(days), delay=delay,
                use_history=use_history,
            )
    except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
            pd.errors.DatabaseError) as exc:
        logger.error("Dashboard operation failed: %s", exc)
        st.error(f"Unable to load the forecast: {exc}")
        return

    _show_result(result)


if __name__ == "__main__":
    main()