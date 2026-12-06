# Cash Flow Clarity

A local cash-flow app for importing invoices and expenses, forecasting daily
cash, and seeing which payments are overdue. **Reporting currency is USD;
invoice imports accept USD, EUR, and GBP.**

## 1. Set up

Run these commands from the project folder. Tested with Python 3.14.5.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Keep the virtual environment activated for the commands below.

## 2. Import the reference data

Use a **new `demo.db`** to reproduce the results below.

```bash
python cli.py --db demo.db import \
  --invoices data/example/invoices.csv \
  --expenses data/example/expenses.csv
```

This saves one invoice and three expenses. Data remains in the database after
the app closes. Reimporting updates matching IDs; it does not clear other data.
Put `--db` before the command name.

For your own CSVs, use the same headers as the reference files, dates in
`YYYY-MM-DD` format, and positive amounts. Invalid rows are reported and skipped;
valid rows still import. Missing files, invalid headers, and database failures
produce an error and a nonzero exit code.

### Import the fictional FX examples offline

Invoice currency codes are stripped and normalized to uppercase. USD, EUR,
and GBP are accepted; unsupported currencies produce row warnings. Imports
preserve original amounts and currencies and never fetch exchange rates.
Expenses and starting cash remain USD.

Use a separate database for the fictional EUR/GBP invoices and USD expense:

```bash
python cli.py --db fx-demo.db import \
  --invoices data/fx/invoices.csv \
  --expenses data/fx/expenses.csv
```

This imports EUR 100.25, GBP 75.50, and a USD 50 expense, even without internet
or cached rates. The USD reference files above are unchanged. Forecasts now
convert unpaid foreign invoices to USD using one shared rate snapshot, without
changing their stored values. Missing usable rates stop the report explicitly.
The standalone CLI `overdue` command and forecast results share currency-safe
aging and converted USD customer totals.

## 3. Run a forecast in the terminal

```bash
python cli.py --db demo.db forecast \
  --as-of 2026-11-20 --cash 12000 --days 30 --delay 0 --no-history

python cli.py --db demo.db forecast \
  --as-of 2026-11-20 --cash 12000 --days 30 --delay 14 --no-history
```

To see overdue invoices and customer totals:

```bash
python cli.py --db demo.db overdue --as-of 2026-12-09
```

Use `python cli.py --help` or `python cli.py forecast --help` for all options.

### Inspect rates and run offline

Both report commands show reporting currency USD, the requested as-of date,
exact applied rates (USD per source unit), effective dates, provider, and
cache/network/identity source. Foreign rates also show their UTC retrieval
timestamps. USD identity uses exactly 1 without HTTP; its effective date is
the report's as-of, not a provider publication date.

Reports reuse eligible saved rates by default. To populate the cache, run
an FX forecast online once, then use `--offline` for a later run:

```bash
python cli.py --db fx-demo.db forecast \
  --as-of 2026-11-20 --cash 1000 --days 30 --delay 0 --no-history
python cli.py --db fx-demo.db forecast \
  --as-of 2026-11-20 --cash 1000 --days 30 --delay 0 --no-history --offline
python cli.py --db fx-demo.db overdue --as-of 2026-11-26 --offline
```

`--refresh-rates` explicitly requests a fetch even with eligible cache.
`--offline` always overrides refresh and never attempts HTTP. Failed fetches
may use cached observations up to seven calendar days old, with a visible
warning in the report and logged request failure/fallback. No usable rate
means a clear error, exit code 1, and no partial report.

**Cold-cache limitation:** importing foreign invoices does not populate the
rate cache. An offline forecast needs an eligible saved rate for every unpaid
invoice currency, including receipts excluded from the forecast window.
Standalone overdue reporting only needs rates for overdue invoices. A new
currency or an as-of date outside the saved observations' seven-day eligibility
can therefore fail offline. Fetch the needed historical rates online first;
offline mode cannot fetch, extend a rate's age, or substitute USD identity for
a foreign currency. USD-only reports work offline without saved rates.

## 4. Open the dashboard

```bash
python -m streamlit run dashboard.py
```

Open the URL printed in the terminal, normally `http://localhost:8501`.
To match the reference forecasts, set:

| Control | Value |
|---|---|
| Database path | `demo.db` |
| Starting cash | `12000` |
| As-of date | `2026-11-20` |
| Forecast horizon | `30` |
| Use payment history | Off |

Move **Receipt delay** from **0** to **14**. The minimum cash should change
from **positive $1,000** to **negative $1,000**. The chart, metrics, and
disclosures update together; the baseline stays at zero delay.

