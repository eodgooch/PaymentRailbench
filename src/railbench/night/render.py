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


def when(moment: datetime) -> str:
    """`Thu 3 Sep 2026, 17:00 EDT`."""
    local = moment.astimezone(NEW_YORK)
    return f"{local:%a} {local.day} {local:%b %Y, %H:%M %Z}"


def day(found: date) -> str:
    """`Fri 4 Sep 2026`."""
    return f"{found:%a} {found.day} {found:%b %Y}"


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
