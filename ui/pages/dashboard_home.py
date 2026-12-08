"""Status-first home with a fixed day-0-through-day-30 outlook."""

from ui.shared import render_report, show_overview


render_report(show_overview, overview=True, horizon=30)
