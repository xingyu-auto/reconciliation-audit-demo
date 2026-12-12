"""Matching layers. `MatchContext` carries configuration, coverage and the decision list."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from recon.components import Prepared
from recon.config import ReconConfig
from recon.models import Component, Outcome
from recon.normalize import minor_units, money


@dataclass
class MatchContext:
    cfg: ReconConfig
    prep: Prepared
    bank_covers_through: date
    ledger_covers_through: date

    @property
    def tolerance(self) -> Decimal:
        return self.cfg.matching.amount_tolerance

    @property
    def places(self) -> int:
        return minor_units(self.cfg.settlement_currency)

    def money(self, value: Decimal) -> str:
        return money(value, self.places, self.cfg.matching.rounding)

    def unclaimed(self, kind: str) -> list[Component]:
        return sorted(c for c in self.prep.components.values() if c.kind == kind and c.status is None
                      and c.layer != "none")

    def decide(self, outcome: Outcome) -> None:
        outcome.members = sorted(outcome.members)
        self.prep.decide(outcome)

    def in_period(self, d: date) -> bool:
        return self.cfg.period.start <= d <= self.cfg.period.end

    def ledger_window(self, anchor: date) -> tuple[date, date]:
        lo, hi = self.cfg.windows.ledger_days
        return anchor + timedelta(days=lo), anchor + timedelta(days=hi)

    def bank_window(self, arrival: date) -> tuple[date, date]:
        lo, hi = self.cfg.windows.bank_arrival_days
        return arrival + timedelta(days=lo), arrival + timedelta(days=hi)
