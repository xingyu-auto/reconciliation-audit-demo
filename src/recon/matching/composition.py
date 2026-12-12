"""Independent payout composition check C-1 (spec section 4.5)."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from recon.components import main_component
from recon.matching import MatchContext
from recon.models import CompositionItem, Outcome, RawRow, Status


def run_composition_check(ctx: MatchContext) -> list[CompositionItem]:
    prep = ctx.prep
    members_by_payout: dict[str, list[RawRow]] = defaultdict(list)
    payout_rows: list[RawRow] = []
    for row in prep.kept_rows["processor"]:
        if row.f("category") == "payout":
            payout_rows.append(row)
        elif row.f("payout_id"):
            members_by_payout[row.f("payout_id")].append(row)

    items: list[CompositionItem] = []
    for row in payout_rows:
        payout = main_component(prep.row_components[id(row)])
        if not ctx.in_period(payout.local_date):
            continue
        members = members_by_payout.get(row.f("payout_id"), [])
        net_sum = sum((m.f("net") for m in members), Decimal(0))
        diff = -payout.amount - net_sum
        member_ids = sorted(main_component(prep.row_components[id(m)]).cid for m in members)
        item = CompositionItem(payout_component=payout.cid, member_count=len(members), member_net_sum=net_sum,
                               payout_amount=payout.amount, diff=diff, members=member_ids)
        items.append(item)
        if diff != 0:
            prep.outcomes.append(Outcome(
                Status.COMPOSITION_MISMATCH, "C-1", "bank", [payout], diff=diff, exception_only=True,
                detail={"members": member_ids, "member_net_sum": ctx.money(net_sum),
                        "payout_amount": ctx.money(payout.amount)},
            ))
    items.sort(key=lambda i: i.payout_component)
    return items
