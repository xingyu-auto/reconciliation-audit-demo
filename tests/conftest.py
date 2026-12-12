"""Shared helpers for the batch 1a/1b test suites (spec v0.1 + interface contract v1.6).

Expected answers come from hand-written golden cases; IDs (match groups, exceptions) are
recomputed here from the contract formulas, never taken from the code under test.
The engine is driven only through its CLI: `python -m recon run ...` in a subprocess.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pytest

# --- repo layout (export replaces this block) ---
PROJECT = Path(__file__).resolve().parents[1]
TEST_ROOT = PROJECT / "tests"
GOLDEN_DIR = Path(os.environ.get("RECON_GOLDEN_DIR", TEST_ROOT / "golden"))
FIXTURE_DIR = TEST_ROOT / "fixtures"
DEMO_DIR = PROJECT / "data" / "demo"
# --- end repo layout ---
SRC_DIR = PROJECT / "src"

PYTHON = sys.executable
CONTRACT_VERSION = "contract-v1.6"

RESULTS_COLUMNS = ["component_id", "layer", "source", "kind", "local_date", "amount", "status", "rule",
                   "match_group", "diff", "flags"]
EXCEPTIONS_COLUMNS = ["exception_id", "exception_type", "layer", "rule", "component_ids", "diff", "candidates",
                      "proposed_adjustment", "detail"]
MATCHED = {"MATCHED_EXACT", "MATCHED_TOLERANCE", "MATCHED_GROUP"}


def recon_available() -> bool:
    if importlib.util.find_spec("recon") is not None:
        return True
    return (SRC_DIR / "recon" / "__main__.py").is_file()


needs_recon = pytest.mark.skipif(not recon_available(), reason="recon package not available yet (batch 1a code pending)")


# ---------------------------------------------------------------- contract encodings (section 1)

def canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def mg_id(members) -> str:
    return "MG-" + hashlib.sha256(canon(sorted(members))).hexdigest()[:12]


def ex_id(exception_type: str, layer: str, rule: str, component_ids) -> str:
    body = {"component_ids": sorted(component_ids), "exception_type": exception_type, "layer": layer, "rule": rule}
    return "EX-" + hashlib.sha256(canon(body)).hexdigest()[:12]


def money(value) -> str:
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


# ---------------------------------------------------------------- golden cases

@dataclass(frozen=True)
class Golden:
    name: str
    path: Path

    @property
    def expected(self) -> dict:
        return json.loads((self.path / "expected.json").read_text(encoding="utf-8"))

    def input_files(self) -> list[Path]:
        return sorted(p for p in self.path.iterdir() if p.name != "expected.json")


def golden_cases() -> list[Golden]:
    return [Golden(p.name, p) for p in sorted(GOLDEN_DIR.iterdir()) if (p / "expected.json").is_file()]


def golden_params():
    return [pytest.param(g, id=g.name) for g in golden_cases()]


def copy_case(golden: Golden, dest: Path) -> Path:
    """Copy a golden case into dest (inputs stay read-only) and return the copied recon.toml."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in golden.input_files():
        shutil.copy2(f, dest / f.name)
    return dest / "recon.toml"


def expected_results_rows(exp: dict) -> dict[str, dict]:
    """Expand expected.json components into full results.csv rows keyed by component_id."""
    groups: dict[str, list[str]] = {}
    for c in exp["components"]:
        if c["group"]:
            groups.setdefault(c["group"], []).append(c["id"])
    rows = {}
    for c in exp["components"]:
        rows[c["id"]] = {
            "component_id": c["id"],
            "layer": c["layer"],
            "source": c["id"].split(":", 1)[0],
            "kind": c["kind"],
            "local_date": c["local_date"],
            "amount": c["amount"],
            "status": c["status"],
            "rule": c["rule"],
            "match_group": mg_id(groups[c["group"]]) if c["group"] else "",
            "diff": c["diff"],
            "flags": ";".join(sorted(c["flags"])),
        }
    return rows


def _json_cell(value) -> str:
    return "" if value is None else canon(value).decode("utf-8")


def expected_exception_rows(exp: dict) -> dict[str, dict]:
    rows = {}
    for e in exp["exceptions"]:
        eid = ex_id(e["type"], e["layer"], e["rule"], e["component_ids"])
        rows[eid] = {
            "exception_id": eid,
            "exception_type": e["type"],
            "layer": e["layer"],
            "rule": e["rule"],
            "component_ids": ";".join(sorted(e["component_ids"])),
            "diff": e["diff"],
            "candidates": _json_cell(e["candidates"]),
            "proposed_adjustment": _json_cell(e["proposed_adjustment"]),
            "detail": _json_cell(e.get("detail")),
        }
    return rows


