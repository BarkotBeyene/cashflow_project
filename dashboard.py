"""Streamlit controls and initialization for the shared cash forecast."""

import csv
import logging
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from cashflow.assistant import DRAFT_NOTICE, ReminderDraft, draft_reminder
from cashflow.controller import (
    ForecastResult, InvoiceConversion, item_disclosures, rate_descriptions, run,
)
from cashflow.ledger import Ledger, load_csv
from cashflow.logging_config import configure_logging
from cashflow.models import CashItem, Invoice


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SavedReminder:
    invoice_id: str
    source: tuple[object, ...]
    draft: ReminderDraft


def _reminder_source(database: Path, as_of: date, invoice: Invoice) -> tuple[object, ...]:
    return (
        database.resolve(), as_of, invoice.get_id(), invoice.customer,
        invoice.get_amount(), invoice.currency, invoice.get_due_date(),
        invoice.get_status(), invoice.issue_date, invoice.paid_date, invoice.expected_date,
    )


def _clear_reminder() -> None:
    st.session_state.pop("reminder_draft", None)


def _invalidate_reminder(ledger: Ledger, database: Path, as_of: date) -> None:
    saved: _SavedReminder | None = st.session_state.get("reminder_draft")
    if saved is not None:
        invoice = ledger.get_invoice(saved.invoice_id)
        if invoice is None or saved.source != _reminder_source(database, as_of, invoice):
            _clear_reminder()


def _show_reminder_drafts(ledger: Ledger, database: Path, as_of: date) -> None:
    st.subheader("Reminder drafts")
    st.caption(DRAFT_NOTICE)
    st.caption(
        "Uses the original amount and contractual due date, not USD equivalents "
        "or scenario receipt dates. No message is sent."
    )
    eligible = {
        item.get_id(): item for item in ledger.open_items(as_of)
        if isinstance(item, Invoice) and item.get_due_date() < as_of
    }
    if not eligible:
        _clear_reminder()
        st.info("No eligible invoices for reminder drafting.")
        return
    invoice_id = st.selectbox(
        "Overdue invoice", list(eligible), index=None, key="reminder_invoice",
        placeholder="Select an unpaid overdue invoice",
    )
    if invoice_id is None:
        _clear_reminder()
        st.info("Select an invoice to review its details before generating a draft.")
        return
    invoice = eligible[invoice_id]
    source = _reminder_source(database, as_of, invoice)
    saved: _SavedReminder | None = st.session_state.get("reminder_draft")
    if saved is not None and saved.source != source:
        _clear_reminder()
        saved = None
    amount = format(Decimal(str(invoice.get_amount())), "f")
    st.text(
        f"Invoice ID: {invoice.get_id()}\nCustomer: {invoice.customer}\n"
        f"Original amount: {invoice.currency.strip().upper()} {amount}\n"
        f"Contractual due date: {invoice.get_due_date().isoformat()}\n"
        f"As-of date: {as_of.isoformat()}\n"
        f"Days overdue: {(as_of - invoice.get_due_date()).days}"
    )
    if st.button("Generate reminder draft", key="generate_reminder"):
        _clear_reminder()
        try:
            saved = _SavedReminder(invoice_id, source, draft_reminder(invoice, as_of))
        except ValueError as exc:
            logger.error("Reminder drafting failed: %s", exc)
            st.error(f"Unable to generate the reminder draft: {exc}")
            return
        st.session_state["reminder_draft"] = saved
    if saved is not None:
        st.text("Subject")
        st.code(saved.draft.subject, language=None, wrap_lines=True)
        st.text("Body")
        st.code(saved.draft.body, language=None, wrap_lines=True)
        st.download_button(
            "Download draft (.txt)",
            data=f"{DRAFT_NOTICE}\nSubject: {saved.draft.subject}\n\n{saved.draft.body}\n",
            file_name="reminder-draft.txt", mime="text/plain", on_click="ignore",
        )


def _display_date(value: date | None) -> str:
    return value.isoformat() if value is not None else "None within forecast"


