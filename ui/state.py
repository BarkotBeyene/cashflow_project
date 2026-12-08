"""Durable UI defaults, callbacks, and reminder source checks."""

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import streamlit as st

from cashflow.assistant import ReminderDraft
from cashflow.ledger import Ledger
from cashflow.models import Invoice


DELAY_PRESETS = (0, 7, 14, 30)


def initialize_state() -> None:
    defaults = {
        "cash": 5000.0,
        "as_of": date.today(),
        "days": 30,
        "delay": 0,
        "use_history": True,
        "db_path": "cashflow.db",
        "offline": False,
        "chart_revision": 0,
        "receivables_search": "",
        "receivables_bucket": "All aging buckets",
        "receivables_status": "All unpaid",
        "reminder_selection": None,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value
    if "delay_preset" not in st.session_state:
        sync_delay_preset()


def sync_delay_preset() -> None:
    delay = st.session_state.get("delay", 0)
    st.session_state["delay_preset"] = delay if delay in DELAY_PRESETS else None


def apply_delay_preset() -> None:
    preset: int | None = st.session_state["delay_preset"]
    if preset is not None:
        st.session_state["delay"] = preset
    sync_delay_preset()


def reset_date_zoom() -> None:
    st.session_state["chart_revision"] += 1


def reset_forecast_assumptions() -> None:
    st.session_state.update(
        cash=5000.0, as_of=date.today(), days=30, delay=0,
        use_history=True, delay_preset=0,
    )
    reset_date_zoom()


@dataclass(frozen=True)
class SavedReminder:
    invoice_id: str
    source: tuple[object, ...]
    draft: ReminderDraft


def reminder_source(database: Path, as_of: date, invoice: Invoice) -> tuple[object, ...]:
    return (
        database.resolve(), as_of, invoice.get_id(), invoice.customer,
        invoice.get_amount(), invoice.currency, invoice.get_due_date(),
        invoice.get_status(), invoice.issue_date, invoice.paid_date, invoice.expected_date,
    )


def clear_reminder() -> None:
    st.session_state.pop("reminder_draft", None)


def select_reminder(invoice_id: str) -> None:
    clear_reminder()
    st.session_state["reminder_selection"] = invoice_id
    st.session_state.pop("reminder_invoice", None)


def invalidate_reminder_context(database: Path, as_of: date | None) -> None:
    saved: SavedReminder | None = st.session_state.get("reminder_draft")
    if saved is not None and saved.source[:2] != (database.resolve(), as_of):
        clear_reminder()


def invalidate_reminder(ledger: Ledger, database: Path, as_of: date) -> None:
    saved: SavedReminder | None = st.session_state.get("reminder_draft")
    if saved is not None:
        invoice = ledger.get_invoice(saved.invoice_id)
        if invoice is None or saved.source != reminder_source(database, as_of, invoice):
            clear_reminder()