# ---------------------------------------------------------------- CSV helpers

def read_csv_text(text: str) -> tuple[list[str], list[dict]]:
    reader = csv.DictReader(io.StringIO(text, newline=""))
    return list(reader.fieldnames or []), list(reader)


def read_csv(path: Path) -> tuple[list[str], list[dict]]:
    return read_csv_text(path.read_text(encoding="utf-8"))


def write_csv(path: Path, header: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


# ---------------------------------------------------------------- CLI runner

@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    out_root: Path
    state_dir: Path

    @property
    def run_dirs(self) -> list[Path]:
        if not self.out_root.is_dir():
            return []
        return sorted(p for p in self.out_root.iterdir() if p.is_dir())

    @property
    def run_dir(self) -> Path:
        dirs = self.run_dirs
        assert len(dirs) == 1, f"expected exactly one run dir under {self.out_root}, found {dirs}\n{self.describe()}"
        return dirs[0]

    def file(self, name: str) -> Path:
        return self.run_dir / name

    @property
    def summary(self) -> dict:
        return json.loads(self.file("summary.json").read_text(encoding="utf-8"))

    def describe(self) -> str:
        return f"exit={self.returncode}\n--- stdout ---\n{self.stdout[-2000:]}\n--- stderr ---\n{self.stderr[-4000:]}"


def run_recon(config: Path, work: Path, *extra: str, timeout: float = 120,
              env_extra: dict | None = None) -> RunResult:
    """Run `python -m recon run` with outputs isolated under work/ (env_extra overrides variables)."""
    out_root = work / "out_runs"
    state_dir = work / "out_state"
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    env.update(env_extra or {})
    if importlib.util.find_spec("recon") is None and SRC_DIR.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SRC_DIR), env.get("PYTHONPATH", "")]))
    cmd = [PYTHON, "-m", "recon", "run", "--config", str(config), "--out-root", str(out_root),
           "--state-dir", str(state_dir), *extra]
    proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=env, timeout=timeout)
    return RunResult(proc.returncode, proc.stdout, proc.stderr, out_root, state_dir)


def run_golden(golden: Golden, work: Path) -> RunResult:
    config = copy_case(golden, work / "case")
    res = run_recon(config, work)
    assert res.returncode == 0, f"{golden.name}: run failed\n{res.describe()}"
    return res


# ================================================================ batch 1b helpers (contract v1.5, sections 9-14)

GEN_FILES = ["processor.csv", "bank.csv", "ledger.csv", "recon.toml", "truth.json"]
ZERO_HASH = "0" * 64
SCENARIO_IDS = (["B-OK1", "B-OK2", "B-OK3", "B-OK4"] + [f"B-{i}" for i in range(1, 8)]
                + [f"T-OK{i}" for i in range(1, 6)] + [f"T-{i}" for i in range(1, 14)])  # spec 2.4
EXCEPTION_KEYS = {"exception_id", "exception_type", "layer", "rule", "component_kinds", "expected_amount",
                  "actual_amount", "diff", "proposed_adjustment_amount", "local_dates", "day_gap",
                  "candidate_scores", "customer_refs"}  # contract 11 (plus "text" when include_text=true)
