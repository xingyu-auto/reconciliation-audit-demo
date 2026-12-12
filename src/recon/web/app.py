"""Local FastAPI review application for exception triage and human sign-off."""

from __future__ import annotations

import csv
import json
import secrets
import socket
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from recon.evidence import EvidenceError, read_verified, adjustment_digest
from recon import store
from recon.components import row_hash8
from recon.loaders import parse_input_bytes
from recon.models import SOURCES
from recon.normalize import sha256_hex
from recon.report.xlsx import PRIORITY_OF, PRIORITY_RANK

_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
_LOCAL_ORIGIN_HOSTS = frozenset({"127.0.0.1", "localhost"})


class ReviewLookupError(Exception):
    """Raised when the state database or target run cannot be opened for review."""


def _read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _safe_json_loads(raw: str) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _abs_diff_key(diff_str: str) -> Decimal:
    if not diff_str:
        return Decimal(0)
    try:
        return abs(Decimal(diff_str))
    except InvalidOperation:
        return Decimal(0)


def _load_raw_records(summary: dict[str, Any]) -> tuple[dict[str, dict[str, str]], list[str], set[str]]:
    """Load raw input rows after verifying file SHA-256 against summary.json."""
    raw_by_key: dict[str, dict[str, str]] = {}
    warnings: list[str] = []
    unavailable: set[str] = set()
    inputs = summary.get("inputs") or {}
    for source, info in inputs.items():
        if source not in SOURCES:
            continue
        raw_path = Path(info.get("path", ""))
        expected_sha = info.get("sha256", "")
        if not raw_path.is_file():
            unavailable.add(source)
            warnings.append(f"Source evidence for {source} unavailable: file missing ({raw_path})")
            continue
        try:
            raw_bytes = raw_path.read_bytes()
        except OSError:
            unavailable.add(source)
            warnings.append(f"Source evidence for {source} unavailable: file unreadable ({raw_path})")
            continue
        if expected_sha and sha256_hex(raw_bytes) != expected_sha:
            unavailable.add(source)
            warnings.append(f"Source evidence for {source} unavailable: file changed since run (sha256 mismatch)")
            continue
        errors: list[tuple[str, int | None, str]] = []
        # Parse the exact bytes whose hash was verified above (3-R02); never re-read by path.
        loaded = parse_input_bytes(source, raw_path, raw_bytes, errors)
        for row in loaded.rows:
            rid = row.raw_id
            h8 = row_hash8(row)
            raw_by_key[f"{source}:{rid}~{h8}"] = row.raw
            if rid:
                raw_by_key.setdefault(f"{source}:{rid}", row.raw)
    return raw_by_key, warnings, unavailable


def _raw_summary_for_component(
    comp_id: str,
    raw_by_key: dict[str, dict[str, str]],
    unavailable_sources: set[str],
) -> str:
    source = comp_id.split(":", 1)[0]
    if source in unavailable_sources:
        return "unavailable"
    head = comp_id.split("#", 1)[0]
    row = raw_by_key.get(head) or raw_by_key.get(head.split("~", 1)[0])
    if not row:
        return "-"
    fields = []
    for k in ("type", "reporting_category", "customer_name", "customer", "description", "memo", "account", "ref_no"):
        v = (row.get(k) or "").strip()
        if v:
            fields.append(f"{k}={v}")
    return " | ".join(fields) or "-"


