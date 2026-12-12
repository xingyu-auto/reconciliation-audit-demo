"""Raw rows -> components, with preprocessing steps PRE-1 to PRE-5."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from recon.config import ReconConfig
from recon.loaders import LoadedInput
from recon.models import Component, Outcome, RawRow, Status
from recon.normalize import canon, sha256_hex

NATURAL_LAYER = {
    "principal": "ledger", "fee": "ledger", "dispute": "ledger", "ledger_entry": "ledger",
    "payout": "bank", "bank_line": "bank",
}


@dataclass
class Prepared:
    components: dict[str, Component] = field(default_factory=dict)
    outcomes: list[Outcome] = field(default_factory=list)
    # component ids derived from each kept processor row, keyed by row id(RawRow)
    row_components: dict[int, list[Component]] = field(default_factory=dict)
    kept_rows: dict[str, list[RawRow]] = field(default_factory=lambda: defaultdict(list))
    log: list[tuple[str, str]] = field(default_factory=list)

    def add(self, comp: Component) -> Component:
        if comp.cid in self.components:
            raise RuntimeError(f"component id collision: {comp.cid}")
        self.components[comp.cid] = comp
        return comp

    def decide(self, outcome: Outcome) -> None:
        self.outcomes.append(outcome)
        if not outcome.exception_only:
            for m in outcome.members:
                m.status = outcome.status
                m.rule = outcome.rule


def _where(item: LoadedInput, row: RawRow) -> str:
    """Log location: '<file>:<line>' plus the record ID when it has one."""
    rid = row.raw_id
    return f"{item.path.name}:{row.line}" + (f" ({rid})" if rid else "")


def row_hash8(row: RawRow) -> str:
    return sha256_hex(canon(row.raw))[:8]


def _raw_component(prep: Prepared, row: RawRow, suffix: bool, period: tuple[date, date]) -> Component:
    rid = row.raw_id
    cid = f"{row.source}:{rid}~{row_hash8(row)}" if (suffix or not rid) else f"{row.source}:{rid}"
    local = row.f("local_date")
    amount = row.f("amount")
    return prep.add(Component(
        cid=cid, source=row.source, kind="", layer="none", local_date=local, amount=amount, row=row,
        category=row.f("category") or "",
        in_period=local is not None and period[0] <= local <= period[1],
    ))


def _natural_components(row: RawRow, period: tuple[date, date]) -> list[Component]:
    local = row.f("local_date")
    in_period = period[0] <= local <= period[1]

    def make(cid: str, kind: str, amount, category: str = "") -> Component:
        return Component(cid=cid, source=row.source, kind=kind, layer=NATURAL_LAYER[kind], local_date=local,
                         amount=amount, row=row, category=category, in_period=in_period)

    if row.source == "bank":
        return [make(f"bank:{row.f('bank_ref')}", "bank_line", row.f("amount"))]
    if row.source == "ledger":
        return [make(f"ledger:{row.f('entry_id')}", "ledger_entry", row.f("amount"))]
    rid, cat = row.f("id"), row.f("category")
    if cat == "payout":
        return [make(f"processor:{rid}#payout", "payout", row.f("amount"), cat)]
    if cat == "dispute":
        return [make(f"processor:{rid}#dispute", "dispute", row.f("net"), cat)]
    comps = [make(f"processor:{rid}#principal", "principal", row.f("amount"), cat)]
    if row.f("fee") != 0:
        comps.append(make(f"processor:{rid}#fee", "fee", row.f("fee"), cat))
    return comps


def main_component(comps: list[Component]) -> Component:
    for kind in ("principal", "dispute", "payout", "bank_line", "ledger_entry"):
        for comp in comps:
            if comp.kind == kind:
                return comp
    return comps[0]


def prepare(cfg: ReconConfig, inputs: dict[str, LoadedInput]) -> Prepared:
    prep = Prepared()
    period = (cfg.period.start, cfg.period.end)
    oldest = cfg.period.start - timedelta(days=cfg.lookback_days)
    settlement = cfg.settlement_currency
    early_fees: list[Component] = []

    for source in ("processor", "bank", "ledger"):
        by_id: dict[str, list[RawRow]] = defaultdict(list)
        for row in inputs[source].rows:
            by_id[row.raw_id].append(row)

        survivors: list[tuple[RawRow, int]] = []  # (kept row, copies)
        for rid in sorted(by_id):
            rows = by_id[rid]
            if rid == "":
                # Missing ID: every distinct row is its own invalid raw component.
                distinct: dict[str, list[RawRow]] = defaultdict(list)
                for row in rows:
                    distinct[row_hash8(row)].append(row)
                for key in sorted(distinct):
                    survivors.append((distinct[key][0], len(distinct[key])))
                continue
            contents = {sha256_hex(canon(r.raw)): r for r in rows}
            if len(contents) == 1:
                survivors.append((rows[0], len(rows)))
                continue
            # PRE-2 ID_CONFLICT: one raw component per distinct row content.
            conflict = [_raw_component(prep, contents[k], True, period) for k in sorted(contents)]
            prep.decide(Outcome(Status.ID_CONFLICT, "PRE-2", "none", sorted(conflict), detail={"rows": len(rows)}))
            prep.log.append(("WARN", f"{inputs[source].path.name}:{','.join(str(r.line) for r in rows)} ({rid}): "
                                     f"{len(rows)} rows with different content -> ID_CONFLICT"))

        kept_ledger: list[Component] = []
        for row, copies in survivors:
            if row.errors:
                comp = _raw_component(prep, row, False, period)
                prep.decide(Outcome(Status.INVALID_RECORD, "PRE-1", "none", [comp]))
                prep.log.append(("WARN", f"{_where(inputs[source], row)}: invalid record: {'; '.join(row.errors)}"))
                comps = [comp]
            elif source != "bank" and row.f("currency") != settlement:
                comp = _raw_component(prep, row, False, period)
                comps = [comp]
                # PRE-4 is decided after PRE-3 below for ledger rows; processor rows decide now.
                if source == "processor":
                    prep.decide(Outcome(Status.CURRENCY_MISMATCH, "PRE-4", "none", [comp]))
                else:
                    kept_ledger.append(comp)
            else:
                comps = [prep.add(c) for c in _natural_components(row, period)]
                if source == "ledger":
                    kept_ledger.extend(comps)
                if source == "processor":
                    prep.row_components[id(row)] = comps
                    prep.kept_rows["processor"].append(row)
                    if row.f("local_date") < oldest:
                        for comp in comps:
                            if comp.kind == "fee" and row.f("payout_id"):
                                early_fees.append(comp)  # decided once all payout rows are known
                            else:
                                prep.decide(Outcome(Status.OUT_OF_PERIOD, "PRE-5", comp.layer, [comp]))
            for w in row.warnings:
                prep.log.append(("WARN", f"{_where(inputs[source], row)}: {w}"))
            if copies > 1:
                kept = main_component(comps)
                layer = kept.layer if kept.kind else "none"
                prep.outcomes.append(Outcome(Status.DUPLICATE, "PRE-2", layer, [kept], detail={"copies": copies},
                                             exception_only=True))
                prep.log.append(("WARN", f"{_where(inputs[source], row)}: {copies} identical rows -> DUPLICATE"))

        if source == "processor":
            # Contract section 4 item 4 (v1.6): an early #fee whose payout row is in the file follows that
            # payout's fee group; without the payout row it is cut off by its own date.
            payouts = {c.f("payout_id") for c in prep.components.values() if c.kind == "payout"}
            for comp in early_fees:
                if comp.f("payout_id") not in payouts:
                    prep.decide(Outcome(Status.OUT_OF_PERIOD, "PRE-5", comp.layer, [comp]))
        if source == "ledger":
            _ledger_suspected_duplicates(prep, kept_ledger, settlement, inputs["ledger"])

    return prep


def _ledger_suspected_duplicates(prep: Prepared, entries: list[Component], settlement: str,
                                 item: LoadedInput) -> None:
    """PRE-3 then PRE-4 for ledger rows that passed PRE-1/PRE-2."""
    groups: dict[tuple, list[Component]] = defaultdict(list)
    for comp in entries:
        fl = comp.row.fields
        if fl.get("ref_no"):
            groups[(fl["type"], fl["ref_no"], fl["amount"], fl["local_date"])].append(comp)
    dup_ids: set[str] = set()
    for key in sorted(groups, key=lambda k: min(c.row.f("entry_id") for c in groups[k])):
        members = sorted(groups[key], key=lambda c: c.row.f("entry_id"))
        if len(members) < 2:
            continue
        keeper = members[0]
        for extra in members[1:]:
            extra.layer = "none"
            dup_ids.add(extra.cid)
            prep.decide(Outcome(Status.DUPLICATE, "PRE-3", "none", [extra], detail={"duplicate_of": keeper.cid}))
            prep.log.append(("WARN", f"{_where(item, extra.row)}: suspected duplicate of {keeper.cid} -> DUPLICATE"))
    for comp in entries:
        if comp.cid in dup_ids:
            continue
        if comp.row.f("currency") != settlement:
            prep.decide(Outcome(Status.CURRENCY_MISMATCH, "PRE-4", "none", [comp]))
