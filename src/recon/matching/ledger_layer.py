"""Layer 2: processor principal/dispute/fee components <-> ledger entries (spec section 4.6)."""

from __future__ import annotations

import bisect
from collections import defaultdict
from decimal import Decimal

from recon.matching import MatchContext
from recon.matching.index import AmountIndex, clusters
from recon.models import LEDGER_TYPE_FOR, Component, Outcome, Status
from recon.normalize import normalize_customer, payout_tokens


def _cid(c: Component) -> str:
    return c.cid


def run_ledger_layer(ctx: MatchContext) -> None:
    procs = sorted(ctx.unclaimed("principal") + ctx.unclaimed("dispute"))
    fees = ctx.unclaimed("fee")
    ledgers = ctx.unclaimed("ledger_entry")

    source_ids = {c.f("source_id") for c in procs if c.f("source_id")}
    invoice_refs = {c.f("invoice_ref") for c in procs if c.category == "charge" and c.f("invoice_ref")}
    ledger_refs = {e.f("ref_no") for e in ledgers if e.f("ref_no")}

    _rule_key_match(ctx, procs, ledgers)
    _rule_invoice_groups(ctx, procs, ledgers)
    _rule_fee_groups(ctx, fees, ledgers)
    _rule_composite(ctx, procs, ledgers, source_ids, invoice_refs, ledger_refs)
    _leftovers(ctx, procs, fees, ledgers)


def _matched_or_cutoff(ctx: MatchContext, matched: Status, entry: Component) -> Status:
    """Contract section 4 item 3 (v1.6): a layer-2 match whose ledger entry is out of period is TIMING_CUTOFF."""
    return matched if ctx.in_period(entry.local_date) else Status.TIMING_CUTOFF


# ---------------------------------------------------------------- L2-1


def _rule_key_match(ctx: MatchContext, procs: list[Component], ledgers: list[Component]) -> None:
    by_source: dict[str, list[Component]] = defaultdict(list)
    for c in procs:
        if c.f("source_id"):
            by_source[c.f("source_id")].append(c)
    edges: dict[Component, list[Component]] = {}
    for e in ledgers:
        ref = e.f("ref_no")
        if ref and ref in by_source:
            targets = [c for c in by_source[ref] if LEDGER_TYPE_FOR[c.category] == e.f("type")]
            if targets:
                edges[e] = targets
    for lefts, rights in clusters(edges, _cid):
        if len(lefts) == 1 and len(rights) == 1:
            e, c = lefts[0], rights[0]
            diff = e.amount - c.amount
            if abs(diff) > ctx.tolerance:
                ctx.decide(Outcome(Status.AMOUNT_MISMATCH, "L2-1", "ledger", [c, e], diff=diff, grouped=True))
            elif not ctx.in_period(e.local_date):
                ctx.decide(Outcome(Status.TIMING_CUTOFF, "L2-1", "ledger", [c, e], grouped=True))
            else:
                ctx.decide(Outcome(Status.MATCHED_EXACT, "L2-1", "ledger", [c, e], grouped=True))
        else:
            ctx.decide(Outcome(Status.AMBIGUOUS, "L2-1", "ledger", lefts + rights))


# ---------------------------------------------------------------- L2-2


