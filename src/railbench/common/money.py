"""Writing an amount in Minor Units for people to read (SPEC §1: money is integers).

Only for display: nothing parses these strings back, and no arithmetic is done on them.
"""

# Digits after the point, per currency (ADR 0003: USDC is its own currency).
MINOR_DIGITS = {"USD": 2, "USDC": 6}


def format_amount(minor: int, currency: str) -> str:
    """`minor` Minor Units of `currency`, e.g. `-1,234.56 USD`, by integer arithmetic.
    Raises ValueError for a currency whose Minor Units aren't known here."""
    digits = MINOR_DIGITS.get(currency)
    if digits is None:
        raise ValueError(f"no Minor Units known for {currency!r}")
    whole, part = divmod(abs(minor), 10**digits)
    sign = "-" if minor < 0 else ""
    return f"{sign}{whole:,}.{part:0{digits}d} {currency}"
