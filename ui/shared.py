"""Shared Streamlit controls, report rendering, exports, and reminder panels."""

import csv
import json
import logging
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pandas as pd
import streamlit as st

from cashflow import assistant, controller, ledger as ledger_store
from cashflow.assistant import DRAFT_NOTICE
from cashflow.controller import (
    ForecastResult, InvoiceConversion, item_disclosures, rate_descriptions,
)
from cashflow.ledger import Ledger
from cashflow.models import CashItem, Expense, Invoice
from ui.charts import show_cash_chart
from ui.formatting import exact_money, format_date, format_money, has_subcent_precision, show_table
from ui.state import (
    DELAY_PRESETS, SavedReminder, apply_delay_preset, clear_reminder,
    invalidate_reminder, invalidate_reminder_context, reminder_source,
    reset_forecast_assumptions, select_reminder, sync_delay_preset,
)


logger = logging.getLogger(__name__)


def show_data_settings_link() -> None:
    st.page_link("ui/pages/data_settings.py", label="Open Data & settings")


def _forecast_labels(result: ForecastResult) -> tuple[str, str]:
    if result["use_history"]:
        return (
            "If customers pay as expected",
            f"If customers pay {result['delay']} days later than expected",
        )
    return (
        "If customers pay on due or promised dates",
        f"If customers pay {result['delay']} days after due or promised dates",
    )


def _forecast_window(result: ForecastResult) -> str:
    end = result["forecast"]["date"].iloc[-1].date()
    return f"{format_date(result['as_of'])} to {format_date(end)}"


def show_branding() -> None:
    st.html(Path(__file__).with_name("styles.css"))
    st.html(
        '<div class="cfc-brand">'
        '<span class="cfc-badge" aria-hidden="true">CFC</span>'
        '<h1>Cash Flow Clarity</h1>'
        '</div>'
    )


def _show_reminder_drafts(ledger: Ledger, database: Path, as_of: date) -> None:
    st.subheader("Draft a payment reminder")
    st.caption(DRAFT_NOTICE)
    st.caption(
        "Uses the invoice's original amount and due date. No message is sent."
    )
    eligible = {
        item.get_id(): item for item in ledger.open_items(as_of)
        if isinstance(item, Invoice) and item.get_due_date() < as_of
    }
    if not eligible:
        clear_reminder()
        st.session_state["reminder_selection"] = None
        st.info("No eligible invoices for reminder drafting.")
        return
    selected = st.session_state["reminder_selection"]
    options = list(eligible)
    invoice_id = st.selectbox(
        "Overdue invoice", options,
        index=options.index(selected) if selected in eligible else None,
        key="reminder_invoice",
        placeholder="Select an unpaid overdue invoice",
    )
    st.session_state["reminder_selection"] = invoice_id
    if invoice_id is None:
        clear_reminder()
        st.info("Select an invoice to review its details before generating a draft.")
        return
    invoice = eligible[invoice_id]
    source = reminder_source(database, as_of, invoice)
    saved: SavedReminder | None = st.session_state.get("reminder_draft")
    if saved is not None and saved.source != source:
        clear_reminder()
        saved = None
    amount = format(Decimal(str(invoice.get_amount())), "f")
    st.text(
        f"Invoice ID: {invoice.get_id()}\nCustomer: {invoice.customer}\n"
        f"Original amount: {invoice.currency.strip().upper()} {amount}\n"
        f"Due date: {format_date(invoice.get_due_date())}\n"
        f"Forecast start date: {format_date(as_of)}\n"
        f"Days overdue: {(as_of - invoice.get_due_date()).days}"
    )
    if st.button("Draft reminder", key="generate_reminder", type="primary"):
        clear_reminder()
        try:
            saved = SavedReminder(invoice_id, source, assistant.draft_reminder(invoice, as_of))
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


def _show_items(
    title: str, items: Iterable[CashItem], conversions: dict[str, InvoiceConversion],
) -> None:
    st.subheader(title)
    disclosures = item_disclosures(items, conversions)
    show_original = any(row.original_currency.strip().upper() != "USD" for row in disclosures)
    rows: list[dict[str, str | float | date]] = []
    for disclosure in disclosures:
        row: dict[str, str | float | date] = {
            "ID": disclosure.item_id,
            "Type": disclosure.item_type,
            "Amount (USD)": disclosure.amount_usd,
            "Due date": disclosure.due_date,
        }
        if show_original:
            row["Original amount"] = disclosure.original_amount
            row["Original currency"] = disclosure.original_currency
        rows.append(row)
    if rows:
        show_table(
            pd.DataFrame(rows), usd_columns=["Amount (USD)"],
            amount_columns=["Original amount"] if show_original else [],
            date_columns=["Due date"],
        )
    else:
        st.caption("None.")


