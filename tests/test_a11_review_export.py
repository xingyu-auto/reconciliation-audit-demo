"""Acceptance A11: local review web UI, CSRF/Origin guards, export, report refresh and concurrency."""

from __future__ import annotations

import concurrent.futures
import csv
import json
import socket
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from recon import audit, store
from recon.export import export_run
from recon.generate import generate, write_outputs
from recon.report.xlsx import SHEETS
from recon.runner import EXIT_FATAL, EXIT_OK, run
from recon.web.app import _bind_local_socket, create_app


@pytest.fixture()
def demo_run(tmp_path: Path) -> dict:
    in_dir = tmp_path / "inputs"
    out_root = tmp_path / "runs"
    state_dir = tmp_path / "state"
    write_outputs(in_dir, generate(42))
    outcome: dict = {}
    rc = run(in_dir / "recon.toml", out_root, state_dir, outcome=outcome)
    assert rc == EXIT_OK
    return {"run_id": outcome["run_id"], "run_dir": outcome["run_dir"], "state_dir": state_dir}


def _exceptions_by_type(run_dir: Path) -> dict[str, list[dict]]:
    with (run_dir / "exceptions.csv").open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    by_type: dict[str, list[dict]] = {}
    for r in rows:
        by_type.setdefault(r["exception_type"], []).append(r)
    return by_type


def test_review_ui_evidence_no_prefill_and_xss_escape(demo_run: dict):
    app = create_app(demo_run["state_dir"], demo_run["run_id"])
    client = TestClient(app, base_url="http://127.0.0.1")

    resp = client.get("/")
    assert resp.status_code == 200
    assert "Exceptions Queue" in resp.text

    filtered = client.get("/?status=FEE_UNRECORDED")
    assert filtered.status_code == 200
    assert "FEE_UNRECORDED" in filtered.text

    by_type = _exceptions_by_type(demo_run["run_dir"])
    fee_exc = by_type["FEE_UNRECORDED"][0]
    detail = client.get(f"/exceptions/{fee_exc['exception_id']}")
    assert detail.status_code == 200
    assert "Involved Components" in detail.text
    assert "AI Advisor Suggestion" in detail.text
    assert "<strong>mock</strong>" in detail.text
    # AI suggestion must never pre-fill reviewer, decision, or reason
    assert 'name="reviewer" type="text" required value=""' in detail.text
    assert '<option value="" selected disabled>' in detail.text
    assert 'name="reason" rows="3" required' in detail.text
    assert 'value="APPROVE_ADJUSTMENT"' in detail.text

    # Non-adjustable exception must not offer APPROVE_ADJUSTMENT
    non_adj = next(e for e in sum(by_type.values(), []) if not e["proposed_adjustment"])
    comp_detail = client.get(f"/exceptions/{non_adj['exception_id']}")
    assert comp_detail.status_code == 200
    assert 'value="APPROVE_ADJUSTMENT"' not in comp_detail.text

    # Jinja2 autoescaping prevents raw HTML/script injection in review reason
    xss = "<script>alert('xss')</script>"
    post = client.post(
        f"/exceptions/{fee_exc['exception_id']}/decide",
        data={
            "csrf_token": app.state.csrf_token,
            "reviewer": "Alice",
            "decision": "ESCALATE",
            "reason": xss,
        },
        follow_redirects=True,
    )
    assert post.status_code == 200
    assert xss not in post.text
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in post.text


def test_csrf_and_origin_guards_reject_403_without_writing(demo_run: dict):
    app = create_app(demo_run["state_dir"], demo_run["run_id"])
    client = TestClient(app, base_url="http://127.0.0.1")
    by_type = _exceptions_by_type(demo_run["run_dir"])
    eid = by_type["FEE_UNRECORDED"][0]["exception_id"]

    conn = store.connect_readonly(store.db_path(demo_run["state_dir"]))
    before_head = audit.read_head(conn)
    conn.close()

    # Missing CSRF token
    r1 = client.post(f"/exceptions/{eid}/decide", data={"reviewer": "Bob", "decision": "ESCALATE", "reason": "test"})
    assert r1.status_code == 403

    # Wrong CSRF token
    r2 = client.post(
        f"/exceptions/{eid}/decide",
        data={"csrf_token": "wrong-token", "reviewer": "Bob", "decision": "ESCALATE", "reason": "test"},
    )
    assert r2.status_code == 403

    # External Origin header
    r3 = client.post(
        f"/exceptions/{eid}/decide",
        headers={"Origin": "https://evil.example.com"},
        data={"csrf_token": app.state.csrf_token, "reviewer": "Bob", "decision": "ESCALATE", "reason": "test"},
    )
    assert r3.status_code == 403

    # Non-local Host header
    r4 = client.post(
        f"/exceptions/{eid}/decide",
        headers={"Host": "evil.example.com"},
        data={"csrf_token": app.state.csrf_token, "reviewer": "Bob", "decision": "ESCALATE", "reason": "test"},
    )
    assert r4.status_code == 403

    conn = store.connect_readonly(store.db_path(demo_run["state_dir"]))
    try:
        assert audit.read_head(conn) == before_head
        assert store.latest_reviews(conn, demo_run["run_id"]) == []
    finally:
        conn.close()