def _show_items(
    title: str, items: Iterable[CashItem], conversions: dict[str, InvoiceConversion],
) -> None:
    st.subheader(title)
    disclosures = item_disclosures(items, conversions)
    show_original = any(row.original_currency.strip().upper() != "USD" for row in disclosures)
    rows: list[dict[str, str | float]] = []
    for disclosure in disclosures:
        row: dict[str, str | float] = {
            "ID": disclosure.item_id,
            "Type": disclosure.item_type,
            "Amount (USD)": disclosure.amount_usd,
            "Due date": disclosure.due_date.isoformat(),
        }
        if show_original:
            row["Original amount"] = disclosure.original_amount
            row["Original currency"] = disclosure.original_currency
        rows.append(row)
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True)
    else:
        st.caption("None.")


def _show_rates(result: ForecastResult) -> None:
    st.subheader("Applied exchange rates")
    mode = (
        "offline (HTTP disabled)" if result["offline"] else
        "online (refresh requested)" if result["refresh_rates"] else "online (cache-first)"
    )
    st.caption(
        f"Reporting currency: {result['reporting_currency']} | Rate mode: {mode} | "
        f"Rate snapshot as-of: {result['as_of'].isoformat()}"
    )
    st.caption(
        "Rates are USD per source unit. USD uses exactly 1 without HTTP. "
        "Baseline, selected scenario, overdue totals, and disclosures share this snapshot."
    )
    descriptions = rate_descriptions(result["rate_snapshot"])
    for description in descriptions:
        st.text(description)
    if not descriptions:
        st.caption("No invoice conversion rates required; cash and expenses are USD.")


def _show_overview(result: ForecastResult) -> None:
    summary = result["summary"]
    metrics = st.columns(2)
    metrics[0].metric("Ending cash", f"USD {summary['end']:,.2f}")
    metrics[1].metric("Minimum cash", f"USD {summary['min']:,.2f}")
    dates = st.columns(2)
    dates[0].metric("Minimum date", _display_date(summary["min_date"]))
    dates[1].metric("First negative date", _display_date(summary["first_negative_date"]))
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



def _show_scenario_lab(result: ForecastResult) -> None:
    st.subheader("Forecast assumptions")
    st.write(
        f"Starting cash: USD {result['cash']:,.2f}. Adjust the shared sidebar "
        "inputs to explore a different cash position, as-of date, horizon, "
        "receipt delay, or payment-history setting."
    )
    st.caption(
        "The horizon includes day 0. Receipt delay affects invoices only, not "
        "expenses. Both forecasts share starting cash, dates, history, and "
        "exchange rates; the baseline always uses zero additional delay."
    )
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
            ("Baseline (delay 0)", result["baseline_summary"]),
            (f"Selected scenario (delay {result['delay']})", result["summary"]),
        )
    ]
    st.dataframe(pd.DataFrame(comparison), hide_index=True)


def _show_receivables(result: ForecastResult) -> None:
    st.subheader("Overdue invoice aging")
    st.caption(
        "Unpaid invoices due before as-of; due today is not overdue. Aging and "
        "customer totals use stored status, not historical status reconstruction. "
        "FX aging shows original_amount/original_currency alongside amount_usd; "
        "customer totals always aggregate USD equivalents."
    )
    st.dataframe(result["overdue_invoices"], hide_index=True)
    st.subheader("Overdue totals by customer (USD)")
    st.dataframe(result["overdue_by_customer"], hide_index=True)
    if result["overdue_invoices"].empty:
        st.info(f"No overdue invoices as of {result['as_of'].isoformat()}.")


def _show_report_details(result: ForecastResult) -> None:
    st.subheader("Daily forecast (USD)")
    st.dataframe(result["forecast"], hide_index=True)
    _show_rates(result)
    st.subheader("Selected-scenario disclosures")
    st.caption(
        "Membership reflects the selected history setting and receipt delay. "
        "USD amounts are converted equivalents; original invoice face values retain "
        "their currency labels. Expenses remain USD outflows shown as positive face "
        "values. Due dates are contractual, not scenario receipt dates."
    )
    _show_items(
        "Before-window receipts (excluded)", result["before_window"], result["invoice_conversions"],
    )
    _show_items(
        "Beyond-window items (excluded)", result["beyond_window"], result["invoice_conversions"],
    )
    _show_items(
        "Overdue expenses (already included on day 0)", result["overdue_expenses"],
        result["invoice_conversions"],
    )
    st.caption("Disclosed overdue expenses must not be subtracted a second time.")


