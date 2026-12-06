"""Terminal interface for CSV imports, overdue reports, forecasts, and reminder drafts."""

import argparse
import csv
import logging
import sqlite3
import sys
from contextlib import closing
from datetime import date

import pandas as pd

from cashflow.assistant import DRAFT_NOTICE, draft_reminder
from cashflow.controller import (
    ForecastResult, InvoiceConversion, OverdueResult, item_disclosures,
    overdue_report, rate_descriptions, run,
)
from cashflow.forecast import ForecastSummary
from cashflow.ledger import Ledger, load_csv
from cashflow.logging_config import configure_logging
from cashflow.models import CashItem


logger = logging.getLogger(__name__)


def _parse_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must use valid YYYY-MM-DD format") from exc
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD format")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="cashflow.db", help="SQLite database path")
    commands = parser.add_subparsers(dest="command", required=True)

    importer = commands.add_parser("import", help="Import invoice and/or expense CSVs")
    importer.add_argument("--invoices", help="Invoice CSV path")
    importer.add_argument("--expenses", help="Expense CSV path")

    aging = commands.add_parser("overdue", help="Show unpaid invoice aging and totals")
    aging.add_argument("--as-of", type=_parse_date, required=True)

    reminder = commands.add_parser("reminder", help="Draft an overdue invoice reminder; never send it")
    reminder.add_argument("--invoice-id", required=True, help="Original invoice ID")
    reminder.add_argument("--as-of", type=_parse_date, required=True)

    forecast = commands.add_parser("forecast", help="Show a cash forecast and baseline")
    forecast.add_argument("--as-of", type=_parse_date, required=True)
    forecast.add_argument("--cash", type=float, required=True, help="Starting cash in USD")
    forecast.add_argument("--days", type=int, default=30, help="Horizon, including day 0")
    forecast.add_argument("--delay", type=int, default=0, help="Additional receipt delay")
    forecast.add_argument("--no-history", action="store_true", help="Use stored dates only")
    for report in (aging, forecast):
        report.add_argument(
            "--offline", action="store_true",
            help="Use eligible cached rates only; never attempt HTTP",
        )
        report.add_argument(
            "--refresh-rates", action="store_true",
            help="Fetch rates even when cached; ignored in offline mode",
        )
    return parser


def _print_table(title: str, frame: pd.DataFrame) -> None:
    print(f"\n{title}")
    print(
        "None" if frame.empty else frame.to_string(
            index=False, float_format=lambda value: f"{value:,.2f}"
        )
    )


def _print_summary(title: str, result: ForecastSummary) -> None:
    print(f"\n{title}")
    print(f"Ending cash: USD {result['end']:,.2f}")
    print(f"Minimum cash: USD {result['min']:,.2f} on {result['min_date'].isoformat()}")
    first_negative = result["first_negative_date"]
    print(
        "First negative date: "
        + (first_negative.isoformat() if first_negative else "None within forecast")
    )


def _print_items(
    title: str, items: list[CashItem], conversions: dict[str, InvoiceConversion],
) -> None:
    print(f"\n{title}")
    if not items:
        print("None")
    for row in item_disclosures(items, conversions):
        if row.original_currency.strip().upper() != "USD":
            print(
                f"{row.item_id}: {row.original_currency} {row.original_amount:,.2f} "
                f"(USD {row.signed_amount_usd:,.2f})"
            )
        else:
            print(f"{row.item_id}: USD {row.signed_amount_usd:,.2f}")


def _print_rates(result: OverdueResult) -> None:
    mode = (
        "offline (HTTP disabled)" if result["offline"] else
        "online (refresh requested)" if result["refresh_rates"] else "online (cache-first)"
    )
    print(f"Reporting currency: {result['reporting_currency']} | Rate mode: {mode}")
    print(f"Rate snapshot as-of: {result['as_of'].isoformat()} (USD per source unit)")
    descriptions = rate_descriptions(result["rate_snapshot"])
    for description in descriptions:
        print(description)
    if not descriptions:
        print("No invoice conversion rates required; cash and expenses are USD.")
    for warning in result["warnings"]:
        print(f"Warning: {warning}")


def _print_forecast(result: ForecastResult) -> None:
    history = "on" if result["use_history"] else "off"
    print(
        f"As of {result['as_of'].isoformat()} | cash USD {result['cash']:,.2f} | "
        f"horizon {result['days']} days (inclusive) | delay {result['delay']} days | "
        f"history {history}"
    )
    _print_rates(result)
    _print_summary("Selected scenario", result["summary"])
    _print_summary("Baseline (delay 0, same history setting)", result["baseline_summary"])
    _print_table("Daily forecast (USD)", result["forecast"])
    _print_table("Overdue invoices", result["overdue_invoices"])
    _print_table("Overdue totals by customer (USD)", result["overdue_by_customer"])
    _print_items(
        "Before-window receipts (excluded)", result["before_window"], result["invoice_conversions"],
    )
    _print_items(
        "Beyond-window items (excluded)", result["beyond_window"], result["invoice_conversions"],
    )
    _print_items(
        "Overdue expenses (already included on day 0)", list(result["overdue_expenses"]),
        result["invoice_conversions"],
    )


def main(argv: list[str] | None = None) -> int:
    """Run a command; return 1 for operational errors and 0 for success.

    argparse exits with 2 for usage errors. Row-level import rejections are
    logged as warnings; accepted rows are saved together in one transaction.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "import" and not (args.invoices or args.expenses):
        parser.error("import requires --invoices and/or --expenses")
    try:
        configure_logging()
    except OSError as exc:
        print(f"Error: cannot configure logging: {exc}", file=sys.stderr)
        return 1

    try:
        logger.info("Starting %s command", args.command)
        if args.command == "import":
            items: list[CashItem] = []
            counts: list[tuple[str, int, int]] = []
            for kind, path in (("invoice", args.invoices), ("expense", args.expenses)):
                if path:
                    accepted, warnings = load_csv(path, kind)
                    items.extend(accepted)
                    counts.append((kind, len(accepted), len(warnings)))
            with closing(Ledger(args.db)) as ledger:
                ledger.save_items(items)
            for kind, accepted_count, rejected_count in counts:
                print(
                    f"{kind.capitalize()} import: {accepted_count} accepted, "
                    f"{rejected_count} rejected"
                )
        else:
            with closing(Ledger(args.db, read_only=args.command == "reminder")) as ledger:
                if args.command == "overdue":
                    result = overdue_report(
                        ledger, args.as_of, offline=args.offline,
                        refresh_rates=args.refresh_rates,
                    )
                    print(f"Overdue invoices as of {args.as_of.isoformat()} (reporting currency USD)")
                    _print_rates(result)
                    _print_table("Invoice aging", result["overdue_invoices"])
                    _print_table("Totals by customer (USD)", result["overdue_by_customer"])
                elif args.command == "reminder":
                    invoice = ledger.get_invoice(args.invoice_id)
                    if invoice is None:
                        raise ValueError(f"Unknown invoice ID: {args.invoice_id}")
                    draft = draft_reminder(invoice, args.as_of)
                    print(DRAFT_NOTICE)
                    print(f"Subject: {draft.subject}\n")
                    print(draft.body)
                else:
                    result = run(
                        ledger, args.cash, args.as_of, days=args.days,
                        delay=args.delay, use_history=not args.no_history,
                        offline=args.offline, refresh_rates=args.refresh_rates,
                    )
                    _print_forecast(result)
    except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
            pd.errors.DatabaseError) as exc:
        logger.error("Error: %s", exc)
        return 1
    logger.info("%s command completed", args.command)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())