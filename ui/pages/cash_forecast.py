"""Existing scenario comparison and full report details."""

from cashflow.controller import ForecastResult
from cashflow.ledger import Ledger
from ui.shared import render_report, show_forecast_controls, show_report_details, show_scenario_lab


def show_forecast(result: ForecastResult, _ledger: Ledger) -> None:
    show_scenario_lab(result)
    show_report_details(result)


show_forecast_controls()
render_report(show_forecast)
