"""Fuzzy name candidates for unmatched ledger-layer items (spec section 4.7). Never changes a status."""

from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

from rapidfuzz import fuzz

from recon.matching import MatchContext
from recon.matching.index import AmountIndex
from recon.models import LEDGER_TYPE_FOR, Component, Outcome, Status
from recon.normalize import normalize_customer

MAX_CANDIDATES = 3
PROCESSOR_LEFTOVERS = frozenset({
    Status.MISSING_IN_LEDGER, Status.REFUND_UNRECORDED, Status.DISPUTE_UNRECORDED, Status.WINDOW_INCOMPLETE,
})


# Processor-side exceptions that look for ledger candidates (contract section 4 item 9, v1.6).
LEDGER_SEARCH = frozenset({Status.MISSING_IN_LEDGER, Status.REFUND_UNRECORDED, Status.DISPUTE_UNRECORDED})


def _score(a: str, b: str) -> float:
    return fuzz.token_sort_ratio(a, b)


def attach_candidates(ctx: MatchContext, outcomes: list[Outcome]) -> None:
    threshold = ctx.cfg.matching.fuzzy_threshold
    comps = ctx.prep.components.values()
    proc_left = [c for c in comps if c.kind in ("principal", "dispute") and c.rule == "L2-R"
                 and c.status in PROCESSOR_LEFTOVERS]
    ledger_left = [e for e in comps if e.kind == "ledger_entry" and e.rule == "L2-R"
                   and e.status is Status.MISSING_IN_PROCESSOR]

    def cid(c: Component) -> str:
        return c.cid

    ledger_by_type: dict[str, list[Component]] = defaultdict(list)
    for e in ledger_left:
        ledger_by_type[e.f("type")].append(e)
    ledger_idx = {t: AmountIndex(v, lambda x: x.amount, ctx.tolerance, cid) for t, v in ledger_by_type.items()}
    proc_by_type: dict[str, list[Component]] = defaultdict(list)
    for c in proc_left:
        proc_by_type[LEDGER_TYPE_FOR[c.category]].append(c)
    proc_idx = {t: AmountIndex(v, lambda x: x.amount, ctx.tolerance, cid) for t, v in proc_by_type.items()}

    def rank(name: str, others: list[Component]) -> list[dict]:
        scored = []
        for other in others:
            other_name = normalize_customer(other.f("customer"))
            if not other_name:
                continue
            score = _score(name, other_name)
            if score >= threshold:
                scored.append((score, other.cid))
        scored.sort(key=lambda s: (-s[0], s[1]))
        return [{"component_id": c, "score": int(Decimal(repr(s)).quantize(Decimal(1), rounding=ROUND_HALF_UP))}
                for s, c in scored[:MAX_CANDIDATES]]

    for outcome in outcomes:
        if outcome.exception_only or outcome.rule != "L2-R" or len(outcome.members) != 1:
            continue
        item = outcome.members[0]
        name = normalize_customer(item.f("customer"))
        if not name:
            continue
        if outcome.status in LEDGER_SEARCH:
            index = ledger_idx.get(LEDGER_TYPE_FOR[item.category])
            if index is None:
                continue
            lo, hi = ctx.ledger_window(item.local_date)
            others = [e for e in index.near(item.amount) if lo <= e.local_date <= hi]
        elif outcome.status is Status.MISSING_IN_PROCESSOR and item.kind == "ledger_entry":
            index = proc_idx.get(item.f("type"))
            if index is None:
                continue
            others = []
            for c in index.near(item.amount):
                lo, hi = ctx.ledger_window(c.local_date)
                if lo <= item.local_date <= hi:
                    others.append(c)
        else:
            continue
        found = rank(name, others)
        if found:
            outcome.candidates = found
