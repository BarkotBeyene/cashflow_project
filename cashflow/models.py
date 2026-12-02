import logging
import math
from datetime import date, datetime


logger = logging.getLogger(__name__)


class CashItem:
    """A cash event with a finite positive amount and a Python date.

    Amounts must be integers or floats, not strings or booleans. Invalid
    construction raises ValueError; rejected updates preserve the old amount.
    """

    def __init__(
        self,
        item_id: str,
        amount: float,
        due_date: date,
        status: str = "unpaid",
    ) -> None:
        if not isinstance(due_date, date) or isinstance(due_date, datetime):
            raise ValueError("due_date must be a Python date")
        if status not in ("paid", "unpaid"):
            raise ValueError("status must be 'paid' or 'unpaid'")

        self._id = item_id
        self._due_date = due_date
        self._status = status
        self._amount: float = 0.0
        if not self.set_amount(amount):
            raise ValueError(f"{item_id}: amount must be a finite positive number")

    def get_id(self) -> str:
        return self._id

    def get_amount(self) -> float:
        return self._amount

    def get_due_date(self) -> date:
        return self._due_date

    def get_status(self) -> str:
        return self._status

    def set_amount(self, new_value: float) -> bool:
        try:
            if isinstance(new_value, bool) or not isinstance(new_value, (int, float)):
                raise ValueError("amount must be numeric")
            amount = float(new_value)
            if not math.isfinite(amount) or amount <= 0:
                raise ValueError("amount must be finite and greater than zero")
        except (ValueError, OverflowError):
            logger.warning(
                "%s: amount must be a finite positive number; update rejected",
                self._id,
            )
            return False

        self._amount = amount
        return True

    def is_paid(self) -> bool:
        return self._status == "paid"

    def cash_date(self) -> date:
        return self._due_date

    def signed_amount(self) -> float:
        raise NotImplementedError


class Invoice(CashItem):
    """A receipt whose CSV expected_payment_date maps to expected_date."""

    def __init__(
        self,
        item_id: str,
        customer: str,
        amount: float,
        due_date: date,
        status: str = "unpaid",
        currency: str = "USD",
        issue_date: date | None = None,
        paid_date: date | None = None,
        expected_date: date | None = None,
    ) -> None:
        super().__init__(item_id, amount, due_date, status)
        for field, value in (
            ("issue_date", issue_date),
            ("paid_date", paid_date),
            ("expected_date", expected_date),
        ):
            if value is not None and (
                not isinstance(value, date) or isinstance(value, datetime)
            ):
                raise ValueError(f"{field} must be a Python date or None")

        self.customer = customer
        self.currency = currency
        self.issue_date = issue_date
        self.paid_date = paid_date
        self.expected_date = expected_date

    def cash_date(self) -> date:
        return self.expected_date if self.expected_date is not None else self._due_date

    def signed_amount(self) -> float:
        return self._amount


class Expense(CashItem):
    """A payment scheduled on its due date."""

    def __init__(
        self,
        item_id: str,
        category: str,
        amount: float,
        due_date: date,
        status: str = "unpaid",
        description: str = "",
    ) -> None:
        super().__init__(item_id, amount, due_date, status)
        self.category = category
        self.description = description

    def signed_amount(self) -> float:
        return -self._amount