"""One cash-chart presentation for the home and detailed forecasts."""

from datetime import date
import json
from textwrap import wrap

import altair as alt
import pandas as pd
import streamlit as st

from cashflow.controller import ForecastResult
from ui.formatting import exact_money, format_date, format_money, has_subcent_precision
from ui.state import reset_date_zoom


def show_cash_chart(result: ForecastResult, forecast_labels: tuple[str, str]) -> None:
    st.subheader("Cash balance outlook")
    st.button(
        "Reset date zoom", key="reset_date_zoom", on_click=reset_date_zoom,
        help="Show the full forecast date range without changing assumptions or cash results.",
    )
    baseline_label, scenario_label = forecast_labels
    labels = [baseline_label, scenario_label] if result["delay"] else [baseline_label]
    balances = pd.concat(
        [
            result["baseline"][["date", "balance"]].assign(series=baseline_label),
            result["forecast"][["date", "balance"]].assign(series=scenario_label),
        ][:2 if result["delay"] else 1],
        ignore_index=True,
    )
    comparison = result["baseline"][["date", "balance"]].rename(
        columns={"balance": "baseline_cash"},
    ).merge(
        result["forecast"][["date", "balance"]].rename(columns={"balance": "scenario_cash"}),
        on="date", validate="one_to_one",
    )
    comparison["cash_difference"] = comparison["scenario_cash"] - comparison["baseline_cash"]
    balances = balances.merge(comparison, on="date", validate="many_to_one")
    balances["cash_sentence"] = [
        f"On {format_date(day.date())}, cash would be {format_money(amount)}."
        for day, amount in balances[["date", "balance"]].itertuples(index=False, name=None)
    ]
    tooltips = [
        alt.Tooltip("cash_sentence:N", title="Cash outlook"),
        alt.Tooltip("series:N", title="Forecast"),
        alt.Tooltip("date:T", title="Date", format="%b %-d, %Y"),
        alt.Tooltip("balance:Q", title="Cash (USD)", format="$,.2f"),
    ]
    if result["delay"]:
        tooltips.extend([
            alt.Tooltip("baseline_cash:Q", title="Cash without extra delay (USD)", format="$,.2f"),
            alt.Tooltip("scenario_cash:Q", title="Cash with extra delay (USD)", format="$,.2f"),
            alt.Tooltip("cash_difference:Q", title="Change from no extra delay (USD)", format="$,.2f"),
        ])
    money_columns = (
        ["balance", "baseline_cash", "scenario_cash", "cash_difference"]
        if result["delay"] else ["balance"]
    )
    if any(balances[column].map(has_subcent_precision).any() for column in money_columns):
        for column, label in (
            ("balance", "Exact cash"),
            ("baseline_cash", "Exact cash without extra delay"),
            ("scenario_cash", "Exact cash with extra delay"),
            ("cash_difference", "Exact difference"),
        ):
            if column in money_columns:
                balances[f"{column}_exact"] = balances[column].map(exact_money)
                tooltips.append(alt.Tooltip(f"{column}_exact:N", title=label))
    # Local-midnight strings avoid the browser shifting date-only UTC values back a day.
    balances["date"] = balances["date"].dt.strftime("%Y-%m-%dT00:00:00")
    legend = alt.Legend(
        orient="bottom", direction="vertical", columns=1, labelLimit=0,
        labelExpr=f"{json.dumps({label: wrap(label, 24) for label in labels})}[datum.label]",
    )
    lines = alt.Chart(
        alt.Data(values=balances.to_dict(orient="records"))
    ).mark_line(point=True).encode(
        x=alt.X(
            "date:T", title="Date",
            axis=alt.Axis(format="%b %d", tickCount="day", labelOverlap="greedy"),
        ),
        y=alt.Y(
            "balance:Q", title="Cash balance (USD)", scale=alt.Scale(zero=True),
            axis=alt.Axis(format=",.6~g"),
        ),
        color=alt.Color(
            "series:N", title="Forecast", legend=legend,
            scale=alt.Scale(
                domain=labels, range=["#64748b", "#0f766e"] if result["delay"] else ["#64748b"],
            ),
        ),
        strokeDash=alt.StrokeDash("series:N", title="Forecast", legend=legend),
        tooltip=tooltips,
    ).properties(name="cash_outlook").interactive(
        name=f"date_zoom_{st.session_state.get('chart_revision', 0)}", bind_y=False,
    )
    zero = alt.Chart(alt.Data(values=[{"balance": 0}])).mark_rule(
        color="#dc2626", strokeDash=[6, 4], strokeWidth=2,
    ).encode(y="balance:Q")
    start = result["as_of"]
    end = result["forecast"]["date"].iloc[-1].date()
    today = date.today()
    dates = [(start, "Forecast starts")] if start != today else []
    if start <= today <= end:
        dates.append((today, "Today"))
    markers = [
        {
            "date": f"{day.isoformat()}T00:00:00", "label": label,
            "align": "right" if day == end and day != start else "left",
            "sentence": f"{label}: {format_date(day)}.",
        }
        for day, label in dates
    ]
    marker_data = alt.Data(values=markers)
    rules = alt.Chart(marker_data).mark_rule(
        color="#475569", strokeDash=[2, 2],
    ).encode(x="date:T", tooltip=[alt.Tooltip("sentence:N", title="Reference date")])
    marker_labels = alt.Chart(marker_data).mark_text(
        align=alt.ExprRef(expr="datum.align"),
        dx=alt.ExprRef(expr="datum.align === 'right' ? -4 : 4"),
        dy=8, baseline="top", color="#475569",
    ).encode(x="date:T", y=alt.value(0), text="label:N")
    st.altair_chart(
        (lines + zero + rules + marker_labels).properties(height=340),
        width="stretch", key="balance_chart",
    )
    st.caption("The red dashed line marks zero cash.")
    with st.expander("Details: chart and comparison"):
        st.caption(
            "The payment-timing assumptions share opening cash, dates, payment-history "
            "settings, and exchange rates. Only extra receipt delay differs; bills do not move."
        )
        st.caption(
            "Today marks the actual current date only when it falls inside this forecast. "
            "Forecast starts marks a selected historical or future reference date."
        )
        st.caption(
            "Drag to pan dates; scroll to zoom; use Reset date zoom to show the full forecast. "
            "Zoom changes the visible dates, not the forecast window or cash results."
        )
