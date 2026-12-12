"""summary.json content (contract section 8)."""

from __future__ import annotations

from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable

from recon import CONTRACT_VERSION
from recon.engine import ReconResult
from recon.models import EXCEPTION_STATUSES, MATCHED_STATUSES, Status
from recon.normalize import sha256_hex


def _ratio(numerator: int, denominator: int) -> str:
    if denominator == 0:
        return "1.0000"
    value = (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return format(value, "f")


def composition_items(result: ReconResult, money: Callable[[Decimal], str]) -> list[dict[str, Any]]:
    return [{
        "payout_component": i.payout_component,
        "member_count": i.member_count,
        "member_net_sum": money(i.member_net_sum),
        "payout_amount": money(i.payout_amount),
        "diff": money(i.diff),
        "result": "PASS" if i.passed else "FAIL",
    } for i in sorted(result.composition, key=lambda x: x.payout_component)]


def build_summary(result: ReconResult, results_csv: bytes, exceptions_csv: bytes,
                  money: Callable[[Decimal], str], extra: dict[str, Any]) -> dict[str, Any]:
    cfg = result.context.cfg
    comps = result.components

    counts = Counter(c.status.value for c in comps)
    layers: dict[str, dict[str, Any]] = {}
    for layer in ("bank", "ledger"):
        members = [c for c in comps if c.layer == layer]
        matched = sum(1 for c in members if c.status in MATCHED_STATUSES)
        excs = sum(1 for c in members if c.status in EXCEPTION_STATUSES)
        oos = sum(1 for c in members if c.status is Status.OUT_OF_SCOPE)
        oop = sum(1 for c in members if c.status is Status.OUT_OF_PERIOD)
        total = len(members)
        layers[layer] = {
            "total": total, "matched": matched, "exceptions": excs, "out_of_scope": oos, "out_of_period": oop,
            "cleared_ratio": _ratio(matched, total - oos - oop),
        }
    none_members = [c for c in comps if c.layer == "none"]
    layers["none"] = {"total": len(none_members),
                      "exceptions": sum(1 for c in none_members if c.status in EXCEPTION_STATUSES)}

    by_layer_source: dict[str, dict[str, dict[str, Any]]] = {}
    for layer, sources in (("bank", ("processor", "bank")), ("ledger", ("processor", "ledger"))):
        by_layer_source[layer] = {}
        for source in sources:
            members = [c for c in comps if c.layer == layer and c.source == source]
            total = sum((c.amount for c in members if c.amount is not None), Decimal(0))
            by_layer_source[layer][source] = {"count": len(members), "amount": money(total)}

    diffs = [e.diff for e in result.exceptions if e.diff is not None]
    exceptions = {
        "count": len(result.exceptions),
        "by_type": dict(sorted(Counter(e.exception_type for e in result.exceptions).items())),
        "net_diff": money(sum(diffs, Decimal(0))),
        "abs_diff": money(sum((abs(d) for d in diffs), Decimal(0))),
    }

    items = composition_items(result, money)

    summary: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "period": {"start": cfg.period.start.isoformat(), "end": cfg.period.end.isoformat(),
                   "timezone": cfg.period.timezone},
        "results_digest": sha256_hex(results_csv + exceptions_csv),
        "counts_by_status": dict(sorted(counts.items())),
        "layers": layers,
        "by_layer_source": by_layer_source,
        "exceptions": exceptions,
        "invalid_record_count": counts.get(Status.INVALID_RECORD.value, 0),
        "currency_mismatch_count": counts.get(Status.CURRENCY_MISMATCH.value, 0),
        "checks": {"payout_composition": {
            "checked": len(items),
            "failed": sum(1 for i in items if i["result"] == "FAIL"),
            "items": items,
        }},
        "coverage": {
            "bank_covers_through": result.context.bank_covers_through.isoformat(),
            "ledger_covers_through": result.context.ledger_covers_through.isoformat(),
        },
        "files": {"results_csv_sha256": sha256_hex(results_csv),
                  "exceptions_csv_sha256": sha256_hex(exceptions_csv)},
    }
    summary.update(extra)
    return summary
