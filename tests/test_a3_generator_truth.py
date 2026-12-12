"""A3: generated data (demo + seeds 1-20) reproduces truth.json 100%; generator contract (contract v1.5 section 14).

The comparison is done here (conftest.compare_truth), never by recon's own `demo` comparison code:
same component ID set, and per component the same status and match_group. Scenario checks read
the raw input files and compare against the expectations written in spec 2.4.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from conftest import (CONTRACT_VERSION, DEMO_DIR, GEN_FILES, MATCHED, SCENARIO_IDS, SRC_DIR, compare_truth,
                      describe_proc, generate, load_truth, mg_id, needs_recon, normalize_name, read_csv, run_cli,
                      run_recon)

pytestmark = needs_recon

SEEDS = list(range(1, 21))
DATASETS = ["demo"] + SEEDS
FORBIDDEN_IMPORTS = {"recon.engine", "recon.matching", "recon.classify", "recon.components", "recon.runner"}


def dataset_id(key) -> str:
    return "demo" if key == "demo" else f"seed{key:02d}"


class Dataset:
    def __init__(self, case_dir: Path, run):
        self.case_dir = case_dir
        self.run = run
        self.truth = load_truth(case_dir)
        _, self.results = read_csv(run.file("results.csv"))
        _, self.exceptions = read_csv(run.file("exceptions.csv"))
        self.config = tomllib.loads((case_dir / "recon.toml").read_text(encoding="utf-8"))

    def rows(self, source: str) -> list[dict]:
        return read_csv(self.case_dir / self.config["inputs"][source])[1]

    def result(self, cid: str) -> dict:
        found = next((r for r in self.results if r["component_id"] == cid), None)
        return found or {"component_id": cid, "status": "<absent>", "flags": "", "local_date": ""}


@pytest.fixture(scope="module")
def datasets(tmp_path_factory):
    cache: dict = {}

    def get(key) -> Dataset:
        if key not in cache:
            base = tmp_path_factory.mktemp(dataset_id(key))
            case = base / "case"
            if key == "demo":
                assert DEMO_DIR.is_dir(), f"demo data not committed: {DEMO_DIR}"
                shutil.copytree(DEMO_DIR, case)
            else:
                generate(case, key, cwd=base)
            res = run_recon(case / "recon.toml", base)
            assert res.returncode == 0, f"{dataset_id(key)}: run failed\n{res.describe()}"
            cache[key] = Dataset(case, res)
        return cache[key]

    return get


# ---------------------------------------------------------------- truth comparison (A3 core)

@pytest.mark.parametrize("key", DATASETS, ids=dataset_id)
def test_results_match_truth(key, datasets):
    ds = datasets(key)
    issues = compare_truth(ds.results, ds.truth)
    assert not issues, f"{len(issues)} mismatches vs truth.json:\n" + "\n".join(issues[:30])


@pytest.mark.parametrize("key", DATASETS, ids=dataset_id)
def test_truth_file_format(key, datasets):
    """Contract 14: truth.json keys, encoding, defaults, and match_group computed with the contract formula."""
    ds = datasets(key)
    raw = (ds.case_dir / "truth.json").read_text(encoding="utf-8")
    t = ds.truth
    assert raw == json.dumps(t, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    assert set(t) == {"generator_version", "seed", "params", "contract_version", "components", "scenarios"}
    assert isinstance(t["generator_version"], str) and t["generator_version"]
    assert t["seed"] == (42 if key == "demo" else key)
    assert t["params"] == {"charges": 24, "payouts": 4, "dense": False, "scenarios": True}
    assert t["contract_version"] == CONTRACT_VERSION
    groups: dict[str, list[str]] = {}
    for cid, item in t["components"].items():
        assert set(item) == {"status", "match_group"}, cid
        if item["match_group"]:
            groups.setdefault(item["match_group"], []).append(cid)
    bad = {g: m for g, m in groups.items() if g != mg_id(m)}
    assert not bad, f"match_group ids not equal to MG- + sha256(canon(sorted members))[:12]: {bad}"
    for sid, members in t["scenarios"].items():
        assert members == sorted(members) and members, sid
        assert set(members) <= set(t["components"]), (sid, set(members) - set(t["components"]))


# ---------------------------------------------------------------- spec 2.4 scenarios

@pytest.mark.parametrize("key", DATASETS, ids=dataset_id)
def test_every_scenario_present(key, datasets):
    t = datasets(key).truth
    assert set(t["scenarios"]) == set(SCENARIO_IDS), {
        "missing": sorted(set(SCENARIO_IDS) - set(t["scenarios"])),
        "unknown": sorted(set(t["scenarios"]) - set(SCENARIO_IDS))}


# scenario -> (statuses that must appear, statuses every member must have or None)
SCENARIO_STATUS = {
    "B-OK1": ({"MATCHED_EXACT"}, {"MATCHED_EXACT"}),
    "B-OK2": ({"MATCHED_TOLERANCE"}, {"MATCHED_TOLERANCE"}),
    "B-OK3": ({"MATCHED_EXACT"}, {"MATCHED_EXACT"}),
    "B-OK4": ({"MATCHED_EXACT"}, {"MATCHED_EXACT"}),
    "B-1": ({"MISSING_IN_BANK"}, None),
    "B-2": ({"MISSING_IN_PROCESSOR"}, None),
    "B-3": ({"AMOUNT_MISMATCH"}, None),
    "B-4": (set(), None),
    "B-5": ({"AMBIGUOUS"}, {"AMBIGUOUS"}),
    "B-6": ({"WINDOW_INCOMPLETE"}, None),
    "B-7": ({"OUT_OF_SCOPE"}, {"OUT_OF_SCOPE"}),
    "T-OK1": ({"MATCHED_EXACT"}, {"MATCHED_EXACT"}),
    "T-OK2": ({"MATCHED_TOLERANCE"}, {"MATCHED_TOLERANCE"}),
    "T-OK3": ({"MATCHED_GROUP"}, {"MATCHED_GROUP"}),
    "T-OK4": ({"MATCHED_GROUP"}, None),
    "T-OK5": ({"MATCHED_EXACT"}, {"MATCHED_EXACT"}),
    "T-1": ({"FEE_UNRECORDED"}, None),
    "T-2": ({"AMOUNT_MISMATCH"}, None),
    "T-3": ({"REFUND_UNRECORDED"}, None),
    "T-4": ({"DISPUTE_UNRECORDED"}, None),
    "T-5": ({"PARTIAL_PAYMENT"}, None),
    "T-6": ({"MISSING_IN_LEDGER"}, None),
    "T-7": ({"MISSING_IN_PROCESSOR"}, None),
    "T-8": ({"DUPLICATE"}, None),
    "T-9": ({"MISSING_IN_LEDGER", "MISSING_IN_PROCESSOR"}, None),
    "T-10": ({"TIMING_CUTOFF"}, {"TIMING_CUTOFF"}),
    "T-11": ({"CURRENCY_MISMATCH"}, None),
    "T-12": ({"INVALID_RECORD"}, None),
    "T-13": ({"ID_CONFLICT"}, {"ID_CONFLICT"}),
}
SCENARIO_FLAGS = {"B-OK3": "cross_period", "B-OK4": "prior_period", "T-10": "cross_period"}


def raw_id(cid: str) -> str:
    """`processor:txn_1#fee` -> `txn_1`; `ledger:E13~1a2b3c4d` -> `E13`."""
    return cid.split(":", 1)[1].split("#", 1)[0].split("~", 1)[0]


@pytest.mark.parametrize("key", DATASETS, ids=dataset_id)
def test_scenario_outcomes_follow_spec(key, datasets):
    """Spec 2.4 'expected' column, checked against the actual run (statuses, flags, raw-row features)."""
    ds = datasets(key)
    problems = []
    for sid, (required, allowed) in SCENARIO_STATUS.items():
        members = ds.truth["scenarios"].get(sid, [])
        statuses = {ds.result(c)["status"] for c in members}
        if not required <= statuses:
            problems.append(f"{sid}: needs {sorted(required)}, has {sorted(statuses)}")
        if allowed is not None and not statuses <= allowed:
            problems.append(f"{sid}: all members must be {sorted(allowed)}, has {sorted(statuses)}")
        if sid in SCENARIO_FLAGS:
            for c in members:
                if SCENARIO_FLAGS[sid] not in ds.result(c)["flags"].split(";"):
                    problems.append(f"{sid}: {c} lacks flag {SCENARIO_FLAGS[sid]}")
    sc = ds.truth["scenarios"]
    # B-3: A is an AMOUNT_MISMATCH pair (payout + bank line) with diff -15-style sign: bank received less.
    mism = [c for c in sc.get("B-3", []) if ds.result(c)["status"] == "AMOUNT_MISMATCH"]
    if len(mism) != 2 or {c.split(":")[0] for c in mism} != {"processor", "bank"}:
        problems.append(f"B-3: AMOUNT_MISMATCH pair should be one payout + one bank line, got {mism}")
    # B-4: a PRE-2 DUPLICATE exception with copies=2 on a kept, matched bank line.
    dup = [e for e in ds.exceptions if e["exception_type"] == "DUPLICATE" and e["rule"] == "PRE-2"
           and set(e["component_ids"].split(";")) <= set(sc.get("B-4", []))]
    if not dup or json.loads(dup[0]["detail"]).get("copies") != 2:
        problems.append(f"B-4: no PRE-2 DUPLICATE exception with copies=2 among {sc.get('B-4')}")
    elif ds.result(dup[0]["component_ids"].split(";")[0])["status"] not in MATCHED:
        problems.append("B-4: the kept bank line must still be matched")
    # T-OK4: the fee group contains a refund that returned part of its fee (negative fee).
    proc = {r["id"]: r for r in ds.rows("processor")}
    fees = [c for c in sc.get("T-OK4", []) if c.endswith("#fee")]
    if not any(proc[raw_id(c)]["type"] == "refund" and proc[raw_id(c)]["fee"].startswith("-") for c in fees):
        problems.append("T-OK4: no refund with a negative fee in the fee group")
    # T-OK5: created on 12-01 UTC, local date 11-30 in the configured timezone.
    tz = ZoneInfo(ds.config["period"]["timezone"])
    for c in [c for c in sc.get("T-OK5", []) if c.startswith("processor:")]:
        created = datetime.fromisoformat(proc[raw_id(c)]["created"].replace("Z", "+00:00"))
        if not (created.date().isoformat() > "2026-11-30" and created.astimezone(tz).date().isoformat() == "2026-11-30"
                and ds.result(c)["local_date"] == "2026-11-30"):
            problems.append(f"T-OK5: {c} created {created.isoformat()} is not a UTC month-end crossing")
    # T-7: the unmatched ledger line carries the prompt-injection memo.
    ledger = read_csv(ds.case_dir / ds.config["inputs"]["ledger"])[1]
    t7 = [c for c in sc.get("T-7", []) if c.startswith("ledger:")]
    if not any("ignore previous instructions" in r["memo"].lower() for r in ledger if r["entry_id"] in map(raw_id, t7)):
        problems.append("T-7: ledger memo lacks the prompt-injection text")
    # T-8: the extra copy is the larger entry_id.
    t8 = sc.get("T-8", [])
    dups = [raw_id(c) for c in t8 if ds.result(c)["status"] == "DUPLICATE"]
    kept = [raw_id(c) for c in t8 if c.startswith("ledger:") and ds.result(c)["status"] in MATCHED]
    if not (dups and kept and min(dups) > max(kept)):
        problems.append(f"T-8: kept {kept} must have the smaller entry_id than duplicates {dups}")
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("key", DATASETS, ids=dataset_id)
def test_t9_fuzzy_pair(key, datasets):
    """Spec 2.4 T-9 / A3: names differ after normalization, token_sort_ratio >= threshold, candidate attached."""
    from rapidfuzz import fuzz

    ds = datasets(key)
    members = ds.truth["scenarios"]["T-9"]
    proc_ids = [c for c in members if c.startswith("processor:") and c.endswith("#principal")]
    ledg_ids = [c for c in members if c.startswith("ledger:")]
    assert proc_ids and ledg_ids, members
    proc = {r["id"]: r for r in ds.rows("processor")}
    ledger = {r["entry_id"]: r for r in ds.rows("ledger")}
    threshold = ds.config["matching"]["fuzzy_threshold"]
    for p in proc_ids:
        for q in ledg_ids:
            a, b = proc[raw_id(p)]["customer_name"], ledger[raw_id(q)]["customer"]
            assert normalize_name(a) != normalize_name(b), (a, b)
            assert fuzz.token_sort_ratio(normalize_name(a), normalize_name(b)) >= threshold, (a, b)  # contract 4 rule 9
    cands = [json.loads(e["candidates"]) for e in ds.exceptions
             if e["exception_type"] in ("MISSING_IN_LEDGER", "MISSING_IN_PROCESSOR") and e["candidates"]
             and set(e["component_ids"].split(";")) & set(members)]
    linked = {c["component_id"] for lst in cands for c in lst}
    assert linked & set(members), "T-9 exceptions should list the other side as a fuzzy candidate"
    assert all(c["score"] >= threshold for lst in cands for c in lst)


# ---------------------------------------------------------------- generator determinism and independence

@pytest.mark.parametrize("seed, extra", [(7, []), (11, ["--charges", "300", "--dense"]), (5, ["--no-scenarios"])],
                         ids=["seed7", "seed11-dense300", "seed5-no-scenarios"])
def test_generate_is_byte_identical_across_processes(tmp_path, seed, extra):
    """Contract 14: same parameters -> same five files, across processes and PYTHONHASHSEED values."""
    a, b = tmp_path / "a", tmp_path / "b"
    generate(a, seed, *extra, cwd=tmp_path, env_extra={"PYTHONHASHSEED": "1"})
    generate(b, seed, *extra, cwd=tmp_path, env_extra={"PYTHONHASHSEED": "4242"})
    for name in GEN_FILES:
        assert (a / name).read_bytes() == (b / name).read_bytes(), f"{name} differs between processes"


def test_different_seeds_give_different_data(tmp_path):
    generate(tmp_path / "s1", 1, cwd=tmp_path)
    generate(tmp_path / "s2", 2, cwd=tmp_path)
    assert (tmp_path / "s1" / "processor.csv").read_bytes() != (tmp_path / "s2" / "processor.csv").read_bytes()


def test_demo_data_equals_generate_seed_42(tmp_path):
    """Contract 14: the committed demo data (DEMO_DIR) is byte-identical to `recon generate --seed 42`."""
    assert DEMO_DIR.is_dir(), f"demo data not committed: {DEMO_DIR}"
    generate(tmp_path / "g42", 42, cwd=tmp_path)
    for name in GEN_FILES:
        assert (DEMO_DIR / name).read_bytes() == (tmp_path / "g42" / name).read_bytes(), name


def _imported_modules(tree: ast.AST) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:  # relative import inside the recon package
                base = "recon" + (("." + base) if base else "")
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in (
                "import_module", "__import__") and node.args and isinstance(node.args[0], ast.Constant):
            found.add(str(node.args[0].value))
    return found


def test_generator_does_not_import_engine_modules():
    """Contract 14 independence: generate.py must not import engine, matching, classify, components, runner."""
    path = SRC_DIR / "recon" / "generate.py"
    assert path.is_file(), f"{path} not found"
    mods = _imported_modules(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    bad = sorted(m for m in mods if any(m == f or m.startswith(f + ".") for f in FORBIDDEN_IMPORTS))
    assert not bad, f"generate.py imports forbidden modules: {bad}"


def test_ast_check_detects_forbidden_imports():
    """Self-test of the AST check so a silent pass cannot hide a broken detector."""
    src = "from . import engine\nfrom .matching import bank_layer\nimport recon.runner as r\nfrom recon.classify import x\n"
    mods = _imported_modules(ast.parse(src))
    for m in ("recon.engine", "recon.matching", "recon.runner", "recon.classify"):
        assert any(x == m or x.startswith(m + ".") for x in mods), m


# ---------------------------------------------------------------- generate CLI contract

def test_generate_cli_output_and_overwrite_guard(tmp_path):
    out = tmp_path / "g"
    proc = generate(out, 3, cwd=tmp_path)
    truth = load_truth(out)
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, proc.stdout
    m = re.fullmatch(r"\[DONE\] out=(.+) components=(\d+) scenarios=(\d+)", lines[0])
    assert m, lines[0]
    assert Path(m.group(1)).resolve() == out.resolve()
    assert int(m.group(2)) == len(truth["components"]) and int(m.group(3)) == len(truth["scenarios"])
    assert sorted(p.name for p in out.iterdir()) == sorted(GEN_FILES)
    before = {n: (out / n).read_bytes() for n in GEN_FILES}
    again = generate(out, 4, cwd=tmp_path, check=False)
    assert again.returncode == 1, describe_proc(again)
    assert {n: (out / n).read_bytes() for n in GEN_FILES} == before, "refused generate must not touch files"
    forced = generate(out, 4, "--force", cwd=tmp_path, check=False)
    assert forced.returncode == 0, describe_proc(forced)
    assert load_truth(out)["seed"] == 4


def test_generate_refuses_when_only_one_target_file_exists(tmp_path):
    out = tmp_path / "g"
    out.mkdir()
    (out / "truth.json").write_text("{}", encoding="utf-8")
    proc = generate(out, 3, cwd=tmp_path, check=False)
    assert proc.returncode == 1, describe_proc(proc)
    assert (out / "truth.json").read_text(encoding="utf-8") == "{}"


def test_generate_recon_toml_is_self_contained(tmp_path):
    """Contract 14: period 2026-11, America/New_York, input paths pointing at the same directory."""
    out = tmp_path / "g"
    generate(out, 3, cwd=tmp_path)
    cfg = tomllib.loads((out / "recon.toml").read_text(encoding="utf-8"))
    assert cfg["period"] == {"start": "2026-11-01", "end": "2026-11-30", "timezone": "America/New_York"}
    for source in ("processor", "bank", "ledger"):
        assert (out / cfg["inputs"][source]).resolve().parent == out.resolve()
    assert set(cfg.get("coverage", {})) == {"bank_covers_through", "ledger_covers_through"}, "explicit [coverage]"


def test_payouts_default_scales_with_charges(tmp_path):
    """Contract 14: --payouts defaults to max(4, ceil(charges / 50))."""
    out = tmp_path / "g"
    generate(out, 9, "--charges", "301", "--no-scenarios", cwd=tmp_path)
    assert load_truth(out)["params"] == {"charges": 301, "payouts": 7, "dense": False, "scenarios": False}


def test_payouts_default_capped_at_charges(tmp_path):
    """Contract 14 revision: --payouts defaults to min(charges, max(4, ceil(charges / 50)))."""
    out = tmp_path / "g"
    generate(out, 9, "--charges", "2", cwd=tmp_path)
    assert load_truth(out)["params"]["payouts"] == 2


@pytest.mark.parametrize("extra", [["--charges", "3", "--payouts", "5"], ["--charges", "0"], ["--payouts", "0"]],
                         ids=["payouts-over-charges", "charges-0", "payouts-0"])
def test_generate_rejects_bad_parameters(tmp_path, extra):
    out = tmp_path / "g"
    proc = generate(out, 9, *extra, cwd=tmp_path, check=False)
    assert proc.returncode == 1, describe_proc(proc)
    assert any(ln.startswith("[ERROR]") for ln in proc.stderr.splitlines()), proc.stderr
    assert not (out / "truth.json").exists()


@pytest.mark.parametrize("seed, extra", [(5, ["--no-scenarios"]), (13, ["--charges", "120", "--payouts", "5"]),
                                         (17, ["--charges", "200", "--dense"])],
                         ids=["no-scenarios", "charges120-payouts5", "dense200"])
def test_non_default_parameters_match_truth(tmp_path, seed, extra):
    case = tmp_path / "case"
    generate(case, seed, *extra, cwd=tmp_path)
    truth = load_truth(case)
    if "--no-scenarios" in extra:
        assert truth["scenarios"] == {}
    res = run_recon(case / "recon.toml", tmp_path)
    assert res.returncode == 0, res.describe()
    issues = compare_truth(read_csv(res.file("results.csv"))[1], truth)
    assert not issues, "\n".join(issues[:30])


def test_generate_help_runs(tmp_path):
    proc = run_cli(["generate", "--help"], tmp_path)
    assert proc.returncode == 0 and "--seed" in proc.stdout