def _show_rates(result: ForecastResult) -> None:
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
        "Both payment-timing assumptions, overdue totals, and exclusions share this snapshot."
    )
    descriptions = rate_descriptions(result["rate_snapshot"])
    for description in descriptions:
        st.text(description)
    if not descriptions:
        st.caption("No invoice conversion rates required; cash and expenses are USD.")


def show_overview(result: ForecastResult, _ledger: Ledger) -> None:
    summary = result["summary"]
    aging = result["overdue_invoices"]
    amount_column = "amount_usd" if "amount_usd" in aging else "amount"
    overdue_total = aging[amount_column].sum()
    net_flow = result["forecast"]["inflow"].sum() - result["forecast"]["outflow"].sum()
    cash_label = (
        "Cash today" if result["as_of"] == date.today()
        else f"Cash as of {format_date(result['as_of'])}"
    )
    st.page_link("ui/pages/cash_forecast.py", label="Adjust forecast")
    st.caption("Dashboard always includes the forecast start and the next 30 days.")
    with st.container(key="cash_position"):
        metrics = st.columns(4)
        metrics[0].metric(
            cash_label, format_money(result["cash"]), border=True,
            help=(
                "Entered opening cash, before receipts and bills on the forecast start date. "
                f"Exact amount: {exact_money(result['cash'])}."
            ),
        )
        metrics[1].metric(
            "Lowest point",
            f"{format_money(summary['min'])} on {format_date(summary['min_date'])}", border=True,
            help=(
                "Lowest cash balance in this 30-day outlook, including its start date. "
                f"Exact amount: {exact_money(summary['min'])}. "
            ),
        )
        metrics[2].metric(
            "Overdue invoices (USD)", format_money(overdue_total), border=True,
            help=f"All overdue invoices, regardless of search filters. Exact amount: {exact_money(overdue_total)}.",
        )
        metrics[3].metric(
            "Net 30-day flow", format_money(net_flow), border=True,
            help=(
                "All forecast cash in minus cash out, including day 0; excludes opening cash. "
                f"Exact amount: {exact_money(net_flow)}."
            ),
        )
    show_cash_chart(result, _forecast_labels(result))
    _show_attention(result)
    _show_coming_up(result)


def _show_attention(result: ForecastResult) -> None:
    st.subheader("Needs attention")
    aging = result["overdue_invoices"].sort_values(
        ["days_overdue", "invoice_id"], ascending=[False, True], kind="stable",
    )
    if aging.empty:
        st.info("No overdue invoices need attention.")
    else:
        st.caption("Oldest due dates first. Review an invoice before explicitly creating a draft; nothing is sent.")
    for row in aging.to_dict(orient="records"):
        with st.container(border=True):
            details, action = st.columns([3, 1])
            with details:
                st.text(f"{row['customer']} - {row['invoice_id']}")
                st.caption(
                    f"{row['days_overdue']} days overdue; due {format_date(pd.Timestamp(row['due_date']).date())}"
                )
                amount = row["amount_usd"] if "amount_usd" in row else row["amount"]
                st.text(f"Amount: {format_money(amount)} USD")
                if "original_currency" in row and row["original_currency"].strip().upper() != "USD":
                    st.text(
                        f"Original invoice: {row['original_currency']} "
                        f"{Decimal(str(row['original_amount'])):,f}"
                    )
                if 0 < abs(amount) < 1 or has_subcent_precision(amount):
                    st.caption(f"Exact USD amount: {exact_money(amount)}.")
            action.button(
                "Draft reminder", key=f"dashboard_reminder_{row['invoice_id']}",
                on_click=select_reminder, args=(row["invoice_id"],),
                help="Open the shared reminder panel below for review. No draft is generated or sent.",
            )
    st.page_link("ui/pages/invoices.py", label="See invoices")


def _show_coming_up(result: ForecastResult) -> None:
    st.subheader("Coming up in 14 days")
    st.caption("The next 14 dates after the selected forecast start; totals follow your payment assumptions.")
    daily = result["forecast"]
    first = daily.iloc[0]
    if first["inflow"] != 0 or first["outflow"] != 0:
        st.write(f"On the forecast start date, {format_date(result['as_of'])}:")
        show_table(
            daily.iloc[:1][["date", "inflow", "outflow"]],
            usd_columns=["inflow", "outflow"], date_columns=["date"],
        )
    show_table(
        daily.iloc[1:15][["date", "inflow", "outflow"]],
        usd_columns=["inflow", "outflow"], date_columns=["date"],
    )
    st.page_link("ui/pages/invoices.py", label="Invoice details")
    st.page_link("ui/pages/expenses.py", label="Bill details")

