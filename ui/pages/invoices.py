"""Existing overdue receivables and local reminder drafting."""

from ui.shared import render_report, show_receivables


render_report(show_receivables, reminders=True)
