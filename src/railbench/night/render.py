"""The Night's report as one static HTML page (SPEC §9, ADR 0018).

`render` is pure: a `NightReport` in, the page out, byte for byte the same for the same
report. The page is self-contained (inline CSS, no script, nothing fetched), every value is
escaped by Jinja2's autoescape, and free text (Break details, root causes, check failures)
passes through `mask_account_numbers` first, so no bank account number reaches it. Times are
New York's, where the Banking Days are.
"""

from datetime import date, datetime

from jinja2 import Environment, PackageLoader, StrictUndefined

from railbench.common.calendar import NEW_YORK
from railbench.common.masking import mask_account_numbers
from railbench.common.money import format_amount
from railbench.night.report import NightReport

TEMPLATE = "report.html.j2"


# Day and month names from fixed tables, not `%a` and `%b`, which follow the locale.
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def day(when_: date) -> str:
    """`Fri 4 Sep 2026`."""
    return f"{DAYS[when_.weekday()]} {when_.day} {MONTHS[when_.month - 1]} {when_.year}"


def when(moment: datetime) -> str:
    """`Thu 3 Sep 2026, 17:00 EDT`: New York time, named by its zone's abbreviation."""
    local = moment.astimezone(NEW_YORK)
    return f"{day(local.date())}, {local.hour:02d}:{local.minute:02d} {local.tzname()}"


def age(seconds: int) -> str:
    """`61 d 4 h`, or `3 h` under a day."""
    days, rest = divmod(seconds, 86_400)
    hours = rest // 3_600
    return f"{days} d {hours} h" if days else f"{hours} h"


def _environment() -> Environment:
    environment = Environment(
        loader=PackageLoader("railbench.night"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    environment.filters.update(
        money=format_amount, when=when, day=day, age=age, masked=mask_account_numbers
    )
    return environment


def render(report: NightReport) -> str:
    """The report's page."""
    return _environment().get_template(TEMPLATE).render(report=report)