def _show_result(result: ForecastResult, destination: str) -> None:
    mode = (
        "offline (HTTP disabled)" if result["offline"] else
        "online (refresh requested)" if result["refresh_rates"] else "online (cache-first)"
    )
    st.caption(
        f"Reporting currency: {result['reporting_currency']} | Rate mode: {mode} | "
        f"As of {result['as_of'].isoformat()} | horizon {result['days']} days "
        f"(inclusive) | delay {result['delay']} days | "
        f"history {'on' if result['use_history'] else 'off'}"
    )
    for warning in result["warnings"]:
        st.warning(warning)
    negative_date = result["summary"]["first_negative_date"]
    if negative_date is not None:
        st.warning(
            f"Cash first turns negative on {negative_date.isoformat()}. "
            "A zero balance is not negative."
        )
    views = {
        "Overview": _show_overview,
        "Scenario Lab": _show_scenario_lab,
        "Receivables": _show_receivables,
        "Report Details": _show_report_details,
    }
    views[destination](result)


def main() -> None:
    st.set_page_config(page_title="Cash Flow Clarity", layout="wide")
    st.title("Cash Flow Clarity")
    try:
        configure_logging()
    except OSError as exc:
        _clear_reminder()
        st.error(f"Unable to configure logging: {exc}")
        return

    st.caption("Reports in USD. Initial controls match the fictional November 20, 2026 demo.")
    with st.sidebar:
        destination = st.radio(
            "Navigate", ("Overview", "Scenario Lab", "Receivables", "Report Details"),
            key="destination",
        )
        st.header("Forecast inputs")
        cash = st.number_input("Starting cash (USD)", value=5000.0, step=100.0, key="cash")
        as_of = st.date_input("As-of date", value=date(2026, 11, 20), key="as_of")
        days = st.number_input(
            "Forecast horizon (days)", min_value=0, value=30, step=1, key="days",
            help="Includes day 0 through the selected day.",
        )
        delay = st.slider("Receipt delay (days)", 0, 30, value=0, key="delay")
        use_history = st.toggle("Use payment history", value=True, key="use_history")
        with st.expander("Settings"):
            db_path = st.text_input("Database path", value="cashflow.db", key="db_path")
            database = Path(db_path.strip()).expanduser()
            st.caption(f"SQLite database: {database.resolve()}")
            offline = st.toggle(
                "Offline mode", value=False, key="offline",
                help="Never attempt HTTP. Foreign invoices require cached rates no more than seven days old.",
            )
            refresh_rates = st.button(
                "Refresh exchange rates", key="refresh_rates", disabled=offline,
                help="Fetch once for this run. Later input changes reuse eligible saved rates.",
            )

    st.header(destination)
    if not db_path.strip():
        _clear_reminder()
        st.error("Enter a database path.")
        return
    if cash is None or days is None or not isinstance(as_of, date):
        _clear_reminder()
        st.error("Enter starting cash, an as-of date, and a forecast horizon.")
        return

    try:
        with closing(Ledger(database)) as ledger:
            if ledger.is_empty():
                empty_state = st.empty()
                with empty_state.container():
                    st.info(
                        "This database is empty. Import the fictional USD demo below, "
                        "or use the CLI to import your CSVs into the database shown in Settings."
                    )
                    st.caption(
                        "Demo import is optional and only runs when you click the button. "
                        "It does not change your forecast inputs."
                    )
                    import_demo = st.button("Import fictional demo data", key="import_demo")
                if not import_demo:
                    _clear_reminder()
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
            _invalidate_reminder(ledger, database, as_of)
            result = run(
                ledger, float(cash), as_of, days=int(days), delay=delay,
                use_history=use_history,
                offline=offline, refresh_rates=refresh_rates,
            )
            _show_result(result, destination)
            if destination == "Receivables":
                _show_reminder_drafts(ledger, database, as_of)
    except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
            pd.errors.DatabaseError) as exc:
        logger.error("Dashboard operation failed: %s", exc)
        _clear_reminder()
        st.error(f"Unable to load the forecast: {exc}")
        return

if __name__ == "__main__":
    main()