def _load_run_bundle(run_dir: Path, run_row: dict) -> dict[str, Any]:
    results_rows, exception_rows = read_verified(run_row)
    summary_path = run_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    raw_by_key, source_warnings, unavailable_sources = _load_raw_records(summary)

    results_by_cid = {r["component_id"]: r for r in results_rows}
    advice_by_eid: dict[str, dict[str, str]] = {}
    for row in _read_csv_rows(run_dir / "advice.csv"):
        provider = row.get("advisor", "")
        model = row.get("model", "")
        row["source_label"] = "mock" if provider == "mock" else f"{provider}:{model}"
        advice_by_eid[row["exception_id"]] = row

    exceptions: list[dict[str, Any]] = []
    for row in exception_rows:
        exc_type = row["exception_type"]
        priority = PRIORITY_OF.get(exc_type, "Low")
        comp_ids = [c for c in row.get("component_ids", "").split(";") if c]
        exceptions.append({
            "exception_id": row["exception_id"],
            "exception_type": exc_type,
            "priority": priority,
            "layer": row["layer"],
            "rule": row["rule"],
            "component_ids": comp_ids,
            "diff": row.get("diff", ""),
            "candidates": _safe_json_loads(row.get("candidates", "")) or [],
            "proposed_adjustment": _safe_json_loads(row.get("proposed_adjustment", "")),
            "detail": row.get("detail", ""),
        })

    exceptions.sort(
        key=lambda e: (PRIORITY_RANK[e["priority"]], -_abs_diff_key(e["diff"]), e["exception_id"])
    )
    exc_by_id = {e["exception_id"]: e for e in exceptions}
    return {
        "summary": summary,
        "period": summary.get("period", {"start": "", "end": "", "timezone": ""}),
        "exceptions": exceptions,
        "exc_by_id": exc_by_id,
        "results_by_cid": results_by_cid,
        "advice_by_eid": advice_by_eid,
        "raw_by_key": raw_by_key,
        "source_warnings": source_warnings,
        "unavailable_sources": unavailable_sources,
    }


def _resolve_run(state_dir: Path, run_id: str | None) -> dict[str, Any]:
    db_file = store.db_path(state_dir)
    if not db_file.is_file():
        raise ReviewLookupError(f"{db_file}: audit database not found")
    conn = store.connect(db_file)
    try:
        try:
            run_row = store.get_run(conn, run_id) if run_id else store.latest_finished_run(conn)
        except store.AmbiguousRunError as exc:
            raise ReviewLookupError(str(exc)) from exc
    finally:
        conn.close()
    if run_row is None:
        target = run_id or "<latest>"
        raise ReviewLookupError(f"run {target} not found in {db_file}")
    if run_id is not None and run_row["status"] != "finished":
        raise ReviewLookupError(
            f"run {run_row['run_id']} status={run_row['status']}: only finished runs can be reviewed/exported"
        )
    run_dir = Path(run_row["run_dir"])
    if not run_dir.is_dir():
        raise ReviewLookupError(f"run directory not found: {run_dir}. For legacy relative paths, restore the original working directory and migrate runs.run_dir to an absolute path.")
    return run_row


