"""A12: report.xlsx (contract v1.5 section 13).

The workbook is read back with `openpyxl.load_workbook(path)` (not data_only) so formulas would show
up as data_type "f". Expected page contents are rebuilt here from results.csv, exceptions.csv,
advice.csv, summary.json and the audit table. Datasets: all golden cases, fixture F01 (external text
starting with =, +, -, @) and the committed demo data.
"""

from __future__ import annotations

import json
import shutil
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest

from conftest import (canon, generate, DEMO_DIR, FIXTURE_DIR, RESULTS_COLUMNS, RawInputs, audit_rows, money, needs_recon, read_csv,
                      run_recon)

pytestmark = needs_recon

SHEETS = ["Summary", "Matches", "Exceptions", "Review", "Audit"]
KPI_HEADER = ["Layer", "Total", "Matched", "Exceptions", "Out of scope", "Out of period", "Cleared ratio"]
EXC_HEADER = ["Priority", "exception_id", "exception_type", "layer", "rule", "component_ids", "diff",
              "adjustment_amount", "advisor_category", "suggested_action", "evidence_text"]
REVIEW_HEADER = ["exception_id", "decision", "reviewer", "reason", "seq"]
AUDIT_HEADER = ["seq", "ts_utc", "actor", "event_type", "object_id", "hash"]
NON_EXCEPTION = {"MATCHED_EXACT", "MATCHED_TOLERANCE", "MATCHED_GROUP", "OUT_OF_SCOPE", "OUT_OF_PERIOD"}
PRIORITY = {
    "High": {"COMPOSITION_MISMATCH", "MISSING_IN_BANK", "MISSING_IN_PROCESSOR", "AMOUNT_MISMATCH",
             "DISPUTE_UNRECORDED"},
    "Medium": {"FEE_UNRECORDED", "REFUND_UNRECORDED", "PARTIAL_PAYMENT", "MISSING_IN_LEDGER", "DUPLICATE",
               "ID_CONFLICT"},
    "Low": {"AMBIGUOUS", "TIMING_CUTOFF", "CURRENCY_MISMATCH", "INVALID_RECORD", "WINDOW_INCOMPLETE"},
}
RANK = {"High": 0, "Medium": 1, "Low": 2}
MONEY_COLUMNS = {"amount", "diff", "adjustment_amount"}
LARGE = "charges2500"
FIRST_COLUMN = {"Matches": "component_id", "Exceptions": "Priority", "Review": "exception_id", "Audit": "seq"}
EVIDENCE_COLS = {"processor": ["customer_name", "description"], "bank": ["description"],
                 "ledger": ["customer", "memo"]}
INJECTION = {"ledger:LF3": "=", "ledger:LF4": "+", "ledger:LF5": "-", "ledger:LF6": "@"}


def expected_evidence(raw: RawInputs, component_ids: list[str]) -> str:
    """Q27: components by ID asc -> raw rows once each; customer, description, memo where the source has them;
    blanks skipped; joined with " | ", truncated to 200."""
    seen, parts = set(), []
    for cid in sorted(component_ids):
        source = cid.split(":", 1)[0]
        for row in raw.rows_for(cid):
            key = (source, canon(row))  # identical PRE-2 copies are one row of the kept component
            if key in seen:
                continue
            seen.add(key)
            parts += [row.get(col, "") for col in EVIDENCE_COLS[source] if row.get(col, "").strip()]
    return " | ".join(parts)[:200]


def priority_of(exception_type: str) -> str:
    return next(p for p, types in PRIORITY.items() if exception_type in types)


class Report:
    def __init__(self, res):
        self.res = res
        self.wb = openpyxl.load_workbook(res.file("report.xlsx"))
        _, self.results = read_csv(res.file("results.csv"))
        _, self.exceptions = read_csv(res.file("exceptions.csv"))
        _, self.advice = read_csv(res.file("advice.csv"))
        self.summary = res.summary
        self.raw = RawInputs(res.out_root.parent / "case")

    def table(self, sheet: str) -> tuple[list, list[list]]:
        """Header row (located by the sheet's first expected column name, so a title banner above it is
        allowed) and the data rows below it (trailing empty rows dropped)."""
        first = FIRST_COLUMN[sheet]
        rows = [list(r) for r in self.wb[sheet].iter_rows()]
        start, col = next(((i, j) for i, r in enumerate(rows) for j, c in enumerate(r) if c.value == first),
                          (None, None))
        assert start is not None, f"{sheet}: header starting with {first!r} not found"
        cells = rows[start][col:]
        n = next((k for k, c in enumerate(cells) if c.value in (None, "")), len(cells))
        header = [c.value for c in cells[:n]]
        data = [r[col:col + n] for r in rows[start + 1:]]
        while data and all(c.value in (None, "") for c in data[-1]):
            data.pop()
        return header, data


