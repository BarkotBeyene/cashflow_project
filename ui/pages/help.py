"""Help entry point independent of database and forecast availability."""

import streamlit as st


st.info(
    "A forecast is an estimate, not a guarantee of available funds. "
    "Help stays available even if a forecast cannot load; review the database "
    "location and saved-rate setting on Data & settings."
)
st.markdown("""
### Reading your forecast

Start with **opening cash**: the amount available before the first day's receipts
and bills. Each day's **cash balance** is opening cash plus all cash received so
far, minus all bills paid so far. The first day's balance already includes that
day's activity, so it can differ from opening cash.

**Lowest point** combines the lowest daily balance and its date. If the same low
occurs more than once, the first date is shown. **You may run short on...** marks
the first date the balance is below zero. Zero cash is not negative, although it
leaves no cushion. **No shortfall expected** applies only to the displayed
forecast window, not to dates after it.

Dashboard always covers day 0 through day 30, regardless of **Detailed forecast
days ahead**. Its four cards show entered opening cash, the lowest balance and
date, all overdue invoices in USD, and **Net 30-day flow**: all forecast receipts
minus bills, including day 0, without opening cash. **Cash today** appears only
when the selected start is today; otherwise the card names the selected date.

**Coming up in 14 days** uses the forecast's daily receipt and bill totals for
the next 14 dates after the start. Any start-date activity is shown separately.
Follow the invoice and bill links for item detail. **Needs attention** lists
overdue invoices oldest first, regardless of invoice search filters.

### Dates and payment assumptions

- Change cash, dates, horizon, payment assumptions, and reset in the top control
  bar on **Cash forecast**. These values survive navigation; database and offline
  settings live on **Data & settings** and are unchanged by reset.
- The forecast includes its start date (**day 0**) and its last date. Choosing
  30 days ahead shows **31 daily rows**; choosing 0 shows only the start date.
- Fresh sessions and **Reset forecast assumptions** use today's date. Explicit
  dates survive navigation. Sidebar **Data as of** means this selected reporting
  reference, not a last-import timestamp.
- With **Predict payment dates from each customer's history** on, a promised
  date takes priority. Otherwise, a customer with at least two usable paid
  invoices gets an estimate based on average days early or late, added to the
  invoice's due date. With less history, the estimate is seven days after the
  due date.
- History uses only invoices currently marked paid, with usable due and payment
  dates, and a payment date on or before the forecast start. Average lateness
  rounds to the nearest whole day, with exact half-day ties rounded to the
  nearest even whole day. Early payments can produce a date before the due date.
- With history on, any promised or estimated date already before the forecast
  start moves to seven days after the start.
- With history off, a stored promised date still applies; otherwise the due date
  is used. A date already in the past stays in the past before extra delay.
  Turning history off therefore does **not** necessarily mean payment on time.
- **What if customers pay late?** adds extra days to these receipt dates, not
  necessarily to contractual due dates. Bills do not move. The two comparisons
  share opening cash, dates, history settings, and exchange rates; only extra
  receipt delay differs. At zero extra delay they are identical, so only one
  forecast is shown.

### What is included or excluded?

The app uses **current stored payment status**, even when you choose a date in
the past. It does not reconstruct the ledger as it existed on that date.
Items currently marked paid are excluded from future cash movements.

- **Overdue invoices** are unpaid invoices with a due date before the forecast
  start. An invoice due on the start date is not overdue. Promised dates and
  extra delay do not change this contractual overdue classification.
- **Overdue bills** are unpaid expenses due before the start. They are counted
  **once on day 0**. Their separate listing is a reminder, not another deduction.
  Expense face values are shown as positive amounts, but reduce cash.
- **Expected earlier (already past)** means unpaid receipts whose payment dates,
  after extra delay, still fall before the start. It does **not** mean collected.
  These receipts are excluded from this forecast and are not added to opening
  cash. Extra delay can move one of them into the forecast window.
- **Expected after this forecast** lists unpaid receipts or bills scheduled
  after the last date. They are excluded from this window, not forgiven or paid.
  Extra delay can move a receipt beyond the window.

Find these lists in **Cash forecast > Details: downloads and exclusions**.
Dates in those lists are contractual due dates, not predicted receipt dates.
### Browsing invoices and bills

**Invoices** starts with all currently unpaid invoices, including those due
today and in the future, even beyond the forecast window. **Due status** compares
the contractual due date to the selected forecast start, not the actual current
date when you choose a historical or future report.

Search is a literal, case-insensitive partial match on customer or invoice ID.
Due-status and overdue-days filters combine; choosing 1-30, 31-60, or 61+ days
overdue excludes due-today and upcoming items. Search and filters survive
navigation. **Filtered overdue (USD)** adds only matching overdue invoices.
**Overall overdue (USD)** and overdue customer totals include every overdue
invoice, regardless of filters. Mixed original currencies are never added together.
All invoice USD equivalents use the same report conversion snapshot.

**Download overdue invoices CSV** exports only matching **overdue** rows in the
original aging order, with unchanged fields and precision. It does not export
due-today or upcoming rows even when they are visible. Filters do not change the
forecast, overall customer totals, stored records, or reminder eligibility.

**Expenses** lists all currently unpaid bills in due-date order, including bills
after the detailed forecast ends. Those later bills are labeled and excluded
from that forecast, not settled. Past-due bills already count **once on day 0**.
The list is read-only and requires neither a forecast calculation nor exchange
rates; it never marks a bill paid. Dashboard keeps its separate 30-day window.

### Exchange rates and amounts

Opening cash and expenses are in US dollars. Foreign-currency invoices use a
**USD equivalent** for forecasting and customer totals; original invoice amounts
and currency labels stay unchanged. A foreign invoice is converted once and
rounded to cents, with half cents rounded up. USD invoice amounts pass through
without rounding. Summary display rounding never changes calculations, inputs,
or CSV precision; exact amounts are available in metric help and below tables
when needed.

Each required invoice currency, including currencies of excluded unpaid
invoices, uses one rate for the whole report and both payment assumptions. Rates
do not vary across forecast days. USD uses exactly 1 and needs no internet
request.

Normally the app first reuses an eligible saved rate. If one is unavailable,
it requests a rate from Frankfurter v2 / ECB. A rate's effective date must be on
or before the forecast start and no more than seven calendar days earlier.
The effective date and the time the rate was retrieved are different.

**Use saved exchange rates only** is offline mode: no rate requests are made.
A missing or too-old rate produces an error, not a skipped invoice or a zero
conversion. **Refresh exchange rates** on **Data & settings** requests rates once;
later input changes
reuse eligible saved rates. Navigating alone does not force a refresh.

If fetching fails and an eligible saved rate can be used, a warning remains
visible on the report. A provider returning an older observation can also
produce a visible saved-rate warning. These warnings describe the current run,
not a permanent error. Other rate or database errors stop the report instead
of leaving old or partially converted figures on screen.

**Cash forecast > Details: exchange rates used** shows each exact rate, source,
provider, effective date, and retrieval time in UTC (except USD's fixed identity
rate, which has no retrieval time). The daily CSV repeats this report metadata
and all unpaid invoices' original amounts and USD equivalents on each row.
That metadata is not the day's receipts. Downloads include the full forecast
window regardless of chart zoom.

### Glossary

| Term | Plain-English meaning |
|---|---|
| Opening cash | Cash available before the forecast's first-day activity. |
| Cash balance | Cash left after receipts and bills through a given day. |
| Net flow | Cash in minus cash out over a day or period; excludes opening cash. |
| Overdue | Still unpaid and contractually due before the forecast start. |
| Promised date | The stored expected payment date supplied for an invoice; it takes priority over history. |
| Extra delay | Additional days after the receipt date chosen by the payment rules. |
| History | A customer's usable paid invoices used to estimate future payment timing. |
| USD equivalent | The original invoice amount expressed in US dollars using the report's exchange rate. |
| Offline rates | Eligible exchange rates already saved locally; no internet request is allowed. |
| Exclusions | Unpaid items outside the forecast window after payment timing is applied; not necessarily settled. |

### Reminders and chart controls

Reminder drafts use the invoice's original amount, currency, and contractual
due date, not a USD equivalent or a delayed payment date. Drafts are local:
no message is sent. Dashboard and Invoices reuse the same reminder panel.
A Dashboard **Draft reminder** action opens the selected invoice inline for
review; a second explicit action creates the draft. Only original, currently
unpaid invoices due before the reporting reference qualify, regardless of
filters or extra delay. Changing the source invoice, database, or reporting date
invalidates an existing draft; a download does not send anything.

Both forecast pages share the same chart: gray means no extra delay, teal means
extra delay, and the red dashed line means zero cash. **Today** marks the actual
current date only if it is in the forecast window. **Forecast starts** marks a
selected historical or future start date, never a fictional "today".
Chart zoom changes only the visible dates, not cash results,
the forecast window, or downloads. **Reset date zoom** restores the whole window.

### Importing and repairing data

Open **Data & settings** for database location, offline mode, CSV templates,
separate invoice/expense uploads, and the optional fictional demo. These remain
usable when a report is empty or missing a rate. Uploads do not save anything until
you click **Import CSV files**. Choosing both files imports them in one transaction.

Keep all template headers, use UTF-8 CSV (a BOM is fine), YYYY-MM-DD dates, positive
amounts, and paid/unpaid status. Invoices accept USD, EUR, or GBP; expenses are USD.
Invoice paid dates are required only for paid invoices; expected payment dates and
expense descriptions may be blank. The page lists all required values.

The first accepted duplicate ID in a file wins. An accepted ID already stored in
the database replaces that record; other records remain. Back up your ledger
before importing replacements. **Imported (accepted)** counts include replacements,
not just new records. Invalid rows are skipped with row-number/ID/reason warnings.
Header, encoding, or CSV-file errors abort both files before saving; database
errors roll back the batch. Fix the named problem and explicitly import again.
Changing files or database clears the old summary; navigation never repeats an import.

Imports save original currencies without requesting exchange rates. If an offline
forecast cannot find a rate, the import still persists. When connected, turn off
saved-rates-only mode and explicitly refresh rates on Data & settings. Nothing is
silently converted with an invented rate.
""")