def show_scenario_lab(result: ForecastResult) -> None:
    st.subheader("Payment timing")
    st.write(
        f"Opening cash: {format_money(result['cash'])}. "
        "Use the controls above to change your cash, dates, or payment assumptions."
    )
    st.caption(f"Exact starting cash: {exact_money(result['cash'])}.")
    with st.expander("Details: payment timing"):
        st.caption(
            "Extra delay affects customer receipts, not bills. The comparison shares opening "
            "cash, dates, payment-history settings, and exchange rates. The reference forecast "
            "uses no extra delay, not necessarily payment on contractual due dates. "
            "Promised dates still apply when payment history is off. See Help for the full rules."
        )
    st.subheader("What changes if customers pay later?")
    baseline_label, scenario_label = _forecast_labels(result)
    forecasts = [(baseline_label, result["baseline_summary"])]
    if result["delay"]:
        forecasts.append((scenario_label, result["summary"]))
    comparison = [
        {
            "Forecast": label,
            "Ending cash (USD)": values["end"],
            "Minimum cash (USD)": values["min"],
            "Ending-cash difference (USD)": values["end"] - result["baseline_summary"]["end"],
            "Minimum-cash difference (USD)": values["min"] - result["baseline_summary"]["min"],
            "Minimum date": values["min_date"],
            "First negative date": values["first_negative_date"],
        }
        for label, values in forecasts
    ]
    show_table(
        pd.DataFrame(comparison),
        usd_columns=[
            "Ending cash (USD)", "Minimum cash (USD)",
            "Ending-cash difference (USD)", "Minimum-cash difference (USD)",
        ],
        date_columns=["Minimum date", "First negative date"],
    )
    show_cash_chart(result, _forecast_labels(result))


def _due_status(due: date, as_of: date) -> str:
    return "Overdue" if due < as_of else "Due today" if due == as_of else "Upcoming"


