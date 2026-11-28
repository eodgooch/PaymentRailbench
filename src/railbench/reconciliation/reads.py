"""Reading Breaks: the Exception Queue's rows with their evidence, resolution, related Breaks
and age (SPEC §7.1, ADR 0015). Read-only, so the MCP server (SPEC §7.2) reads Breaks the same
way Reconciliation shows them without importing the service that writes them (ADR 0001)."""

from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from sqlalchemy import Connection, Row, select

from railbench.common.settlement_reports import report_published_at
from railbench.reconciliation.matching import BreakType
from railbench.reconciliation.model import Break, BreakStatus, EvidenceView, Resolution, Resolver
from railbench.reconciliation.tables import (
    EVIDENCE_COLUMNS,
    break_evidence,
    break_resolutions,
    breaks,
)


def concerns_since(banking_day: date) -> datetime:
    """When a Break about this Banking Day began to matter, the moment its age counts from:
    when the day's report was due (ADR 0014's 20:00 New York)."""
    return report_published_at(banking_day)


def evidence_of(connection: Connection, identities: Iterable[str]) -> dict[str, EvidenceView]:
    """Each Break's evidence, by kind, as the row ids it rests on."""
    found: dict[str, dict[str, list[int]]] = {}
    for item in connection.execute(
        select(break_evidence)
        .where(break_evidence.c.break_id.in_(list(identities)))
        .order_by(break_evidence.c.id)
    ):
        for kind, column in EVIDENCE_COLUMNS.items():
            ref = getattr(item, column)
            if ref is not None:
                found.setdefault(item.break_id, {}).setdefault(kind, []).append(ref)
    return {identity: EvidenceView(**kinds) for identity, kinds in found.items()}


def read_breaks(connection: Connection, now: datetime | None, where: Any) -> list[Break]:
    """The Breaks matching `where`, each with its evidence, resolution and related Breaks
    (those it names, and those that name it), ordered as the Exception Queue: within each
    currency, largest exposure first, then oldest, then by id. `now` gives their age (None:
    no age is wanted, and it reads 0)."""
    rows = connection.execute(
        select(breaks, break_resolutions.c.id.label("resolution_id"))
        .outerjoin(break_resolutions, break_resolutions.c.break_id == breaks.c.id)
        .where(where)
        .order_by(breaks.c.currency, breaks.c.exposure.desc(), breaks.c.banking_day, breaks.c.id)
    ).all()
    ids = [row.id for row in rows]
    evidence = evidence_of(connection, ids)
    resolved = {
        row.break_id: resolution_from(row)
        for row in connection.execute(
            select(break_resolutions).where(break_resolutions.c.break_id.in_(ids))
        )
    }
    related: dict[str, set[str]] = {}
    for row in connection.execute(
        select(breaks.c.id, breaks.c.facts["related_breaks"].label("names")).where(
            breaks.c.facts.has_key("related_breaks")
        )
    ):
        for other in row.names:
            related.setdefault(row.id, set()).add(other)
            related.setdefault(other, set()).add(row.id)
    views = []
    for row in rows:
        resolution = resolved.get(row.id)
        until = now if resolution is None or now is None else min(now, resolution.recorded_at)
        age = 0 if until is None else (until - concerns_since(row.banking_day)).total_seconds()
        views.append(
            Break(
                id=row.id,
                provider=row.provider,
                banking_day=row.banking_day,
                break_type=BreakType(row.break_type),
                match_key=row.match_key,
                exposure=row.exposure,
                currency=row.currency,
                facts=row.facts,
                evidence=evidence.get(row.id, EvidenceView()),
                related_breaks=sorted(related.get(row.id, set())),
                detected_at=row.detected_at,
                status=BreakStatus.OPEN if resolution is None else BreakStatus.RESOLVED,
                age_seconds=max(0, int(age)),
                resolution=resolution,
            )
        )
    return views


def resolution_from(row: Row[Any]) -> Resolution:
    return Resolution(
        actor=Resolver(operator_id=row.actor_operator_id, proposal_id=row.actor_proposal_id),
        correcting_transaction_id=row.correcting_transaction_id,
        reason=row.reason,
        recorded_at=row.recorded_at,
    )