def _validate_local_post(
    request: Request,
    csrf_token: str,
    expected_token: str,
    allowed_hosts: frozenset[str],
) -> None:
    host_header = request.headers.get("host", "")
    hostname = host_header.split(":", 1)[0].strip().lower()
    if hostname not in allowed_hosts:
        raise HTTPException(status_code=403, detail="Forbidden host")
    origin = request.headers.get("origin")
    if origin is not None:
        parsed = urlparse(origin)
        origin_host = (parsed.hostname or "").lower()
        if origin_host not in _LOCAL_ORIGIN_HOSTS:
            raise HTTPException(status_code=403, detail="Forbidden origin")
    if not csrf_token or not secrets.compare_digest(csrf_token, expected_token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def create_app(
    state_dir: str | Path,
    run_id: str | None = None,
    *,
    allowed_hosts: frozenset[str] | None = None,
) -> FastAPI:
    state_path = Path(state_dir)
    run_row = _resolve_run(state_path, run_id)
    resolved_run_id = run_row["run_id"]
    try:
        bundle = _load_run_bundle(Path(run_row["run_dir"]), run_row)
    except EvidenceError as exc:
        raise ReviewLookupError(str(exc)) from exc
    effective_hosts = allowed_hosts if allowed_hosts is not None else _LOCAL_HOSTS

    app = FastAPI(title="Reconciliation Exception Review")
    app.state.csrf_token = secrets.token_urlsafe(32)
    app.state.state_dir = state_path
    app.state.run_id = resolved_run_id
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    templates.env.autoescape = True

    @app.get("/", response_class=HTMLResponse)
    def list_exceptions(request: Request, status: str = "", exception_type: str = "") -> HTMLResponse:
        selected = (exception_type or status).strip()
        conn = store.connect(store.db_path(state_path))
        try:
            latest = {r["exception_id"]: r for r in store.latest_reviews(conn, resolved_run_id)}
        finally:
            conn.close()

        items = []
        for exc in bundle["exceptions"]:
            if selected and exc["exception_type"] != selected:
                continue
            items.append({**exc, "latest_review": latest.get(exc["exception_id"])})

        all_types = sorted({e["exception_type"] for e in bundle["exceptions"]})
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "run": run_row,
                "period": bundle["period"],
                "total_exceptions": len(bundle["exceptions"]),
                "reviewed_count": len(latest),
                "exceptions": items,
                "exception_types": all_types,
                "selected_type": selected,
                "source_warnings": bundle["source_warnings"],
            },
        )

    @app.get("/exceptions/{exception_id}", response_class=HTMLResponse)
    def exception_detail(request: Request, exception_id: str, saved: int = 0, error: str = "") -> HTMLResponse:
        exc = bundle["exc_by_id"].get(exception_id)
        if exc is None:
            raise HTTPException(status_code=404, detail="Exception not found")

        conn = store.connect(store.db_path(state_path))
        try:
            history = store.review_history(conn, resolved_run_id, exception_id)
            latest_count = len(store.latest_reviews(conn, resolved_run_id))
        finally:
            conn.close()

        comps = []
        for cid in exc["component_ids"]:
            row = dict(bundle["results_by_cid"].get(cid, {"component_id": cid, "source": "", "kind": "", "local_date": "", "amount": "", "status": "", "rule": ""}))
            row["raw_summary"] = _raw_summary_for_component(cid, bundle["raw_by_key"], bundle["unavailable_sources"])
            comps.append(row)

        return templates.TemplateResponse(
            request=request,
            name="detail.html",
            context={
                "run": run_row,
                "period": bundle["period"],
                "total_exceptions": len(bundle["exceptions"]),
                "reviewed_count": latest_count,
                "exc": exc,
                "components": comps,
                "advice": bundle["advice_by_eid"].get(exception_id),
                "history": history,
                "csrf_token": app.state.csrf_token,
                "saved": bool(saved),
                "error": error,
                "source_warnings": bundle["source_warnings"],
            },
        )

    @app.post("/exceptions/{exception_id}/decide")
    def submit_decision(
        request: Request,
        exception_id: str,
        csrf_token: str = Form(""),
        reviewer: str = Form(""),
        decision: str = Form(""),
        reason: str = Form(""),
    ) -> RedirectResponse:
        _validate_local_post(request, csrf_token, app.state.csrf_token, effective_hosts)

        exc = bundle["exc_by_id"].get(exception_id)
        if exc is None:
            raise HTTPException(status_code=404, detail="Exception not found")

        reviewer_clean = reviewer.strip()
        reason_clean = reason.strip()
        decision_clean = decision.strip()
        if not reviewer_clean or not reason_clean:
            raise HTTPException(status_code=400, detail="Reviewer and reason are required")
        if decision_clean not in store.REVIEW_DECISIONS:
            raise HTTPException(status_code=400, detail="Invalid decision")
        if decision_clean == "APPROVE_ADJUSTMENT" and not exc["proposed_adjustment"]:
            raise HTTPException(status_code=400, detail="APPROVE_ADJUSTMENT is not available without a proposed adjustment")

        conn = store.connect(store.db_path(state_path))
        try:
            store.record_review(
                conn, resolved_run_id, exception_id, decision_clean, reviewer_clean, reason_clean,
                expected_adjustment_digest=adjustment_digest(exc["proposed_adjustment"]),
            )
        except EvidenceError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        finally:
            conn.close()

        return RedirectResponse(url=f"/exceptions/{exception_id}?saved=1", status_code=303)

    return app


def _bind_local_socket(port: int) -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        sock.bind(("127.0.0.1", 0))
    actual_port = sock.getsockname()[1]
    sock.listen(128)
    return sock, actual_port


def serve_review(run_id: str | None, state_dir: str | Path, port: int = 8780) -> int:
    try:
        app = create_app(state_dir, run_id)
    except ReviewLookupError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr, flush=True)
        return 1

    sock, actual_port = _bind_local_socket(port)
    print(
        f"[REVIEW] listening on http://127.0.0.1:{actual_port} run_id={app.state.run_id}",
        flush=True,
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=actual_port, log_level="warning")
    server = uvicorn.Server(config)
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()
    return 0
