from datetime import date


def thirsty(last_watered: dict[str, date], today: date, days: int = 7) -> list[str]:
    """Plants that have waited longer than `days`."""
    return sorted(p for p, d in last_watered.items() if (today - d).days > days)
