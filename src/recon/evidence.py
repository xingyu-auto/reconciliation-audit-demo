"""Read and parse one verified snapshot of reconciliation evidence."""

import csv
import io
import json
from pathlib import Path

from recon.normalize import canon, sha256_hex


class EvidenceError(ValueError):
    """Run evidence is missing, changed or invalid."""


def read_verified(run_row):
    run_dir = Path(run_row["run_dir"])
    try:
        results = (run_dir / "results.csv").read_bytes()
        exceptions = (run_dir / "exceptions.csv").read_bytes()
        if not run_row.get("results_digest") or sha256_hex(results + exceptions) != run_row["results_digest"]:
            raise EvidenceError("Reconciliation evidence results_digest missing or mismatch")
        return tuple(list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline="")))
                     for data in (results, exceptions))
    except (OSError, UnicodeError, csv.Error) as exc:
        raise EvidenceError(f"Cannot read reconciliation evidence: {exc}") from exc


def adjustment_digest(adjustment):
    return sha256_hex(canon(adjustment))


def proposed_adjustments(rows):
    try:
        return {row["exception_id"]: json.loads(row["proposed_adjustment"])
                for row in rows if row.get("proposed_adjustment", "").strip()}
    except (ValueError, KeyError) as exc:
        raise EvidenceError(f"Invalid proposed adjustment: {exc}") from exc