def show_receivables(result: ForecastResult, ledger: Ledger) -> None:
    st.subheader("Unpaid invoices")
    aging = result["overdue_invoices"]
    invoices = ledger.invoices_df()
    unpaid = invoices.loc[invoices["status"] == "unpaid"].copy()
    unpaid["days_overdue"] = (
        pd.Timestamp(result["as_of"]) - unpaid["due_date"]
    ).dt.days.clip(lower=0)
    unpaid["bucket"] = pd.Categorical(
        unpaid["invoice_id"].map(aging.set_index("invoice_id")["bucket"]),
        categories=aging["bucket"].cat.categories,
    )
    unpaid["due_status"] = "Upcoming"
    unpaid.loc[unpaid["due_date"] == pd.Timestamp(result["as_of"]), "due_status"] = "Due today"
    unpaid.loc[unpaid["due_date"] < pd.Timestamp(result["as_of"]), "due_status"] = "Overdue"
    amount_column = "amount_usd" if "amount_usd" in aging else "amount"
    if amount_column == "amount_usd":
        unpaid = unpaid.rename(columns={"amount": "original_amount", "currency": "original_currency"})
        unpaid["amount_usd"] = unpaid["invoice_id"].map({
            invoice_id: conversion.amount_usd
            for invoice_id, conversion in result["invoice_conversions"].items()
        })
        if unpaid["amount_usd"].isna().any():
            raise ValueError("unpaid invoice rows do not match the report's conversion snapshot")
    unpaid = unpaid.sort_values("due_date", kind="stable")
    search = st.text_input(
        "Search customer or invoice ID",
        value=st.session_state.get("receivables_search", ""),
        key="receivables_search_widget",
        help="Case-insensitive, literal partial match in either field.",
    )
    if search is None:
        st.error("Enter search text, or leave it blank to show all unpaid invoices.")
        return
    status = st.selectbox(
        "Due status", ["All unpaid", "Overdue", "Due today", "Upcoming"],
        index=["All unpaid", "Overdue", "Due today", "Upcoming"].index(
            st.session_state["receivables_status"],
        ),
        key="receivables_status_widget",
    )
    buckets = ["All aging buckets", *aging["bucket"].cat.categories]
    bucket = st.selectbox(
        "How late is payment?", buckets,
        format_func=lambda value: (
            "Any age" if value == "All aging buckets" else f"{value} days overdue"
        ),
        index=buckets.index(st.session_state.get("receivables_bucket", "All aging buckets")),
        key="receivables_bucket_widget",
    )
    st.session_state["receivables_search"] = search
    st.session_state["receivables_bucket"] = bucket
    st.session_state["receivables_status"] = status
    st.caption("Filters combine. Choosing an overdue days group excludes due-today and upcoming invoices.")
    query = search.strip()
    matches = (
        unpaid["customer"].str.contains(query, case=False, regex=False, na=False)
        | unpaid["invoice_id"].str.contains(query, case=False, regex=False, na=False)
    )
    if status != "All unpaid":
        matches &= unpaid["due_status"] == status
    if bucket != "All aging buckets":
        matches &= unpaid["bucket"] == bucket
    filtered = unpaid.loc[matches]
    filtered_overdue = aging.loc[aging["invoice_id"].isin(filtered["invoice_id"])]
    with st.container(key="receivables_totals"):
        metrics = st.columns(3)
        metrics[0].metric("Matching invoices", len(filtered), border=True)
        metrics[1].metric(
            "Filtered overdue (USD)", format_money(filtered_overdue[amount_column].sum()), border=True,
            help=f"Matching overdue invoices only. Exact amount: {exact_money(filtered_overdue[amount_column].sum())}.",
        )
        metrics[2].metric(
            "Overall overdue (USD)", format_money(aging[amount_column].sum()), border=True,
            help=f"Exact amount: {exact_money(aging[amount_column].sum())}.",
        )
    st.caption(
        "Customer totals below include every overdue invoice, not just this filtered list."
    )
    show_table(
        filtered, usd_columns=[amount_column],
        amount_columns=["original_amount"] if "original_amount" in filtered else [],
        date_columns=["issue_date", "due_date", "paid_date", "expected_payment_date"],
    )
    if unpaid.empty:
        st.info(f"No unpaid invoices as of {format_date(result['as_of'])}.")
    elif filtered.empty:
        st.info(
            "No unpaid invoices match these filters. Clear the search, set Due status to "
            "All unpaid, and choose Any age to broaden the selection."
        )
    st.caption(
        "The overdue CSV includes only matching overdue invoices, in the original aging order. "
        "Due-today and upcoming invoices shown above are not included."
    )
    st.download_button(
        "Download overdue invoices CSV",
        data=filtered_overdue.assign(reporting_currency="USD").to_csv(index=False),
        file_name=f"receivables-{result['as_of'].isoformat()}.csv",
        mime="text/csv", key="download_receivables", on_click="ignore",
        disabled=filtered_overdue.empty,
    )
    st.subheader("Overall overdue by customer (USD)")
    show_table(result["overdue_by_customer"], usd_columns=["owed"])
    with st.expander("Details: overdue invoices"):
        st.caption(
            "Overdue means unpaid and due before the forecast start; due today is not overdue. "
            "These totals use current stored payment status, not a reconstruction of past status. "
            "Foreign invoices show original amounts and currencies alongside their USD equivalents; "
            "customer totals always add USD equivalents."
        )
        st.caption(
            "Filters change this invoice list and its overdue CSV only, not customer totals, "
            "reminder eligibility, forecast calculations, or stored invoices."
        )
    with st.expander("Details: exchange rates used"):
        _show_rates(result)


