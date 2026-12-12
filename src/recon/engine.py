"""End-to-end reconciliation of loaded inputs. Pure: no clock, no file writes."""

from __future__ import annotations

from dataclasses import dataclass

from recon.classify import annotate_components, apply_period_rule, build_exceptions, unresolved
from recon.components import Prepared, prepare
from recon.config import ReconConfig
from recon.loaders import LoadedInput
from recon.matching import MatchContext
from recon.matching.bank_layer import run_bank_layer
from recon.matching.candidates import attach_candidates
from recon.matching.composition import run_composition_check
from recon.matching.ledger_layer import run_ledger_layer
from recon.models import CompositionItem, Component, ExceptionRecord


@dataclass
class ReconResult:
    components: list[Component]
    exceptions: list[ExceptionRecord]
    composition: list[CompositionItem]
    context: MatchContext
    log: list[tuple[str, str]]


def reconcile(cfg: ReconConfig, inputs: dict[str, LoadedInput]) -> ReconResult:
    prep: Prepared = prepare(cfg, inputs)
    period_end = cfg.period.end
    bank_cov = cfg.coverage.bank_covers_through or inputs["bank"].max_date() or period_end
    ledger_cov = cfg.coverage.ledger_covers_through or inputs["ledger"].max_date() or period_end
    ctx = MatchContext(cfg=cfg, prep=prep, bank_covers_through=bank_cov, ledger_covers_through=ledger_cov)

    run_bank_layer(ctx)
    composition = run_composition_check(ctx)
    run_ledger_layer(ctx)

    prep.outcomes = apply_period_rule(prep.outcomes, cfg.period.start, cfg.period.end)
    attach_candidates(ctx, prep.outcomes)
    annotate_components(prep.outcomes, cfg.period.start, cfg.period.end)

    components = sorted(prep.components.values())
    missing = unresolved(components)
    if missing:
        raise RuntimeError(f"{len(missing)} component(s) left without a status, first: {missing[0]}")
    return ReconResult(components=components, exceptions=build_exceptions(prep.outcomes),
                       composition=composition, context=ctx, log=prep.log)
