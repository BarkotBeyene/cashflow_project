"""Deterministic reminder drafts from original invoice details."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from cashflow.ledger import SUPPORTED_CURRENCIES
from cashflow.models import Invoice


DRAFT_NOTICE = "Draft only — not sent."


@dataclass(frozen=True)
class ReminderDraft:
    subject: str
    body: str


def draft_reminder(invoice: Invoice, as_of: date) -> ReminderDraft:
    """Draft an overdue reminder without fetching rates or changing records.

    Pass the original invoice, not a converted forecast copy. Eligibility uses
    stored status and the contractual due date, never the expected receipt date.
    Invalid selections raise ValueError for the calling interface to display.
    """
    if not isinstance(invoice, Invoice):
        raise ValueError("A known Invoice is required to draft a reminder")
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise ValueError("as_of must be a Python date")
    invoice_id = invoice.get_id()
    if (
        not isinstance(invoice_id, str) or not invoice_id.strip()
        or not isinstance(invoice.customer, str) or not invoice.customer.strip()
    ):
        raise ValueError("invoice_id and customer must be non-empty text")
    if invoice.is_paid():
        raise ValueError(f"{invoice_id}: paid invoices cannot receive reminders")
    due_date = invoice.get_due_date()
    if due_date >= as_of:
        raise ValueError(f"{invoice_id}: invoice must be due before as_of")
    if not isinstance(invoice.currency, str):
        raise ValueError("invoice currency must be USD, EUR, or GBP")
    currency = invoice.currency.strip().upper()
    if currency not in SUPPORTED_CURRENCIES:
        raise ValueError("invoice currency must be USD, EUR, or GBP")

    whole, _, fraction = format(Decimal(str(invoice.get_amount())), "f").partition(".")
    amount = f"{whole}.{fraction.ljust(2, '0')}"
    days_overdue = (as_of - due_date).days
    day_or_days = "day" if days_overdue == 1 else "days"
    return ReminderDraft(
        subject=f"Payment reminder: invoice {invoice_id}",
        body=(
            f"Hello {invoice.customer},\n\n"
            f"Our records show invoice {invoice_id} for {currency} {amount}, "
            f"due on {due_date.isoformat()}, remains unpaid as of {as_of.isoformat()} "
            f"({days_overdue} {day_or_days} overdue).\n\n"
            "Could you confirm the expected payment date? If payment has already "
            "been made, please disregard this reminder.\n\n"
            "Thank you."
        ),
    )