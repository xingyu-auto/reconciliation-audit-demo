"""Append-only hash-chained audit log and its verification (contract section 10)."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from recon.normalize import canon, sha256_hex

CANON_VERSION = "canon-v1"
KNOWN_CANON_VERSIONS = frozenset({CANON_VERSION})
GENESIS_HASH = "0" * 64

EVENT_COLUMNS = ("seq", "ts_utc", "run_id", "actor", "event_type", "object_id", "payload", "canon_version",
                 "prev_hash", "hash")


def utc_now() -> str:
    """Audit timestamp: YYYY-MM-DDTHH:MM:SS.ffffffZ (recorded only, never used for decisions)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def event_hash(seq: int, ts_utc: str, run_id: str, actor: str, event_type: str, object_id: str, payload: str,
               canon_version: str, prev_hash: str) -> str:
    return sha256_hex(canon({
        "actor": actor, "canon_version": canon_version, "event_type": event_type, "object_id": object_id,
        "payload": payload, "prev_hash": prev_hash, "run_id": run_id, "seq": seq, "ts_utc": ts_utc,
    }))


@dataclass(frozen=True)
class NewEvent:
    actor: str
    event_type: str
    object_id: str
    payload: Any


@dataclass(frozen=True)
class Head:
    seq: int
    hash: str

    def as_json(self) -> bytes:
        return canon({"canon_version": CANON_VERSION, "hash": self.hash, "seq": self.seq}) + b"\n"


def read_head(conn: sqlite3.Connection) -> Head:
    row = conn.execute("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
    return Head(row[0], row[1]) if row else Head(0, GENESIS_HASH)


def append_in_tx(conn: sqlite3.Connection, run_id: str, events: list[NewEvent]) -> tuple[Head, list[tuple[int, str]]]:
    """Append events inside an already-open BEGIN IMMEDIATE transaction.

    Returns (new_head, [(seq, ts_utc), ...]).
    """
    if not events:
        return read_head(conn), []
    head = read_head(conn)
    seq, prev = head.seq, head.hash
    rows = []
    meta: list[tuple[int, str]] = []
    for ev in events:
        seq += 1
        ts = utc_now()
        payload = canon(ev.payload).decode("utf-8")
        digest = event_hash(seq, ts, run_id, ev.actor, ev.event_type, ev.object_id, payload, CANON_VERSION, prev)
        rows.append((seq, ts, run_id, ev.actor, ev.event_type, ev.object_id, payload, CANON_VERSION, prev, digest))
        meta.append((seq, ts))
        prev = digest
    conn.executemany(
        "INSERT INTO audit_events (" + ", ".join(EVENT_COLUMNS) + ") VALUES (" + ", ".join("?" * len(EVENT_COLUMNS)) + ")",
        rows,
    )
    return Head(seq, prev), meta


def append(conn: sqlite3.Connection, run_id: str, events: list[NewEvent]) -> Head:
    """Append events in one BEGIN IMMEDIATE transaction; returns the new chain head."""
    if not events:
        return read_head(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        head, _ = append_in_tx(conn, run_id, events)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return head


def run_events(conn: sqlite3.Connection, run_id: str) -> list[tuple]:
    """seq, ts_utc, actor, event_type, object_id, hash of one run, by seq."""
    return conn.execute("SELECT seq, ts_utc, actor, event_type, object_id, hash FROM audit_events "
                        "WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()


# ---------------------------------------------------------------- verification


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    events: int
    head: Head
    first_bad_seq: int | None = None
    reason: str | None = None


def verify_chain(conn: sqlite3.Connection, expect_head: Head | None = None) -> VerifyResult:
    expected_seq = 1
    prev_hash = GENESIS_HASH
    count = 0
    head = Head(0, GENESIS_HASH)
    hashes: dict[int, str] = {}
    cursor = conn.execute("SELECT " + ", ".join(EVENT_COLUMNS) + " FROM audit_events ORDER BY seq")
    for row in cursor:
        seq, ts, run_id, actor, event_type, object_id, payload, canon_version, stored_prev, stored_hash = row
        if seq != expected_seq:
            return VerifyResult(False, count, head, expected_seq, "seq_gap")
        if canon_version not in KNOWN_CANON_VERSIONS:
            return VerifyResult(False, count, head, seq, "canon_version")
        try:
            recomputed = event_hash(seq, ts, run_id, actor, event_type, object_id, payload, canon_version,
                                    stored_prev)
        except TypeError:
            return VerifyResult(False, count, head, seq, "hash")
        if recomputed != stored_hash:
            return VerifyResult(False, count, head, seq, "hash")
        if stored_prev != prev_hash:
            return VerifyResult(False, count, head, seq, "prev_hash")
        prev_hash = stored_hash
        head = Head(seq, stored_hash)
        if expect_head is not None and seq == expect_head.seq:
            hashes[seq] = stored_hash
        count += 1
        expected_seq += 1
    if expect_head is not None:
        if count == 0 or expect_head.seq > head.seq:
            return VerifyResult(False, count, head, expect_head.seq, "truncated")
        if expect_head.seq > 0 and hashes.get(expect_head.seq) != expect_head.hash:
            return VerifyResult(False, count, head, expect_head.seq, "head_mismatch")
    return VerifyResult(True, count, head)


def load_head_file(path: Path) -> Head:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("seq"), int) or not isinstance(data.get("hash"), str):
        raise ValueError("expected an object with integer 'seq' and string 'hash'")
    return Head(data["seq"], data["hash"])
