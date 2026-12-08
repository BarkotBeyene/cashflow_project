"""Explicit browser imports and settings, independent of forecast availability."""

import csv
import hashlib
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import pandas as pd
import streamlit as st

from cashflow import controller, ledger as ledger_store
from cashflow.models import CashItem
from ui.formatting import format_date
from ui.shared import _show_rates
from ui.state import clear_reminder, invalidate_reminder_context, reset_date_zoom


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CsvUpload:
    kind: Literal["invoice", "expense"]
    name: str
    content: bytes


@dataclass(frozen=True)
class ImportCount:
    kind: str
    name: str
    accepted: int
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class ImportSummary:
    database: Path
    files: tuple[ImportCount, ...]


def upload_signature(uploads: tuple[CsvUpload, ...]) -> tuple[tuple[str, str, str], ...]:
    return tuple(
        (upload.kind, upload.name, hashlib.sha256(upload.content).hexdigest())
        for upload in uploads
    )


def import_csvs(database: Path, uploads: tuple[CsvUpload, ...]) -> ImportSummary:
    """Parse the entire batch before opening the ledger, as the CLI does."""
    if not uploads:
        raise ValueError("Choose at least one invoice or expense CSV.")
    items: list[CashItem] = []
    counts: list[ImportCount] = []
    with TemporaryDirectory(prefix="cfc-import-") as directory:
        for index, upload in enumerate(uploads):
            path = Path(directory) / f"{index}.csv"
            path.write_bytes(upload.content)
            accepted, warnings = ledger_store.load_csv(path, upload.kind)
            items.extend(accepted)
            counts.append(ImportCount(upload.kind, upload.name, len(accepted), tuple(warnings)))
    with closing(ledger_store.Ledger(database)) as ledger:
        ledger.save_items(items)
    return ImportSummary(database.resolve(), tuple(counts))


def csv_template(columns: tuple[str, ...]) -> str:
    output = StringIO(newline="")
    csv.writer(output).writerow(columns)
    return output.getvalue()


def _submit_import(
    database: Path, uploads: tuple[CsvUpload, ...],
    context: tuple[Path, tuple[tuple[str, str, str], ...]],
) -> None:
    st.session_state.pop("import_summary", None)
    st.session_state.pop("import_context", None)
    summary = import_csvs(database, uploads)
    clear_reminder()
    st.session_state["reminder_selection"] = None
    st.session_state.pop("reminder_invoice", None)
    reset_date_zoom()
    st.session_state["import_summary"] = summary
    st.session_state["import_context"] = context
    logger.info("Browser CSV import completed")


def _refresh_rates(database: Path) -> None:
    as_of = st.session_state["as_of"]
    cash, days = st.session_state["cash"], st.session_state["days"]
    if not isinstance(as_of, date) or cash is None or days is None:
        raise ValueError("Choose opening cash, a start date, and a horizon on Cash forecast.")
    with closing(ledger_store.Ledger(database)) as ledger:
        result = controller.run(
            ledger, float(cash), as_of, days=int(days),
            delay=st.session_state["delay"], use_history=st.session_state["use_history"],
            offline=st.session_state["offline"], refresh_rates=True,
        )
    st.success(f"Exchange-rate check completed for {format_date(as_of)}.")
    for warning in result["warnings"]:
        st.warning(warning)
    with st.expander("Details: exchange rates used", expanded=True):
        _show_rates(result)