STATUS_WORDS = re.compile(r"(?i)\b(matched|reconciled|resolved|cleared)\b")
MOCK_MAP = {  # contract 11 Mock table: exception_type (or (type, layer)) -> (category, suggested_action)
    "FEE_UNRECORDED": ("FEE_NOT_BOOKED", "APPROVE_PROPOSED_ADJUSTMENT"),
    "REFUND_UNRECORDED": ("REFUND_NOT_BOOKED", "APPROVE_PROPOSED_ADJUSTMENT"),
    "DISPUTE_UNRECORDED": ("CHARGEBACK", "APPROVE_PROPOSED_ADJUSTMENT"),
    ("AMOUNT_MISMATCH", "bank"): ("BANK_CHARGE", "ESCALATE"),
    ("AMOUNT_MISMATCH", "ledger"): ("DATA_ENTRY_ERROR", "CORRECT_LEDGER_ENTRY"),
    "PARTIAL_PAYMENT": ("PARTIAL_PAYMENT", "CONFIRM_WITH_CUSTOMER"),
    "TIMING_CUTOFF": ("TIMING_DIFFERENCE", "WAIT_NEXT_PERIOD"),
    "WINDOW_INCOMPLETE": ("TIMING_DIFFERENCE", "WAIT_NEXT_PERIOD"),
    "MISSING_IN_LEDGER": ("DATA_ENTRY_ERROR", "CORRECT_LEDGER_ENTRY"),
    "INVALID_RECORD": ("DATA_ENTRY_ERROR", "CORRECT_LEDGER_ENTRY"),
    "DUPLICATE": ("DUPLICATE_ENTRY", "CORRECT_LEDGER_ENTRY"),
    "ID_CONFLICT": ("DATA_ENTRY_ERROR", "ESCALATE"),
    "MISSING_IN_BANK": ("UNKNOWN", "ESCALATE"),
    "MISSING_IN_PROCESSOR": ("UNKNOWN", "ESCALATE"),
    "AMBIGUOUS": ("UNKNOWN", "ESCALATE"),
    "CURRENCY_MISMATCH": ("UNKNOWN", "ESCALATE"),
    "COMPOSITION_MISMATCH": ("UNKNOWN", "ESCALATE"),
}
ADVICE_COLUMNS = ["exception_id", "advisor", "model", "prompt_version", "category", "suggested_action", "confidence",
                  "explanation", "evidence_fields"]


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: long-running test (A6 scale); always run for archived batches")


def mock_expectation(exception_type: str, layer: str) -> tuple[str, str]:
    return MOCK_MAP.get((exception_type, layer)) or MOCK_MAP[exception_type]


def recon_env(extra: dict | None = None) -> dict:
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if importlib.util.find_spec("recon") is None and SRC_DIR.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SRC_DIR), env.get("PYTHONPATH", "")]))
    env.update(extra or {})
    return env


def run_cli(args, cwd: Path, *, env_extra: dict | None = None, timeout: float = 300,
            prefix: list[str] | None = None) -> subprocess.CompletedProcess:
    """Run `python -m recon <args>` (or `python <prefix> <args>`) and capture text output."""
    cmd = [PYTHON, *(prefix if prefix is not None else ["-m", "recon"]), *map(str, args)]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=recon_env(env_extra), timeout=timeout)


def describe_proc(proc: subprocess.CompletedProcess) -> str:
    return f"exit={proc.returncode}\n--- stdout ---\n{proc.stdout[-2000:]}\n--- stderr ---\n{proc.stderr[-4000:]}"


def generate(out: Path, seed: int, *extra, cwd: Path | None = None, env_extra: dict | None = None,
             check: bool = True, timeout: float = 300) -> subprocess.CompletedProcess:
    proc = run_cli(["generate", "--seed", seed, "--out", out, *extra], cwd or out.parent, env_extra=env_extra,
                   timeout=timeout)
    if check:
        assert proc.returncode == 0, f"generate --seed {seed} failed\n{describe_proc(proc)}"
    return proc


def load_truth(case_dir: Path) -> dict:
    return json.loads((case_dir / "truth.json").read_text(encoding="utf-8"))


def compare_truth(results_rows: list[dict], truth: dict) -> list[str]:
    """Contract 14 comparison: same component ID set; per component same status and match_group."""
    got = {r["component_id"]: r for r in results_rows}
    want = truth["components"]
    issues = [f"missing in results: {cid}" for cid in sorted(set(want) - set(got))]
    issues += [f"not in truth: {cid}" for cid in sorted(set(got) - set(want))]
    for cid in sorted(set(want) & set(got)):
        for key in ("status", "match_group"):
            if got[cid][key] != want[cid][key]:
                issues.append(f"{cid}.{key}: truth {want[cid][key]!r}, got {got[cid][key]!r}")
    return issues


# ---------------------------------------------------------------- audit chain (contract 10)

def db_path(state_dir: Path) -> Path:
    return state_dir / "recon.db"


def audit_rows(state_dir: Path) -> list[dict]:
    import sqlite3
    # as_uri() percent-encodes space, "#", "%" and non-ASCII (contract 10, 3-R07).
    con = sqlite3.connect(Path(db_path(state_dir)).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute("SELECT * FROM audit_events ORDER BY seq")]
    finally:
        con.close()


