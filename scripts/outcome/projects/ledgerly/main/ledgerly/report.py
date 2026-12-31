from ledgerly.models import Expense


def monthly_total(expenses: list[Expense], year: int, month: int) -> int:
    """Cents spent in one calendar month."""
    return sum(e.amount_cents for e in expenses if e.when.year == year and e.when.month == month)


def quarter_total(expenses: list[Expense], year: int, quarter: int) -> int:
    """Cents spent in one calendar quarter (1 to 4)."""
    first = (quarter - 1) * 3 + 1
    return sum(monthly_total(expenses, year, m) for m in range(first, first + 2))