**Applied exchange rates** shows the same provenance as the CLI, including
effective and retrieval dates separately and any cached-fallback warning.
Select **Offline mode** to prohibit HTTP. **Refresh exchange rates** is a
one-shot button, disabled offline; subsequent slider/input changes reuse
eligible persistent cache rather than repeatedly fetching rates. Conversion
failure displays an error and removes the previous forecast instead of
showing stale or partially converted results.

### Application layout

Use the native **Navigate** radio control in the sidebar to switch between
four focused views. The shared controller still supplies all report results;
navigation introduces no changes to forecasting or FX arithmetic.

#### Shared application shell

- **Sidebar navigation:** Overview, Scenario Lab, Receivables, and Report Details,
  in that order. Overview is the initial destination.
- **Shared forecast inputs:** starting cash (USD), as-of date, forecast horizon,
  receipt-delay slider, and payment-history toggle remain visible in the sidebar
  on every destination. Each input has one widget/state owner, not a separate
  copy per destination. Navigation preserves values and existing demo defaults.
- **Expandable Settings:** database path, resolved SQLite path, offline toggle,
  and the one-shot exchange-rate refresh button belong together in the sidebar.
  Settings is initially collapsed and available from every destination.
  Refresh remains disabled offline; navigation is not a refresh request.
- **Main header:** application title and active destination, followed by the
  reporting currency, selected scenario delay, as-of date, inclusive horizon,
  history setting, and rate mode. Keep the fictional-demo context visible.
- **Global notices:** validation, logging, database, import, and conversion
  errors appear before report content. Rate fallback warnings and the first
  negative-cash warning remain visible on every destination, not hidden inside
  Settings   or a details page. Rate warnings describe the current run; a later successful
  cache-only run does not retain an earlier refresh-failure warning.

#### Report destinations

| Destination | Existing elements assigned here |
|---|---|
| **Overview** | Ending cash, minimum cash, minimum date, and first negative date; baseline/scenario balance chart with tooltips, zero-cash reference line, and explanation that only receipt delay differs between the two forecasts. |
| **Scenario Lab** | A readout/explanation of the shared forecast assumptions and baseline/scenario comparison table, including ending cash, minimum cash, minimum date, and first negative date for each forecast. Users adjust the shared sidebar controls rather than duplicate inputs here. |
| **Receivables** | Overdue invoice aging and overdue customer totals in USD. Retain the explanation that due-today invoices are not overdue, aging uses stored status, and foreign face values are distinguished from USD equivalents. Eligible-invoice selection, original invoice details, explicit reminder generation, and draft text/download appear here. |
| **Report Details** | Selected-scenario daily forecast; applied exchange-rate descriptions with exact rates, effective dates, provider, source, UTC retrieval times where applicable, snapshot as-of, and the USD identity/no-rates explanation; before-window receipts, beyond-window items, and overdue-expense disclosures. |

Keep the disclosure explanations with their tables in Report Details: membership
uses the selected history/delay settings; due dates are contractual; original
currency labels are preserved; expense face values are positive USD outflows;
overdue expenses already count on day 0 and must not be subtracted again.
The chart's zero-cash explanation and warnings must distinguish zero from a
negative balance.

#### Empty states and failure behavior

- An empty database shows the existing explicit fictional-demo import action,
  optional-import explanation, and CLI-import guidance instead of report content,
  regardless of destination. Navigation never imports data automatically.
- Import warnings and the successful-import count remain global notices.
- Empty disclosure lists retain an explicit "None" state. Receivables tables
  with no overdue items should explain that there are no overdue invoices for
  the selected as-of date; do not imply the whole database is empty.
- Failed report generation shows its error without stale metrics, tables, or
  charts on any destination. Technical details may be expandable, but warnings
  must remain visible and financial disclosures must remain accessible.

All shared input widgets stay mounted when changing destinations, preserving
their values and the existing demo defaults. Each rerun calculates one report
through the controller, renders only the selected view, and closes its ledger
connection. Empty databases still require explicit import, and failed runs
never display a previously successful report.

### Expected reference results

With the reference CSVs, as-of **November 20, 2026**, a **30-day horizon**, and
**history off**, both interfaces should show:

| Starting cash | Delay | Ending cash | Minimum cash | First negative |
|---:|---:|---:|---:|---|
| $10,000 | 0 | $3,000 | -$1,000 | Dec 5 |
| $10,000 | 14 | -$3,000 | -$3,000 | Dec 5 |
| $12,000 | 0 | $5,000 | $1,000 | None within forecast |
| $12,000 | 14 | -$1,000 | -$1,000 | Dec 18 |