def event_hash(row: dict) -> str:
    body = {k: row[k] for k in ("actor", "canon_version", "event_type", "object_id", "payload", "prev_hash",
                                "run_id", "seq", "ts_utc")}
    return hashlib.sha256(canon(body)).hexdigest()


def verify_chain(rows: list[dict]) -> tuple[int | None, str | None]:
    """Independent re-implementation of `audit verify` steps 1-4; returns (first_bad_seq, reason) or (None, None)."""
    prev = ZERO_HASH
    for expected_seq, row in enumerate(rows, start=1):
        if row["seq"] != expected_seq:
            return expected_seq, "seq_gap"
        if row["canon_version"] != "canon-v1":
            return expected_seq, "canon_version"
        if event_hash(row) != row["hash"]:
            return expected_seq, "hash"
        if row["prev_hash"] != prev:
            return expected_seq, "prev_hash"
        prev = row["hash"]
    return None, None


def copy_state(src: Path, dest: Path) -> Path:
    """Copy recon.db (and any WAL/SHM side files) so tampering never touches the original run."""
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("recon.db", "recon.db-wal", "recon.db-shm"):
        if (src / name).is_file():
            shutil.copy2(src / name, dest / name)
    return dest


# ---------------------------------------------------------------- shared golden runs

@pytest.fixture(scope="session")
def golden_runs(tmp_path_factory):
    """Run every golden case once through the CLI; keyed by case name (shared by A2, A7, A8, A12)."""
    runs = {}
    for g in golden_cases():
        runs[g.name] = run_golden(g, tmp_path_factory.mktemp(g.name))
    return runs


# ---------------------------------------------------------------- customer names and raw rows (spec 4.6, contract 5/11)

NAME_SUFFIXES = {"inc", "llc", "ltd", "corp", "corporation", "co"}


def normalize_name(name: str) -> str:
    """Spec 4.6: strip, lower, drop punctuation, collapse spaces, drop common suffixes."""
    words = re.sub(r"[^\w\s]", "", (name or "").strip().lower()).split()
    while words and words[-1] in NAME_SUFFIXES:
        words.pop()
    return " ".join(words)


def read_table(path: Path) -> list[dict]:
    """Rows of an input file as {column: raw string}; XLSX cells are stringified (None -> "")."""
    if path.suffix.lower() == ".xlsx":
        import openpyxl
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
        try:
            it = wb.worksheets[0].iter_rows(values_only=True)
            header = [str(h) for h in next(it)]
            return [{h: "" if v is None else str(v) for h, v in zip(header, row)} for row in it]
        finally:
            wb.close()
    return read_csv(path)[1]


class RawInputs:
    """Raw input rows of one case, addressable by component ID (contract 5, including `~` suffixes)."""

    ID_COL = {"processor": "id", "bank": "bank_ref", "ledger": "entry_id"}
    NAME_COL = {"processor": "customer_name", "ledger": "customer"}
    TEXT_COL = {"processor": "description", "bank": "description", "ledger": "memo"}

    def __init__(self, case_dir: Path):
        import tomllib
        cfg = tomllib.loads((case_dir / "recon.toml").read_text(encoding="utf-8"))
        self.rows = {src: read_table(case_dir / cfg["inputs"][src]) for src in ("processor", "bank", "ledger")}

    def rows_for(self, component_id: str) -> list[dict]:
        source, rest = component_id.split(":", 1)
        rid, _, suffix = rest.split("#", 1)[0].partition("~")
        rows = [r for r in self.rows[source] if r.get(self.ID_COL[source], "") == rid]
        if suffix:
            exact = [r for r in rows if hashlib.sha256(canon(r)).hexdigest()[:8] == suffix]
            rows = exact or rows
        return rows

    def names(self, component_id: str) -> list[str]:
        col = self.NAME_COL.get(component_id.split(":", 1)[0])
        return [r.get(col, "") for r in self.rows_for(component_id)] if col else []

    def texts(self, component_id: str) -> list[str]:
        col = self.TEXT_COL[component_id.split(":", 1)[0]]
        return [r.get(col, "") for r in self.rows_for(component_id)]

    def all_values(self, kind: str) -> set[str]:
        cols = {"name": self.NAME_COL, "text": self.TEXT_COL, "id": self.ID_COL}[kind]
        return {r.get(col, "").strip() for src, col in cols.items() for r in self.rows[src]} - {""}