def _rule_invoice_groups(ctx: MatchContext, procs: list[Component], ledgers: list[Component]) -> None:
    invoices: dict[str, list[Component]] = defaultdict(list)
    for c in procs:
        if c.status is None and c.category == "charge" and c.f("invoice_ref"):
            invoices[c.f("invoice_ref")].append(c)
    # Invoice nodes are represented by their first charge so that clustering stays on components.
    edges: dict[Component, list[Component]] = {}
    for e in ledgers:
        if e.status is None and e.f("type") == "Payment" and e.f("ref_no") in invoices:
            edges[e] = [min(invoices[e.f("ref_no")])]
    for lefts, rights in clusters(edges, _cid):
        charges = sorted(c for head in rights for c in invoices[head.f("invoice_ref")])
        if len(lefts) == 1 and len(rights) == 1:
            e = lefts[0]
            total = sum((c.amount for c in charges), Decimal(0))
            diff = e.amount - total
            if diff == 0:
                ctx.decide(Outcome(_matched_or_cutoff(ctx, Status.MATCHED_GROUP, e), "L2-2", "ledger", charges + [e],
                                   grouped=True))
            elif diff > 0:
                ctx.decide(Outcome(Status.PARTIAL_PAYMENT, "L2-2", "ledger", charges + [e], diff=diff, grouped=True))
            else:
                ctx.decide(Outcome(Status.AMOUNT_MISMATCH, "L2-2", "ledger", charges + [e], diff=diff, grouped=True))
        else:
            ctx.decide(Outcome(Status.AMBIGUOUS, "L2-2", "ledger", lefts + charges))


# ---------------------------------------------------------------- L2-3


def _payout_dates(ctx: MatchContext) -> dict[str, object]:
    """payout_id -> local date of its payout component (smallest component ID wins)."""
    dates: dict[str, object] = {}
    for comp in sorted(ctx.prep.components.values()):
        if comp.kind == "payout":
            dates.setdefault(comp.f("payout_id"), comp.local_date)
    return dates


def _rule_fee_groups(ctx: MatchContext, fees: list[Component], ledgers: list[Component]) -> None:
    groups: dict[str, list[Component]] = defaultdict(list)
    for f in fees:
        if f.f("payout_id"):
            groups[f.f("payout_id")].append(f)
    heads = {pid: min(members) for pid, members in groups.items()}
    payout_dates = _payout_dates(ctx)
    for pid, members in groups.items():
        if pid in payout_dates:
            for f in members:
                f.flag_date = payout_dates[pid]

    def owners(pids: list[str]) -> list | None:
        """Fee-group period ownership follows the payout date (contract section 4, item 7)."""
        dates = [payout_dates[p] for p in pids if p in payout_dates]
        return dates if len(dates) == len(pids) else None
    fee_account = ctx.cfg.accounts.fees
    edges: dict[Component, list[Component]] = {}
    for e in ledgers:
        if e.status is not None or e.f("type") != "Expense" or e.f("account") != fee_account:
            continue
        targets = sorted(heads[t] for t in payout_tokens(e.f("ref_no"), e.f("memo")) if t in heads)
        if targets:
            edges[e] = targets
    for lefts, rights in clusters(edges, _cid):
        pids = [head.f("payout_id") for head in rights]
        members = sorted(f for pid in pids for f in groups[pid])
        dates = owners(pids)
        if len(lefts) == 1 and len(rights) == 1:
            e = lefts[0]
            total = sum((f.amount for f in members), Decimal(0))
            diff = e.amount - (-total)
            if diff == 0:  # the Expense's own date decides the cut-off; ownership follows the payout
                ctx.decide(Outcome(_matched_or_cutoff(ctx, Status.MATCHED_GROUP, e), "L2-3", "ledger", members + [e],
                                   grouped=True, period_dates=dates))
            else:
                ctx.decide(Outcome(Status.AMOUNT_MISMATCH, "L2-3", "ledger", members + [e], diff=diff, grouped=True,
                                   period_dates=dates))
        else:
            ctx.decide(Outcome(Status.AMBIGUOUS, "L2-3", "ledger", lefts + members, period_dates=dates))

    accounts = ctx.cfg.accounts
    for pid in sorted(groups):
        members = groups[pid]
        if any(m.status is not None for m in members):
            continue
        total = sum((f.amount for f in members), Decimal(0))
        if total == 0:
            ctx.decide(Outcome(Status.MATCHED_GROUP, "L2-3", "ledger", members, grouped=True,
                               period_dates=owners([pid])))
            continue
        anchor = payout_dates.get(pid) or max(f.local_date for f in members)
        _, window_end = ctx.ledger_window(anchor)
        if window_end > ctx.ledger_covers_through:
            ctx.decide(Outcome(Status.WINDOW_INCOMPLETE, "L2-R", "ledger", members, period_dates=owners([pid])))
            continue
        debit, credit = accounts.fees, accounts.clearing
        if total < 0:  # more fees returned than charged: book the reverse entry
            debit, credit = credit, debit
        adjustment = {
            "entry_date": anchor.isoformat(),
            "debit_account": debit,
            "credit_account": credit,
            "amount": ctx.money(abs(total)),
            "memo": f"Stripe fees for payout {pid}",
            "source_refs": sorted(m.cid for m in members),
        }
        ctx.decide(Outcome(Status.FEE_UNRECORDED, "L2-3", "ledger", members, grouped=True, adjustment=adjustment,
                           period_dates=owners([pid])))


