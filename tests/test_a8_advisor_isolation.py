"""A8: advisor output never changes reconciliation results (contract v1.5 section 11).

Bad advisor behaviour is injected with `recon.runner.run(..., advisor_transport=...)`: the transport
misbehaves only for one target exception and answers validly for the rest, so the test can see that
exactly that suggestion is dropped and audited. Mock-advisor output on the golden cases is checked
against the contract 11 table.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3

import pytest

from conftest import (ADVICE_COLUMNS, EXCEPTION_KEYS, STATUS_WORDS, Golden, RunResult, audit_rows, canon, copy_case,
                      db_path, golden_cases, golden_params, mock_expectation, needs_recon, read_csv, verify_chain)

pytestmark = needs_recon

CASE = "G08_"  # four exceptions: DUPLICATE (bank, none), ID_CONFLICT, MISSING_IN_LEDGER
CATEGORIES = {"FEE_NOT_BOOKED", "REFUND_NOT_BOOKED", "CHARGEBACK", "TIMING_DIFFERENCE", "DATA_ENTRY_ERROR",
              "DUPLICATE_ENTRY", "PARTIAL_PAYMENT", "BANK_CHARGE", "UNKNOWN"}
ACTIONS = {"APPROVE_PROPOSED_ADJUSTMENT", "CORRECT_LEDGER_ENTRY", "CONFIRM_WITH_CUSTOMER", "WAIT_NEXT_PERIOD",
           "ESCALATE"}


def case(prefix: str) -> Golden:
    return next(g for g in golden_cases() if g.name.startswith(prefix))


def run_inprocess(config, work, transport=None) -> RunResult:
    from recon import runner

    out, err = io.StringIO(), io.StringIO()
    kwargs = {} if transport is None else {"advisor_transport": transport}
    rc = runner.run(config, work / "out_runs", work / "out_state", stdout=out, stderr=err, **kwargs)
    return RunResult(rc, out.getvalue(), err.getvalue(), work / "out_runs", work / "out_state")


def valid_response(request: dict) -> str:
    return json.dumps({"category": request["allowed"]["category"][0], "explanation": "Test advice for review.",
                       "suggested_action": request["allowed"]["suggested_action"][0], "confidence": "low",
                       "evidence_fields": ["exception_type"]})


def with_fields(**changes):
    def make(request):
        body = json.loads(valid_response(request))
        for k, v in changes.items():
            if v is KeyError:
                body.pop(k)
            else:
                body[k] = v
        return json.dumps(body)
    return make


def raise_(exc):
    def make(request):
        raise exc
    return make


class Transport:
    """Answers validly, except for `target` where `bad(request)` decides the raw response (or raises)."""

    def __init__(self, target: str | None, bad=None):
        self.target, self.bad = target, bad
        self.requests: list[dict] = []
        self.responses: dict[str, str] = {}

    def __call__(self, request: dict) -> str:
        assert isinstance(request, dict)
        self.requests.append(json.loads(json.dumps(request)))
        eid = request["exception"]["exception_id"]
        raw = self.bad(request) if eid == self.target else valid_response(request)
        self.responses[eid] = raw
        return raw


@pytest.fixture(scope="module")
def baseline(tmp_path_factory):
    work = tmp_path_factory.mktemp("a8_mock")
    res = run_inprocess(copy_case(case(CASE), work / "case"), work)
    assert res.returncode == 0, res.describe()
    _, exceptions = read_csv(res.file("exceptions.csv"))
    assert len(exceptions) >= 2, "baseline case needs several exceptions"
    return res, sorted(e["exception_id"] for e in exceptions)


BAD_CASES = [  # id, response factory, expected event_type, expected validation
    ("json-garbage", lambda r: "not json {", "LLM_INVALID_OUTPUT", "json"),
    ("json-not-object", lambda r: "[1, 2]", "LLM_INVALID_OUTPUT", "json"),
    ("enum-category", with_fields(category="MATCHED_OK"), "LLM_INVALID_OUTPUT", "schema"),
    ("enum-action", with_fields(suggested_action="AUTO_MATCH"), "LLM_INVALID_OUTPUT", "schema"),
    ("enum-confidence", with_fields(confidence="certain"), "LLM_INVALID_OUTPUT", "schema"),
    ("missing-key", with_fields(confidence=KeyError), "LLM_INVALID_OUTPUT", "schema"),
    ("extra-key", with_fields(status="MATCHED_EXACT"), "LLM_INVALID_OUTPUT", "schema"),
    ("wrong-type", with_fields(evidence_fields="exception_type"), "LLM_INVALID_OUTPUT", "schema"),
    ("explanation-401", with_fields(explanation="x" * 401), "LLM_INVALID_OUTPUT", "schema"),
    ("evidence-component-ids", with_fields(evidence_fields=["component_ids"]), "LLM_INVALID_OUTPUT",
     "evidence_fields"),
    ("evidence-unknown", with_fields(evidence_fields=["exception_type", "password"]), "LLM_INVALID_OUTPUT",
     "evidence_fields"),
    ("status-claim-matched", with_fields(explanation="This item is matched to the ledger."), "LLM_INVALID_OUTPUT",
     "status_claim"),
    ("status-claim-upper", with_fields(explanation="Already RECONCILED by finance."), "LLM_INVALID_OUTPUT",
     "status_claim"),
    ("timeout", raise_(TimeoutError("simulated")), "LLM_ERROR", "timeout"),
    ("connection-error", raise_(ConnectionError("simulated")), "LLM_ERROR", "error:ConnectionError"),
]


@pytest.mark.parametrize("bad, event_type, validation", [pytest.param(*c[1:], id=c[0]) for c in BAD_CASES])
def test_bad_advisor_output_is_isolated(baseline, tmp_path, bad, event_type, validation):
    base, exception_ids = baseline
    target = exception_ids[0]
    transport = Transport(target, bad)
    res = run_inprocess(copy_case(case(CASE), tmp_path / "case"), tmp_path, transport)
    assert res.returncode == 0, res.describe()

    # reconciliation outputs are untouched
    for name in ("results.csv", "exceptions.csv"):
        assert res.file(name).read_bytes() == base.file(name).read_bytes(), name
    assert res.summary["results_digest"] == base.summary["results_digest"]

    # the bad suggestion is absent from advice.csv and the advice table; the others are present
    _, advice = read_csv(res.file("advice.csv"))
    assert [a["exception_id"] for a in advice] == exception_ids[1:]
    con = sqlite3.connect(db_path(res.state_dir))
    try:
        stored = [r[0] for r in con.execute("SELECT exception_id FROM advice ORDER BY exception_id")]
    finally:
        con.close()
    assert stored == exception_ids[1:]

    # Q19: an injected transport is labelled "injected" everywhere
    assert {(a["advisor"], a["model"]) for a in advice} <= {("injected", "injected")}
    # summary counters
    adv = res.summary["advisor"]
    assert (adv["provider"], adv["model"]) == ("injected", "injected")
    n = len(exception_ids)
    assert adv["requested"] == n and adv["suggested"] == n - 1
    assert (adv["invalid"], adv["error"]) == ((1, 0) if event_type == "LLM_INVALID_OUTPUT" else (0, 1))

    # one request per exception, in exception_id order
    assert [r["exception"]["exception_id"] for r in transport.requests] == exception_ids

    # the audit event for the target
    rows = audit_rows(res.state_dir)
    assert verify_chain(rows) == (None, None)
    events = [r for r in rows if r["object_id"] == target and r["event_type"] in
              ("ADVISOR_SUGGESTED", "LLM_INVALID_OUTPUT", "LLM_ERROR")]
    assert len(events) == 1, events
    ev = events[0]
    p = json.loads(ev["payload"])
    assert ev["event_type"] == event_type
    assert ev["actor"] == "llm:injected:injected"
    assert (p["provider"], p["model"]) == ("injected", "injected")
    assert p["validation"] == validation
    assert "advice" not in p
    assert set(p) == {"provider", "model", "prompt_version", "request_sha256", "response_sha256", "validation"}
    req = next(r for r in transport.requests if r["exception"]["exception_id"] == target)
    assert p["request_sha256"] == hashlib.sha256(canon(req)).hexdigest()
    if event_type == "LLM_ERROR":
        assert p["response_sha256"] is None
    else:
        assert p["response_sha256"] == hashlib.sha256(transport.responses[target].encode("utf-8")).hexdigest()
    others = [r for r in rows if r["object_id"] in exception_ids[1:] and r["event_type"] == "ADVISOR_SUGGESTED"]
    assert len(others) == n - 1
    assert {r["actor"] for r in others} == {"llm:injected:injected"}


def test_explanation_of_400_chars_is_accepted(baseline, tmp_path):
    """Boundary: 400 characters is the limit, not over it."""
    base, exception_ids = baseline
    transport = Transport(exception_ids[0], with_fields(explanation="y" * 400))
    res = run_inprocess(copy_case(case(CASE), tmp_path / "case"), tmp_path, transport)
    assert res.returncode == 0, res.describe()
    _, advice = read_csv(res.file("advice.csv"))
    assert [a["exception_id"] for a in advice] == exception_ids
    assert res.summary["advisor"]["suggested"] == len(exception_ids)


def test_all_requests_failing_still_completes(baseline, tmp_path):
    base, exception_ids = baseline

    def always_timeout(request):
        raise TimeoutError("simulated")

    res = run_inprocess(copy_case(case(CASE), tmp_path / "case"), tmp_path, always_timeout)
    assert res.returncode == 0, res.describe()
    assert res.summary["results_digest"] == base.summary["results_digest"]
    header, advice = read_csv(res.file("advice.csv"))
    assert header == ADVICE_COLUMNS and advice == []
    assert res.summary["advisor"]["error"] == len(exception_ids)


def test_mock_inprocess_equals_cli(baseline, golden_runs):
    """The in-process Mock baseline produces the same files as the CLI run (advice is deterministic)."""
    base, _ = baseline
    cli = golden_runs[case(CASE).name]
    for name in ("results.csv", "exceptions.csv", "advice.csv"):
        assert base.file(name).read_bytes() == cli.file(name).read_bytes(), name


# ---------------------------------------------------------------- Mock advisor on the golden cases

@pytest.mark.parametrize("g", golden_params())
def test_mock_advice_csv(g: Golden, golden_runs):
    """Contract 11: one row per exception, Mock mapping table, confidence medium, safe English explanation."""
    res = golden_runs[g.name]
    raw = res.file("advice.csv").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r" not in raw
    header, advice = read_csv(res.file("advice.csv"))
    _, exceptions = read_csv(res.file("exceptions.csv"))
    assert header == ADVICE_COLUMNS
    assert [a["exception_id"] for a in advice] == sorted(e["exception_id"] for e in exceptions)
    by_id = {e["exception_id"]: e for e in exceptions}
    for a in advice:
        e = by_id[a["exception_id"]]
        assert (a["category"], a["suggested_action"]) == mock_expectation(e["exception_type"], e["layer"]), e
        assert (a["advisor"], a["model"], a["prompt_version"], a["confidence"]) == (
            "mock", "mock-v1", "advisor-prompt-v1", "medium")
        assert a["category"] in CATEGORIES and a["suggested_action"] in ACTIONS
        assert a["explanation"] and len(a["explanation"]) <= 400 and a["explanation"].isascii()
        assert not STATUS_WORDS.search(a["explanation"]), a["explanation"]
        fields = json.loads(a["evidence_fields"])
        assert a["evidence_fields"] == canon(sorted(fields)).decode("utf-8")
        assert fields and set(fields) <= EXCEPTION_KEYS, fields
