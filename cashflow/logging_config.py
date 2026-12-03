"""Console and file logging shared by application entry points."""

import logging
from pathlib import Path


def configure_logging(log_dir: str | Path = "logs") -> None:
    """Create the log directory and reuse named handlers across reruns.

    Warnings/errors go to stderr; INFO and above also go to cashflow.log.
    Filesystem errors propagate so the entry point can report startup failure.
    Existing handlers owned by other libraries are left untouched.
    """
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    log_path = (directory / "cashflow.log").resolve()
    root = logging.getLogger()
    existing = next(
        (handler for handler in root.handlers if handler.name == "cashflow.file"),
        None,
    )
    if not isinstance(existing, logging.FileHandler) or existing.baseFilename != str(log_path):
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.set_name("cashflow.file")
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"
        ))
        if existing is not None:
            root.removeHandler(existing)
            existing.close()
        root.addHandler(file_handler)

    if not any(handler.name == "cashflow.console" for handler in root.handlers):
        console = logging.StreamHandler()
        console.set_name("cashflow.console")
        console.setLevel(logging.WARNING)
        console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        root.addHandler(console)
    root.setLevel(logging.INFO)
