"""A9: what leaves the process towards the advisor (contract v1.5 section 11).

Every request is captured with an injected transport (`recon.runner.run(..., advisor_transport=...)`).
Default config: no raw customer names, descriptions, memos, e-mails, component IDs or record IDs.
include_text=true: free text is present only after e-mail / phone / 6+ digit redaction and 200-char
truncation. Datasets: every golden case, fixture F01 (e-mails, phones, long numbers, injection text)
and the committed demo data.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import tomllib
from datetime import date
from pathlib import Path

import pytest

from conftest import (money, DEMO_DIR, EXCEPTION_KEYS, FIXTURE_DIR, RawInputs, RunResult, canon, golden_cases, needs_recon,
                      normalize_name, read_csv)

pytestmark = needs_recon

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
LONGNUM = re.compile(r"\d{6,}")
CUST = re.compile(r"CUST_\d{4}")
CATEGORIES = ["FEE_NOT_BOOKED", "REFUND_NOT_BOOKED", "CHARGEBACK", "TIMING_DIFFERENCE", "DATA_ENTRY_ERROR",
              "DUPLICATE_ENTRY", "PARTIAL_PAYMENT", "BANK_CHARGE", "UNKNOWN"]
ACTIONS = ["APPROVE_PROPOSED_ADJUSTMENT", "CORRECT_LEDGER_ENTRY", "CONFIRM_WITH_CUSTOMER", "WAIT_NEXT_PERIOD",
           "ESCALATE"]


def redact(text: str) -> str:
    """Contract 11 include_text pipeline: e-mail, phone, 6+ digits, then truncate to 200 characters."""
    text = EMAIL.sub("[EMAIL]", text)
    text = PHONE.sub("[PHONE]", text)
    text = LONGNUM.sub("[NUM]", text)
    return text[:200]


def expected_texts(raw: RawInputs, component_ids: list[str]) -> list[str]:
    """Q23: components by ID asc -> their raw rows, each row once; processor/bank description, ledger memo;
    blank values skipped; each text redacted and truncated."""
    seen, out = set(), []
    for cid in sorted(component_ids):
        source = cid.split(":", 1)[0]
        for row in raw.rows_for(cid):
            key = (source, canon(row))  # identical PRE-2 copies are one row of the kept component
            if key in seen:
                continue
            seen.add(key)
            text = row.get(RawInputs.TEXT_COL[source], "")
            if text.strip():
                out.append(redact(text))
    return out


def expected_actual(e: dict, results: dict[str, dict]) -> tuple[str | None, str | None]:
    """Contract 11 revision: only for exceptions with a diff. actual = non-processor side total,
    expected = actual - diff; COMPOSITION_MISMATCH: actual = -payout_amount, expected = member_net_sum."""
    from decimal import Decimal
    if e["exception_type"] == "COMPOSITION_MISMATCH":
        d = json.loads(e["detail"])
        return d["member_net_sum"], money(-Decimal(d["payout_amount"]))
    if e["exception_type"] not in ("AMOUNT_MISMATCH", "PARTIAL_PAYMENT"):
        return None, None
    actual = sum((Decimal(results[c]["amount"]) for c in e["component_ids"].split(";")
                  if not c.startswith("processor:")), Decimal("0"))
    return money(actual - Decimal(e["diff"])), money(actual)


def sources() -> dict[str, Path]:
    found = {g.name: g.path for g in golden_cases()}
    found["F01_privacy_injection"] = FIXTURE_DIR / "F01_privacy_injection"
    found["demo"] = DEMO_DIR
    return found


SOURCE_NAMES = list(sources())


def set_include_text(config: Path, value: bool) -> None:
    text = config.read_text(encoding="utf-8")
    flag = "true" if value else "false"
    adv = tomllib.loads(text).get("advisor")
    if adv is None:
        text += f'\n[advisor]\nprovider = "mock"\ninclude_text = {flag}\n'
    elif "include_text" in adv:
        text = re.sub(r"(?m)^(\s*include_text\s*=\s*)\S+", rf"\g<1>{flag}", text)
    else:
        text = re.sub(r"(?m)^\[advisor\]\s*$", f"[advisor]\ninclude_text = {flag}", text)
    config.write_text(text, encoding="utf-8")
    assert tomllib.loads(text)["advisor"]["include_text"] is value


class Capture:
    def __init__(self):
        self.requests: list[dict] = []

    def __call__(self, request: dict) -> str:
        self.requests.append(json.loads(json.dumps(request)))
        return json.dumps({"category": "UNKNOWN", "explanation": "Captured for privacy test.",
                           "suggested_action": "ESCALATE", "confidence": "low", "evidence_fields": ["exception_type"]})


class Captured:
    def __init__(self, case_dir: Path, res: RunResult, requests: list[dict]):
        self.case_dir, self.res, self.requests = case_dir, res, requests
        self.raw = RawInputs(case_dir)
        _, self.results = read_csv(res.file("results.csv"))
        _, self.exceptions = read_csv(res.file("exceptions.csv"))


@pytest.fixture(scope="module")
def captured(tmp_path_factory):
    from recon import runner

    cache: dict = {}

    def get(name: str, include_text: bool) -> Captured:
        key = (name, include_text)
        if key not in cache:
            src = sources()[name]
            assert src.is_dir(), f"input data not found: {src}"
            work = tmp_path_factory.mktemp(f"a9_{name[:12]}_{int(include_text)}")
            case_dir = work / "case"
            shutil.copytree(src, case_dir, ignore=shutil.ignore_patterns("expected.json"))
            set_include_text(case_dir / "recon.toml", include_text)
            cap = Capture()
            out, err = io.StringIO(), io.StringIO()
            rc = runner.run(case_dir / "recon.toml", work / "out_runs", work / "out_state", stdout=out, stderr=err,
                            advisor_transport=cap)
            res = RunResult(rc, out.getvalue(), err.getvalue(), work / "out_runs", work / "out_state")
            assert rc == 0, res.describe()
            cache[key] = Captured(case_dir, res, cap.requests)
        return cache[key]

    return get


def walk_values(obj):
    """String values (not keys) anywhere inside obj."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from walk_values(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_values(v)


def walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from walk_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk_strings(v)


# ---------------------------------------------------------------- default configuration

@pytest.mark.parametrize("name", SOURCE_NAMES)
def test_request_shape_default(captured, name):
    c = captured(name, False)
    assert [r["exception"]["exception_id"] for r in c.requests] == sorted(e["exception_id"] for e in c.exceptions)
    by_id = {e["exception_id"]: e for e in c.exceptions}
    kinds = {r["component_id"]: r for r in c.results}
    for req in c.requests:
        assert set(req) == {"prompt_version", "exception", "allowed"}
        assert req["prompt_version"] == "advisor-prompt-v1"
        assert set(req["allowed"]) == {"category", "suggested_action", "confidence"}
        assert set(req["allowed"]["category"]) == set(CATEGORIES)
        assert set(req["allowed"]["suggested_action"]) == set(ACTIONS)
        assert req["allowed"]["confidence"] == ["low", "medium", "high"]
        ex = req["exception"]
        assert set(ex) == EXCEPTION_KEYS, sorted(set(ex) ^ EXCEPTION_KEYS)
        e = by_id[ex["exception_id"]]
        assert (ex["exception_type"], ex["layer"], ex["rule"]) == (e["exception_type"], e["layer"], e["rule"])
        assert ex["diff"] == (e["diff"] or None)
        adj = json.loads(e["proposed_adjustment"]) if e["proposed_adjustment"] else None
        assert ex["proposed_adjustment_amount"] == (adj["amount"] if adj else None)
        members = e["component_ids"].split(";")
        assert (ex["expected_amount"], ex["actual_amount"]) == expected_actual(e, kinds), e["exception_id"]
        assert ex["component_kinds"] == sorted({kinds[m]["kind"] for m in members} - {""})  # Q25
        want_dates = sorted({kinds[m]["local_date"] for m in members} - {""})
        assert ex["local_dates"] == want_dates
        gap = (date.fromisoformat(want_dates[-1]) - date.fromisoformat(want_dates[0])).days if len(
            want_dates) >= 2 else None
        assert ex["day_gap"] == gap
        cands = json.loads(e["candidates"]) if e["candidates"] else []
        assert ex["candidate_scores"] == [x["score"] for x in cands]  # Q26: same order as candidates
        assert all(CUST.fullmatch(x) for x in ex["customer_refs"]), ex["customer_refs"]


@pytest.mark.parametrize("name", SOURCE_NAMES)
def test_no_private_text_default(captured, name):
    """Default config: no raw names, descriptions/memos, e-mails, component IDs or raw record IDs."""
    c = captured(name, False)
    names = {n for n in c.raw.all_values("name") if len(n) >= 3}
    texts = {t for t in c.raw.all_values("text") if len(t) >= 6}
    record_ids = c.raw.all_values("id")
    component_ids = {r["component_id"] for r in c.results}
    problems = []
    for req in c.requests:
        blob = canon(req).decode("utf-8")
        eid = req["exception"]["exception_id"]
        problems += [f"{eid}: e-mail {m!r}" for m in EMAIL.findall(blob)]
        # Names and free text are searched in the values of the `exception` object (the only data part of the
        # request); `allowed` is a fixed enum list, so a description such as "Chargeback" must not match CHARGEBACK.
        data = "\n".join(v for v in walk_values(req["exception"])).lower()
        problems += [f"{eid}: customer name {n!r}" for n in names if n.lower() in data]
        problems += [f"{eid}: free text {t!r}" for t in texts if t.lower() in data]
        problems += [f"{eid}: component id {cid!r}" for cid in component_ids if cid in blob]
        values = set(walk_strings(req))
        problems += [f"{eid}: record id {rid!r}" for rid in record_ids if rid in values
                     or (len(rid) >= 5 and rid in blob)]
        if "text" in req["exception"]:
            problems.append(f"{eid}: text sent although include_text=false")
    assert not problems, "\n".join(sorted(set(problems))[:40])


