import re


def slug(name: str) -> str:
    """'Blue Lake Loop' -> 'blue-lake-loop'"""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