The window ends **December 20**. At delay 14, `INV-001` moves to **December 22**,
so its $6,000 is excluded and listed beyond the window.

## Try the richer demo

In the dashboard, change **Database path** to a new `rich-demo.db`, then click
**Import fictional demo data**. This loads fictional payment history, all three
aging buckets, and overdue/beyond-window examples. Nothing imports automatically.

Use cash **5000**, as-of **2026-11-20**, horizon **30**, and delay **0**:

| Payment history | Ending cash | Minimum cash |
|---|---:|---:|
| On | $7,900 | $3,300 |
| Off | $5,300 | $4,900 |

These are separate CSVs at `data/invoices.csv` and `data/expenses.csv`.
Keep this demo separate from the reference database.

## Try the FX demo

Start with a **new `fx-demo.db`** and import the separate `data/fx/` files
using section 2. Use starting cash **USD 1,000**, as-of **2026-11-20**, a
**30-day** horizon ending **2026-12-20**, and **history off**:

| Item | Original amount | Receipt/payment date |
|---|---:|---|
| `FX-EUR-001` invoice | EUR 100.25 | 2026-12-09 (stored promise) |
| `FX-GBP-001` invoice | GBP 75.50 | 2026-12-10 (due date) |
| `FX-EXP-001` expense | USD 50.00 | 2026-12-05 |

The live ECB observations verified for **2026-11-20** were **1.099 USD/EUR**
and **1.3125 USD/GBP**. Multiplication and per-invoice half-up rounding give
**USD 110.17** and **USD 99.09** in receipts. These are recorded provider
observations, not hardcoded app rates; inspect the applied snapshot if the
provider revises an observation.

```bash
# Fetch the historical snapshot and save it in this database.
python cli.py --db fx-demo.db forecast \
  --as-of 2026-11-20 --cash 1000 --days 30 --delay 0 --no-history --refresh-rates

# Restart with the same inputs, without HTTP.
python cli.py --db fx-demo.db forecast \
  --as-of 2026-11-20 --cash 1000 --days 30 --delay 0 --no-history --offline

# Exclude both receipts by delaying them beyond December 20.
python cli.py --db fx-demo.db forecast \
  --as-of 2026-11-20 --cash 1000 --days 30 --delay 14 --no-history --offline
```

With those recorded rates:

| Delay | Ending cash (USD) | Minimum cash (USD) | Baseline ending cash (USD) |
|---:|---:|---:|---:|
| 0 | 1,159.26 | 950.00 | 1,159.26 |
| 14 | 950.00 | 950.00 | 1,159.26 |

At delay 14, the excluded receipts disclose **EUR 100.25 / USD 110.17**
and **GBP 75.50 / USD 99.09**. Use the same inputs and database in the
dashboard, with **Offline mode** on, for the same calculations.
Restarting preserves rates, effective dates, provider, and retrieval times;
the first successful fetch has source `network`, and later reuse has source
`cache`. Original invoice records never change.

## How it works

- **History is on by default.** A stored promised date wins. Otherwise, use
  average lateness from at least two eligible paid invoices, or a seven-day
  fallback. Averages round to the nearest day, ties to even. Stale estimates
  or promises move to as-of plus seven days.
- **History off** uses the stored expected date, or the invoice due date.
- **Delay affects receipts only**, not expenses. Forecast settings never
  change stored payment dates or amounts.
- **The window includes day 0 through day 30** for a 30-day forecast. Receipts
  before it and items beyond it are excluded and disclosed.
- **Past-due unpaid expenses count once on day 0.** Their disclosure does not
  mean subtracting them again. Paid items are excluded; zero cash is not negative.
- **Overdue** means unpaid and due before as-of, not due today. Reports use
  current stored status, not a reconstruction of past status.

## Day 4 conversion contract

Reports use USD. Foreign invoice imports, persistent rate
storage, the standalone HTTP adapter, and cache/offline rate resolution are
implemented, along with shared controller conversion, CLI/dashboard offline
and refresh controls, and applied-rate provenance displays.

### Reconciliation with the earlier outline

This milestone follows the detailed Day 4 contract below where it differs
from the earlier implementation outline:

- The foreign invoice examples use EUR and GBP, not EUR and CAD. CAD remains
  unsupported and is rejected explicitly.
- Missing usable rates stop the entire report with an error; affected invoices
  are not silently excluded from otherwise successful totals.