@pytest.mark.parametrize("name", SOURCE_NAMES)
def test_pseudonyms_follow_first_appearance(captured, name):
    """Contract 11: CUST_0001.. numbered by first appearance of the normalized name, walking exceptions by
    exception_id and components by ID; same name -> same pseudonym."""
    c = captured(name, False)
    mapping: dict[str, str] = {}
    want: dict[str, set[str]] = {}
    for e in sorted(c.exceptions, key=lambda e: e["exception_id"]):
        refs = set()
        for cid in sorted(e["component_ids"].split(";")):
            for raw_name in c.raw.names(cid):
                n = normalize_name(raw_name)
                if n:
                    mapping.setdefault(n, f"CUST_{len(mapping) + 1:04d}")
                    refs.add(mapping[n])
        want[e["exception_id"]] = refs
    got = {r["exception"]["exception_id"]: r["exception"]["customer_refs"] for r in c.requests}
    diffs = {k: (sorted(want[k]), got.get(k)) for k in want if sorted(want[k]) != got.get(k)}  # Q24: unique, asc
    assert not diffs, f"exception_id: (expected, got) {diffs}"


# ---------------------------------------------------------------- include_text = true

def test_redaction_oracle_self_check():
    assert redact("Order for jane.roe@example.com call +1 (212) 555-0199 acct 12345678901") == (
        "Order for [EMAIL] call [PHONE] acct [PHONE]")
    assert redact("-2+3 invoice 1234567") == "-2+3 invoice [NUM]"
    assert redact("STRIPE DEPOSIT ref 9876543210 contact john.doe@mail.test") == (
        "STRIPE DEPOSIT ref [PHONE] contact [EMAIL]")
    assert len(redact("a" * 250)) == 200


@pytest.mark.parametrize("name", SOURCE_NAMES)
def test_include_text_is_redacted(captured, name):
    c = captured(name, True)
    by_id = {e["exception_id"]: e for e in c.exceptions}
    problems = []
    for req in c.requests:
        ex = req["exception"]
        eid = ex["exception_id"]
        assert set(ex) == EXCEPTION_KEYS | {"text"}, sorted(set(ex) ^ (EXCEPTION_KEYS | {"text"}))
        assert isinstance(ex["text"], list) and all(isinstance(t, str) for t in ex["text"])
        for t in ex["text"]:
            if len(t) > 200:
                problems.append(f"{eid}: text longer than 200: {len(t)}")
            for label, pat in (("e-mail", EMAIL), ("phone", PHONE), ("6+ digits", LONGNUM)):
                problems += [f"{eid}: {label} {m!r} in {t!r}" for m in pat.findall(t)]
        blob = canon(req).decode("utf-8")
        problems += [f"{eid}: e-mail {m!r} in request" for m in EMAIL.findall(blob)]
        problems += [f"{eid}: component id {cid!r}" for cid in (r["component_id"] for r in c.results) if cid in blob]
        expected = expected_texts(c.raw, by_id[eid]["component_ids"].split(";"))
        if ex["text"] != expected:
            problems.append(f"{eid}: text {ex['text']} != expected {expected}")
    assert not problems, "\n".join(problems[:40])


@pytest.mark.parametrize("name", SOURCE_NAMES)
def test_include_text_does_not_change_results(captured, name):
    off, on = captured(name, False), captured(name, True)
    for f in ("results.csv", "exceptions.csv"):
        assert off.res.file(f).read_bytes() == on.res.file(f).read_bytes(), f
    assert on.res.summary["advisor"]["include_text"] is True and off.res.summary["advisor"]["include_text"] is False


def test_fixture_exercises_sensitive_text(captured):
    """Guard: F01 must actually route e-mails, phones and long numbers into exceptions, else A9 proves nothing."""
    c = captured("F01_privacy_injection", True)
    sent = [t for r in c.requests for t in r["exception"]["text"]]
    assert any("[EMAIL]" in t for t in sent) and any("[PHONE]" in t for t in sent) and any("[NUM]" in t for t in sent)