# ---------------------------------------------------------------- L2-4


def _rule_composite(ctx: MatchContext, procs: list[Component], ledgers: list[Component],
                    source_ids: set[str], invoice_refs: set[str], ledger_refs: set[str]) -> None:
    def proc_has_key(c: Component) -> bool:
        if c.f("source_id") and c.f("source_id") in ledger_refs:
            return True
        return c.category == "charge" and bool(c.f("invoice_ref")) and c.f("invoice_ref") in ledger_refs

    def ledger_has_key(e: Component) -> bool:
        ref = e.f("ref_no")
        return bool(ref) and (ref in source_ids or ref in invoice_refs)

    open_procs = [c for c in procs if c.status is None and not proc_has_key(c)]
    by_type: dict[str, list[Component]] = defaultdict(list)
    for e in ledgers:
        if e.status is None and not ledger_has_key(e) and e.f("type") in LEDGER_TYPE_FOR.values():
            by_type[e.f("type")].append(e)
    names: dict[str, str] = {}

    def name_of(x: Component) -> str:
        found = names.get(x.cid)
        if found is None:
            found = names[x.cid] = normalize_customer(x.f("customer"))
        return found

    if ctx.tolerance == 0:
        found = _composite_clusters_exact(ctx, open_procs, by_type, name_of)
    else:
        found = _composite_clusters_scan(ctx, open_procs, by_type, name_of)
    for lefts, rights in found:
        if len(lefts) == 1 and len(rights) == 1:
            ctx.decide(Outcome(_matched_or_cutoff(ctx, Status.MATCHED_TOLERANCE, rights[0]), "L2-4", "ledger",
                               [lefts[0], rights[0]], grouped=True))
        else:
            ctx.decide(Outcome(Status.AMBIGUOUS, "L2-4", "ledger", lefts + rights))


def _composite_clusters_scan(ctx: MatchContext, open_procs: list[Component], by_type: dict[str, list[Component]],
                             name_of) -> list[tuple[list[Component], list[Component]]]:
    """General path (non-zero tolerance): enumerate candidate edges, then connected components."""
    indexes = {t: AmountIndex(items, lambda x: x.amount, ctx.tolerance, _cid) for t, items in by_type.items()}
    edges: dict[Component, list[Component]] = {}
    for c in open_procs:
        index = indexes.get(LEDGER_TYPE_FOR[c.category])
        name = name_of(c)
        if index is None or not name:
            continue
        lo, hi = ctx.ledger_window(c.local_date)
        edges[c] = [e for e in index.near(c.amount) if lo <= e.local_date <= hi and name_of(e) == name]
    return clusters(edges, _cid)


