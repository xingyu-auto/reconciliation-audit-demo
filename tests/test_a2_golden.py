"""A2 / A10: every hand-written golden case reproduces its answer key 100% (spec 9, contract 5-8).

Each case runs once through `python -m recon run`; results.csv, exceptions.csv and the
contract summary keys are compared field by field with expected.json.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from conftest import (CONTRACT_VERSION, EXCEPTIONS_COLUMNS, RESULTS_COLUMNS, Golden, expected_exception_rows,
                      expected_results_rows, golden_params, needs_recon, read_csv)

pytestmark = needs_recon


def _diff_rows(expected: dict[str, dict], actual: dict[str, dict]) -> list[str]:
    lines = []
    for key in sorted(set(expected) | set(actual)):
        e, a = expected.get(key), actual.get(key)
        if e is None:
            lines.append(f"unexpected row {key}: {a}")
        elif a is None:
            lines.append(f"missing row {key}: {e}")
        else:
            for col, val in e.items():
                if a.get(col) != val:
                    lines.append(f"{key}.{col}: expected {val!r}, got {a.get(col)!r}")
    return lines


@pytest.mark.parametrize("g", golden_params())
def test_results_csv_matches_golden(g: Golden, golden_runs):
    res = golden_runs[g.name]
    header, rows = read_csv(res.file("results.csv"))
    assert header == RESULTS_COLUMNS
    actual = {r["component_id"]: r for r in rows}
    assert len(actual) == len(rows), "duplicate component_id rows"
    problems = _diff_rows(expected_results_rows(g.expected), actual)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("g", golden_params())
def test_exceptions_csv_matches_golden(g: Golden, golden_runs):
    res = golden_runs[g.name]
    header, rows = read_csv(res.file("exceptions.csv"))
    assert header == EXCEPTIONS_COLUMNS
    actual = {r["exception_id"]: r for r in rows}
    assert len(actual) == len(rows), "duplicate exception_id rows"
    problems = _diff_rows(expected_exception_rows(g.expected), actual)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("g", golden_params())
def test_output_csv_format(g: Golden, golden_runs):
    res = golden_runs[g.name]
    for name in ("results.csv", "exceptions.csv"):
        raw = res.file(name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} must not have a BOM"
        assert b"\r" not in raw, f"{name} must use \\n line endings"
        _, rows = read_csv(res.file(name))
        first = [r[next(iter(r))] for r in rows]
        assert first == sorted(first), f"{name} must be sorted by its first column"


@pytest.mark.parametrize("g", golden_params())
def test_summary_matches_golden(g: Golden, golden_runs):
    res = golden_runs[g.name]
    s = res.summary
    exp = g.expected["summary"]
    assert s["contract_version"] == CONTRACT_VERSION
    assert s["period"] == {"start": "2026-11-01", "end": "2026-11-30", "timezone": "America/New_York"}
    assert s["counts_by_status"] == exp["counts_by_status"]
    assert list(s["counts_by_status"]) == sorted(s["counts_by_status"])
    assert s["exceptions"]["count"] == exp["exceptions"]["count"]
    assert s["exceptions"]["by_type"] == exp["exceptions"]["by_type"]
    assert s["exceptions"]["net_diff"] == exp["exceptions"]["net_diff"]
    assert s["exceptions"]["abs_diff"] == exp["exceptions"]["abs_diff"]
    assert s["invalid_record_count"] == exp["invalid_record_count"]
    assert s["currency_mismatch_count"] == exp["currency_mismatch_count"]
    assert s["checks"]["payout_composition"] == exp["payout_composition"]
    digest = hashlib.sha256(res.file("results.csv").read_bytes() + res.file("exceptions.csv").read_bytes()).hexdigest()
    assert s["results_digest"] == digest
    assert f"digest={digest}" in res.stdout and "[DONE]" in res.stdout


@pytest.mark.parametrize("g", golden_params())
def test_summary_kpi_identity_per_layer(g: Golden, golden_runs):
    """Spec 8 / contract 8: total = matched + exceptions + out_of_scope + out_of_period, per layer."""
    s = golden_runs[g.name].summary
    comps = g.expected["components"]
    for layer in ("bank", "ledger", "none"):
        mine = [c for c in comps if c["layer"] == layer]
        got = s["layers"][layer]
        assert got["total"] == len(mine), layer
        if layer == "none":
            assert got["exceptions"] == len(mine)
            continue
        matched = sum(c["status"].startswith("MATCHED_") for c in mine)
        oos = sum(c["status"] == "OUT_OF_SCOPE" for c in mine)
        oop = sum(c["status"] == "OUT_OF_PERIOD" for c in mine)
        assert (got["matched"], got["out_of_scope"], got["out_of_period"]) == (matched, oos, oop), layer
        assert got["exceptions"] == len(mine) - matched - oos - oop, layer
        denom = len(mine) - oos - oop
        ratio = "1.0000" if denom == 0 else f"{matched / denom:.4f}"
        assert got["cleared_ratio"] == ratio, layer


def test_composition_error_leaves_bank_layer_unchanged(golden_runs):
    """A2-1: making the composition wrong changes nothing in the bank layer rows."""
    names = sorted(golden_runs)
    g1 = next(n for n in names if n.startswith("G01_"))
    g2 = next(n for n in names if n.startswith("G02_"))
    bank = lambda name: [r for r in read_csv(golden_runs[name].file("results.csv"))[1] if r["layer"] == "bank"]
    assert bank(g1) == bank(g2)
    types = [r["exception_type"] for r in read_csv(golden_runs[g2].file("exceptions.csv"))[1]]
    assert types == ["COMPOSITION_MISMATCH"]


def test_xlsx_datetime_with_time_is_warned(golden_runs):
    """Spec 3.5: a datetime cell with a non-zero time logs [WARN] and keeps the date."""
    name = next(n for n in golden_runs if n.startswith("G09_"))
    res = golden_runs[name]
    log = res.file("run.log").read_text(encoding="utf-8")
    warned = [line for line in (log + "\n" + res.stderr).splitlines() if "[WARN]" in line and ("LE602" in line or "ledger.xlsx:3" in line)]
    assert warned, "expected a [WARN] line naming LE602 (or ledger.xlsx:3) in run.log or stderr"


def test_run_dir_layout(golden_runs):
    """Spec 8: one run dir named {YYYYMMDD_HHMMSS}_{run_id[:6]} with the batch 1a files."""
    import re

    res = next(iter(golden_runs.values()))
    assert re.fullmatch(r"\d{8}_\d{6}_[0-9A-Za-z]{6}", res.run_dir.name), res.run_dir.name
    for name in ("results.csv", "exceptions.csv", "summary.json", "run.log"):
        assert res.file(name).is_file(), name
    json.loads(res.file("summary.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("g", golden_params())
def test_summary_advisor_block(g: Golden, golden_runs):
    """Contract 12 (v1.5): summary.json gains `advisor`; requested = suggested + invalid + error = exceptions.count."""
    s = golden_runs[g.name].summary
    adv = s["advisor"]
    assert set(adv) == {"provider", "model", "prompt_version", "include_text", "requested", "suggested", "invalid",
                        "error"}
    assert (adv["provider"], adv["model"], adv["prompt_version"]) == ("mock", "mock-v1", "advisor-prompt-v1")
    assert adv["include_text"] is False
    n = s["exceptions"]["count"]
    assert adv["requested"] == n == adv["suggested"] + adv["invalid"] + adv["error"]
    assert (adv["invalid"], adv["error"]) == (0, 0), "the Mock advisor never produces invalid output"


@pytest.mark.parametrize("g", golden_params())
def test_run_dir_contains_batch_1b_files(g: Golden, golden_runs):
    """Spec 8: the run directory holds report.xlsx, results/exceptions/advice CSVs, summary, audit head, run.log."""
    names = {p.name for p in golden_runs[g.name].run_dir.iterdir()}
    assert {"report.xlsx", "results.csv", "exceptions.csv", "advice.csv", "summary.json", "audit_head.json",
            "run.log"} <= names


@pytest.mark.parametrize("prefix, needles", [
    ("G11a_", [("processor.csv", "fee", "out of range"), ("processor.csv", "net", "out of range"),
               ("ledger.csv", "amount", "out of range")]),
    ("G11b_", [("ledger.xlsx", "amount", "out of range")]),
], ids=["G11a", "G11b"])
def test_out_of_range_warn_lines(prefix, needles, golden_runs):
    """contract-v1.6 section 1: the [WARN] line names the column and says "out of range"; the batch still finishes."""
    res = next(r for name, r in golden_runs.items() if name.startswith(prefix))
    warns = [ln for ln in res.stderr.splitlines() if ln.startswith("[WARN]")]
    for group in needles:
        assert any(all(n.lower() in ln.lower() for n in group) for ln in warns), (group, warns)
    assert "InvalidOperation" not in res.stderr and "Traceback" not in res.stderr
