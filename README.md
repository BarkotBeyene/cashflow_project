# Cash Flow Clarity

Import invoices and bills, forecast cash, and see what needs attention.
Reports use US dollars. Invoices can be in USD, EUR, or GBP; bills and opening
cash are always USD.

## Set up and start

From the project folder (tested with Python 3.14.5):

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run dashboard.py
```

Open the address printed in the terminal, normally `http://localhost:8501`.
Keep the environment activated for the commands below. After updating the app,
stop Streamlit with Ctrl+C and start it again.

## The six pages

| Page | What you can do |
|---|---|
| **Dashboard** | Check cash health, four cash/overdue cards, overdue invoices needing attention, and the next 14 days of receipts and bills. Always covers the start date through 30 days ahead. |
| **Cash forecast** | Set opening cash, start date, days ahead, payment delay, and payment-history assumptions. Compare results, explore the chart, and download the daily figures. |
| **Invoices** | Browse unpaid invoices; search customer/ID; filter upcoming, due today, or overdue items. View overdue totals and draft reminders. |
| **Expenses** | Read unpaid bills in due-date order, including bills after the forecast ends. This page never changes stored bills. |
| **Data & settings** | Choose the database, import CSVs, download templates, try fictional data, and manage exchange rates. |
| **Help** | Read the payment rules, explanations, and glossary, even if a report cannot load. |

The sidebar shows the database filename, rate mode, and **Data as of** date.
That date is the selected reporting date, not the last import time. The full
database path is only in Data & settings's collapsed location details.

## Import data in the browser

1. Open **Data & settings** and choose a database location. A relative path is
   relative to the folder where Streamlit started. The path is on the computer
   running the app, not an uploaded file's location.
2. Download the invoice and/or expense template. Keep every column header.
3. Fill in your rows and upload either or both files.
4. Read the replacement warning, then click **Import CSV files**.
5. Check each file's imported/skipped counts and row-number, ID, and reason warnings.

Use UTF-8 CSV files (a UTF-8 BOM is supported), `YYYY-MM-DD` dates, positive
amounts, and status `paid` or `unpaid`.

- **Invoices:** require ID, customer, amount, currency, issue date, due date,
  and status. Currency is USD, EUR, or GBP, ignoring letter case. `paid_date`
  is required for paid invoices and must be blank for unpaid invoices.
  `expected_payment_date` is optional. Due, paid, and expected dates cannot
  precede the issue date.
- **Expenses:** require ID, category, amount, due date, and status.
  Description may be blank; amounts are USD.
- Optional values may be blank, but their column headers must remain.

**Replacement rules:** the first accepted ID in each file wins; later duplicates
are skipped. An accepted ID already stored in that invoice or expense table
replaces the whole record. Other records remain. Back up your database first.
Imported counts mean accepted rows, including replacements, not just new records.

Both files are checked before one combined save. Bad rows are skipped; a bad
header, encoding, or CSV file stops the whole batch. A database failure undoes
the whole save. Fix the problem and explicitly import again. Navigation and
reruns never repeat an import. Changing files or database clears the old summary.

Imports work offline without exchange rates. Records and saved rates remain in
the SQLite database after the app closes; page selections last only for the session.

For a quick trial, use a separate database and click **Import fictional demo data**.
This explicitly loads 10 fictional invoices and 5 bills, with payment history,
promised dates, and overdue examples. It is separate from the reference data below.

## Read and adjust the forecast

Fresh sessions start with $5,000, today's date, 30 days ahead, no extra delay,
and payment history on. Cash forecast accepts negative opening cash and a
zero-day horizon. A horizon includes the start date: 30 days ahead means 31
daily rows. Dashboard stays at 30 days even when the detailed horizon changes.

Inputs, filters, and reminder selection survive page navigation.
**Reset forecast assumptions** restores the defaults above but keeps the
database and offline settings. Change assumptions in Cash forecast's top bar.

- **Cash today** means entered opening cash, before start-date receipts/bills.
  For another start date, the card says **Cash as of** that date.
- **Lowest point** is the smallest daily cash balance and its date.
- **Net 30-day flow** is receipts minus bills, including start-date activity;
  it does not include opening cash.
- A shortfall means cash is **below** zero, within the displayed window.
  Exactly zero is not a shortfall.
- Overdue means currently unpaid and due **before** the reporting date.
  Due today is not overdue. Past-due bills count once on forecast day 0.

Promised payment dates take priority. With history on, other receipt dates use
customer payment history where available; Help explains the fallback rules.
Extra delay moves receipts, not bills. The gray chart line has no extra delay;
teal adds the chosen delay. Zero delay shows one prediction, not two identical ones.
Friendly UI labels use the same calculations as the CLI's baseline, scenario,
minimum cash, and first-negative-date results; CLI wording is unchanged.