def render_expenses() -> None:
    if not st.session_state["logging_ready"]:
        return
    as_of = st.session_state["as_of"]
    days = st.session_state["days"]
    db_path = st.session_state["db_path"]
    if not db_path.strip():
        st.error("Enter a database location.")
        show_data_settings_link()
        return
    if not isinstance(as_of, date) or days is None:
        st.error("Choose a forecast start date and detailed horizon on Cash forecast.")
        return
    try:
        end = as_of + timedelta(days=int(days))
        with closing(ledger_store.Ledger(Path(db_path.strip()).expanduser(), read_only=True)) as ledger:
            invalidate_reminder(ledger, Path(db_path.strip()).expanduser(), as_of)
            bills = sorted(
                (item for item in ledger.open_items(as_of) if isinstance(item, Expense)),
                key=lambda item: (item.get_due_date(), item.get_id()),
            )
        st.subheader("Unpaid bills")
        st.caption(
            f"Due status is relative to {format_date(as_of)}. "
            f"The detailed forecast ends on {format_date(end)}."
        )
        st.info(
            "Past-due bills already count once on forecast day 0. "
            "This read-only list does not deduct them again or mark anything paid."
        )
        if not bills:
            st.info("No unpaid bills.")
            show_data_settings_link()
            return
        show_table(
            pd.DataFrame([
                {
                    "expense_id": item.get_id(), "category": item.category,
                    "description": item.description, "amount": item.get_amount(),
                    "due_date": item.get_due_date(),
                    "due_status": _due_status(item.get_due_date(), as_of),
                    "forecast_window": (
                        "After detailed forecast" if item.get_due_date() > end
                        else "Day 0 (past due)" if item.get_due_date() < as_of
                        else "Within detailed forecast"
                    ),
                }
                for item in bills
            ]),
            usd_columns=["amount"], date_columns=["due_date"],
        )
        st.caption(
            "Bills after the detailed forecast are still unpaid and listed here, "
            "but are excluded from that forecast window. Dashboard has its own 30-day window."
        )
    except (OSError, ValueError, sqlite3.Error, pd.errors.DatabaseError) as exc:
        logger.error("Bills operation failed: %s", exc)
        st.error(f"Unable to load bills: {exc}")
        show_data_settings_link()


def show_report_details(result: ForecastResult) -> None:
    st.subheader("Daily cash forecast (USD)")
    show_table(
        result["forecast"], usd_columns=["inflow", "outflow", "balance"], date_columns=["date"],
    )
    originals = [
        {
            "invoice_id": invoice_id,
            "original_amount": conversion.original_amount,
            "original_currency": conversion.original_currency,
            "amount_usd": conversion.amount_usd,
        }
        for invoice_id, conversion in result["invoice_conversions"].items()
    ]
    export = result["forecast"].assign(
        reporting_currency="USD",
        invoice_currency_disclosures=json.dumps(originals),
        applied_exchange_rates="\n".join(rate_descriptions(result["rate_snapshot"])),
    )
    st.download_button(
        "Download daily forecast CSV", data=export.to_csv(index=False),
        file_name=f"daily-forecast-{result['as_of'].isoformat()}-delay-{result['delay']}.csv",
        mime="text/csv", key="download_forecast", on_click="ignore",
    )
    with st.expander("Details: exchange rates used"):
        _show_rates(result)
    with st.expander("Details: downloads and exclusions"):
        st.caption(
            "The CSV covers the full forecast window for your selected extra delay, independent "
            "of invoice filters and chart zoom. Financial columns are USD. Original amounts and "
            "currencies for all unpaid invoices (including exclusions), and exchange rates used, "
            "are report metadata repeated per row, not that day's receipts."
        )
        st.caption(
            "Exclusions reflect the selected history setting and extra delay. "
            "USD amounts are converted equivalents; original invoice face values retain "
            "their currency labels. Expenses remain USD outflows shown as positive face "
            "values. Due dates are contractual, not scenario receipt dates."
        )
        _show_items(
            "Expected earlier (already past)", result["before_window"], result["invoice_conversions"],
        )
        st.caption(
            "These receipts are still unpaid, not collected. Their expected payment dates, "
            "after extra delay, fall before the forecast start, so they are excluded from "
            "this forecast and are not added to opening cash."
        )
        _show_items(
            "Expected after this forecast", result["beyond_window"], result["invoice_conversions"],
        )
        _show_items(
            "Overdue bills (already counted on the first day)", result["overdue_expenses"],
            result["invoice_conversions"],
        )
        st.caption("These overdue bills are counted once on day 0. Do not subtract them again.")


def _show_report_notices(result: ForecastResult, *, overview: bool) -> None:
    window = _forecast_window(result)
    labels = _forecast_labels(result)
    st.caption(
        f"Forecast window: {window}. Amounts are in US dollars."
    )
    st.caption(labels[1] if result["delay"] else labels[0])
    if not result["delay"]:
        st.caption("No extra delay selected; one forecast is shown.")
    for warning in result["warnings"]:
        st.warning(warning)
    negative_date = result["summary"]["first_negative_date"]
    if negative_date is not None:
        st.warning(
            f"You may run short on {format_date(negative_date)}. "
            f"This forecast covers {window}."
        )
    elif overview:
        st.success(
            f"No shortfall expected for {window}. This is an estimate, not a guarantee."
        )
    else:
        st.caption(f"No shortfall expected for {window}. This is an estimate, not a guarantee.")


