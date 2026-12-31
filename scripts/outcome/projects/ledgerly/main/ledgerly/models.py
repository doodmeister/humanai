from dataclasses import dataclass
from datetime import datetime


@dataclass
class Expense:
    id: int
    when: datetime          # timezone-aware
    amount_cents: int
    category: str
    paid_by: str
