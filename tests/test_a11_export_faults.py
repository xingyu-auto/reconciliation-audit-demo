"""3-R04: export commit boundary under injected faults (contract 15).

Stages: (1) write adjustments.csv, (2) refresh report.xlsx, (3) append EXPORT_WRITTEN, (4) write audit_head.json.
Stages 1-3 must exit 3, leave both products byte-identical to the previous version (adjustments.csv absent
on a first export), append EXPORT_FAILED and keep `audit verify` passing. Stage 4 must exit 3 with the new
products published and EXPORT_WRITTEN on the chain. No stage may end in a traceback.

Faults are injected through `os.replace` (by destination file name, first call only) and through
`recon.audit.append_in_tx` / `recon.audit.append` (only for EXPORT_WRITTEN), so EXPORT_FAILED can still land.
Each test asserts the fault actually fired, so a changed write path shows up as a clear failure.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest

from conftest import describe_proc, needs_recon, run_cli
from recon import audit, store
from recon.export import export_run
from recon.generate import generate, write_outputs
from recon.runner import EXIT_OK, run

pytestmark = needs_recon

EXIT_WRITE = 3


class InjectedError(RuntimeError):
    """Deliberately not an OSError: contract 15 says any Exception is handled."""


@pytest.fixture()
def demo_run(tmp_path: Path) -> dict:
    in_dir = tmp_path / "inputs"
    write_outputs(in_dir, generate(42))
    outcome: dict = {}
    assert run(in_dir / "recon.toml", tmp_path / "runs", tmp_path / "state", outcome=outcome) == EXIT_OK
    return {"run_id": outcome["run_id"], "run_dir": Path(outcome["run_dir"]), "state_dir": tmp_path / "state",
            "tmp": tmp_path}


def adjustable_ids(run_dir: Path) -> list[str]:
    with (run_dir / "exceptions.csv").open(encoding="utf-8", newline="") as fh:
        return sorted(r["exception_id"] for r in csv.DictReader(fh) if r["proposed_adjustment"])


def approve(state_dir: Path, run_id: str, eid: str) -> None:
    conn = store.connect(store.db_path(state_dir))
    try:
        store.record_review(conn, run_id, eid, "APPROVE_ADJUSTMENT", "Alice", "Verified")
    finally:
        conn.close()


def snapshot(run_dir: Path) -> dict[str, bytes | None]:
    return {name: (run_dir / name).read_bytes() if (run_dir / name).is_file() else None
            for name in ("adjustments.csv", "report.xlsx", "audit_head.json")}


def chain(state_dir: Path) -> list[tuple]:
    con = sqlite3.connect(state_dir / "recon.db")
    try:
        return con.execute("SELECT seq, event_type, object_id, payload FROM audit_events ORDER BY seq").fetchall()
    finally:
        con.close()


def do_export(demo: dict) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    rc = export_run(demo["run_id"], demo["state_dir"], stdout=out, stderr=err)  # must not raise
    return rc, out.getvalue(), err.getvalue()


def verify(demo: dict, expect_head: bool) -> None:
    args = ["audit", "verify", "--state-dir", demo["state_dir"]]
    if expect_head:
        args += ["--expect-head", demo["run_dir"] / "audit_head.json"]
    proc = run_cli(args, demo["tmp"])
    assert proc.returncode == 0 and proc.stdout.startswith("[PASS] "), describe_proc(proc)


def inject(monkeypatch, stage: str) -> dict:
    fired = {"count": 0}
    if stage in ("adjustments", "report", "head"):
        target = {"adjustments": "adjustments.csv", "report": "report.xlsx", "head": "audit_head.json"}[stage]
        real_replace = os.replace

        def failing_replace(src, dst, *args, **kwargs):
            if Path(dst).name == target and fired["count"] == 0:
                fired["count"] += 1
                raise InjectedError(f"injected fault replacing {target}")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "replace", failing_replace)
    else:
        def guard(real):
            def wrapper(conn, run_id, events, *args, **kwargs):
                if any(e.event_type == "EXPORT_WRITTEN" for e in events):
                    fired["count"] += 1
                    raise sqlite3.OperationalError("injected fault appending EXPORT_WRITTEN")
                return real(conn, run_id, events, *args, **kwargs)
            return wrapper

        monkeypatch.setattr(audit, "append_in_tx", guard(audit.append_in_tx))
        monkeypatch.setattr(audit, "append", guard(audit.append))
    return fired


def prepare(demo: dict, mode: str) -> None:
    ids = adjustable_ids(demo["run_dir"])
    assert len(ids) >= 2, ids
    approve(demo["state_dir"], demo["run_id"], ids[0])
    if mode == "repeat":
        rc, out, err = do_export(demo)
        assert rc == EXIT_OK, err
        approve(demo["state_dir"], demo["run_id"], ids[1])  # the next export produces a different version


@pytest.mark.parametrize("mode", ["first", "repeat"])
@pytest.mark.parametrize("stage", ["adjustments", "report", "export_written"])
def test_pre_commit_fault_restores_previous_products(demo_run, monkeypatch, stage, mode):
    prepare(demo_run, mode)
    before, events_before = snapshot(demo_run["run_dir"]), chain(demo_run["state_dir"])
    assert (before["adjustments.csv"] is None) == (mode == "first")

    fired = inject(monkeypatch, stage)
    rc, out, err = do_export(demo_run)
    monkeypatch.undo()
    assert fired["count"] == 1, f"fault for stage {stage!r} never fired; the export write path changed"

    assert rc == EXIT_WRITE, err
    assert "Traceback" not in err and "[DONE]" not in out
    assert err.startswith("[ERROR] export failed: "), err
    after = snapshot(demo_run["run_dir"])
    assert after["adjustments.csv"] == before["adjustments.csv"], "adjustments.csv must be the previous version"
    assert after["report.xlsx"] == before["report.xlsx"], "report.xlsx must be the previous version"
    assert after["audit_head.json"] == before["audit_head.json"]

    events = chain(demo_run["state_dir"])
    new = events[len(events_before):]
    assert [e[1] for e in new] == ["EXPORT_FAILED"], new
    assert new[0][2] == demo_run["run_id"]
    payload = json.loads(new[0][3])
    assert set(payload) == {"error_type", "message"}
    expected_type = "OperationalError" if stage == "export_written" else "InjectedError"
    assert payload["error_type"] == expected_type and "injected fault" in payload["message"], payload
    verify(demo_run, expect_head=True)

    # The fault is gone: the next export succeeds and moves the checkpoint.
    rc, out, err = do_export(demo_run)
    assert rc == EXIT_OK, err
    verify(demo_run, expect_head=True)


@pytest.mark.parametrize("mode", ["first", "repeat"])
def test_head_write_fault_keeps_committed_export(demo_run, monkeypatch, mode):
    prepare(demo_run, mode)
    before, events_before = snapshot(demo_run["run_dir"]), chain(demo_run["state_dir"])

    fired = inject(monkeypatch, "head")
    rc, out, err = do_export(demo_run)
    monkeypatch.undo()
    assert fired["count"] == 1, "audit_head.json fault never fired; the export write path changed"

    assert rc == EXIT_WRITE, err
    assert "Traceback" not in err
    assert err.startswith("[ERROR] export committed but audit_head.json not updated: "), err
    events = chain(demo_run["state_dir"])
    new = events[len(events_before):]
    assert [e[1] for e in new] == ["EXPORT_WRITTEN"], new
    payload = json.loads(new[0][3])
    after = snapshot(demo_run["run_dir"])
    assert after["adjustments.csv"] is not None and after["adjustments.csv"] != before["adjustments.csv"]
    assert hashlib.sha256(after["adjustments.csv"]).hexdigest() == payload["adjustments_sha256"]
    assert hashlib.sha256(after["report.xlsx"]).hexdigest() == payload["report_sha256"]
    assert after["report.xlsx"] != before["report.xlsx"]
    assert after["audit_head.json"] == before["audit_head.json"], "the old checkpoint stays in place"
    verify(demo_run, expect_head=False)
    verify(demo_run, expect_head=True)  # the old checkpoint is a prefix of the chain, so it still passes

    # The next successful export rewrites the checkpoint to the chain head.
    rc, out, err = do_export(demo_run)
    assert rc == EXIT_OK, err
    head = json.loads((demo_run["run_dir"] / "audit_head.json").read_text(encoding="utf-8"))
    assert head["seq"] == chain(demo_run["state_dir"])[-1][0]
    verify(demo_run, expect_head=True)