def test_approve_export_redecide_and_report_refresh(demo_run: dict):
    run_id = demo_run["run_id"]
    run_dir = demo_run["run_dir"]
    state_dir = demo_run["state_dir"]
    app = create_app(state_dir, run_id)
    client = TestClient(app, base_url="http://127.0.0.1")

    by_type = _exceptions_by_type(run_dir)
    fee_exc = by_type["FEE_UNRECORDED"][0]       # T-1
    refund_exc = by_type["REFUND_UNRECORDED"][0]  # T-3
    dispute_exc = by_type["DISPUTE_UNRECORDED"][0]  # T-4

    # Capture original Summary/Matches/Exceptions sheet names and dimensions
    wb_before = load_workbook(run_dir / "report.xlsx")
    assert wb_before.sheetnames == list(SHEETS)
    matches_rows_before = wb_before["Matches"].max_row
    exc_rows_before = wb_before["Exceptions"].max_row

    for exc in (fee_exc, refund_exc, dispute_exc):
        r = client.post(
            f"/exceptions/{exc['exception_id']}/decide",
            data={
                "csrf_token": app.state.csrf_token,
                "reviewer": "Alice",
                "decision": "APPROVE_ADJUSTMENT",
                "reason": "Verified against processor settlement",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303

    assert export_run(run_id, state_dir) == EXIT_OK
    adj_path = run_dir / "adjustments.csv"
    first_bytes = adj_path.read_bytes()

    with adj_path.open("r", encoding="utf-8", newline="") as fh:
        adj_rows = list(csv.DictReader(fh))
    assert len(adj_rows) == 3
    for row in adj_rows:
        eid = row["exception_id"]
        assert row["adjustment_id"] == "ADJ-" + eid[3:]
        expected_adj = json.loads(
            next(e["proposed_adjustment"] for e in sum(by_type.values(), []) if e["exception_id"] == eid)
        )
        assert Decimal(row["amount"]) == Decimal(expected_adj["amount"])

    # Repeat export is byte-for-byte identical
    assert export_run(run_id, state_dir) == EXIT_OK
    assert adj_path.read_bytes() == first_bytes

    # Verify report.xlsx Review & Audit refreshed, Summary/Matches/Exceptions intact
    wb_after = load_workbook(run_dir / "report.xlsx")
    assert wb_after.sheetnames == list(SHEETS)
    assert wb_after["Matches"].max_row == matches_rows_before
    assert wb_after["Exceptions"].max_row == exc_rows_before
    review_sheet_ids = [wb_after["Review"].cell(row=r, column=1).value for r in range(2, wb_after["Review"].max_row + 1)]
    assert sorted(review_sheet_ids) == sorted([fee_exc["exception_id"], refund_exc["exception_id"], dispute_exc["exception_id"]])

    # Re-decide T-3 as ACCEPT_AS_IS -> history preserved, latest wins, T-3 removed from adjustments.csv
    r2 = client.post(
        f"/exceptions/{refund_exc['exception_id']}/decide",
        data={
            "csrf_token": app.state.csrf_token,
            "reviewer": "Bob",
            "decision": "ACCEPT_AS_IS",
            "reason": "Refund booked in next batch",
        },
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert export_run(run_id, state_dir) == EXIT_OK

    with adj_path.open("r", encoding="utf-8", newline="") as fh:
        adj_rows_after = list(csv.DictReader(fh))
    assert {r["exception_id"] for r in adj_rows_after} == {fee_exc["exception_id"], dispute_exc["exception_id"]}

    conn = store.connect_readonly(store.db_path(state_dir))
    try:
        hist = store.review_history(conn, run_id, refund_exc["exception_id"])
        assert [h["decision"] for h in hist] == ["ACCEPT_AS_IS", "APPROVE_ADJUSTMENT"]
        actors = [
            r[0]
            for r in conn.execute(
                "SELECT actor FROM audit_events WHERE event_type = 'REVIEW_DECIDED' ORDER BY seq"
            ).fetchall()
        ]
        assert actors == ["user:Alice", "user:Alice", "user:Alice", "user:Bob"]
        export_ev = conn.execute(
            "SELECT payload FROM audit_events WHERE event_type = 'EXPORT_WRITTEN' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        assert json.loads(export_ev[0])["reviewers"] == ["Alice", "Bob"]
        assert audit.verify_chain(conn, audit.load_head_file(run_dir / "audit_head.json")).ok
    finally:
        conn.close()


def test_export_failure_preserves_previous_files_and_logs_audit(demo_run: dict, monkeypatch: pytest.MonkeyPatch):
    run_id = demo_run["run_id"]
    run_dir = demo_run["run_dir"]
    state_dir = demo_run["state_dir"]
    by_type = _exceptions_by_type(run_dir)
    fee_exc = by_type["FEE_UNRECORDED"][0]

    conn = store.connect(store.db_path(state_dir))
    try:
        store.record_review(conn, run_id, fee_exc["exception_id"], "APPROVE_ADJUSTMENT", "Alice", "Initial ok")
    finally:
        conn.close()

    assert export_run(run_id, state_dir) == EXIT_OK
    prev_adj = (run_dir / "adjustments.csv").read_bytes()
    prev_xlsx = (run_dir / "report.xlsx").read_bytes()

    # Now re-decide and simulate failure during report.xlsx refresh
    conn = store.connect(store.db_path(state_dir))
    try:
        store.record_review(conn, run_id, fee_exc["exception_id"], "ESCALATE", "Bob", "Hold")
    finally:
        conn.close()

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("recon.export.refresh_review_and_audit", boom)
    assert export_run(run_id, state_dir) == EXIT_FATAL

    # Previous artifacts preserved intact
    assert (run_dir / "adjustments.csv").read_bytes() == prev_adj
    assert (run_dir / "report.xlsx").read_bytes() == prev_xlsx
    assert not list(run_dir.glob("*.tmp"))

    conn = store.connect_readonly(store.db_path(state_dir))
    try:
        events = [r[3] for r in audit.run_events(conn, run_id)]
        assert "EXPORT_FAILED" in events
        assert audit.verify_chain(conn).ok
    finally:
        conn.close()


def test_concurrent_review_and_export_preserve_audit_chain(demo_run: dict):
    run_id = demo_run["run_id"]
    run_dir = demo_run["run_dir"]
    state_dir = demo_run["state_dir"]
    app = create_app(state_dir, run_id)
    by_type = _exceptions_by_type(run_dir)
    all_excs = sum(by_type.values(), [])[:6]

    def submit_review(idx: int, exc: dict) -> int:
        client = TestClient(app, base_url="http://127.0.0.1")
        decision = "APPROVE_ADJUSTMENT" if exc["proposed_adjustment"] else "ESCALATE"
        res = client.post(
            f"/exceptions/{exc['exception_id']}/decide",
            data={
                "csrf_token": app.state.csrf_token,
                "reviewer": f"Reviewer{idx}",
                "decision": decision,
                "reason": f"Concurrent decision {idx}",
            },
            follow_redirects=False,
        )
        return res.status_code

    def run_export() -> int:
        return export_run(run_id, state_dir)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(submit_review, i, exc) for i, exc in enumerate(all_excs)]
        futures.append(pool.submit(run_export))
        futures.append(pool.submit(run_export))
        results = [f.result() for f in futures]

    assert all(code in (303, EXIT_OK, 2) for code in results)

    verify = subprocess.run(
        [sys.executable, "-m", "recon", "audit", "verify", "--state-dir", str(state_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr
    assert verify.stdout.startswith("[PASS]")


def test_bind_local_socket_falls_back_when_port_occupied():
    busy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    occupied_port = busy.getsockname()[1]
    try:
        sock, actual = _bind_local_socket(occupied_port)
        try:
            assert actual != occupied_port
            assert sock.getsockname()[0] == "127.0.0.1"
        finally:
            sock.close()
    finally:
        busy.close()


def test_bind_local_socket_consecutive_calls_use_distinct_ports():
    sock1, port1 = _bind_local_socket(0)
    try:
        sock2, port2 = _bind_local_socket(port1)
        try:
            assert port2 != port1
            assert sock2.getsockname()[0] == "127.0.0.1"
        finally:
            sock2.close()
    finally:
        sock1.close()


def _write_minimal_config(in_dir: Path, ledger_name: str = "ledger.csv") -> Path:
    cfg = in_dir / "recon.toml"
    cfg.write_text(
        'settlement_currency = "usd"\n'
        'lookback_days = 7\n'
        '[period]\n'
        'start = "2026-03-01"\n'
        'end = "2026-03-31"\n'
        'timezone = "UTC"\n'
        '[inputs]\n'
        'processor = "processor.csv"\n'
        'bank = "bank.csv"\n'
        f'ledger = "{ledger_name}"\n'
        '[windows]\n'
        'bank_arrival_days = [0, 3]\n'
        'ledger_days = [-1, 3]\n'
        '[matching]\n'
        'amount_tolerance = "0.00"\n'
        'bank_keyword = "STRIPE"\n'
        'fuzzy_threshold = 85\n'
        'rounding = "ROUND_HALF_UP"\n'
        '[accounts]\n'
        'clearing = "Stripe Clearing"\n'
        'fees = "Stripe Fees"\n'
        'refunds = "Sales Refunds"\n'
        'chargebacks = "Chargeback Losses"\n'
        '[advisor]\n'
        'provider = "mock"\n'
        'include_text = false\n',
        encoding="utf-8",
    )
    return cfg


def test_detail_page_distinguishes_id_conflict_raw_records(tmp_path: Path):
    in_dir = tmp_path / "inputs"
    in_dir.mkdir()
    (in_dir / "processor.csv").write_text(
        "id,created,type,reporting_category,amount,fee,net,currency,source_id,payout_id,arrival_date,customer_name,invoice_ref,description\n"
        "ch_1,2026-03-05T10:00:00Z,charge,charge,100.00,0.00,100.00,USD,src_1,po_1,2026-03-06,Acme,INV-1,Charge 1\n",
        encoding="utf-8",
    )
    (in_dir / "bank.csv").write_text(
        "date,description,amount,bank_ref,balance\n"
        "2026-03-06,CONFLICT_ALPHA,100.00,BNK-DUP1,100.00\n"
        "2026-03-06,CONFLICT_BETA,105.00,BNK-DUP1,205.00\n",
        encoding="utf-8",
    )
    (in_dir / "ledger.csv").write_text(
        "entry_id,date,type,ref_no,customer,account,amount,currency,memo\n"
        "LED-1,2026-03-05,Payment,INV-1,Acme,1010 Checking,100.00,USD,Payment 1\n",
        encoding="utf-8",
    )
    cfg = _write_minimal_config(in_dir)
    outcome: dict = {}
    rc = run(cfg, tmp_path / "runs", tmp_path / "state", outcome=outcome)
    assert rc == EXIT_OK

    by_type = _exceptions_by_type(outcome["run_dir"])
    assert "ID_CONFLICT" in by_type
    conflict_exc = by_type["ID_CONFLICT"][0]

    app = create_app(tmp_path / "state", outcome["run_id"])
    client = TestClient(app)
    resp = client.get(f"/exceptions/{conflict_exc['exception_id']}")
    assert resp.status_code == 200
    assert "CONFLICT_ALPHA" in resp.text
    assert "CONFLICT_BETA" in resp.text


def test_detail_page_loads_raw_record_from_xlsx_ledger(tmp_path: Path):
    in_dir = tmp_path / "inputs"
    in_dir.mkdir()
    (in_dir / "processor.csv").write_text(
        "id,created,type,reporting_category,amount,fee,net,currency,source_id,payout_id,arrival_date,customer_name,invoice_ref,description\n"
        "ch_1,2026-03-05T10:00:00Z,charge,charge,100.00,0.00,100.00,USD,src_1,po_1,2026-03-06,Acme,INV-1,Charge 1\n",
        encoding="utf-8",
    )
    (in_dir / "bank.csv").write_text(
        "date,description,amount,bank_ref,balance\n"
        "2026-03-06,Stripe payout,100.00,BNK-1,100.00\n",
        encoding="utf-8",
    )
    wb = Workbook()
    ws = wb.active
    ws.append(["entry_id", "date", "type", "ref_no", "customer", "account", "amount", "currency", "memo"])
    ws.append(["LED-XLSX-1", "2026-03-05", "Payment", "INV-99", "XlsxCust", "1010 Checking", "250.00", "USD", "XlsxMemoEvidence"])
    wb.save(in_dir / "ledger.xlsx")
    wb.close()

    cfg = _write_minimal_config(in_dir, ledger_name="ledger.xlsx")
    outcome: dict = {}
    rc = run(cfg, tmp_path / "runs", tmp_path / "state", outcome=outcome)
    assert rc == EXIT_OK

    by_type = _exceptions_by_type(outcome["run_dir"])
    assert "MISSING_IN_PROCESSOR" in by_type
    exc = next(e for e in by_type["MISSING_IN_PROCESSOR"] if "ledger:LED-XLSX-1" in e["component_ids"])

    app = create_app(tmp_path / "state", outcome["run_id"])
    client = TestClient(app, base_url="http://127.0.0.1")
    resp = client.get(f"/exceptions/{exc['exception_id']}")
    assert resp.status_code == 200
    assert "XlsxCust" in resp.text
    assert "XlsxMemoEvidence" in resp.text


def test_default_allowed_hosts_rejects_testserver_post(demo_run: dict):
    app = create_app(demo_run["state_dir"], demo_run["run_id"])
    client = TestClient(app)  # Host defaults to "testserver"
    eid = _exceptions_by_type(demo_run["run_dir"])["FEE_UNRECORDED"][0]["exception_id"]
    resp = client.post(
        f"/exceptions/{eid}/decide",
        data={"csrf_token": app.state.csrf_token, "reviewer": "Alice", "decision": "ESCALATE", "reason": "check"},
    )
    assert resp.status_code == 403


def test_source_hash_mismatch_and_missing_file_warn_without_blocking(demo_run: dict):
    run_id = demo_run["run_id"]
    run_dir = demo_run["run_dir"]
    state_dir = demo_run["state_dir"]
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    ledger_path = Path(summary["inputs"]["ledger"]["path"])
    bank_path = Path(summary["inputs"]["bank"]["path"])

    # Tamper ledger.csv by appending a marker line and delete bank.csv
    ledger_path.write_text(ledger_path.read_text(encoding="utf-8") + "#TAMPERED_MARKER\n", encoding="utf-8")
    bank_path.unlink()

    app = create_app(state_dir, run_id)
    client = TestClient(app, base_url="http://127.0.0.1")

    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert "sha256 mismatch" in index_resp.text
    assert "file missing" in index_resp.text

    eid = _exceptions_by_type(run_dir)["MISSING_IN_BANK"][0]["exception_id"]
    detail_resp = client.get(f"/exceptions/{eid}")
    assert detail_resp.status_code == 200
    assert "sha256 mismatch" in detail_resp.text
    assert "TAMPERED_MARKER" not in detail_resp.text
    assert "unavailable" in detail_resp.text

    # Approval is still allowed despite source evidence warning
    post = client.post(
        f"/exceptions/{eid}/decide",
        data={"csrf_token": app.state.csrf_token, "reviewer": "Alice", "decision": "ESCALATE", "reason": "Confirmed"},
        follow_redirects=False,
    )
    assert post.status_code == 303


def test_review_and_export_reject_non_finished_and_ambiguous_prefix(demo_run: dict, capsys):
    from recon.runner import EXIT_INPUT
    from recon.web.app import ReviewLookupError, serve_review

    state_dir = demo_run["state_dir"]
    conn = store.connect(store.db_path(state_dir))
    try:
        store.insert_run(conn, "abcdef00000000000000000000000001", str(demo_run["run_dir"]), "2026-12-12T00:00:00Z")
        store.finish_run(conn, "abcdef00000000000000000000000001", "2026-12-12T00:01:00Z", "failed", None)
        store.insert_run(conn, "11111100000000000000000000000001", str(demo_run["run_dir"]), "2026-12-12T00:02:00Z")
        store.finish_run(conn, "11111100000000000000000000000001", "2026-12-12T00:03:00Z", "finished", "x")
        store.insert_run(conn, "11111100000000000000000000000002", str(demo_run["run_dir"]), "2026-12-12T00:04:00Z")
        store.finish_run(conn, "11111100000000000000000000000002", "2026-12-12T00:05:00Z", "finished", "y")
    finally:
        conn.close()

    with pytest.raises(ReviewLookupError, match="only finished runs can be reviewed/exported"):
        create_app(state_dir, "abcdef00000000000000000000000001")
    assert serve_review("abcdef00000000000000000000000001", state_dir) == EXIT_INPUT
    err_rev = capsys.readouterr().err
    assert "only finished runs can be reviewed/exported" in err_rev

    assert export_run("abcdef00000000000000000000000001", state_dir) == EXIT_INPUT
    err_exp = capsys.readouterr().err
    assert "only finished runs can be reviewed/exported" in err_exp

    assert serve_review("111111", state_dir) == EXIT_INPUT
    assert "ambiguous run id prefix" in capsys.readouterr().err
    assert export_run("111111", state_dir) == EXIT_INPUT
    assert "ambiguous run id prefix" in capsys.readouterr().err

@pytest.mark.parametrize("filename", ["results.csv", "exceptions.csv"])
def test_changed_evidence_blocks_review_and_export(demo_run, filename):
    from recon.web.app import ReviewLookupError
    path = demo_run["run_dir"] / filename
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ReviewLookupError, match="digest"):
        create_app(demo_run["state_dir"], demo_run["run_id"])
    assert export_run(demo_run["run_id"], demo_run["state_dir"]) == 1


def test_loaded_review_rechecks_evidence_before_decision(demo_run):
    app = create_app(demo_run["state_dir"], demo_run["run_id"])
    client = TestClient(app, base_url="http://127.0.0.1")
    eid = _exceptions_by_type(demo_run["run_dir"])["FEE_UNRECORDED"][0]["exception_id"]
    path = demo_run["run_dir"] / "exceptions.csv"
    path.write_bytes(path.read_bytes() + b"\n")
    response = client.post(f"/exceptions/{eid}/decide", data={
        "csrf_token": app.state.csrf_token, "reviewer": "Alice",
        "decision": "APPROVE_ADJUSTMENT", "reason": "Verified",
    })
    assert response.status_code == 409


def test_legacy_unbound_approval_requires_review_again(demo_run):
    from recon.normalize import canon
    eid = _exceptions_by_type(demo_run["run_dir"])["FEE_UNRECORDED"][0]["exception_id"]
    conn = store.connect(store.db_path(demo_run["state_dir"]))
    try:
        # Reproduce the old writer, preserving a valid audit chain.
        conn.execute("BEGIN IMMEDIATE")
        _, meta = audit.append_in_tx(conn, demo_run["run_id"], [audit.NewEvent(
            "user:Legacy", "REVIEW_DECIDED", eid,
            {"exception_id": eid, "decision": "APPROVE_ADJUSTMENT", "reviewer": "Legacy", "reason": "Old"},
        )])
        seq, ts = meta[0]
        conn.execute("INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (seq, demo_run["run_id"], eid, "APPROVE_ADJUSTMENT", "Legacy", "Old", ts))
        conn.execute("COMMIT")
        assert export_run(demo_run["run_id"], demo_run["state_dir"]) == 1
        store.record_review(conn, demo_run["run_id"], eid, "APPROVE_ADJUSTMENT", "Alice", "Rechecked")
        assert export_run(demo_run["run_id"], demo_run["state_dir"]) == 0
    finally:
        conn.close()

@pytest.mark.parametrize("damage", ["missing_results", "missing_exceptions", "missing_digest", "missing_proposal", "changed_binding"])
def test_invalid_or_unbound_evidence_blocks_export(demo_run, damage):
    from recon.normalize import sha256_hex
    eid = _exceptions_by_type(demo_run["run_dir"])["FEE_UNRECORDED"][0]["exception_id"]
    conn = store.connect(store.db_path(demo_run["state_dir"]))
    try:
        store.record_review(conn, demo_run["run_id"], eid, "APPROVE_ADJUSTMENT", "Alice", "Verified")
        directory = demo_run["run_dir"]
        if damage.startswith("missing_") and damage.split("_", 1)[1] in {"results", "exceptions"}:
            (directory / (damage.split("_", 1)[1] + ".csv")).unlink()
        elif damage == "missing_digest":
            conn.execute("UPDATE runs SET results_digest = NULL WHERE run_id = ?", (demo_run["run_id"],))
        else:
            path = directory / "exceptions.csv"
            with path.open(encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                fields = reader.fieldnames
                rows = list(reader)
            row = next(r for r in rows if r["exception_id"] == eid)
            if damage == "missing_proposal":
                row["proposed_adjustment"] = ""
            else:
                proposal = json.loads(row["proposed_adjustment"])
                proposal["memo"] = "Changed after approval"
                row["proposed_adjustment"] = json.dumps(proposal)
            with path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            # Even if the run digest is replaced, the approval must bind its original proposal.
            conn.execute("UPDATE runs SET results_digest = ? WHERE run_id = ?", (
                sha256_hex((directory / "results.csv").read_bytes() + path.read_bytes()), demo_run["run_id"]))
        assert export_run(demo_run["run_id"], demo_run["state_dir"]) == 1
        assert not (directory / "adjustments.csv").exists()
    finally:
        conn.close()


def test_legacy_relative_run_path_recovery(demo_run, monkeypatch, tmp_path):
    conn = store.connect(store.db_path(demo_run["state_dir"]))
    try:
        relative = demo_run["run_dir"].relative_to(tmp_path)
        conn.execute("UPDATE runs SET run_dir = ? WHERE run_id = ?", (str(relative), demo_run["run_id"]))
        monkeypatch.chdir(tmp_path)
        assert TestClient(create_app(demo_run["state_dir"], demo_run["run_id"])).get("/").status_code == 200
        # Explicit recovery from the known original working directory.
        conn.execute("UPDATE runs SET run_dir = ? WHERE run_id = ?", (str(relative.resolve()), demo_run["run_id"]))
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.chdir(other)
        assert TestClient(create_app(demo_run["state_dir"], demo_run["run_id"])).get("/").status_code == 200
        assert export_run(demo_run["run_id"], demo_run["state_dir"]) == 0
    finally:
        conn.close()


@pytest.mark.parametrize("field", ["adjustment_digest", "results_digest"])
def test_single_mismatched_binding_digest_blocks_export(demo_run, field):
    """3-R02: each binding digest is checked on its own; one wrong digest with the other intact still rejects."""
    import hashlib
    import io
    from recon.normalize import canon
    row = _exceptions_by_type(demo_run["run_dir"])["FEE_UNRECORDED"][0]
    eid = row["exception_id"]
    binding = {
        "adjustment_digest": hashlib.sha256(canon(json.loads(row["proposed_adjustment"]))).hexdigest(),
        "results_digest": None,
    }
    conn = store.connect(store.db_path(demo_run["state_dir"]))
    try:
        binding["results_digest"] = conn.execute(
            "SELECT results_digest FROM runs WHERE run_id = ?", (demo_run["run_id"],)).fetchone()[0]
        # Sanity: a genuine approval carries exactly this binding.
        store.record_review(conn, demo_run["run_id"], eid, "APPROVE_ADJUSTMENT", "Alice", "Verified")
        payload = json.loads(conn.execute(
            "SELECT payload FROM audit_events WHERE event_type = 'REVIEW_DECIDED' ORDER BY seq DESC LIMIT 1").fetchone()[0])
        assert {k: payload.get(k) for k in binding} == binding
        # Append a newer approval (valid chain) whose single digest is wrong.
        bad = dict(binding, **{field: "0" * 64})
        conn.execute("BEGIN IMMEDIATE")
        _, meta = audit.append_in_tx(conn, demo_run["run_id"], [audit.NewEvent(
            "user:Mallory", "REVIEW_DECIDED", eid,
            {"exception_id": eid, "decision": "APPROVE_ADJUSTMENT", "reviewer": "Mallory", "reason": "Edited", **bad},
        )])
        seq, ts = meta[0]
        conn.execute("INSERT INTO reviews VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (seq, demo_run["run_id"], eid, "APPROVE_ADJUSTMENT", "Mallory", "Edited", ts))
        conn.execute("COMMIT")
        err = io.StringIO()
        assert export_run(demo_run["run_id"], demo_run["state_dir"], stdout=io.StringIO(), stderr=err) == 1
        assert "review again" in err.getvalue().lower(), err.getvalue()
        assert "Traceback" not in err.getvalue()
        assert not (demo_run["run_dir"] / "adjustments.csv").exists()
        # A fresh approval restores export.
        store.record_review(conn, demo_run["run_id"], eid, "APPROVE_ADJUSTMENT", "Alice", "Rechecked")
        assert export_run(demo_run["run_id"], demo_run["state_dir"], stdout=io.StringIO(), stderr=io.StringIO()) == 0
    finally:
        conn.close()