def _composite_clusters_exact(ctx: MatchContext, open_procs: list[Component], by_type: dict[str, list[Component]],
                              name_of) -> list[tuple[list[Component], list[Component]]]:
    """Zero tolerance: same components as `_composite_clusters_scan` without enumerating every edge.

    Edges only join equal (type, amount, normalized name), and inside such a group a component's
    candidates are the ledger entries whose date falls in its window: one contiguous run of the
    group sorted by date. Components are therefore chains of overlapping runs, found by a sweep.
    """
    groups: dict[tuple, list[Component]] = defaultdict(list)
    for t, items in by_type.items():
        for e in items:
            name = name_of(e)
            if name:
                groups[(t, e.amount, name)].append(e)
    dates: dict[tuple, list] = {}
    for key, items in groups.items():
        items.sort(key=lambda e: (e.local_date, e.cid))
        dates[key] = [e.local_date for e in items]

    runs: dict[tuple, list[tuple[int, int, Component]]] = defaultdict(list)
    for c in open_procs:
        name = name_of(c)
        if not name:
            continue
        key = (LEDGER_TYPE_FOR[c.category], c.amount, name)
        if key not in groups:
            continue
        lo, hi = ctx.ledger_window(c.local_date)
        start, end = bisect.bisect_left(dates[key], lo), bisect.bisect_right(dates[key], hi)
        if start < end:
            runs[key].append((start, end, c))

    found: list[tuple[list[Component], list[Component]]] = []
    for key, items in runs.items():
        items.sort(key=lambda r: (r[0], r[1], r[2].cid))
        cur_start, cur_end, members = items[0][0], items[0][1], [items[0][2]]
        for start, end, c in items[1:]:
            if start < cur_end:  # shares at least one ledger entry with the current chain
                cur_end = max(cur_end, end)
                members.append(c)
            else:
                found.append((sorted(members), sorted(groups[key][cur_start:cur_end])))
                cur_start, cur_end, members = start, end, [c]
        found.append((sorted(members), sorted(groups[key][cur_start:cur_end])))
    found.sort(key=lambda lr: lr[0][0].cid)
    return found


# ---------------------------------------------------------------- L2-R


def _leftovers(ctx: MatchContext, procs: list[Component], fees: list[Component], ledgers: list[Component]) -> None:
    accounts = ctx.cfg.accounts
    for c in procs:
        if c.status is not None:
            continue
        _, window_end = ctx.ledger_window(c.local_date)
        if window_end > ctx.ledger_covers_through:
            ctx.decide(Outcome(Status.WINDOW_INCOMPLETE, "L2-R", "ledger", [c]))
        elif c.category == "refund":
            ref = c.f("source_id") or c.f("id")
            ctx.decide(Outcome(Status.REFUND_UNRECORDED, "L2-R", "ledger", [c], adjustment={
                "entry_date": c.local_date.isoformat(),
                "debit_account": accounts.refunds,
                "credit_account": accounts.clearing,
                "amount": ctx.money(abs(c.amount)),
                "memo": f"Refund {ref}",
                "source_refs": [c.cid],
            }))
        elif c.category == "dispute":
            ref = c.f("source_id") or c.f("id")
            memo = f"Dispute {ref}: amount {ctx.money(abs(c.f('amount')))} + fee {ctx.money(c.f('fee'))}"
            ctx.decide(Outcome(Status.DISPUTE_UNRECORDED, "L2-R", "ledger", [c], adjustment={
                "entry_date": c.local_date.isoformat(),
                "debit_account": accounts.chargebacks,
                "credit_account": accounts.clearing,
                "amount": ctx.money(abs(c.amount)),
                "memo": memo,
                "source_refs": [c.cid],
            }))
        else:
            ctx.decide(Outcome(Status.MISSING_IN_LEDGER, "L2-R", "ledger", [c]))
    for f in fees:
        if f.status is None:  # no payout yet (contract section 4, item 6)
            ctx.decide(Outcome(Status.WINDOW_INCOMPLETE, "L2-R", "ledger", [f]))
    for e in ledgers:
        if e.status is None:
            ctx.decide(Outcome(Status.MISSING_IN_PROCESSOR, "L2-R", "ledger", [e]))
