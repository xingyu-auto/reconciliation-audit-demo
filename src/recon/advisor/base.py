"""Advisor pipeline: whitelisted request, provider call, staged response validation (contract section 11).

The Advisor never changes reconciliation results; it only produces advice records and audit events.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

from recon.advisor.redact import Pseudonyms, scrub_text
from recon.models import Component, ExceptionRecord
from recon.normalize import canon, normalize_customer, sha256_hex

PROMPT_VERSION = "advisor-prompt-v1"
CATEGORIES = ["FEE_NOT_BOOKED", "REFUND_NOT_BOOKED", "CHARGEBACK", "TIMING_DIFFERENCE", "DATA_ENTRY_ERROR",
              "DUPLICATE_ENTRY", "PARTIAL_PAYMENT", "BANK_CHARGE", "UNKNOWN"]
ACTIONS = ["APPROVE_PROPOSED_ADJUSTMENT", "CORRECT_LEDGER_ENTRY", "CONFIRM_WITH_CUSTOMER", "WAIT_NEXT_PERIOD",
           "ESCALATE"]
CONFIDENCE = ["low", "medium", "high"]
RESPONSE_KEYS = frozenset({"category", "explanation", "suggested_action", "confidence", "evidence_fields"})
EXPLANATION_LIMIT = 400
STATUS_CLAIM_RE = re.compile(r"(?i)\b(matched|reconciled|resolved|cleared)\b")

Transport = Callable[[dict[str, Any]], str]


def advice_json_schema() -> dict[str, Any]:
    """Return strict JSON Schema for Advisor structured output (5 keys, closed enums)."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["category", "explanation", "suggested_action", "confidence", "evidence_fields"],
        "properties": {
            "category": {"type": "string", "enum": list(CATEGORIES)},
            "suggested_action": {"type": "string", "enum": list(ACTIONS)},
            "confidence": {"type": "string", "enum": list(CONFIDENCE)},
            "explanation": {"type": "string", "maxLength": EXPLANATION_LIMIT},
            "evidence_fields": {"type": "array", "items": {"type": "string"}},
        },
    }


@dataclass
class AdvisorSettings:
    provider: str
    model: str
    include_text: bool

    @property
    def actor(self) -> str:
        return f"llm:{self.provider}:{self.model}"


@dataclass
class AdviceResult:
    exception_id: str
    event_type: str  # ADVISOR_SUGGESTED / LLM_INVALID_OUTPUT / LLM_ERROR
    payload: dict[str, Any]
    advice: dict[str, Any] | None = None


@dataclass
class AdvisorRun:
    settings: AdvisorSettings
    results: list[AdviceResult] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        kinds = [r.event_type for r in self.results]
        return {
            "requested": len(kinds),
            "suggested": kinds.count("ADVISOR_SUGGESTED"),
            "invalid": kinds.count("LLM_INVALID_OUTPUT"),
            "error": kinds.count("LLM_ERROR"),
        }

    def summary(self) -> dict[str, Any]:
        return {"provider": self.settings.provider, "model": self.settings.model, "prompt_version": PROMPT_VERSION,
                "include_text": self.settings.include_text, **self.counts()}

    def advice_rows(self) -> list[dict[str, str]]:
        rows = []
        for r in sorted(self.results, key=lambda x: x.exception_id):
            if r.advice is None:
                continue
            a = r.advice
            rows.append({
                "exception_id": r.exception_id,
                "advisor": self.settings.provider,
                "model": self.settings.model,
                "prompt_version": PROMPT_VERSION,
                "category": a["category"],
                "suggested_action": a["suggested_action"],
                "confidence": a["confidence"],
                "explanation": a["explanation"],
                "evidence_fields": canon(sorted(a["evidence_fields"])).decode("utf-8"),
            })
        return rows


# ---------------------------------------------------------------- request


def _amount_sum(comps: list[Component]) -> Decimal | None:
    values = [c.amount for c in comps]
    if not values or any(v is None for v in values):
        return None
    return sum(values, Decimal(0))


