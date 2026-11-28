"""Keeping bank account numbers out of what Railbench shows (SPEC §7.2, ADR 0017): the MCP
server's tools and the Night's report both pass their free text through here."""

import re

# At least this many digits in one number is treated as a possible account number: a US
# routing number has 9 digits, an account number up to 17; an amount or an ID in prose is
# shorter.
MASKED_DIGITS = 8

# Left as they are, digits and all: the identifiers Railbench and its Simulator generate
# (a hash, or a prefix and 24 hex digits of one) and ISO 8601 dates and times.
_KEPT = re.compile(
    r"(?<![0-9A-Za-z])(?:brk|simpay|simevt|simline)_[0-9a-f]{24}(?![0-9A-Za-z])"
    r"|(?<![0-9A-Za-z])[0-9a-f]{64}(?![0-9A-Za-z])"
    r"|(?<![0-9])(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?"
    r"(?![0-9])"
)
# Digits, single spaces or dashes allowed between them ("1234 5678 9012", "123-456-789-0").
_NUMBER = re.compile(r"[0-9](?:[ -]?[0-9])*")


def _mask_number(match: re.Match[str]) -> str:
    digits = re.sub(r"[^0-9]", "", match.group())
    return "****" + digits[-4:] if len(digits) >= MASKED_DIGITS else match.group()


def mask_account_numbers(text: str) -> str:
    """`text` with every number of 8 or more digits, written straight or grouped by single
    spaces or dashes, whatever stands beside it, cut to its last four digits behind
    asterisks; except inside one of Railbench's own identifiers or an ISO 8601 date."""
    kept, at = [], 0
    for match in _KEPT.finditer(text):
        kept.append(_NUMBER.sub(_mask_number, text[at : match.start()]))
        kept.append(match.group())
        at = match.end()
    kept.append(_NUMBER.sub(_mask_number, text[at:]))
    return "".join(kept)
