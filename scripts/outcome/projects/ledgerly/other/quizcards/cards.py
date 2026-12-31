import random


def pick(cards: dict[str, str], seen: set[str]) -> str | None:
    """A question that has not been asked yet."""
    left = [q for q in cards if q not in seen]
    return random.choice(left) if left else None


def is_right(cards: dict[str, str], question: str, answer: str) -> bool:
    return cards[question].strip().lower() == answer.strip().lower()
