"""CSV validation and SQLite persistence for cash items and exchange rates."""

import csv
import logging
import math
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

from cashflow.models import CashItem, Expense, Invoice


logger = logging.getLogger(__name__)

SUPPORTED_CURRENCIES = ("USD", "EUR", "GBP")

INVOICE_COLUMNS = (
    "invoice_id", "customer", "amount", "currency", "issue_date", "due_date",
    "status", "paid_date", "expected_payment_date",
)
EXPENSE_COLUMNS = (
    "expense_id", "category", "amount", "due_date", "status", "description",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    invoice_id TEXT PRIMARY KEY NOT NULL,
    customer TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0),
    currency TEXT NOT NULL,
    issue_date TEXT,
    due_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('paid', 'unpaid')),
    paid_date TEXT,
    expected_payment_date TEXT
);
CREATE TABLE IF NOT EXISTS expenses (
    expense_id TEXT PRIMARY KEY NOT NULL,
    category TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0),
    due_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('paid', 'unpaid')),
    description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exchange_rates (
    source_currency TEXT NOT NULL CHECK (source_currency IN ('USD', 'EUR', 'GBP')),
    target_currency TEXT NOT NULL CHECK (target_currency = 'USD'),
    effective_date TEXT NOT NULL,
    rate_to_usd TEXT NOT NULL CHECK (positive_decimal(rate_to_usd)),
    provider TEXT NOT NULL CHECK (length(trim(provider)) > 0 AND provider = trim(provider)),
    retrieved_at TEXT NOT NULL,
    PRIMARY KEY (source_currency, target_currency, effective_date, provider)
);
"""


def _positive_decimal(value: object) -> int:
    """SQLite CHECK predicate that validates decimal text without float coercion."""
    if not isinstance(value, str):
        return 0
    try:
        rate = Decimal(value)
    except InvalidOperation:
        return 0
    return int(rate.is_finite() and rate > 0)


def _validate_rate_key(
    source_currency: str, target_currency: str, provider: str,
) -> None:
    if source_currency not in SUPPORTED_CURRENCIES or target_currency != "USD":
        raise ValueError("exchange rates require a USD, EUR, or GBP source and USD target")
    if not isinstance(provider, str) or not provider.strip() or provider != provider.strip():
        raise ValueError("provider must be non-empty text without surrounding whitespace")


def _validate_rate_date(value: date, name: str) -> None:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError(f"{name} must be a Python date")


@dataclass(frozen=True)
class ExchangeRate:
    """One published observation; rate_to_usd is USD per source-currency unit."""

    source_currency: str
    target_currency: str
    effective_date: date
    rate_to_usd: Decimal
    provider: str
    retrieved_at: datetime

    def __post_init__(self) -> None:
        _validate_rate_key(self.source_currency, self.target_currency, self.provider)
        _validate_rate_date(self.effective_date, "effective_date")
        if (
            not isinstance(self.rate_to_usd, Decimal)
            or not _positive_decimal(str(self.rate_to_usd))
        ):
            raise ValueError("rate_to_usd must be a finite positive Decimal")
        if self.source_currency == "USD" and self.rate_to_usd != 1:
            raise ValueError("USD rate_to_usd must equal 1")
        if (
            not isinstance(self.retrieved_at, datetime)
            or self.retrieved_at.utcoffset() is None
        ):
            raise ValueError("retrieved_at must be a timezone-aware datetime")


def _required(row: dict[str, str], field: str) -> str:
    value = row[field]
    if not value:
        raise ValueError(f"{field} is required")
    return value


def _parse_date(value: str, field: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid YYYY-MM-DD date") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must use YYYY-MM-DD format")
    return parsed


def _make_item(row: dict[str, str], kind: str) -> CashItem:
    amount = float(_required(row, "amount"))
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("amount must be a finite positive number")
    due = _parse_date(_required(row, "due_date"), "due_date")
    status = _required(row, "status")
    if status not in ("paid", "unpaid"):
        raise ValueError("status must be 'paid' or 'unpaid'")

    if kind == "expense":
        return Expense(
            row["expense_id"], _required(row, "category"), amount, due,
            status=status, description=row["description"],
        )

    customer = _required(row, "customer")
    currency = _required(row, "currency").upper()
    if currency not in SUPPORTED_CURRENCIES:
        raise ValueError(
            f"unsupported currency {currency}; supported currencies: "
            f"{', '.join(SUPPORTED_CURRENCIES)}"
        )
    issue = _parse_date(_required(row, "issue_date"), "issue_date")
    paid = _parse_date(row["paid_date"], "paid_date") if row["paid_date"] else None
    expected = (
        _parse_date(row["expected_payment_date"], "expected_payment_date")
        if row["expected_payment_date"] else None
    )
    if due < issue:
        raise ValueError("due_date cannot precede issue_date")
    if paid is not None and paid < issue:
        raise ValueError("paid_date cannot precede issue_date")
    if expected is not None and expected < issue:
        raise ValueError("expected_payment_date cannot precede issue_date")
    if status == "paid" and paid is None:
        raise ValueError("paid invoices require paid_date")
    if status == "unpaid" and paid is not None:
        raise ValueError("unpaid invoices cannot have paid_date")

    return Invoice(
        row["invoice_id"], customer, amount, due, status=status,
        currency=currency, issue_date=issue, paid_date=paid, expected_date=expected,
    )


def load_csv(path: str | Path, kind: str) -> tuple[list[CashItem], list[str]]:
    """Load invoice or expense CSVs, returning accepted items and row warnings.

    All columns in INVOICE_COLUMNS or EXPENSE_COLUMNS must be present. Values
    are stripped of surrounding whitespace. Invoice paid/expected dates and
    expense descriptions may be blank; all other schema values are required.
    Dates use YYYY-MM-DD. Invoice currency is normalized to uppercase and must
    be USD, EUR, or GBP; expenses remain USD. Amounts stay in their original
    currency. Loading makes no HTTP requests and requires no exchange rates.
    Paid invoices require a paid date; unpaid invoices must leave it blank.

    Duplicate IDs are rejected only after an earlier row was accepted.
    Data records are numbered from 2. Each rejected row is logged once.
    Invalid kind/headers raise ValueError; file and CSV parsing errors propagate.
    """
    if kind not in ("invoice", "expense"):
        raise ValueError("kind must be 'invoice' or 'expense'")

    columns = INVOICE_COLUMNS if kind == "invoice" else EXPENSE_COLUMNS
    id_column = columns[0]
    items: list[CashItem] = []
    warnings: list[str] = []
    seen: set[str] = set()

    with open(path, newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source, strict=True)
        headers = reader.fieldnames
        if headers is None:
            raise ValueError("CSV is missing its header row")
        missing = sorted(set(columns) - set(headers))
        if missing:
            raise ValueError(f"CSV is missing required columns: {', '.join(missing)}")
        if len(headers) != len(set(headers)):
            raise ValueError("CSV contains duplicate column headers")

        for line_no, raw in enumerate(reader, start=2):
            item_id = (raw.get(id_column) or "").strip()
            try:
                if None in raw or any(value is None for value in raw.values()):
                    raise ValueError("row has a different number of values than headers")
                row = {field: raw[field].strip() for field in columns}
                _required(row, id_column)
                if item_id in seen:
                    raise ValueError(f"duplicate id {item_id}")
                item = _make_item(row, kind)
            except ValueError as exc:
                warning = f"row {line_no} ({item_id or 'missing id'}): {exc}"
                warnings.append(warning)
                logger.warning("%s", warning)
                continue

            seen.add(item_id)
            items.append(item)

    return items, warnings


def _invoice_from_row(row: sqlite3.Row) -> Invoice:
    return Invoice(
        row["invoice_id"], row["customer"], row["amount"],
        date.fromisoformat(row["due_date"]), status=row["status"],
        currency=row["currency"],
        issue_date=(
            date.fromisoformat(row["issue_date"])
            if row["issue_date"] is not None else None
        ),
        paid_date=(
            date.fromisoformat(row["paid_date"])
            if row["paid_date"] is not None else None
        ),
        expected_date=(
            date.fromisoformat(row["expected_payment_date"])
            if row["expected_payment_date"] is not None else None
        ),
    )


class Ledger:
    """Persist cash items; callers must close the ledger when finished.

    Saving an existing ID replaces all its fields within its invoice or expense
    table. Each save_items call is one transaction; failures propagate after
    rollback. Dates are stored as ISO text, with absent optional dates as NULL.
    """

    def __init__(
        self, db_path: str | Path = "cashflow.db", *, read_only: bool = False,
    ) -> None:
        """Read-only connections require an existing database and skip schema setup."""
        if read_only:
            uri = Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True)
        else:
            self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.create_function("positive_decimal", 1, _positive_decimal, deterministic=True)
            if not read_only:
                self.conn.executescript(SCHEMA)
        except sqlite3.Error:
            self.conn.close()
            raise

    def save_items(self, items: Iterable[CashItem]) -> None:
        """Atomically insert/replace invoices and expenses, rejecting other types."""
        with self.conn:
            for item in items:
                if isinstance(item, Invoice):
                    self.conn.execute(
                        """
                        INSERT OR REPLACE INTO invoices (
                            invoice_id, customer, amount, currency, issue_date,
                            due_date, status, paid_date, expected_payment_date
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item.get_id(), item.customer, item.get_amount(),
                            item.currency,
                            (
                                item.issue_date.isoformat()
                                if item.issue_date is not None else None
                            ),
                            item.get_due_date().isoformat(), item.get_status(),
                            (
                                item.paid_date.isoformat()
                                if item.paid_date is not None else None
                            ),
                            (
                                item.expected_date.isoformat()
                                if item.expected_date is not None else None
                            ),
                        ),
                    )
                elif isinstance(item, Expense):
                    self.conn.execute(
                        """
                        INSERT OR REPLACE INTO expenses (
                            expense_id, category, amount, due_date, status, description
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item.get_id(), item.category, item.get_amount(),
                            item.get_due_date().isoformat(), item.get_status(),
                            item.description,
                        ),
                    )
                else:
                    raise TypeError("save_items accepts only Invoice or Expense objects")

    def save_exchange_rates(self, rates: Iterable[ExchangeRate]) -> None:
        """Atomically upsert observations, preserving exact decimal text.

        The key is currency pair, effective date, and provider. Saving the same
        key updates its rate and retrieval time; any batch failure rolls back
        both updates and new observations. Retrieval timestamps are stored in UTC.
        """
        with self.conn:
            for rate in rates:
                if not isinstance(rate, ExchangeRate):
                    raise TypeError("save_exchange_rates accepts only ExchangeRate objects")
                self.conn.execute(
                    """
                    INSERT INTO exchange_rates (
                        source_currency, target_currency, effective_date,
                        rate_to_usd, provider, retrieved_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (source_currency, target_currency, effective_date, provider)
                    DO UPDATE SET rate_to_usd = excluded.rate_to_usd,
                                  retrieved_at = excluded.retrieved_at
                    """,
                    (
                        rate.source_currency, rate.target_currency,
                        rate.effective_date.isoformat(), str(rate.rate_to_usd),
                        rate.provider,
                        rate.retrieved_at.astimezone(timezone.utc).isoformat(),
                    ),
                )

    def read_exchange_rates(
        self,
        source_currency: str,
        target_currency: str,
        provider: str,
        start_date: date,
        end_date: date,
    ) -> list[ExchangeRate]:
        """Read one provider/pair in an inclusive range, newest effective date first.

        Missing observations return an empty list. Eligibility, fetching, and
        fallback decisions belong to the caller; no HTTP requests are made here.
        Invalid stored observations raise rather than becoming usable cache.
        """
        _validate_rate_key(source_currency, target_currency, provider)
        _validate_rate_date(start_date, "start_date")
        _validate_rate_date(end_date, "end_date")
        if start_date > end_date:
            raise ValueError("start_date cannot follow end_date")
        rows = self.conn.execute(
            """
            SELECT source_currency, target_currency, effective_date,
                   rate_to_usd, provider, retrieved_at
            FROM exchange_rates
            WHERE source_currency = ? AND target_currency = ? AND provider = ?
                  AND effective_date BETWEEN ? AND ?
            ORDER BY effective_date DESC
            """,
            (
                source_currency, target_currency, provider,
                start_date.isoformat(), end_date.isoformat(),
            ),
        )
        return [
            ExchangeRate(
                source_currency=row["source_currency"],
                target_currency=row["target_currency"],
                effective_date=date.fromisoformat(row["effective_date"]),
                rate_to_usd=Decimal(row["rate_to_usd"]),
                provider=row["provider"],
                retrieved_at=datetime.fromisoformat(row["retrieved_at"]),
            )
            for row in rows
        ]

    def get_invoice(self, invoice_id: str) -> Invoice | None:
        """Load original invoice details, including paid records; None means not found."""
        row = self.conn.execute(
            "SELECT * FROM invoices WHERE invoice_id = ?",
            (invoice_id,),
        ).fetchone()
        return _invoice_from_row(row) if row is not None else None

    def open_items(self, as_of: date) -> list[CashItem]:
        """Return all unpaid items, including past-due and future obligations.

        as_of is the caller's forecast reference, not a due-date cutoff.
        This method reflects stored status, not historical payment reconstruction.
        """
        items: list[CashItem] = []
        invoices = self.conn.execute(
            "SELECT * FROM invoices WHERE status = ? ORDER BY invoice_id",
            ("unpaid",),
        )
        for row in invoices:
            items.append(_invoice_from_row(row))
        expenses = self.conn.execute(
            "SELECT * FROM expenses WHERE status = ? ORDER BY expense_id",
            ("unpaid",),
        )
        for row in expenses:
            items.append(
                Expense(
                    row["expense_id"], row["category"], row["amount"],
                    date.fromisoformat(row["due_date"]), status=row["status"],
                    description=row["description"],
                )
            )
        return items

    def invoices_df(self) -> pd.DataFrame:
        """Return all invoices, including paid history, with parsed date columns."""
        return pd.read_sql_query(
            "SELECT * FROM invoices ORDER BY invoice_id",
            self.conn,
            parse_dates=[
                "issue_date", "due_date", "paid_date", "expected_payment_date",
            ],
        )

    def overdue_by_customer(self, as_of: date) -> pd.DataFrame:
        """Return USD overdue invoice counts and amounts by customer.

        Reject overdue non-USD invoices rather than combining currencies. This
        is based on stored status, not a reconstruction of past status.
        """
        result = pd.read_sql_query(
            """
            SELECT customer, COUNT(*) AS open_invoices, SUM(amount) AS owed,
                   SUM(CASE WHEN UPPER(currency) != 'USD' THEN 1 ELSE 0 END)
                       AS non_usd_count
            FROM invoices
            WHERE status = 'unpaid' AND due_date < :as_of
            GROUP BY customer
            ORDER BY owed DESC, customer ASC
            """,
            self.conn,
            params={"as_of": as_of.isoformat()},
        )
        if (result["non_usd_count"] > 0).any():
            raise ValueError(
                "cannot calculate overdue totals: non-USD invoices require conversion"
            )
        return result.drop(columns="non_usd_count")

    def is_empty(self) -> bool:
        """Return whether both tables lack records, including paid items."""
        row = self.conn.execute(
            "SELECT EXISTS(SELECT 1 FROM invoices) OR EXISTS(SELECT 1 FROM expenses)"
        ).fetchone()
        return not bool(row[0])

    def close(self) -> None:
        self.conn.close()