- Typed fetching and resolution functions provide the HTTP adapter instead
  of a `RateFetcher` class. Both interfaces use the shared controller boundary.

### Scope and rate direction

- Reporting currency, starting cash, and all expenses remain USD.
- Supported invoice currencies are USD, EUR, and GBP. Normalize currency
  codes to uppercase and reject other currencies explicitly.
- Preserve original invoice amounts and currencies in SQLite. Convert only
  copies prepared for reporting, never overwrite stored invoice values.
- `rate_to_usd` means **USD per one unit of the source currency**:
  `amount_usd = original_amount * rate_to_usd`.
  For example, EUR 100 at a rate of 1.10 becomes USD 110.00.
- USD always uses exactly 1 and never needs an exchange-rate network request.
- Use one shared rate snapshot per report. Baseline, selected scenario,
  overdue totals, and disclosures must use the same rates. Receipt delay
  changes payment timing, not the exchange rate.
- Amounts labeled USD must be converted USD values. When showing original
  invoice amounts alongside them, retain their original currency labels.

### Precision and rounding

- Use decimal arithmetic for conversion, constructing decimal values from
  decimal text rather than directly from binary floats.
- Preserve the available rate precision; do not round rates to cents.
- Round each foreign invoice's converted USD amount once to two decimal
  places using round-half-up, before aggregation. For example, USD 1.005
  rounds to USD 1.01.
- Reuse that rounded amount in every calculation and disclosure; do not
  reconvert or round the same invoice differently for separate views.
- USD amounts pass through unchanged, preserving existing USD calculations.
  This contract does not change existing starting-cash or expense precision.
- A foreign invoice that rounds to USD 0.00 stops the report with a clear
  error; stored invoices retain the existing strictly positive amount rule.
  Conversions too large for the floating-point forecast also fail explicitly.

### Shared controller conversion

`run(ledger, cash, as_of, ..., offline=False, refresh_rates=False)` in
`cashflow/controller.py` resolves each unpaid invoice currency once. The new
flags are keyword-only; default behavior remains cache-first. Paid invoice
history does not require exchange rates. USD-only forecasts make no HTTP calls.

History dates are calculated from original invoice history. Only invoice
copies receive predicted dates and converted amounts. Each foreign amount is
multiplied with sufficient decimal precision, then rounded half-up once to
cents before entering the forecast. Baseline and scenario share these prepared
items; delay changes timing, never the rate or conversion amount.

Controller results add:

- `reporting_currency`, `offline`, and `refresh_rates`.
- `rate_snapshot`, keyed by normalized source currency, with effective date,
  provider, retrieval timestamp, cache/network/identity provenance, and warning.
- `invoice_conversions`, keyed by invoice ID, with original amount/currency
  and the USD amount used in the report. Expense IDs do not enter this map.
- `warnings`, collected once per currency for interface display. Both interfaces
  display them; the resolver also logs request failures and fallback warnings.

Forecast aging, customer totals, and before/beyond-window receipts use these
same USD amounts. USD-only aging/totals retain their existing output shapes.
Original values remain available in conversion metadata and SQLite; repeated
runs never reconvert a previously converted invoice or save predicted dates.
Rate-cache writes are separate from invoice/expense persistence.

To require cached rates without any HTTP, call `run(..., offline=True)`.
To explicitly update rates, call `run(..., refresh_rates=True)`; offline still
takes precedence. The CLI exposes `--offline` and `--refresh-rates`; the
dashboard has an offline toggle and a one-shot refresh button. Invalid input,
missing rates, and conversion errors produce no report.

### Currency-safe overdue reports and disclosures

`overdue_report(ledger, as_of, offline=False, refresh_rates=False)` shares the
controller's rate resolution, conversion, and aggregation helpers. It only
needs rates for unpaid invoices due before as-of, not paid history, due-today
invoices, or future receipts. The CLI `overdue` command uses this entry point.
Its offline/refresh options are keyword-only at the Python API.

For FX reports, aging tables expose `original_amount`, `original_currency`,
and `amount_usd`. Customer counts and `owed` totals aggregate `amount_usd`,
never mixed original amounts. USD-only aging keeps its existing `amount` and
`currency` columns; those amounts are already USD.

The shared `item_disclosures` helper describes normalized before-window and
beyond-window items using the original invoice metadata. Both interfaces use
these records, without their own conversion calculations:

- The CLI shows foreign receipts as `EUR 100.00 (USD 110.00)`.
- Dashboard disclosure tables containing foreign invoices show original amount
  and currency alongside `Amount (USD)`.
