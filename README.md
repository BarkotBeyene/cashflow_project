# Cash Flow Clarity

A local cash-flow app for importing invoices and expenses, forecasting daily
cash, and seeing which payments are overdue. **USD only.**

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
