import json
from datetime import datetime
from pathlib import Path

from ledgerly.models import Expense


def save(path: Path, expenses: list[Expense]) -> None:
    rows = [{"id": e.id, "when": e.when.isoformat(), "amount_cents": e.amount_cents, "category": e.category,
             "paid_by": e.paid_by} for e in expenses]
    Path(path).write_text(json.dumps(rows, indent=1), encoding="utf-8")


def load(path: Path) -> list[Expense]:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    return [Expense(r["id"], datetime.fromisoformat(r["when"]), r["amount_cents"], r["category"], r["paid_by"])
            for r in rows]