- Expenses remain USD even when an expense ID matches a foreign invoice ID.
  Dashboard expenses use positive face values; CLI outflows retain their
  negative sign.

An overdue foreign receipt excluded from forecast inflows still has its
original currency and converted USD overdue amount shown. Direct
`Ledger.overdue_by_customer` retains its mixed-currency error, even when the
rate cache is populated; safe conversion occurs explicitly in the controller.

### Rate dates and offline eligibility

- Request rates relative to the report's explicit as-of date, not today's
  date, the invoice due date, or the delayed receipt date.
- For each foreign currency, use the most recent available published rate
  effective on or before as-of, with a maximum age of seven calendar days:
  `0 <= (as_of - effective_date).days <= 7`. Exactly seven days is allowed;
  eight days is not. Apply this same limit to online and cached rates.
- Keep the requested as-of date, provider's effective rate date, and retrieval
  timestamp distinct. Retrieval time does not make an old rate fresh.
- In offline mode, make no HTTP requests. Use eligible persistent cached
  rates and disclose their source and effective dates. If an online request
  fails and eligible cache is used instead, also show a fallback warning.
- Missing, invalid, future-dated, or over-age rates must produce an explicit
  report error when no eligible alternative exists. Never silently substitute
  zero, 1 for a foreign currency, or a partial report that omits an invoice.
- Historical rates retrieved later may be used if their effective dates meet
  this policy. This is an as-of valuation, not a reconstruction of what rate
  data was available at that historical moment.

### Selected provider and verified response mapping

