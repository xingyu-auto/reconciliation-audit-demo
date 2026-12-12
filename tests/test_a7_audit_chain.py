"""A7: audit chain in <state-dir>/recon.db and `recon audit verify` (contract v1.5 sections 9-10).

Hashes are recomputed here from the stored columns (payload taken as the stored string). Tampering
is always done on a copy of the database with sqlite3, then `recon audit verify` is run on the copy.
Expected first_bad_seq / reason come from the contract rules, cross-checked with conftest.verify_chain.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

import pytest

from conftest import (ZERO_HASH, Golden, audit_rows, canon, copy_case, copy_state, db_path, describe_proc,
                      event_hash, generate, golden_cases, load_truth, needs_recon, read_csv, run_cli, run_recon,
                      verify_chain)

pytestmark = needs_recon

PASS_RE = re.compile(r"\[PASS\] events=(\d+) head_seq=(\d+) head_hash=([0-9a-f]{64})")
PASS_EMPTY = "[PASS] events=0 head_seq=0 head_hash=" + "0" * 64
FAIL_RE = re.compile(r"\[FAIL\] first_bad_seq=(\d+) reason=([a-z_]+)")
TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")
NO_HEAD_WARN = "[WARN] no --expect-head given: tail truncation cannot be detected"
ADVISOR_EVENTS = {"ADVISOR_SUGGESTED", "LLM_INVALID_OUTPUT", "LLM_ERROR"}
CASE = "G08_"  # four exceptions of different types -> advisor events present


def case(prefix: str) -> Golden:
    return next(g for g in golden_cases() if g.name.startswith(prefix))


@pytest.fixture(scope="module")
def base(golden_runs):
    res = golden_runs[case(CASE).name]
    return res, audit_rows(res.state_dir)


def verify(state_dir: Path, cwd: Path, expect_head: Path | None = None):
    args = ["audit", "verify", "--state-dir", state_dir]
    if expect_head is not None:
        args += ["--expect-head", expect_head]
    return run_cli(args, cwd, timeout=120)


def stdout_line(proc) -> str:
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, describe_proc(proc)
    return lines[0]


# ---------------------------------------------------------------- normal run: structure and independent recompute

def test_chain_recomputes_and_head_file_matches(base):
    res, rows = base
    assert rows, "no audit events written"
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    assert rows[0]["prev_hash"] == ZERO_HASH
    assert verify_chain(rows) == (None, None)
    head = res.file("audit_head.json").read_bytes()
    assert head == canon({"canon_version": "canon-v1", "hash": rows[-1]["hash"], "seq": rows[-1]["seq"]}) + b"\n"


def test_event_columns_and_formats(base):
    res, rows = base
    run_ids = {r["run_id"] for r in rows}
    assert len(run_ids) == 1 and re.fullmatch(r"[0-9a-f]{32}", next(iter(run_ids)))
    for r in rows:
        assert TS_RE.fullmatch(r["ts_utc"]), r["ts_utc"]
        assert r["canon_version"] == "canon-v1"
        assert re.fullmatch(r"[0-9a-f]{64}", r["hash"]) and re.fullmatch(r"[0-9a-f]{64}", r["prev_hash"])
        assert r["payload"] == canon(json.loads(r["payload"])).decode("utf-8"), f"seq {r['seq']} payload not canon"
        want_actor = "llm:mock:mock-v1" if r["event_type"] in ADVISOR_EVENTS else "engine"
        assert r["actor"] == want_actor, (r["seq"], r["event_type"], r["actor"])
        assert isinstance(r["object_id"], str)
    assert [r["ts_utc"] for r in rows] == sorted(r["ts_utc"] for r in rows)
    con = sqlite3.connect(db_path(res.state_dir))
    try:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        con.close()


def test_event_order_and_payloads(base):
    """Contract 9: RUN_STARTED, COMPONENT_CLASSIFIED (component_id asc), CHECK_RESULT (payout asc),
    advisor events (exception_id asc), RUN_FINISHED; payloads mirror the run's output files."""
    res, rows = base
    _, results = read_csv(res.file("results.csv"))
    _, exceptions = read_csv(res.file("exceptions.csv"))
    _, advice = read_csv(res.file("advice.csv"))
    summary = res.summary
    items = summary["checks"]["payout_composition"]["items"]
    n_c, n_k, n_e = len(results), len(items), len(exceptions)
    types = [r["event_type"] for r in rows]
    assert types == (["RUN_STARTED"] + ["COMPONENT_CLASSIFIED"] * n_c + ["CHECK_RESULT"] * n_k
                     + [types[1 + n_c + n_k + i] for i in range(n_e)] + ["RUN_FINISHED"]), types
    assert all(t in ADVISOR_EVENTS for t in types[1 + n_c + n_k:-1])

    started = json.loads(rows[0]["payload"])
    assert rows[0]["object_id"] == ""
    assert set(started) == {"config_sha256", "contract_version", "recon_version", "inputs", "generator"}
    case_dir = res.out_root.parent / "case"
    assert started["config_sha256"] == hashlib.sha256((case_dir / "recon.toml").read_bytes()).hexdigest()
    assert started["contract_version"] == summary["contract_version"]
    assert started["generator"] is None, "golden cases have no truth.json"
    assert set(started["inputs"]) == {"processor", "bank", "ledger"}
    for source, info in started["inputs"].items():
        path = case_dir / f"{source}.csv"
        assert set(info) == {"path", "rows", "sha256"}
        assert info["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest(), source
        assert info["rows"] == len(read_csv(path)[1]), f"{source}: rows should count data rows"

    cc = rows[1:1 + n_c]
    assert [r["object_id"] for r in cc] == sorted(r["component_id"] for r in results)
    by_id = {r["component_id"]: r for r in results}
    for r in cc:
        row = by_id[r["object_id"]]
        assert json.loads(r["payload"]) == {k: row[k] for k in ("status", "rule", "match_group", "flags")}

    cr = rows[1 + n_c:1 + n_c + n_k]
    assert [r["object_id"] for r in cr] == sorted(i["payout_component"] for i in items)
    for r in cr:
        assert json.loads(r["payload"]) == next(i for i in items if i["payout_component"] == r["object_id"])

    adv = rows[1 + n_c + n_k:-1]
    assert [r["object_id"] for r in adv] == sorted(e["exception_id"] for e in exceptions)
    advice_by_id = {a["exception_id"]: a for a in advice}
    for r in adv:
        p = json.loads(r["payload"])
        assert r["event_type"] == "ADVISOR_SUGGESTED", "Mock advice must always validate"
        assert set(p) == {"provider", "model", "prompt_version", "request_sha256", "response_sha256", "validation",
                          "advice"}
        assert (p["provider"], p["model"], p["prompt_version"], p["validation"]) == (
            "mock", "mock-v1", "advisor-prompt-v1", "ok")
        assert re.fullmatch(r"[0-9a-f]{64}", p["request_sha256"]) and re.fullmatch(r"[0-9a-f]{64}",
                                                                                   p["response_sha256"])
        a = advice_by_id[r["object_id"]]
        assert set(p["advice"]) == {"category", "explanation", "suggested_action", "confidence", "evidence_fields"}
        for k in ("category", "explanation", "suggested_action", "confidence"):
            assert p["advice"][k] == a[k], k
        assert canon(sorted(p["advice"]["evidence_fields"])).decode("utf-8") == a["evidence_fields"]

    fin = json.loads(rows[-1]["payload"])
    assert rows[-1]["object_id"] == ""
    assert fin == {"results_digest": summary["results_digest"], "exception_count": summary["exceptions"]["count"],
                   "counts_by_status": summary["counts_by_status"], "advisor": summary["advisor"]}


def test_runs_and_advice_tables(base):
    res, rows = base
    con = sqlite3.connect(db_path(res.state_dir))
    con.row_factory = sqlite3.Row
    try:
        runs = [dict(r) for r in con.execute("SELECT * FROM runs")]
        advice_rows = [dict(r) for r in con.execute("SELECT * FROM advice ORDER BY exception_id")]
    finally:
        con.close()
    assert len(runs) == 1
    run = runs[0]
    assert run["run_id"] == rows[0]["run_id"]
    assert run["status"] == "finished" and run["finished_utc"] and run["started_utc"]
    assert run["results_digest"] == res.summary["results_digest"]
    assert Path(run["run_dir"]).resolve() == res.run_dir.resolve()
    _, advice_csv = read_csv(res.file("advice.csv"))
    assert [a["exception_id"] for a in advice_rows] == [a["exception_id"] for a in advice_csv]
    for db_row, csv_row in zip(advice_rows, advice_csv):
        assert db_row["run_id"] == run["run_id"]
        for k in ("advisor", "model", "prompt_version", "category", "suggested_action", "confidence", "explanation"):
            assert db_row[k] == csv_row[k], k


def test_seq_continues_across_runs(tmp_path):
    """Contract 10: seq is global to the database and links across runs; a longer chain than a checkpoint is OK."""
    first = run_recon(copy_case(case("G01_"), tmp_path / "c1"), tmp_path)
    assert first.returncode == 0, first.describe()
    head1 = json.loads(first.file("audit_head.json").read_text(encoding="utf-8"))
    rows1 = audit_rows(first.state_dir)
    second_work = tmp_path / "w2"
    second_work.mkdir()
    out2 = second_work / "out_runs"
    proc = run_cli(["run", "--config", copy_case(case("G03_"), tmp_path / "c2"), "--out-root", out2,
                    "--state-dir", first.state_dir], second_work)
    assert proc.returncode == 0, describe_proc(proc)
    rows = audit_rows(first.state_dir)
    assert verify_chain(rows) == (None, None)
    nxt = rows[len(rows1)]
    assert nxt["seq"] == head1["seq"] + 1 and nxt["event_type"] == "RUN_STARTED"
    assert nxt["prev_hash"] == head1["hash"] and nxt["run_id"] != rows1[0]["run_id"]
    run_dir2 = next(p for p in out2.iterdir() if p.is_dir())
    for head_file in (run_dir2 / "audit_head.json", first.file("audit_head.json")):
        v = verify(first.state_dir, tmp_path, head_file)
        assert v.returncode == 0 and PASS_RE.fullmatch(stdout_line(v)), describe_proc(v)


def test_run_started_records_generator(tmp_path):
    """Contract 10: RUN_STARTED.generator comes from truth.json next to the processor input."""
    gen = tmp_path / "gen"
    generate(gen, 3, cwd=tmp_path)
    res = run_recon(gen / "recon.toml", tmp_path)
    assert res.returncode == 0, res.describe()
    truth = load_truth(gen)
    started = json.loads(audit_rows(res.state_dir)[0]["payload"])
    assert started["generator"] == {"generator_version": truth["generator_version"], "seed": 3}


def test_lock_failure_writes_no_audit(tmp_path):
    """Contract 9 step 2: a held run lock -> exit 2, no run directory, no audit events."""
    from filelock import FileLock

    state = tmp_path / "out_state"
    state.mkdir()
    config = copy_case(case("G01_"), tmp_path / "case")
    with FileLock(str(state / "run.lock")):
        res = run_recon(config, tmp_path)
    assert res.returncode == 2, res.describe()
    assert res.run_dirs == []
    if db_path(state).is_file():
        con = sqlite3.connect(db_path(state))
        try:
            has = con.execute("SELECT 1 FROM sqlite_master WHERE name='audit_events'").fetchone()
            assert not has or con.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == 0
        finally:
            con.close()


# ---------------------------------------------------------------- verify CLI on the pristine chain

def test_verify_pass_with_expect_head(base, tmp_path):
    res, rows = base
    proc = verify(res.state_dir, tmp_path, res.file("audit_head.json"))
    assert proc.returncode == 0, describe_proc(proc)
    m = PASS_RE.fullmatch(stdout_line(proc))
    assert m and (int(m.group(1)), int(m.group(2)), m.group(3)) == (len(rows), rows[-1]["seq"], rows[-1]["hash"])
    assert NO_HEAD_WARN not in proc.stderr


def test_verify_pass_without_expect_head_warns(base, tmp_path):
    res, rows = base
    proc = verify(res.state_dir, tmp_path)
    assert proc.returncode == 0, describe_proc(proc)
    assert PASS_RE.fullmatch(stdout_line(proc))
    assert NO_HEAD_WARN in proc.stderr


def test_verify_missing_database(tmp_path):
    state = tmp_path / "empty_state"
    state.mkdir()
    proc = verify(state, tmp_path)
    assert proc.returncode == 1, describe_proc(proc)
    err = [ln for ln in proc.stderr.splitlines() if ln.startswith("[ERROR]")]
    assert err and err[0].endswith(": audit database not found") and "recon.db" in err[0], proc.stderr
    assert not db_path(state).exists(), "verify must not create the database"


# ---------------------------------------------------------------- tampering

def _exec(state: Path, *statements: tuple[str, tuple]) -> None:
    con = sqlite3.connect(db_path(state))
    try:
        for sql, params in statements:
            con.execute(sql, params)
        con.commit()
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()


def _rehash(state: Path, seq: int) -> None:
    row = next(r for r in audit_rows(state) if r["seq"] == seq)
    _exec(state, ("UPDATE audit_events SET hash=? WHERE seq=?", (event_hash(row), seq)))


def _middle(rows) -> int:
    k = len(rows) // 2
    assert 2 <= k <= len(rows) - 2, "chain too short for middle tampering"
    return k


def tamper_payload(state, rows):
    k = _middle(rows)
    p = json.loads(rows[k - 1]["payload"])
    p["tampered"] = True
    _exec(state, ("UPDATE audit_events SET payload=? WHERE seq=?", (canon(p).decode("utf-8"), k)))
    return k, "hash"


def tamper_delete_middle(state, rows):
    k = _middle(rows)
    _exec(state, ("DELETE FROM audit_events WHERE seq=?", (k,)))
    return k, "seq_gap"


def tamper_swap_seq(state, rows):
    k = _middle(rows)
    _exec(state, ("UPDATE audit_events SET seq=-1 WHERE seq=?", (k,)),
          ("UPDATE audit_events SET seq=? WHERE seq=?", (k, k + 1)),
          ("UPDATE audit_events SET seq=? WHERE seq=-1", (k + 1,)))
    return k, "hash"


def tamper_prev_hash(state, rows):
    k = _middle(rows)
    _exec(state, ("UPDATE audit_events SET prev_hash=? WHERE seq=?", ("f" * 64, k)))
    _rehash(state, k)
    return k, "prev_hash"


def tamper_canon_version(state, rows):
    k = _middle(rows)
    _exec(state, ("UPDATE audit_events SET canon_version=? WHERE seq=?", ("canon-v9", k)))
    return k, "canon_version"


@pytest.mark.parametrize("tamper", [tamper_payload, tamper_delete_middle, tamper_swap_seq, tamper_prev_hash,
                                    tamper_canon_version],
                         ids=["payload-edit", "delete-middle", "swap-seq", "prev-hash", "canon-version"])
@pytest.mark.parametrize("with_head", [False, True], ids=["no-head", "with-head"])
def test_verify_detects_tampering(base, tmp_path, tamper, with_head):
    res, rows = base
    state = copy_state(res.state_dir, tmp_path / "state")
    want_seq, want_reason = tamper(state, rows)
    assert verify_chain(audit_rows(state)) == (want_seq, want_reason), "test oracle disagrees with the contract"
    proc = verify(state, tmp_path, res.file("audit_head.json") if with_head else None)
    assert proc.returncode == 4, describe_proc(proc)
    m = FAIL_RE.fullmatch(stdout_line(proc))
    assert m, proc.stdout
    assert (int(m.group(1)), m.group(2)) == (want_seq, want_reason)


def test_tail_truncation_detected_only_with_expect_head(base, tmp_path):
    res, rows = base
    n = len(rows)
    state = copy_state(res.state_dir, tmp_path / "state")
    _exec(state, ("DELETE FROM audit_events WHERE seq>?", (n - 2,)))
    with_head = verify(state, tmp_path, res.file("audit_head.json"))
    assert with_head.returncode == 4, describe_proc(with_head)
    m = FAIL_RE.fullmatch(stdout_line(with_head))
    assert m and (int(m.group(1)), m.group(2)) == (n, "truncated"), with_head.stdout
    without = verify(state, tmp_path)
    assert without.returncode == 0, describe_proc(without)
    m = PASS_RE.fullmatch(stdout_line(without))
    assert m and (int(m.group(1)), int(m.group(2)), m.group(3)) == (n - 2, n - 2, rows[n - 3]["hash"])
    assert NO_HEAD_WARN in without.stderr


def test_head_mismatch_with_consistent_rewrite(base, tmp_path):
    """Rewrite the last event and recompute its hash: the chain is self-consistent, the checkpoint is not."""
    res, rows = base
    n = len(rows)
    state = copy_state(res.state_dir, tmp_path / "state")
    p = json.loads(rows[-1]["payload"])
    p["exception_count"] = -1
    _exec(state, ("UPDATE audit_events SET payload=? WHERE seq=?", (canon(p).decode("utf-8"), n)))
    _rehash(state, n)
    assert verify_chain(audit_rows(state)) == (None, None)
    proc = verify(state, tmp_path, res.file("audit_head.json"))
    assert proc.returncode == 4, describe_proc(proc)
    m = FAIL_RE.fullmatch(stdout_line(proc))
    assert m and (int(m.group(1)), m.group(2)) == (n, "head_mismatch"), proc.stdout
    plain = verify(state, tmp_path)
    assert plain.returncode == 0, "without a checkpoint a consistent rewrite is not detectable"


def test_empty_chain(base, tmp_path):
    """Contract 10 (Q22): an empty chain passes with head_seq=0 and a zero hash; with --expect-head it is truncated."""
    res, _ = base
    state = copy_state(res.state_dir, tmp_path / "state")
    _exec(state, ("DELETE FROM audit_events", ()))
    plain = verify(state, tmp_path)
    assert plain.returncode == 0 and stdout_line(plain) == PASS_EMPTY, describe_proc(plain)
    head = json.loads(res.file("audit_head.json").read_text(encoding="utf-8"))
    with_head = verify(state, tmp_path, res.file("audit_head.json"))
    assert with_head.returncode == 4, describe_proc(with_head)
    m = FAIL_RE.fullmatch(stdout_line(with_head))
    assert m and (int(m.group(1)), m.group(2)) == (head["seq"], "truncated")
