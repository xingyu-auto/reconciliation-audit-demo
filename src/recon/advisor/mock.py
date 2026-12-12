"""Offline deterministic Advisor: fixed mapping by exception type, English template explanation."""

from __future__ import annotations

import json
from typing import Any

PROVIDER = "mock"
MODEL = "mock-v1"

_MAPPING = {
    "FEE_UNRECORDED": ("FEE_NOT_BOOKED", "APPROVE_PROPOSED_ADJUSTMENT"),
    "REFUND_UNRECORDED": ("REFUND_NOT_BOOKED", "APPROVE_PROPOSED_ADJUSTMENT"),
    "DISPUTE_UNRECORDED": ("CHARGEBACK", "APPROVE_PROPOSED_ADJUSTMENT"),
    "PARTIAL_PAYMENT": ("PARTIAL_PAYMENT", "CONFIRM_WITH_CUSTOMER"),
    "TIMING_CUTOFF": ("TIMING_DIFFERENCE", "WAIT_NEXT_PERIOD"),
    "WINDOW_INCOMPLETE": ("TIMING_DIFFERENCE", "WAIT_NEXT_PERIOD"),
    "MISSING_IN_LEDGER": ("DATA_ENTRY_ERROR", "CORRECT_LEDGER_ENTRY"),
    "INVALID_RECORD": ("DATA_ENTRY_ERROR", "CORRECT_LEDGER_ENTRY"),
    "DUPLICATE": ("DUPLICATE_ENTRY", "CORRECT_LEDGER_ENTRY"),
    "ID_CONFLICT": ("DATA_ENTRY_ERROR", "ESCALATE"),
}


def classify(exception_type: str, layer: str) -> tuple[str, str]:
    if exception_type == "AMOUNT_MISMATCH":
        return ("BANK_CHARGE", "ESCALATE") if layer == "bank" else ("DATA_ENTRY_ERROR", "CORRECT_LEDGER_ENTRY")
    return _MAPPING.get(exception_type, ("UNKNOWN", "ESCALATE"))


def mock_transport(request: dict[str, Any]) -> str:
    """Build the response only from the structured request fields."""
    exc = request["exception"]
    category, action = classify(exc["exception_type"], exc["layer"])
    used = ["exception_type", "layer", "rule"]
    parts = [f"{exc['exception_type']} raised on the {exc['layer']} layer by rule {exc['rule']}."]
    if exc.get("diff") is not None:
        parts.append(f"Actual minus expected amount is {exc['diff']}.")
        used.append("diff")
    if exc.get("proposed_adjustment_amount") is not None:
        parts.append(f"The engine proposes an adjusting entry of {exc['proposed_adjustment_amount']}.")
        used.append("proposed_adjustment_amount")
    if exc.get("day_gap") is not None:
        parts.append(f"Related dates are {exc['day_gap']} day(s) apart.")
        used.append("day_gap")
    if exc.get("candidate_scores"):
        parts.append(f"Possible counterparts scored {', '.join(str(s) for s in exc['candidate_scores'])}.")
        used.append("candidate_scores")
    parts.append(f"Suggested next step: {action}.")
    response = {
        "category": category,
        "explanation": " ".join(parts)[:400],
        "suggested_action": action,
        "confidence": "medium",
        "evidence_fields": sorted(used),
    }
    return json.dumps(response, sort_keys=True)