def text_of(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def money_of(cell) -> str:
    if cell.value in (None, ""):
        return ""
    assert isinstance(cell.value, (int, float, Decimal)) and not isinstance(cell.value, bool), (
        f"{cell.coordinate}: amount must be numeric, got {cell.value!r}")
    assert cell.number_format == "#,##0.00", f"{cell.coordinate}: number format {cell.number_format!r}"
    return money(Decimal(str(cell.value)))


@pytest.fixture(scope="module")
def reports(golden_runs, tmp_path_factory):
    """Lazy per-dataset loader, so a missing dataset only fails its own parameters."""
    cache: dict = {}
    extra = {"F01_privacy_injection": FIXTURE_DIR / "F01_privacy_injection", "demo": DEMO_DIR, LARGE: None}

    class Loader:
        def __getitem__(self, name):
            if name not in cache:
                if name in golden_runs:
                    res = golden_runs[name]
                else:
                    src = extra[name]
                    work = tmp_path_factory.mktemp(f"a12_{name[:10]}")
                    if src is None:  # > 5,000-row workbook: whole book written in write-only mode
                        generate(work / "case", 42, "--charges", "2500", cwd=work)
                    else:
                        assert src.is_dir(), f"input data not found: {src}"
                        shutil.copytree(src, work / "case")
                    res = run_recon(work / "case" / "recon.toml", work)
                    assert res.returncode == 0, res.describe()
                cache[name] = Report(res)
            return cache[name]

    return Loader()


def report_names():
    from conftest import golden_cases
    return [g.name for g in golden_cases()] + ["F01_privacy_injection", "demo", LARGE]


NAMES = report_names()


@pytest.mark.parametrize("name", NAMES)
def test_sheet_names_and_order(reports, name):
    assert reports[name].wb.sheetnames == SHEETS


@pytest.mark.parametrize("name", NAMES)
def test_no_formulas_and_text_stays_text(reports, name):
    """Contract 13: no formula cells anywhere; every str value is a text cell (data_type "s")."""
    problems = []
    for ws in reports[name].wb.worksheets:
        for row in ws.iter_rows():
            for c in row:
                if c.data_type == "f" or (isinstance(c.value, str) and c.data_type != "s"):
                    problems.append(f"{ws.title}!{c.coordinate}: data_type={c.data_type} value={c.value!r}")
                elif type(c.value).__name__ in ("ArrayFormula", "DataTableFormula"):
                    problems.append(f"{ws.title}!{c.coordinate}: formula object")
    assert not problems, "\n".join(problems[:30])


def test_injection_text_read_back_as_text(reports):
    """F01: evidence starting with =, +, -, @ comes back unchanged as text, never as a formula."""
    rep = reports["F01_privacy_injection"]
    header, data = rep.table("Exceptions")
    col = {h: i for i, h in enumerate(header)}
    seen = {}
    for row in data:
        cid = text_of(row[col["component_ids"]].value)
        if cid in INJECTION:
            cell = row[col["evidence_text"]]
            seen[cid] = cell
            assert isinstance(cell.value, str) and cell.data_type == "s", (cid, cell.value, cell.data_type)
            assert cell.value.startswith(INJECTION[cid]), (cid, cell.value)
    assert set(seen) == set(INJECTION), f"injection exceptions missing from the Exceptions page: {seen.keys()}"
    assert "=SUM(1,2)" in seen["ledger:LF3"].value and "@SUM(A1:A2)" in seen["ledger:LF6"].value


@pytest.mark.parametrize("name", NAMES)
def test_summary_kpi_table(reports, name):
    """Contract 13: a KPI table found by its header; integers equal summary.json layers; identity holds."""
    rep = reports[name]
    ws = rep.wb["Summary"]
    grid = [list(r) for r in ws.iter_rows()]
    hit = None
    for i, row in enumerate(grid):
        vals = [c.value for c in row]
        for j in range(len(vals) - len(KPI_HEADER) + 1):
            if vals[j:j + len(KPI_HEADER)] == KPI_HEADER:
                hit = (i, j)
    assert hit, "KPI header row not found on Summary"
    i, j = hit
    for k, layer in enumerate(("bank", "ledger"), start=1):
        cells = grid[i + k][j:j + len(KPI_HEADER)]
        vals = [c.value for c in cells]
        want = rep.summary["layers"][layer]
        assert vals[0] == layer
        assert vals[1:6] == [want["total"], want["matched"], want["exceptions"], want["out_of_scope"],
                             want["out_of_period"]], (layer, vals)
        assert vals[1] == vals[2] + vals[3] + vals[4] + vals[5], f"{layer}: KPI identity broken {vals}"
        ratio = cells[6]
        assert isinstance(ratio.value, (int, float, Decimal)) and not isinstance(ratio.value, bool), ratio.value
        assert abs(Decimal(str(ratio.value)) - Decimal(want["cleared_ratio"])) <= Decimal("0.00005"), (
            ratio.value, want["cleared_ratio"])
        assert "%" in ratio.number_format, ratio.number_format


@pytest.mark.parametrize("name", NAMES)
def test_matches_page(reports, name):
    rep = reports[name]
    header, data = rep.table("Matches")
    assert header == RESULTS_COLUMNS
    want = sorted((r for r in rep.results if r["status"] in NON_EXCEPTION), key=lambda r: r["component_id"])
    got = []
    for row in data:
        got.append({h: (money_of(c) if h in MONEY_COLUMNS else text_of(c.value)) for h, c in zip(header, row)})
        date_cell = row[header.index("local_date")]
        assert date_cell.value in (None, "") or isinstance(date_cell.value, str), (
            f"{date_cell.coordinate}: local_date must be text YYYY-MM-DD (Q28), got {date_cell.value!r}")
    assert got == want


@pytest.mark.parametrize("name", NAMES)
def test_exceptions_page_content_and_order(reports, name):
    """Contract 13: one row per exception; priority, |diff| desc (empty = 0), exception_id asc."""
    rep = reports[name]
    header, data = rep.table("Exceptions")
    assert header == EXC_HEADER
    advice = {a["exception_id"]: a for a in rep.advice}
    want = []
    for e in rep.exceptions:
        adj = json.loads(e["proposed_adjustment"]) if e["proposed_adjustment"] else None
        a = advice.get(e["exception_id"], {})
        want.append({"Priority": priority_of(e["exception_type"]), "exception_id": e["exception_id"],
                     "exception_type": e["exception_type"], "layer": e["layer"], "rule": e["rule"],
                     "component_ids": e["component_ids"], "diff": e["diff"],
                     "adjustment_amount": adj["amount"] if adj else "",
                     "advisor_category": a.get("category", ""), "suggested_action": a.get("suggested_action", ""),
                     "evidence_text": expected_evidence(rep.raw, e["component_ids"].split(";"))})
    want.sort(key=lambda w: (RANK[w["Priority"]], -abs(Decimal(w["diff"] or "0")), w["exception_id"]))
    got = []
    for row in data:
        item = {h: (money_of(c) if h in MONEY_COLUMNS else text_of(c.value)) for h, c in zip(header, row)}
        got.append(item)
    assert got == want


@pytest.mark.parametrize("name", NAMES)
def test_review_page_is_empty_with_header(reports, name):
    header, data = reports[name].table("Review")
    assert header == REVIEW_HEADER
    assert data == [], "batch 1b writes no review rows"


@pytest.mark.parametrize("name", NAMES)
def test_audit_page_lists_events_before_run_finished(reports, name):
    rep = reports[name]
    header, data = rep.table("Audit")
    assert header == AUDIT_HEADER
    rows = audit_rows(rep.res.state_dir)
    run_id = rows[-1]["run_id"]
    want = [[r[h] for h in AUDIT_HEADER] for r in rows if r["run_id"] == run_id and r["event_type"] != "RUN_FINISHED"]
    got = [[c.value if h == "seq" else text_of(c.value) for h, c in zip(header, row)] for row in data]
    assert got == want


@pytest.mark.parametrize("name", NAMES)
def test_visual_baseline(reports, name):
    """Contract 13: gridlines off on every page; data pages have freeze panes and an auto filter; Segoe UI."""
    wb = reports[name].wb
    for ws in wb.worksheets:
        assert ws.sheet_view.showGridLines is False, f"{ws.title}: gridlines should be off"
    for title in ("Matches", "Exceptions", "Audit"):
        ws = wb[title]
        assert ws.freeze_panes, f"{title}: freeze_panes not set"
        assert ws.auto_filter.ref, f"{title}: auto_filter not set"
    cell = next(c for r in wb["Matches"].iter_rows() for c in r if c.value == "component_id")
    assert cell.font.name == "Segoe UI", cell.font.name


def test_large_dataset_exceeds_write_only_threshold(reports):
    """Guard: the large dataset really has a sheet over 5,000 rows, so the write-only path is exercised."""
    header, data = reports[LARGE].table("Matches")
    assert len(data) > 5000, len(data)
