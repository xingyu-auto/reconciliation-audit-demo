"""3-R07 regression: state and run directories containing a space, '#', '%', '?' or non-ASCII text.

Contract 10: read-only connections open `Path.resolve().as_uri() + "?mode=ro"`, so such directories
must behave exactly like plain ones for `demo`, `review`, `export` and `audit verify`.
"""

from __future__ import annotations

import csv
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import audit_rows, describe_proc, needs_recon, run_cli
from recon import store
from recon.web.app import create_app

pytestmark = needs_recon

# "%41" is a valid percent escape ("A"): an unencoded URI would silently open a different path.
# CJK names are built from code points so the source stays ASCII (contract 16, export gate 1).
CJK = "".join(map(chr, (0x4E2D, 0x6587, 0x76EE, 0x5F55)))

NAMES = {
    "space": "with space",
    "hash": "hash#mark",
    "percent": "pct%41sign",
    "question": "q?mark",
    "cjk": CJK,
    "mixed": "a #b%20 " + CJK[0],
}


def _skip_if_not_allowed(name: str, tmp_path: Path) -> None:
    probe = tmp_path / "probe"
    try:
        (probe / name).mkdir(parents=True)
    except OSError as exc:
        pytest.skip(f"directory name {name!r} not allowed on this platform: {exc}")
    if sys.platform == "win32" and "?" in name:
        pytest.skip("'?' is not allowed in Windows file names")


@pytest.mark.parametrize("key", list(NAMES))
def test_special_directory_names(tmp_path, key):
    name = NAMES[key]
    _skip_if_not_allowed(name, tmp_path)
    root = tmp_path / name
    in_dir, out_root, state_dir = root / "in", root / "runs", root / "state"

    proc = run_cli(["demo", "--input-dir", in_dir, "--out-root", out_root, "--state-dir", state_dir], tmp_path)
    assert proc.returncode == 0, describe_proc(proc)
    assert "[TRUTH]" in proc.stdout and "result=PASS" in proc.stdout, describe_proc(proc)

    # Independent oracle: open the database by plain path, not through the code's URI builder.
    con = sqlite3.connect(state_dir / "recon.db")
    try:
        run_id, run_dir = con.execute("SELECT run_id, run_dir FROM runs WHERE status = 'finished'").fetchone()
        events_before = con.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    finally:
        con.close()
    run_dir = Path(run_dir)
    assert run_dir.is_dir() and run_dir.resolve().parent == out_root.resolve(), run_dir

    # store.connect_readonly must see the same database.
    ro = store.connect_readonly(store.db_path(state_dir))
    try:
        assert ro.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == events_before
    finally:
        ro.close()
    # The test helper opens read-only URIs too and must see the same rows.
    assert len(audit_rows(state_dir)) == events_before

    # review: queue page and one approval.
    with (run_dir / "exceptions.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    target = next(r for r in rows if r["proposed_adjustment"])
    app = create_app(state_dir, run_id)
    client = TestClient(app, base_url="http://127.0.0.1")
    listing = client.get("/")
    assert listing.status_code == 200
    assert target["exception_id"] in listing.text
    post = client.post(f"/exceptions/{target['exception_id']}/decide", data={
        "csrf_token": app.state.csrf_token, "reviewer": "Alice",
        "decision": "APPROVE_ADJUSTMENT", "reason": "Verified",
    }, follow_redirects=False)
    assert post.status_code in (200, 302, 303), post.status_code

    # export through the CLI.
    proc = run_cli(["export", "--run", run_id, "--state-dir", state_dir], tmp_path)
    assert proc.returncode == 0, describe_proc(proc)
    assert re.search(rf"^\[DONE\] run_id={run_id} adjustments=1 ", proc.stdout, re.M), describe_proc(proc)
    assert (run_dir / "adjustments.csv").is_file()

    # audit verify through the CLI, with the checkpoint written by export.
    proc = run_cli(["audit", "verify", "--state-dir", state_dir, "--expect-head", run_dir / "audit_head.json"],
                   tmp_path)
    assert proc.returncode == 0, describe_proc(proc)
    assert proc.stdout.startswith(f"[PASS] events={events_before + 2} "), describe_proc(proc)


def test_relative_paths_inside_special_directory(tmp_path):
    """The same flow with the special directory as the working directory and relative arguments."""
    root = tmp_path / NAMES["mixed"]
    root.mkdir()
    proc = run_cli(["demo", "--input-dir", "in", "--out-root", "runs", "--state-dir", "state"], root)
    assert proc.returncode == 0, describe_proc(proc)
    con = sqlite3.connect(root / "state" / "recon.db")
    try:
        (run_id,) = con.execute("SELECT run_id FROM runs WHERE status = 'finished'").fetchone()
    finally:
        con.close()
    proc = run_cli(["export", "--run", run_id, "--state-dir", "state"], root)
    assert proc.returncode == 0, describe_proc(proc)
    proc = run_cli(["audit", "verify", "--state-dir", "state"], root)
    assert proc.returncode == 0 and proc.stdout.startswith("[PASS] "), describe_proc(proc)
    events = audit_rows(root / "state")
    assert events and events[-1]["event_type"] == "EXPORT_WRITTEN"