def render_data_settings() -> None:
    st.info(
        "Manage data here even if the database is empty or a forecast cannot load. "
        "Nothing is imported or refreshed just by opening this page."
    )
    with st.container(border=True):
        st.subheader("Database and exchange rates")
        db_path = st.text_input(
            "Database location", key="db_path", persist_state="session",
            help="A relative or absolute SQLite path on the computer running this app.",
        )
        database: Path | None = None
        try:
            if not db_path.strip():
                raise ValueError("Enter a database location.")
            database = Path(db_path.strip()).expanduser().resolve()
            with st.expander("Details: database location"):
                st.text(str(database))
            invalidate_reminder_context(database, st.session_state["as_of"])
        except (OSError, ValueError) as exc:
            clear_reminder()
            logger.error("Invalid database location: %s", exc)
            st.error(f"Unable to use this database location: {exc}")
        offline = st.toggle(
            "Use saved exchange rates only", key="offline", persist_state="session",
            help="Never attempt HTTP. Foreign invoices need cached rates no more than seven days old.",
        )
        st.caption(
            "Refresh uses the selected forecast start date and existing controller rules. "
            "It runs once per click; later navigation and input changes do not request another refresh."
        )
        if st.button(
            "Refresh exchange rates", key="refresh_rates",
            disabled=offline or database is None or not st.session_state["logging_ready"],
        ):
            try:
                if database is not None:
                    _refresh_rates(database)
            except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
                    pd.errors.DatabaseError) as exc:
                logger.error("Exchange-rate refresh failed: %s", exc)
                st.error(f"Unable to refresh exchange rates: {exc}")

    st.subheader("CSV templates and required values")
    invoice, expense = st.columns(2)
    with invoice:
        st.download_button(
            "Download invoice template", csv_template(ledger_store.INVOICE_COLUMNS),
            file_name="invoice_template.csv", mime="text/csv", on_click="ignore",
        )
    with expense:
        st.download_button(
            "Download expense template", csv_template(ledger_store.EXPENSE_COLUMNS),
            file_name="expense_template.csv", mime="text/csv", on_click="ignore",
        )
    st.markdown("""
- Keep **all template headers**, including optional-value columns. Save as UTF-8 CSV;
  a UTF-8 BOM is supported. Dates must use **YYYY-MM-DD**.
- Every row needs a nonblank ID, a finite positive amount, a due date, and status
  **paid** or **unpaid**. Invoices also need customer, currency, and issue date;
  expenses need category. Expense description may be blank.
- Invoice currencies are **USD, EUR, GBP** (case-insensitive); expenses are **USD**.
  Imports need no exchange rates or internet, even for EUR/GBP.
- Invoice **paid_date** is required for paid invoices and must be blank for unpaid
  invoices. **expected_payment_date** is optional. Due, paid, and expected dates
  cannot precede the issue date.
""")
    st.subheader("Import your CSV files")
    st.warning(
        "Duplicate handling: the first accepted ID in each file wins; later duplicate IDs "
        "are skipped. An accepted ID already in this database replaces all fields of that "
        "invoice or expense. Unrelated records remain. Back up your database before replacing data."
    )
    st.caption(
        "All supplied files are parsed before one save transaction. Invalid rows are skipped; "
        "a file/header/encoding/CSV error aborts the whole batch. A database error rolls back "
        "the save. Imported counts mean accepted rows, not necessarily newly inserted records."
    )
    invoice_upload = st.file_uploader("Invoice CSV", type=["csv"], key="invoice_upload")
    expense_upload = st.file_uploader("Expense CSV", type=["csv"], key="expense_upload")
    uploads: list[CsvUpload] = []
    if invoice_upload is not None:
        uploads.append(CsvUpload("invoice", invoice_upload.name, invoice_upload.getvalue()))
    if expense_upload is not None:
        uploads.append(CsvUpload("expense", expense_upload.name, expense_upload.getvalue()))
    signature = upload_signature(tuple(uploads))
    context = (database, signature)
    if st.session_state.get("import_context") != context:
        st.session_state.pop("import_summary", None)
        st.session_state.pop("import_context", None)
    if st.button(
        "Import CSV files", key="import_csvs", type="primary",
        disabled=not uploads or database is None or not st.session_state["logging_ready"],
    ):
        try:
            if database is not None:
                _submit_import(database, tuple(uploads), (database, signature))
        except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
                pd.errors.DatabaseError) as exc:
            logger.error("Browser CSV import failed: %s", exc)
            st.error(f"Import failed; no rows were saved: {exc}")

    st.subheader("Try fictional demo data")
    st.caption(
        "Explicitly import the richer USD demo: 10 invoices and 5 expenses, including "
        "payment history, promised dates, and overdue bills. Matching IDs are replaced; "
        "other records remain. Clear uploaded files first to choose this separate action."
    )
    if st.button(
        "Import fictional demo data", key="import_demo",
        disabled=bool(uploads) or database is None or not st.session_state["logging_ready"],
    ):
        st.session_state.pop("import_summary", None)
        try:
            data = Path(__file__).resolve().parents[1] / "data"
            demo = (
                CsvUpload("invoice", "invoices.csv (fictional demo)", (data / "invoices.csv").read_bytes()),
                CsvUpload("expense", "expenses.csv (fictional demo)", (data / "expenses.csv").read_bytes()),
            )
            if database is not None:
                _submit_import(database, demo, (database, signature))
        except (OSError, UnicodeError, csv.Error, ValueError, sqlite3.Error,
                pd.errors.DatabaseError) as exc:
            logger.error("Fictional demo import failed: %s", exc)
            st.error(f"Demo import failed; no rows were saved: {exc}")

    summary: ImportSummary | None = st.session_state.get("import_summary")
    if summary is not None:
        if any(count.accepted for count in summary.files):
            st.success("Import completed. Accepted rows were saved.")
        else:
            st.warning("Import finished with no accepted rows; no records were changed.")
        st.caption(f"Database file: {summary.database.name}")
        for count in summary.files:
            st.text(
                f"{count.kind.capitalize()} file: {count.name}\n"
                f"Imported (accepted): {count.accepted} | Skipped: {len(count.warnings)}"
            )
            for warning in count.warnings:
                st.warning(f"{count.kind.capitalize()} file {count.name}: {warning}")
        st.caption("Changing the database or selected files clears this summary.")
    st.markdown("""
**Need to repair a failed import or forecast?** Check the database path and folder
permissions, then correct the headers or rows named in the error and explicitly
import again. For missing EUR/GBP rates, imports still work offline: turn off
saved-rates-only mode and click **Refresh exchange rates** when connected.
No rate is invented when a fetch fails; any eligible-cache fallback is shown.
""")