def build_request(exc: ExceptionRecord, comps: list[Component], pseudonyms: Pseudonyms, include_text: bool,
                  money: Callable[[Decimal], str]) -> dict[str, Any]:
    expected = actual = None
    if exc.diff is not None:
        if exc.exception_type == "COMPOSITION_MISMATCH" and exc.detail:
            actual_d = -Decimal(exc.detail["payout_amount"])
            expected_d: Decimal | None = Decimal(exc.detail["member_net_sum"])
        else:
            actual_d = _amount_sum([c for c in comps if c.source != "processor"])
            expected_d = None if actual_d is None else actual_d - exc.diff
        if actual_d is not None and expected_d is not None:
            actual, expected = money(actual_d), money(expected_d)
    dates = sorted({c.local_date for c in comps if c.local_date is not None})
    refs: list[str] = []
    for c in comps:  # comps are in component ID order
        name = normalize_customer(c.row.customer_text)
        if name:
            code = pseudonyms.code(name)
            if code not in refs:
                refs.append(code)
    exception: dict[str, Any] = {
        "exception_id": exc.exception_id,
        "exception_type": exc.exception_type,
        "layer": exc.layer,
        "rule": exc.rule,
        "component_kinds": sorted({c.kind for c in comps if c.kind}),
        "expected_amount": expected,
        "actual_amount": actual,
        "diff": None if exc.diff is None else money(exc.diff),
        "proposed_adjustment_amount": exc.proposed_adjustment["amount"] if exc.proposed_adjustment else None,
        "local_dates": [d.isoformat() for d in dates],
        "day_gap": (dates[-1] - dates[0]).days if len(dates) >= 2 else None,
        "candidate_scores": [c["score"] for c in (exc.candidates or [])],
        "customer_refs": sorted(refs),
    }
    if include_text:
        texts, seen_rows = [], set()
        for c in comps:
            if id(c.row) in seen_rows:
                continue
            seen_rows.add(id(c.row))
            text = c.row.free_text
            if text:
                texts.append(scrub_text(text))
        exception["text"] = texts
    return {
        "prompt_version": PROMPT_VERSION,
        "exception": exception,
        "allowed": {"category": CATEGORIES, "suggested_action": ACTIONS, "confidence": CONFIDENCE},
    }


# ---------------------------------------------------------------- validation


def validate_response(text: str, request: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Return (validation, advice). validation is 'ok' or the first failing stage."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return "json", None
    if not isinstance(data, dict):
        return "json", None
    if set(data) != RESPONSE_KEYS:
        return "schema", None
    category, action, confidence = data["category"], data["suggested_action"], data["confidence"]
    explanation, evidence = data["explanation"], data["evidence_fields"]
    if not (isinstance(category, str) and category in CATEGORIES
            and isinstance(action, str) and action in ACTIONS
            and isinstance(confidence, str) and confidence in CONFIDENCE
            and isinstance(explanation, str) and len(explanation) <= EXPLANATION_LIMIT
            and isinstance(evidence, list) and all(isinstance(x, str) for x in evidence)):
        return "schema", None
    if any(name not in request["exception"] for name in evidence):
        return "evidence_fields", None
    if STATUS_CLAIM_RE.search(explanation):
        return "status_claim", None
    return "ok", data


# ---------------------------------------------------------------- run


def advise(exceptions: list[ExceptionRecord], components: dict[str, Component], settings: AdvisorSettings,
           transport: Transport, money: Callable[[Decimal], str]) -> AdvisorRun:
    run = AdvisorRun(settings)
    pseudonyms = Pseudonyms()
    for exc in sorted(exceptions, key=lambda e: e.exception_id):
        comps = [components[cid] for cid in sorted(exc.component_ids)]
        request = build_request(exc, comps, pseudonyms, settings.include_text, money)
        base = {"provider": settings.provider, "model": settings.model, "prompt_version": PROMPT_VERSION,
                "request_sha256": sha256_hex(canon(request))}
        try:
            response = transport(request)
        except TimeoutError:
            run.results.append(AdviceResult(exc.exception_id, "LLM_ERROR",
                                            {**base, "response_sha256": None, "validation": "timeout"}))
            continue
        except Exception as err:  # provider failure never stops the run
            run.results.append(AdviceResult(exc.exception_id, "LLM_ERROR", {
                **base, "response_sha256": None, "validation": f"error:{type(err).__name__}"}))
            continue
        response_text = response if isinstance(response, str) else ""
        base["response_sha256"] = sha256_hex(response_text.encode("utf-8"))
        validation, advice = validate_response(response if isinstance(response, str) else None, request)
        if advice is None:
            run.results.append(AdviceResult(exc.exception_id, "LLM_INVALID_OUTPUT", {**base, "validation": validation}))
        else:
            run.results.append(AdviceResult(exc.exception_id, "ADVISOR_SUGGESTED",
                                            {**base, "validation": "ok", "advice": advice}, advice=advice))
    return run

