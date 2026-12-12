"""SQLite state store: schema, connection settings, runs and advice tables (contract section 10)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterable

DB_NAME = "recon.db"
USER_VERSION = 1
BUSY_TIMEOUT_MS = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY,
    ts_utc TEXT NOT NULL,
    run_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    canon_version TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    run_dir TEXT NOT NULL,
    started_utc TEXT NOT NULL,
    finished_utc TEXT,
    status TEXT NOT NULL,
    results_digest TEXT
);
CREATE TABLE IF NOT EXISTS advice (
    run_id TEXT NOT NULL,
    exception_id TEXT NOT NULL,
    advisor TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    category TEXT NOT NULL,
    suggested_action TEXT NOT NULL,
    confidence TEXT NOT NULL,
    explanation TEXT NOT NULL,
    evidence_fields TEXT NOT NULL,
    PRIMARY KEY (run_id, exception_id)
);
CREATE TABLE IF NOT EXISTS reviews (
    seq INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL,
    exception_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT NOT NULL,
    ts_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reviews_run_exc ON reviews (run_id, exception_id, seq);
"""

ADVICE_COLUMNS = ("exception_id", "advisor", "model", "prompt_version", "category", "suggested_action",
                  "confidence", "explanation", "evidence_fields")
REVIEW_DECISIONS = frozenset({"APPROVE_ADJUSTMENT", "ACCEPT_AS_IS", "ESCALATE"})


class StoreError(Exception):
    """The state database has an unexpected layout."""


class AmbiguousRunError(Exception):
    """Raised when a run ID prefix matches multiple runs."""


def db_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / DB_NAME


def connect(path: Path) -> sqlite3.Connection:
    """Open (creating if needed) the state database with WAL and the schema in place."""
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA journal_mode = WAL")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, USER_VERSION):
        conn.close()
        raise StoreError(f"{path}: unsupported state database version {version}")
    if version == 0:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Statements one by one: executescript() would commit outside our transaction.
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {USER_VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    else:
        has_reviews = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reviews'"
        ).fetchone()
        if not has_reviews:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS reviews ("
                    "seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, exception_id TEXT NOT NULL, "
                    "decision TEXT NOT NULL, reviewer TEXT NOT NULL, reason TEXT NOT NULL, ts_utc TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_reviews_run_exc ON reviews (run_id, exception_id, seq)"
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
    return conn


def connect_readonly(path: Path) -> sqlite3.Connection:
    # as_uri() percent-encodes spaces, "#", "%" and non-ASCII characters (contract section 10, 3-R07).
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


def _write(conn: sqlite3.Connection, sql: str, params: Iterable[Any]) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(sql, tuple(params))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def insert_run(conn: sqlite3.Connection, run_id: str, run_dir: str, started_utc: str) -> None:
    _write(conn, "INSERT INTO runs (run_id, run_dir, started_utc, finished_utc, status, results_digest) "
                 "VALUES (?, ?, ?, NULL, 'running', NULL)", (run_id, str(Path(run_dir).resolve()), started_utc))


def finish_run(conn: sqlite3.Connection, run_id: str, finished_utc: str, status: str,
               results_digest: str | None) -> None:
    _write(conn, "UPDATE runs SET finished_utc = ?, status = ?, results_digest = ? WHERE run_id = ?",
           (finished_utc, status, results_digest, run_id))


def insert_advice(conn: sqlite3.Connection, run_id: str, rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "INSERT INTO advice (run_id, " + ", ".join(ADVICE_COLUMNS) + ") VALUES (?" + ", ?" * len(ADVICE_COLUMNS)
            + ")",
            [(run_id, *(row[c] for c in ADVICE_COLUMNS)) for row in rows])
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _row_to_run(row: tuple | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "run_id": row[0],
        "run_dir": row[1],
        "started_utc": row[2],
        "finished_utc": row[3],
        "status": row[4],
        "results_digest": row[5],
    }


def get_run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT run_id, run_dir, started_utc, finished_utc, status, results_digest FROM runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is not None:
        return _row_to_run(row)
    if len(run_id) >= 4:
        matches = conn.execute(
            "SELECT run_id, run_dir, started_utc, finished_utc, status, results_digest FROM runs "
            "WHERE run_id LIKE ? ORDER BY started_utc DESC",
            (run_id + "%",),
        ).fetchall()
        if len(matches) == 1:
            return _row_to_run(matches[0])
        if len(matches) > 1:
            raise AmbiguousRunError(f"ambiguous run id prefix {run_id!r} ({len(matches)} matches)")
    return None


def latest_finished_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT run_id, run_dir, started_utc, finished_utc, status, results_digest FROM runs "
        "WHERE status = 'finished' ORDER BY started_utc DESC, rowid DESC LIMIT 1"
    ).fetchone()
    return _row_to_run(row)


