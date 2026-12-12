"""`recon demo`: generate seed-42 data, run it, compare results.csv with truth.json (contract section 14)."""

from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path

from recon.generate import DEFAULT_CHARGES, generate, write_outputs
from recon.runner import EXIT_FATAL, EXIT_OK, run

DEMO_SEED = 42
MAX_LISTED = 10


def compare_with_truth(results_csv: bytes, truth: dict) -> list[str]:
    """Component IDs whose presence, status or match_group differ from truth.json, sorted."""
    rows = {r["component_id"]: r for r in csv.DictReader(io.StringIO(results_csv.decode("utf-8")))}
    expected = truth["components"]
    bad = set(rows) ^ set(expected)
    for cid in set(rows) & set(expected):
        if rows[cid]["status"] != expected[cid]["status"] or rows[cid]["match_group"] != expected[cid]["match_group"]:
            bad.add(cid)
    return sorted(bad)


def run_demo(input_dir: str, out_root: str, state_dir: str) -> int:
    target = Path(input_dir)
    files = generate(DEMO_SEED, DEFAULT_CHARGES)
    try:
        write_outputs(target, files)  # the demo input directory is overwritten on every run
    except OSError as exc:
        print(f"[ERROR] {target}: cannot write demo input: {exc}", file=sys.stderr, flush=True)
        return EXIT_FATAL
    outcome: dict = {}
    code = run(target / "recon.toml", out_root, state_dir, outcome=outcome)
    if code != EXIT_OK:
        return code
    truth = json.loads(files["truth.json"])
    mismatches = compare_with_truth((Path(outcome["run_dir"]) / "results.csv").read_bytes(), truth)
    result = "PASS" if not mismatches else "FAIL"
    print(f"[TRUTH] components={len(truth['components'])} mismatches={len(mismatches)} "
          f"scenarios={len(truth['scenarios'])} result={result}", flush=True)
    if mismatches:
        for cid in mismatches[:MAX_LISTED]:
            print(f"[ERROR] truth mismatch: {cid}", file=sys.stderr, flush=True)
        return EXIT_FATAL
    return EXIT_OK
