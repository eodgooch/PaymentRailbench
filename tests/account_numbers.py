"""Hypothesis strategies for bank-account-number-like text, the shapes the MCP server must
mask (ADR 0017): straight runs of 8 or more digits, digits grouped by spaces or dashes, and
digits glued to letters. Each example is (as written, its digits)."""

import re

from hypothesis import strategies as st

_ISO_DATE = re.compile(r"(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])")


def _digits(min_size: int, max_size: int) -> st.SearchStrategy[str]:
    return st.text(alphabet="0123456789", min_size=min_size, max_size=max_size)


straight = _digits(8, 30).map(lambda d: (d, d))

grouped = (
    st.lists(_digits(1, 6), min_size=2, max_size=6)
    .filter(lambda groups: sum(map(len, groups)) >= 8)
    .flatmap(
        lambda groups: st.lists(
            st.sampled_from([" ", "-"]), min_size=len(groups) - 1, max_size=len(groups) - 1
        ).map(
            lambda seps: (
                groups[0]
                + "".join(sep + group for sep, group in zip(seps, groups[1:], strict=True)),
                "".join(groups),
            )
        )
    )
    # A number written exactly like an ISO 8601 date is kept as a date (a known gap).
    .filter(lambda written: not _ISO_DATE.search(written[0]))
)

_letters = st.text(alphabet="abcdefghijklmnopqrstuvwxyzACHRT", min_size=1, max_size=6)
glued = st.tuples(_letters, _digits(8, 17), _letters | st.just("")).map(
    lambda parts: (parts[0] + parts[1] + parts[2], parts[1])
)

account_numbers = st.one_of(straight, grouped, glued)