def show_forecast_controls() -> None:
    with st.container(border=True, key="forecast_controls"):
        st.subheader("Forecast assumptions")
        cash, start, horizon = st.columns(3)
        with cash:
            st.number_input(
                "Opening cash (USD)", step=100.0, format="%.17g",
                key="cash", persist_state="session",
            )
        with start:
            st.date_input("Forecast start date", key="as_of", persist_state="session")
        with horizon:
            st.number_input(
                "Detailed forecast days ahead", min_value=0, step=1, key="days",
                help="Dashboard always looks 30 days ahead. This sets the detailed forecast window.",
                persist_state="session",
            )
        timing, assumptions = st.columns([2, 1])
        with timing:
            st.segmented_control(
                "Extra days", DELAY_PRESETS,
                format_func=lambda days: f"{days} days" if days else "No extra delay",
                key="delay_preset", on_change=apply_delay_preset, wrap=True,
                help="Apply a preset or use the slider for a custom delay.",
                persist_state="session",
            )
            st.slider(
                "What if customers pay late?", 0, 30, key="delay",
                on_change=sync_delay_preset,
                help="Extra days after expected, due, or promised payment dates. Bills do not move.",
                persist_state="session",
            )
        with assumptions:
            st.toggle(
                "Predict payment dates from each customer's history", key="use_history",
                help="Promised dates take priority. Turn this off to use promised dates or due dates.",
                persist_state="session",
            )
            st.button(
                "Reset forecast assumptions", key="reset_assumptions",
                on_click=reset_forecast_assumptions,
                help=(
                    "Restore defaults: $5,000, today's date, 30 days ahead, "
                    "no extra delay, and history on. Database and connection settings stay unchanged."
                ),
            )


def show_sidebar() -> None:
    with st.sidebar:
        reference = st.session_state["as_of"]
        st.caption(
            f"Data as of {format_date(reference)}" if isinstance(reference, date)
            else "Choose a reporting date."
        )
        st.caption("Selected reporting date, not the last import time.")
        st.page_link("ui/pages/cash_forecast.py", label="Cash, dates and payment assumptions")
        db_path = st.session_state["db_path"]
        st.caption(f"Database file: {Path(db_path.strip()).name}" if db_path.strip() else "No database selected")
        st.caption("Exchange rates: saved only" if st.session_state["offline"] else "Exchange rates: online, cache first")
        show_data_settings_link()

    try:
        if db_path.strip():
            invalidate_reminder_context(Path(db_path.strip()).expanduser(), st.session_state["as_of"])
        else:
            clear_reminder()
    except (OSError, ValueError) as exc:
        clear_reminder()
        logger.error("Invalid database location: %s", exc)
        st.error(f"Unable to use this database location: {exc}")


def render_report(
    view: Callable[[ForecastResult, Ledger], None], *, overview: bool = False,
    reminders: bool = False, horizon: int | None = None,
) -> None:
    if not st.session_state["logging_ready"]:
        return
    db_path = st.session_state["db_path"]
    cash = st.session_state["cash"]
    as_of = st.session_state["as_of"]
    days = horizon if horizon is not None else st.session_state["days"]
    if not db_path.strip():
        clear_reminder()
        st.error("Enter a database location.")
        show_data_settings_link()
        return
    if cash is None or days is None or not isinstance(as_of, date):
        clear_reminder()
        st.error("Enter opening cash, a forecast start date, and days to look ahead.")
        return

    try:
        database = Path(db_path.strip()).expanduser()
        with closing(ledger_store.Ledger(database)) as ledger:
            if ledger.is_empty():
                st.info("This database is empty. Open Data & settings to upload CSVs or try fictional demo data.")
                show_data_settings_link()
                clear_reminder()
                return
            invalidate_reminder(ledger, database, as_of)
            result = controller.run(
                ledger, float(cash), as_of, days=int(days),
                delay=st.session_state["delay"],
                use_history=st.session_state["use_history"],
                offline=st.session_state["offline"], refresh_rates=False,
            )
            _show_report_notices(result, overview=overview)
            if overview:
                view(result, ledger)
            else:
                with st.container(border=True, key="report_card"):
                    view(result, ledger)
            if reminders or (overview and st.session_state["reminder_selection"] is not None):
                with st.container(border=True, key="reminder_card"):
                    _show_reminder_drafts(ledger, database, as_of)
    except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
            pd.errors.DatabaseError) as exc:
        logger.error("Dashboard operation failed: %s", exc)
        clear_reminder()
        st.error(f"Unable to load the forecast: {exc}")
        show_data_settings_link()
        return
