from datetime import date


def canonical_date(value):
    """A YYYY-MM-DD date as given, None for a blank one. Anything else,
    including a real date written some other way, raises ValueError."""
    if value in (None, ""):
        return None
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError()
    except (TypeError, ValueError):
        raise ValueError("Enter a valid ISO date (YYYY-MM-DD)")
    return value
