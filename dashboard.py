"""Streamlit entry point and native navigation for Cash Flow Clarity."""

import streamlit as st

from cashflow import logging_config
from ui.shared import show_branding, show_sidebar
from ui.state import clear_reminder, initialize_state


def main() -> None:
    st.set_page_config(page_title="Cash Flow Clarity", layout="wide")
    with st.container(key="cfc_shell"):
        show_application()


def show_application() -> None:
    show_branding()
    st.caption("Cash forecasts in US dollars. Start with your available cash and reporting date.")
    initialize_state()
    page = st.navigation([
        st.Page("ui/pages/dashboard_home.py", title="Dashboard", default=True),
        st.Page("ui/pages/cash_forecast.py", title="Cash forecast", url_path="cash-forecast"),
        st.Page("ui/pages/invoices.py", title="Invoices", url_path="invoices"),
        st.Page("ui/pages/expenses.py", title="Expenses", url_path="expenses"),
        st.Page("ui/pages/data_settings.py", title="Data & settings", url_path="data-settings"),
        st.Page("ui/pages/help.py", title="Help", url_path="help"),
    ])
    show_sidebar()
    st.header(page.title)
    try:
        logging_config.configure_logging()
        st.session_state["logging_ready"] = True
    except OSError as exc:
        clear_reminder()
        st.session_state["logging_ready"] = False
        st.error(f"Unable to configure logging: {exc}")
    page.run()


if __name__ == "__main__":
    main()
