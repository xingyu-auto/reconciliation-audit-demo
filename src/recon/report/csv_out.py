"""results.csv / exceptions.csv rendering (contract sections 5 and 6) and atomic file writes."""

from __future__ import annotations

import csv
import io
import os
from pathlib import Path

from recon.models import Component, ExceptionRecord
from recon.normalize import canon

RESULTS_COLUMNS = ["component_id", "layer", "source", "kind", "local_date", "amount", "status", "rule",
                   "match_group", "diff", "flags"]
EXCEPTIONS_COLUMNS = ["exception_id", "exception_type", "layer", "rule", "component_ids", "diff", "candidates",
                      "proposed_adjustment", "detail"]


def _render(columns: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows(sorted(rows, key=lambda r: r[0]))
    return buf.getvalue().encode("utf-8")


def render_results(components: list[Component], money) -> bytes:
    rows = []
    for c in components:
        rows.append([
            c.cid,
            c.layer,
            c.source,
            c.kind,
            c.local_date.isoformat() if c.local_date is not None else "",
            money(c.amount) if c.amount is not None else "",
            c.status.value,
            c.rule,
            c.match_group,
            money(c.diff) if c.diff is not None else "",
            ";".join(sorted(c.flags)),
        ])
    return _render(RESULTS_COLUMNS, rows)


def _json_or_empty(value) -> str:
    if value is None or value == {} or value == []:
        return ""
    return canon(value).decode("utf-8")


def render_exceptions(exceptions: list[ExceptionRecord], money) -> bytes:
    rows = []
    for e in exceptions:
        rows.append([
            e.exception_id,
            e.exception_type,
            e.layer,
            e.rule,
            ";".join(e.component_ids),
            money(e.diff) if e.diff is not None else "",
            _json_or_empty(e.candidates),
            _json_or_empty(e.proposed_adjustment),
            _json_or_empty(e.detail),
        ])
    return _render(EXCEPTIONS_COLUMNS, rows)


ADVICE_COLUMNS = ["exception_id", "advisor", "model", "prompt_version", "category", "suggested_action", "confidence",
                  "explanation", "evidence_fields"]
ADJUSTMENTS_COLUMNS = [
    "adjustment_id",
    "exception_id",
    "entry_date",
    "debit_account",
    "credit_account",
    "amount",
    "memo",
    "source_refs",
]
CSV_INJECTION_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: str) -> str:
    """OWASP CSV formula injection guard for text cells."""
    if value and value.startswith(CSV_INJECTION_PREFIXES):
        return "'" + value
    return value


def render_advice(rows: list[dict[str, str]]) -> bytes:
    return _render(ADVICE_COLUMNS, [[row[c] for c in ADVICE_COLUMNS] for row in rows])


def render_adjustments(rows: list[list[str]]) -> bytes:
    return _render(ADJUSTMENTS_COLUMNS, rows)


def atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