Hover for balances and comparisons, drag to move across dates, and scroll to zoom.
**Reset date zoom** restores the whole window. **Today** marks the real current
date only when it is in range; **Forecast starts** labels another selected date.

The daily CSV always includes the full detailed window, regardless of chart zoom,
with unchanged amounts and original-currency/rate information. That information
describes the report, not extra receipts. The overdue CSV contains only matching
overdue invoices, even when upcoming invoices are also visible. Overall overdue
and customer totals stay separate from filtered totals.

Whole-dollar summaries are for display only. Tables show cents; very small amounts
have exact-value details. Inputs, calculations, and CSV precision are not rounded
to match the display.

### Reminders

Dashboard and Invoices share the reminder panel. Opening it does not create a
draft: click its **Draft reminder** button explicitly, then download the text.
Only original, unpaid, overdue invoices qualify, regardless of filters or delay.
Drafts use the original currency and amount. Changing the source invoice,
database, or reporting date clears an old draft. **Nothing is sent.**

### Exchange rates and offline use

Reports convert unpaid foreign invoices to USD without changing stored amounts.
They normally reuse saved rates; online reports may fetch a missing rate.
An eligible rate is on or before the reporting date and no more than seven days old.
USD needs no internet or saved rate.

In **Data & settings**, **Use saved exchange rates only** disables all rate
requests. **Refresh exchange rates** is disabled offline and otherwise runs
once per click through the existing forecast calculation. Navigation does not
force another refresh. A failed fetch may use an eligible saved rate with a
visible warning; no usable rate means an explicit error, never a made-up value.

Offline forecasts need rates for every unpaid foreign currency, even when a
receipt falls outside the forecast window. Importing foreign invoices does not
fetch rates. If a forecast fails, settings, templates, uploads, and Help remain
available. Connect and explicitly refresh for the selected date, or use a
USD-only demonstration. Exact rates and sources are in collapsed Details.

## CLI and reference results

The CLI commands and wording are unchanged. Put `--db` before the command.
To reproduce the reference results, use a **new, separate** `demo.db`:

```bash
python cli.py --db demo.db import \
  --invoices data/example/invoices.csv \
  --expenses data/example/expenses.csv

python cli.py --db demo.db forecast \
  --as-of 2026-11-20 --cash 12000 --days 30 --delay 0 --no-history

python cli.py --db demo.db forecast \
  --as-of 2026-11-20 --cash 12000 --days 30 --delay 14 --no-history

python cli.py --db demo.db overdue --as-of 2026-12-09
```

For the UI, select `demo.db` on Data & settings. On Cash forecast, set
November 20, 2026, 30 days ahead, and history off. Try the cash/delay pairs below.
The window ends December 20, 2026.

| Opening cash | Extra delay | Ending cash | Lowest point | First shortfall |
|---:|---:|---:|---|---|
| $10,000 | 0 days | $3,000 | -$1,000 on Dec 5 | Dec 5 |
| $10,000 | 14 days | -$3,000 | -$3,000 on Dec 18 | Dec 5 |
| $12,000 | 0 days | $5,000 | $1,000 on Dec 5 | None in window |
| $12,000 | 14 days | -$1,000 | -$1,000 on Dec 18 | Dec 18 |

At 14 days late, `INV-001` moves to December 22. Its $6,000 is excluded and
shown under **Expected after this forecast**, not lost or treated as collected.
To reproduce the other CLI rows, change `--cash` to `10000`.

Use `python cli.py --help` or `python cli.py forecast --help` for all options,
including `--offline` and `--refresh-rates`. The separate foreign-currency sample
files are in `data/fx/`; they import offline, but their forecasts need usable rates.

## Check the app

Run UI tests after UI changes, then the full suite before finishing:

```bash
python -m pytest tests/test_dashboard.py -q
python -m pytest -q
```

Tests use temporary databases, fixed dates for financial expectations, and no
live rate requests. Do not import test or demo data into your working ledger.

For a browser check, use a separate temporary database at desktop and narrow
mobile widths (including 320px):

1. Visit all six pages. Check saved selections, readable cards/tables, and
   stacked forecast controls. Check that Cash forecast's horizon does not change Dashboard's.
2. Check chart hover, date zoom/reset, and that daily downloads still cover the
   full window. Draft and download a reminder; confirm nothing is sent.
3. Download both templates, upload both file types, and explicitly import.
   Check valid/skipped rows, duplicate replacement warnings, and failed batches.
   Revisit pages and change inputs: neither imports nor forced refreshes should repeat.
4. Try an empty database and an offline foreign-currency database without rates.
   Follow the recovery link; settings, templates, upload, and Help should still work.
5. Open a new session and restart Streamlit with the same temporary database.
   Records/rates should remain, session defaults should reset, and nothing should import itself.

The app is an estimate based on current stored payment status, not a reconstruction
of historical paid/unpaid records or a guarantee of available funds. See **Help**
for payment timing, excluded receipts, and other calculation details.
