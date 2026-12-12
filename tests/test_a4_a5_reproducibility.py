"""A4 (same input twice -> same results_digest) and A5 (row order and out-of-scope noise).

A5 setup per golden case: every CSV input gets its data rows shuffled with fixed seeds; a second
variant also appends bank lines that carry neither the bank keyword nor a payout token, dated inside
the existing bank date range so default coverage does not move.
"""

from __future__ import annotations

import random

import pytest

from conftest import Golden, copy_case, golden_params, needs_recon, read_csv, run_golden, run_recon, write_csv

pytestmark = needs_recon

SHUFFLE_SEEDS = (1, 7)
NOISE_DESCRIPTIONS = ["OFFICE RENT NOVEMBER", "PAYROLL ADP 1130", "AWS INVOICE 88812", "TRANSFER TO SAVINGS"]


def _results(res) -> dict[str, dict]:
    return {r["component_id"]: r for r in read_csv(res.file("results.csv"))[1]}


def _shuffle_inputs(case_dir, seed: int) -> None:
    rng = random.Random(seed)
    for path in sorted(case_dir.glob("*.csv")):
        header, rows = read_csv(path)
        original = list(rows)
        for _ in range(5):  # make sure the order really changes when there are >= 2 rows
            rng.shuffle(rows)
            if len(rows) < 2 or rows != original:
                break
        write_csv(path, header, rows)


def _add_noise_bank_lines(case_dir) -> list[str]:
    header, rows = read_csv(case_dir / "bank.csv")
    # In-period dates no later than the file's max date, so the default bank coverage stays put.
    dates = sorted(r["date"] for r in rows if "2026-11-01" <= r["date"] <= "2026-11-30") or ["2026-11-15"]
    added = []
    for i, desc in enumerate(NOISE_DESCRIPTIONS):
        ref = f"NOISE{i + 1:02d}"
        rows.insert(i % (len(rows) + 1), {"date": dates[i % len(dates)], "description": desc,
                                          "amount": f"-{1250 + i * 17}.40", "bank_ref": ref, "balance": ""})
        added.append(f"bank:{ref}")
    write_csv(case_dir / "bank.csv", header, rows)
    return added


@pytest.mark.parametrize("g", golden_params())
def test_a4_two_runs_same_digest(g: Golden, tmp_path):
    first = run_golden(g, tmp_path / "first")
    second = run_golden(g, tmp_path / "second")
    assert first.summary["results_digest"] == second.summary["results_digest"]
    for name in ("results.csv", "exceptions.csv"):
        assert first.file(name).read_bytes() == second.file(name).read_bytes(), name


@pytest.mark.parametrize("g", golden_params())
def test_a5_shuffled_rows_keep_digest(g: Golden, tmp_path):
    baseline = run_golden(g, tmp_path / "base")
    for seed in SHUFFLE_SEEDS:
        work = tmp_path / f"shuffled_{seed}"
        config = copy_case(g, work / "case")
        _shuffle_inputs(config.parent, seed)
        res = run_recon(config, work)
        assert res.returncode == 0, res.describe()
        assert res.summary["results_digest"] == baseline.summary["results_digest"], f"seed {seed}"


@pytest.mark.parametrize("g", golden_params())
def test_a5_out_of_scope_noise_keeps_matches(g: Golden, tmp_path):
    baseline = _results(run_golden(g, tmp_path / "base"))
    work = tmp_path / "noisy"
    config = copy_case(g, work / "case")
    added = _add_noise_bank_lines(config.parent)
    _shuffle_inputs(config.parent, SHUFFLE_SEEDS[0])
    res = run_recon(config, work)
    assert res.returncode == 0, res.describe()
    noisy = _results(res)
    for cid, row in baseline.items():
        if row["status"].startswith("MATCHED_"):
            got = noisy[cid]
            assert (got["status"], got["match_group"]) == (row["status"], row["match_group"]), cid
    assert set(noisy) == set(baseline) | set(added)
    for cid in added:
        assert (noisy[cid]["status"], noisy[cid]["rule"], noisy[cid]["layer"]) == ("OUT_OF_SCOPE", "L1-S", "bank"), cid
    assert res.summary["layers"]["bank"]["out_of_scope"] == len(added) + sum(
        r["status"] == "OUT_OF_SCOPE" for r in baseline.values())