def latest_reviews(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT r.exception_id, r.decision, r.reviewer, r.reason, r.seq, r.ts_utc "
        "FROM reviews r "
        "INNER JOIN (SELECT exception_id, MAX(seq) AS max_seq FROM reviews WHERE run_id = ? GROUP BY exception_id) m "
        "ON r.exception_id = m.exception_id AND r.seq = m.max_seq "
        "WHERE r.run_id = ? ORDER BY r.exception_id",
        (run_id, run_id),
    ).fetchall()
    return [
        {
            "exception_id": r[0],
            "decision": r[1],
            "reviewer": r[2],
            "reason": r[3],
            "seq": r[4],
            "ts_utc": r[5],
        }
        for r in rows
    ]


def review_history(conn: sqlite3.Connection, run_id: str, exception_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, decision, reviewer, reason, ts_utc FROM reviews "
        "WHERE run_id = ? AND exception_id = ? ORDER BY seq DESC",
        (run_id, exception_id),
    ).fetchall()
    return [
        {"seq": r[0], "decision": r[1], "reviewer": r[2], "reason": r[3], "ts_utc": r[4]}
        for r in rows
    ]


def record_review(
    conn: sqlite3.Connection,
    run_id: str,
    exception_id: str,
    decision: str,
    reviewer: str,
    reason: str,
    expected_adjustment_digest: str | None = None,
) -> tuple[int, str]:
    """Append REVIEW_DECIDED audit event and reviews row in one BEGIN IMMEDIATE transaction."""
    from recon import audit

    if decision not in REVIEW_DECISIONS:
        raise ValueError(f"unsupported decision: {decision}")
    from recon.evidence import EvidenceError, read_verified, proposed_adjustments, adjustment_digest

    run_row = get_run(conn, run_id)
    if run_row is None or run_row["status"] != "finished":
        raise EvidenceError("Review requires a finished run")
    _, exceptions = read_verified(run_row)
    if exception_id not in {row["exception_id"] for row in exceptions}:
        raise EvidenceError("Exception missing from verified evidence")
    binding = {}
    if decision == "APPROVE_ADJUSTMENT":
        adj = proposed_adjustments(exceptions).get(exception_id)
        if not adj:
            raise EvidenceError("Approved exception has no proposed adjustment")
        digest = adjustment_digest(adj)
        if expected_adjustment_digest is not None and digest != expected_adjustment_digest:
            raise EvidenceError("Proposed adjustment changed since review was loaded")
        binding = {"adjustment_digest": digest, "results_digest": run_row["results_digest"]}
    ev = audit.NewEvent(
        actor=f"user:{reviewer}",
        event_type="REVIEW_DECIDED",
        object_id=exception_id,
        payload={
            "exception_id": exception_id,
            "decision": decision,
            "reviewer": reviewer,
            "reason": reason,
            **binding,
        },
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        _, meta = audit.append_in_tx(conn, run_id, [ev])
        seq, ts_utc = meta[0]
        conn.execute(
            "INSERT INTO reviews (seq, run_id, exception_id, decision, reviewer, reason, ts_utc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (seq, run_id, exception_id, decision, reviewer, reason, ts_utc),
        )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return seq, ts_utc
