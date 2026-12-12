"""`recon export`: export approved adjustments and refresh report.xlsx (contract section 7.2)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from filelock import FileLock, Timeout

from recon import audit, store
from recon.evidence import EvidenceError, adjustment_digest, proposed_adjustments, read_verified
from recon.normalize import canon, sha256_hex
from recon.report.csv_out import atomic_write, csv_safe, render_adjustments
from recon.report.xlsx import refresh_review_and_audit
from recon.runner import ENGINE, EXIT_FATAL, EXIT_INPUT, EXIT_LOCKED, EXIT_OK, LOCK_NAME


def _adjustment_id(exception_id: str) -> str:
    suffix = exception_id[3:] if exception_id.startswith("EX-") else exception_id
    return f"ADJ-{suffix}"


def _restore(path: Path, previous: bytes | None, stderr: TextIO) -> None:
    """Put an artifact back to its pre-export bytes; delete it if it did not exist."""
    try:
        if previous is None:
            if path.exists():
                path.unlink()
        else:
            atomic_write(path, previous)
    except Exception as exc:
        print(f"[ERROR] {path}: cannot restore previous version: {type(exc).__name__}: {exc}",
              file=stderr, flush=True)


def _record_failure(
    conn: Any,
    run_id: str,
    exc: Exception,
    stderr: TextIO,
) -> None:
    """Best-effort EXPORT_FAILED event, then the contract error line."""
    try:
        audit.append(
            conn,
            run_id,
            [audit.NewEvent(ENGINE, "EXPORT_FAILED", run_id,
                            {"error_type": type(exc).__name__, "message": str(exc)})],
        )
    except Exception as audit_exc:
        print(f"[WARN] cannot record EXPORT_FAILED: {type(audit_exc).__name__}: {audit_exc}",
              file=stderr, flush=True)
    print(f"[ERROR] export failed: {type(exc).__name__}: {exc}", file=stderr, flush=True)


def export_run(
    run_id: str,
    state_dir: str | Path,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr

    state = Path(state_dir)
    db_file = store.db_path(state)
    if not db_file.is_file():
        print(f"[ERROR] {db_file}: audit database not found", file=stderr, flush=True)
        return EXIT_INPUT

    try:
        state.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(state / LOCK_NAME), timeout=0)
        lock.acquire()
    except Timeout:
        print(f"[ERROR] {state / LOCK_NAME}: another recon run holds the lock", file=stderr, flush=True)
        return EXIT_LOCKED
    except OSError as exc:
        print(f"[ERROR] {state}: cannot acquire lock: {exc}", file=stderr, flush=True)
        return EXIT_FATAL

    conn = None
    resolved_run_id: str | None = None
    try:
        conn = store.connect(db_file)
        try:
            run_row = store.get_run(conn, run_id)
        except store.AmbiguousRunError as exc:
            print(f"[ERROR] {exc}", file=stderr, flush=True)
            return EXIT_INPUT
        if run_row is None:
            print(f"[ERROR] run {run_id!r} not found in {db_file}", file=stderr, flush=True)
            return EXIT_INPUT
        if run_row["status"] != "finished":
            print(
                f"[ERROR] run {run_row['run_id']} status={run_row['status']}: only finished runs can be reviewed/exported",
                file=stderr,
                flush=True,
            )
            return EXIT_INPUT

        resolved_run_id = run_row["run_id"]
        run_dir = Path(run_row["run_dir"])
        exceptions_path = run_dir / "exceptions.csv"
        report_path = run_dir / "report.xlsx"
        if not exceptions_path.is_file() or not report_path.is_file():
            print(f"[ERROR] {run_dir}: missing exceptions.csv or report.xlsx", file=stderr, flush=True)
            return EXIT_INPUT

        latest = store.latest_reviews(conn, resolved_run_id)
        try:
            _, exception_rows = read_verified(run_row)
            proposed_map = proposed_adjustments(exception_rows)
            for rev in latest:
                if rev["decision"] != "APPROVE_ADJUSTMENT":
                    continue
                adj = proposed_map.get(rev["exception_id"])
                if not adj:
                    raise EvidenceError(f"Approved exception {rev['exception_id']} has no proposed adjustment")
                event = conn.execute(
                    "SELECT payload FROM audit_events WHERE seq = ? AND run_id = ? AND event_type = 'REVIEW_DECIDED'",
                    (rev["seq"], resolved_run_id),
                ).fetchone()
                binding = json.loads(event[0]) if event else {}
                if (binding.get("adjustment_digest") != adjustment_digest(adj)
                        or binding.get("results_digest") != run_row["results_digest"]):
                    raise EvidenceError(f"Approval {rev['seq']} has missing or mismatched evidence binding; review again")
        except EvidenceError as exc:
            print(f"[ERROR] {exc}", file=stderr, flush=True)
            return EXIT_INPUT

        adj_rows: list[list[str]] = []
        for rev in latest:
            if rev["decision"] != "APPROVE_ADJUSTMENT":
                continue
            eid = rev["exception_id"]
            adj = proposed_map.get(eid)
            adj_rows.append([
                _adjustment_id(eid),
                eid,
                csv_safe(str(adj["entry_date"])),
                csv_safe(str(adj["debit_account"])),
                csv_safe(str(adj["credit_account"])),
                str(adj["amount"]),
                csv_safe(str(adj["memo"])),
                canon(adj["source_refs"]).decode("utf-8"),
            ])

        adj_bytes = render_adjustments(adj_rows)
        adj_path = run_dir / "adjustments.csv"
        head_path = run_dir / "audit_head.json"

        # Commit boundary (contract section 15, 3-R04).
        # Step 1: keep the previous bytes of both artifacts (adjustments.csv may not exist).
        try:
            prev_adj: bytes | None = adj_path.read_bytes() if adj_path.is_file() else None
            prev_report: bytes | None = report_path.read_bytes()
        except Exception as exc:
            _record_failure(conn, resolved_run_id, exc, stderr)
            return EXIT_FATAL

        # Steps 2-3: write artifacts, then append EXPORT_WRITTEN in one transaction.
        try:
            atomic_write(adj_path, adj_bytes)
            audit_rows = audit.run_events(conn, resolved_run_id)
            refresh_review_and_audit(report_path, latest, audit_rows)
            adj_sha = sha256_hex(adj_bytes)
            rep_sha = sha256_hex(report_path.read_bytes())
            head = audit.append(
                conn,
                resolved_run_id,
                [
                    audit.NewEvent(
                        ENGINE,
                        "EXPORT_WRITTEN",
                        resolved_run_id,
                        {
                            "adjustments_count": len(adj_rows),
                            "adjustments_sha256": adj_sha,
                            "decision_seqs": [r["seq"] for r in latest],
                            "reviewers": sorted({r["reviewer"] for r in latest}),
                            "report_sha256": rep_sha,
                        },
                    )
                ],
            )
        except Exception as exc:
            _restore(adj_path, prev_adj, stderr)
            _restore(report_path, prev_report, stderr)
            _record_failure(conn, resolved_run_id, exc, stderr)
            return EXIT_FATAL

        # Step 4: the export is committed; a head file failure does not roll artifacts back.
        try:
            atomic_write(head_path, head.as_json())
        except Exception as exc:
            print(
                f"[ERROR] export committed but audit_head.json not updated: {type(exc).__name__}: {exc}",
                file=stderr,
                flush=True,
            )
            return EXIT_FATAL

        print(
            f"[DONE] run_id={resolved_run_id} adjustments={len(adj_rows)} "
            f"adjustments_sha256={adj_sha} audit_head_seq={head.seq}",
            file=stdout,
            flush=True,
        )
        return EXIT_OK
    except Exception as exc:
        # Unexpected failure before the commit boundary: no artifact has been touched yet.
        if conn is not None and resolved_run_id is not None:
            _record_failure(conn, resolved_run_id, exc, stderr)
        else:
            print(f"[ERROR] export failed: {type(exc).__name__}: {exc}", file=stderr, flush=True)
        return EXIT_FATAL
    finally:
        if conn is not None:
            conn.close()
        lock.release()
