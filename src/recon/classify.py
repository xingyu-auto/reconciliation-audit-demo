"""Final classification: period rule PRE-5, match groups, flags, diffs and exception records."""

from __future__ import annotations

from datetime import date

from recon.models import (
    DIFF_STATUSES,
    EXCEPTION_STATUSES,
    Component,
    ExceptionRecord,
    Outcome,
    Status,
)
from recon.normalize import canon, sha256_hex

MATCHING_RULE_PREFIXES = ("L1-", "L2-")


def exception_id(layer: str, exception_type: str, rule: str, component_ids: list[str]) -> str:
    payload = {"component_ids": sorted(component_ids), "exception_type": exception_type,
               "layer": layer, "rule": rule}
    return "EX-" + sha256_hex(canon(payload))[:12]


def match_group_id(member_ids: list[str]) -> str:
    return "MG-" + sha256_hex(canon(sorted(member_ids)))[:12]


def _outside(o: Outcome, start: date, end: date) -> bool:
    if o.period_dates is not None:  # fee groups: ownership follows the payout date
        return all(not (start <= d <= end) for d in o.period_dates)
    return all(not m.in_period for m in o.members)


def apply_period_rule(outcomes: list[Outcome], start: date, end: date) -> list[Outcome]:
    """A matching outcome owned entirely outside the period becomes OUT_OF_PERIOD (PRE-5)."""
    result: list[Outcome] = []
    for o in outcomes:
        applies = (not o.exception_only and o.rule.startswith(MATCHING_RULE_PREFIXES) and o.rule != "L1-S")
        if applies and _outside(o, start, end):
            for m in o.members:
                m.status, m.rule = Status.OUT_OF_PERIOD, "PRE-5"
                result.append(Outcome(Status.OUT_OF_PERIOD, "PRE-5", m.layer, [m]))
        else:
            result.append(o)
    return result


def annotate_components(outcomes: list[Outcome], period_start: date, period_end: date) -> None:
    for o in outcomes:
        if o.exception_only:
            continue
        if o.grouped:
            group = match_group_id([m.cid for m in o.members])
            flags = set()
            dates = [m.flag_date or m.local_date for m in o.members]
            if any(d is not None and d < period_start for d in dates):
                flags.add("prior_period")
            if any(d is not None and d > period_end for d in dates):
                flags.add("cross_period")
            for m in o.members:
                m.match_group = group
                m.flags |= flags
        if o.status in DIFF_STATUSES and o.diff is not None:
            for m in o.members:
                m.diff = o.diff


def build_exceptions(outcomes: list[Outcome]) -> list[ExceptionRecord]:
    records: dict[str, ExceptionRecord] = {}
    for o in outcomes:
        if o.status not in EXCEPTION_STATUSES:
            continue
        ids = sorted(m.cid for m in o.members)
        ex_id = exception_id(o.layer, o.status.value, o.rule, ids)
        if ex_id in records:
            raise RuntimeError(f"exception id collision: {ex_id}")
        records[ex_id] = ExceptionRecord(
            exception_id=ex_id,
            exception_type=o.status.value,
            layer=o.layer,
            rule=o.rule,
            component_ids=ids,
            diff=o.diff if o.status in DIFF_STATUSES else None,
            candidates=o.candidates,
            proposed_adjustment=o.adjustment,
            detail=o.detail,
        )
    return [records[k] for k in sorted(records)]


def unresolved(components: list[Component]) -> list[str]:
    return sorted(c.cid for c in components if c.status is None)
