"""Layer 1: processor payouts <-> bank lines (spec section 4.4)."""

from __future__ import annotations

from collections import defaultdict

from recon.matching import MatchContext
from recon.matching.index import AmountIndex, clusters
from recon.models import Component, Outcome, Status
from recon.normalize import payout_tokens


def _cid(c: Component) -> str:
    return c.cid


def run_bank_layer(ctx: MatchContext) -> None:
    keyword = ctx.cfg.matching.bank_keyword.lower()
    banks = ctx.unclaimed("bank_line")
    payouts = ctx.unclaimed("payout")
    by_payout_id: dict[str, list[Component]] = defaultdict(list)
    for p in payouts:
        by_payout_id[p.f("payout_id")].append(p)

    keyed: dict[Component, list[Component]] = {}
    composite: list[Component] = []
    for b in banks:
        desc = b.f("description") or ""
        tokens = payout_tokens(desc, b.f("bank_ref"))
        if not tokens and keyword not in desc.lower():
            ctx.decide(Outcome(Status.OUT_OF_SCOPE, "L1-S", "bank", [b]))
            continue
        if not tokens:
            composite.append(b)
            continue
        targets = sorted({p for t in tokens for p in by_payout_id.get(t, ())})
        if targets:
            keyed[b] = targets
        else:
            ctx.decide(Outcome(Status.MISSING_IN_PROCESSOR, "L1-1", "bank", [b]))

    # L1-1 key recognition
    for lefts, rights in clusters(keyed, _cid):
        if len(lefts) == 1 and len(rights) == 1:
            _settle(ctx, lefts[0], rights[0], "L1-1", Status.MATCHED_EXACT)
        else:
            ctx.decide(Outcome(Status.AMBIGUOUS, "L1-1", "bank", lefts + rights))

    # L1-2 composite: amount within tolerance and bank date inside the arrival window
    open_payouts = [p for p in payouts if p.status is None]
    index = AmountIndex(composite, lambda b: b.amount, ctx.tolerance, _cid)
    edges: dict[Component, list[Component]] = {}
    for p in open_payouts:
        lo, hi = ctx.bank_window(p.f("arrival_date"))
        edges[p] = [b for b in index.near(-p.amount) if lo <= b.local_date <= hi]
    for lefts, rights in clusters(edges, _cid):
        if len(lefts) == 1 and len(rights) == 1:
            _settle(ctx, rights[0], lefts[0], "L1-2", Status.MATCHED_TOLERANCE)
        else:
            ctx.decide(Outcome(Status.AMBIGUOUS, "L1-2", "bank", lefts + rights))

    # L1-R leftovers
    for p in open_payouts:
        if p.status is not None:
            continue
        _, window_end = ctx.bank_window(p.f("arrival_date"))
        status = Status.WINDOW_INCOMPLETE if window_end > ctx.bank_covers_through else Status.MISSING_IN_BANK
        ctx.decide(Outcome(status, "L1-R", "bank", [p]))
    for b in composite:
        if b.status is None:
            ctx.decide(Outcome(Status.MISSING_IN_PROCESSOR, "L1-R", "bank", [b]))


def _settle(ctx: MatchContext, bank: Component, payout: Component, rule: str, matched: Status) -> None:
    diff = bank.amount - (-payout.amount)
    if abs(diff) <= ctx.tolerance:
        ctx.decide(Outcome(matched, rule, "bank", [bank, payout], grouped=True))
    else:
        ctx.decide(Outcome(Status.AMOUNT_MISMATCH, rule, "bank", [bank, payout], diff=diff, grouped=True))