Use [Frankfurter v2](https://frankfurter.dev/), restricted to its
[European Central Bank provider](https://api.frankfurter.dev/v2/providers/ecb).
Use `/v2/providers/ecb/rates`, not the default blended-provider endpoint.
The public API requires no API key. Provider metadata lists EUR, GBP, and USD,
with daily historical coverage starting January 4, 1999. Individual dates can
have no observation; these are reference rates, not live trading quotes.

Verification on December 4, 2026 used public currency/date queries only.
This historical request returned HTTP 200:

```text
https://api.frankfurter.dev/v2/providers/ecb/rates?date=2026-11-21&base=eur&quotes=usd
```

```json
[{"date":"2026-11-20","base":"EUR","quote":"USD","rate":1.099}]
```

The requested Saturday resolves to Friday's published rate. Map the response
without inversion:

| Contract field | Source or value |
|---|---|
| Requested as-of date | Request input: `2026-11-21` |
| Source currency | Response `base`: `EUR` |
| Target currency | Response `quote`: `USD` |
| Effective rate date | Response `date`: `2026-11-20` |
| `rate_to_usd` | Response `rate`, parsed as decimal text: `1.099` |
| Provider/source | Fixed endpoint identity: `Frankfurter v2 / ECB` |
| Retrieved at | Client-recorded timezone-aware UTC timestamp when fetched; not supplied by this response |

Thus EUR 100 converts to USD 109.90. A GBP-to-USD historical range query
also returned HTTP 200, including this observation:

```json
{"date":"2026-11-20","base":"GBP","quote":"USD","rate":1.3125}
```

Thus GBP 100 converts to USD 131.25. These observed values document response
mapping, not hardcoded production rates or replacements for fixed test fixtures.

For implementation, request the inclusive interval from `as_of - 7 days` to
`as_of`, using `from`, `to`, `base`, and `quotes=usd`. Validate each observation's
pair, date, and finite positive decimal rate; select the latest eligible date.
The probed GBP interval starting November 14 returned a November 13 observation
as well, so do not assume the server enforces the lower date bound. Enforce
both date bounds locally and never fall back to an undated/latest endpoint.
All report consumers reuse the resulting snapshot rather than fetching again.

### Provider errors and client timeout policy

The [official API documentation](https://frankfurter.dev/#errors) describes
JSON errors with HTTP 400 (invalid request), 404 (not found), and 422
(unprocessable request). A live invalid-currency probe returned HTTP 422:

```json
{"status":422,"message":"invalid currency: XYZ"}
```

A pre-coverage historical interval returned HTTP 200 with `[]`. HTTP success
alone therefore does not establish that a usable rate exists.

Request and fallback policy:

- Set explicit connect/read timeouts of 5 and 10 seconds respectively.
  These are client policies, not provider guarantees or a total wall-clock
  deadline. The public service has no uptime SLA and applies abuse rate limits.
- Check HTTP status before accepting JSON; handle HTTP failures, connection
  failures, timeouts, malformed JSON, and invalid or empty rate data explicitly.
- Do not automatically retry within a report run. Use eligible persistent
  cache with a visible fallback warning when available; otherwise fail clearly.
  Invalid request parameters must be corrected rather than hidden by fallback.
- Store only validated observations. Never overwrite valid cache with an error
  response, empty result, or invalid rate. Offline mode bypasses HTTP entirely.

Only successful historical lookups, a weekend lookup, an empty historical
result, and a 422 response were live-verified during provider selection.
HTTP failure, timeout, connection failure, and malformed-response handling
are covered by mocked adapter tests. Cache persistence, offline success/failure,
and explicit-refresh fallback also have deterministic tests.

### HTTP adapter

`fetch_exchange_rate(source_currency, as_of)` in `cashflow/fetchers.py` returns
one validated `ExchangeRate`: the latest eligible ECB observation for EUR or
GBP, quoted directly in USD per source unit. It requests the inclusive seven-day
lookback with connect/read timeouts of 5/10 seconds, checks HTTP status before
parsing JSON, and preserves numeric rate precision using `Decimal`.

Every observation must contain the requested currency pair, a valid
`YYYY-MM-DD` effective date, and a finite positive numeric rate. Missing,
boolean, quoted-string, zero, negative, and nonfinite rates are rejected.
Out-of-window observations are not eligible; conflicting rates for the same
eligible date are rejected rather than guessed. An empty response or no eligible
observation raises an error. Retrieval time is recorded separately in UTC.

USD returns a rate of exactly 1 with source `USD identity`, without HTTP.
Request failures and validation errors propagate; there are no automatic
retries, cache writes, or fallback in this adapter. The caller must explicitly
save a successfully returned observation with `save_exchange_rates([rate])`.
The CLI and dashboard call the adapter indirectly through controller rate
resolution, never independently.

### Cache resolution and offline behavior

`resolve_exchange_rate(ledger, source_currency, as_of, offline=False,
refresh=False)` in `cashflow/fetchers.py` returns a `RateResolution` containing
the rate, requested as-of date, origin (`identity`, `cache`, or `network`), and
an optional display-ready warning. `offline` and `refresh` are keyword-only.
The caller owns the ledger and must display any returned warning.

The maximum allowed rate age remains **seven calendar days**, inclusive, based
on effective date rather than retrieval time. Only the selected ECB provider
and requested currency pair are considered. No future-dated rate is eligible.

| Situation | Resolver behavior |
|---|---|
| USD | Return exactly 1 with identity provenance; no cache access or HTTP |
| Eligible cache, default online mode | Reuse the newest eligible saved observation without HTTP |
| Missing cache, online mode | Fetch, validate, persist, then return network provenance |
| Explicit `refresh=True`, online mode | Attempt HTTP even with eligible cache |
| Fetch fails with eligible cache | Log the failure at ERROR, log fallback at WARNING, and return the cached rate plus warning |
| Fetch fails without eligible cache | Log the failure and raise `ExchangeRateUnavailableError`; stop the report |
| `offline=True`, eligible cache | Return cached provenance without HTTP, even if refresh is also true |
| `offline=True`, no eligible cache | Log and raise `ExchangeRateUnavailableError` without attempting HTTP |

HTTP 400/422 and invalid request-configuration errors propagate instead of
being hidden by fallback. Ledger read/write failures also propagate; a failed cache write
does not produce a successful network result or a cached fallback. A successful
refresh returning an older observation never replaces a newer eligible rate
in the report; the resolver discloses that choice with a warning.

Cache-first reuse and failed-request fallback are intentionally distinct:
eligible cache avoids HTTP by default; fallback is normally reached during
an explicit refresh. There are no automatic retries or silent substitutes.
CLI/dashboard forecasts use this resolver through the shared controller.
Both interfaces expose offline/refresh controls and display the applied
snapshot through the shared `rate_descriptions` helper without rounding rates.

### Persistent rate storage

Opening a `Ledger` in its default writable mode adds an `exchange_rates` table
without changing existing invoice or expense records. Each observation is represented by `ExchangeRate`
in `cashflow/ledger.py`, with source/target currency, effective date, a finite
positive `Decimal` rate, provider, and a timezone-aware retrieval timestamp.

- `save_exchange_rates(rates)` saves a batch atomically. The unique key is
  `(source_currency, target_currency, effective_date, provider)`. Re-saving
  that key updates its rate and retrieval timestamp; a failed batch rolls
  back both updates and new observations.
- `read_exchange_rates(source_currency, target_currency, provider, start_date,
  end_date)` returns that pair/provider's observations within the inclusive
  date range, newest effective date first. No observations returns an empty
  list; invalid inputs or stored observations raise errors.
- Rates are stored as decimal text, not SQLite floating-point values.
  Retrieval timestamps are normalized to UTC. Each ledger connection
  registers `positive_decimal`, used by the table's SQLite CHECK constraint
  to reject invalid rates without losing decimal precision. External SQLite
  writers must register that function too; use the ledger methods for writes.
- Storage methods make no HTTP requests and do not choose fallback rates.
  The caller will apply the seven-day policy when selecting its read range.
  Cached rates alone do not make an otherwise empty cash ledger populated.

## Day 5 reminder contract

The eligibility rules, output shape, and fictional examples below are approved.
Local generation, the CLI reminder command, and Receivables drafting controls
are implemented.

`draft_reminder(invoice, as_of)` accepts an original `Invoice` and an explicit
Python `date`, returning a frozen `ReminderDraft` with `subject` and `body`.
Pass an invoice loaded from the ledger, not a USD-converted forecast copy.
Invalid selections raise `ValueError` for the calling interface to display;
unknown IDs must be rejected when selecting the original invoice. The shared
`DRAFT_NOTICE` constant supplies the separate draft-only label for interfaces.

```python
from datetime import date

from cashflow.assistant import DRAFT_NOTICE, draft_reminder
from cashflow.models import Invoice

invoice = Invoice(
    "INV-EUR-001", "Fictional Euro Studio", 100, date(2026, 11, 18),
    currency="EUR",
)
draft = draft_reminder(invoice, date(2026, 11, 20))
print(DRAFT_NOTICE)
print(draft.subject)
print(draft.body)
```

### CLI usage

Select an original invoice by ID and supply the as-of date:

```bash
python cli.py --db demo.db reminder \
  --invoice-id INV-001 --as-of 2026-12-09
python cli.py --db fx-demo.db reminder \
  --invoice-id FX-EUR-001 --as-of 2026-12-09
```

The command prints the draft-only notice, subject, and body using the shared
`draft_reminder` function. It is always local/offline: no `--offline` flag, API
key, or FX cache is needed. Foreign amounts retain their original denomination.
No message is sent.

Reminder lookup uses `Ledger(..., read_only=True)` and the parameterized
`get_invoice(invoice_id)` method. Paid invoices are loaded so they can be
rejected explicitly rather than mislabeled as unknown. Read-only mode requires
an existing database, skips schema creation/migration, and forbids database
writes; it cannot create a missing database or populate the rate cache.
Default writable ledger behavior for imports and financial reports is unchanged.

Unknown, paid, due-today, and future-due selections return exit code **1** with
a visible error and no partial draft. Missing required arguments or invalid
date formats return argparse exit code **2**. A valid draft returns **0**.

### Dashboard usage

Open **Receivables**, select an **Overdue invoice**, and review its original
amount/currency, customer, contractual due date, as-of date, and days overdue.
Click **Generate reminder draft** explicitly; selecting an invoice never
generates a draft automatically. The subject and body are selectable/copyable
text, with an optional **Download draft (.txt)** containing the draft-only notice.
Nothing is sent or saved to the ledger.

Drafts are invalidated when the selected invoice, resolved database path, as-of
date, or any stored invoice details change, including payment status or deletion.
Invalid inputs, empty databases, and operational failures also clear drafts.
Changing receipt delay, horizon, starting cash, or the history setting alone
does not change the draft. Returning to Receivables may require reselecting the
invoice and generating again; an old draft is never shown for a new selection.
The shared forecast still requires usable cached rates for foreign invoices
in offline mode; draft generation itself does not retrieve rates.

### Eligibility and source values

- Select a known invoice whose stored status is `unpaid` and whose contractual
  due date is strictly before the explicit as-of date.
- Calculate `days_overdue = (as_of - due_date).days`; it must be positive.
  Due-today, future-due, paid, and unknown invoices produce an explicit error
  and no draft, not an empty or partially populated successful result.
- Eligibility reflects current stored status, not historical status
  reconstruction. A paid invoice is ineligible even for an earlier as-of date.
- Use invoice ID, customer, contractual due date, original stored amount,
  original currency, and as-of date. Supported currencies remain USD, EUR,
  and GBP, displayed as uppercase codes.
- Promised receipt dates, payment-history estimates, and receipt-delay
  scenarios must not affect eligibility, days overdue, or wording.
- Never use converted USD equivalents for foreign invoice face values.
  Format the original stored amount in fixed-point notation with at least two
  decimal places, preserving additional precision when present. For example,
  USD `0.005` remains `USD 0.005`, not `USD 0.01` or `USD 0.00`.
- Drafting is deterministic and local, requires no HTTP request, API key, or
  exchange-rate cache, and changes no invoice, expense, or rate records.

### Output and wording

Return two non-empty plain-text strings: `subject` and `body`. Both interfaces
must separately display the exact notice **Draft only — not sent.** The notice
is not part of the email subject or body. Human review is required; generation
never sends a message.

Subject:

```text
Payment reminder: invoice {invoice_id}
```

Body:

```text
Hello {customer},

Our records show invoice {invoice_id} for {currency} {original_amount}, due on {due_date}, remains unpaid as of {as_of} ({days_overdue} {day_or_days} overdue).

Could you confirm the expected payment date? If payment has already been made, please disregard this reminder.

Thank you.
```

Dates use `YYYY-MM-DD`. Use `day` for one overdue day and `days` otherwise.
Do not invent fees, payment instructions, commitments, contact information,
or sender details. Identical original invoice details and as-of dates must
produce identical subject/body text in the CLI and dashboard.

### Approved fictional examples

All three examples use as-of **2026-11-20** and stored status `unpaid`.
Each is shown under the separate **Draft only — not sent.** notice.

**USD**

```text
Subject: Payment reminder: invoice INV-USD-001

Hello Fictional Harbor Co,

Our records show invoice INV-USD-001 for USD 100.00, due on 2026-11-19, remains unpaid as of 2026-11-20 (1 day overdue).

Could you confirm the expected payment date? If payment has already been made, please disregard this reminder.

Thank you.
```

**EUR**

```text
Subject: Payment reminder: invoice INV-EUR-001

Hello Fictional Euro Studio,

Our records show invoice INV-EUR-001 for EUR 100.00, due on 2026-11-18, remains unpaid as of 2026-11-20 (2 days overdue).

Could you confirm the expected payment date? If payment has already been made, please disregard this reminder.

Thank you.
```

**GBP**

```text
Subject: Payment reminder: invoice INV-GBP-001

Hello Fictional Sterling Supplies,

Our records show invoice INV-GBP-001 for GBP 80.00, due on 2026-11-17, remains unpaid as of 2026-11-20 (3 days overdue).

Could you confirm the expected payment date? If payment has already been made, please disregard this reminder.

Thank you.
```

These are specification examples, not records imported automatically.
Implementation tests must cover these exact outputs, ineligible selections,
original-value preservation, and independence from forecast timing and FX.

## Local files

The default database is `cashflow.db` in the folder where you launch the app.
The dashboard shows its full path; use that same path with CLI `--db` to share
data. The database's parent folder must already exist.

Logs are created automatically in `logs/cashflow.log`. Errors are visible in
the terminal or dashboard. Databases, logs, and `.venv/` are ignored by Git.

## Run the tests

```bash
python -m pytest -q
```

Tests cover calculations, imports, persistence, CLI errors, dashboard controls,
and matching rendered results across both interfaces. They use temporary
databases and need no external API or running Streamlit server.
HTTP is blocked by default in the test process; fetching tests explicitly
mock responses or failures. The deterministic FX acceptance fixture verifies
USD 1,000 + (EUR 100 x 1.10) - USD 50 = **USD 1,060**. Delaying the receipt
beyond the horizon yields **USD 950**, with the excluded invoice disclosed
as **EUR 100 / USD 110**. These outcomes, USD overdue totals, unchanged original
invoices, and CLI/dashboard parity use mocked-online and persisted-offline paths.

Reminder regressions cover exact USD/EUR/GBP wording, original amount precision,
paid/unknown/due-today rejection, explicit generation, source-bound draft
invalidation, and receipt-delay independence. Direct CLI/dashboard reminder
parity tests also verify unchanged forecast tables, charts, metrics, aging,
customer totals, and database bytes, with HTTP blocked.

Run local drafting and related CLI, dashboard, and storage regressions:

```bash
python -m pytest -q \
  tests/test_assistant.py tests/test_cli.py tests/test_dashboard.py tests/test_rules.py
```

Run just the deterministic FX acceptance cases without internet access:

```bash
python -m pytest -q \
  tests/test_controller.py::test_exact_fx_calculation_online_and_offline_survives_reopen \
  tests/test_cli.py::test_exact_fx_cli_dashboard_parity_with_same_persisted_snapshot
```
