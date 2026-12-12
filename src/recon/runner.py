"""`recon run`: validate, lock, reconcile, advise, report and audit (contract section 9)."""

from __future__ import annotations

import json
import os
import sys
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from filelock import FileLock, Timeout

from recon import CONTRACT_VERSION, __version__
from recon import audit, store
from recon.advisor import anthropic as anthropic_advisor
from recon.advisor import gemini as gemini_advisor
from recon.advisor import mock
from recon.advisor import openai_compat as openai_compat_advisor
from recon.advisor.base import AdvisorSettings, Transport, advise
from recon.config import ConfigError, load_config
from recon.engine import reconcile
from recon.loaders import InputError, load_inputs
from recon.report.csv_out import atomic_write, render_advice, render_exceptions, render_results
from recon.report.summary import build_summary, composition_items
from recon.report.xlsx import ReportData, write_report
from recon.runlog import RunLog

EXIT_OK = 0
EXIT_INPUT = 1
EXIT_LOCKED = 2
EXIT_FATAL = 3

LOCK_NAME = "run.lock"
TRUTH_FILE = "truth.json"
ENGINE = "engine"
INJECTED = "injected"


def _structural(errors: list[tuple[str, int | None, str]], stderr: TextIO) -> int:
    for path, line, msg in errors:
        where = f"{path}:{line}" if line is not None else path
        print(f"[ERROR] {where}: {msg}", file=stderr, flush=True)
    return EXIT_INPUT


def _generator_info(processor_path: Path, log: RunLog) -> dict[str, Any] | None:
    truth = processor_path.parent / TRUTH_FILE
    if not truth.is_file():
        return None
    try:
        data = json.loads(truth.read_text(encoding="utf-8"))
        return {"generator_version": data["generator_version"], "seed": data["seed"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warn(f"{truth}: cannot read generator version and seed ({type(exc).__name__}); recorded as null")
        return None


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def run(config_path: str | Path, out_root: str | Path, state_dir: str | Path,
        stdout: TextIO | None = None, stderr: TextIO | None = None,
        advisor_transport: Transport | None = None, outcome: dict[str, Any] | None = None) -> int:
    """Run once and return the exit code. `outcome`, when given, receives run_id and run_dir."""
    stdout = stdout if stdout is not None else sys.stdout
    stderr = stderr if stderr is not None else sys.stderr

    # Step 1: structural validation, before any directory or audit record is created.
    try:
        loaded_cfg = load_config(config_path)
    except ConfigError as exc:
        return _structural([(f, None, m) for f, m in exc.errors], stderr)
    cfg = loaded_cfg.config
    paths = {name: loaded_cfg.input_path(name) for name in ("processor", "bank", "ledger")}
    try:
        inputs = load_inputs(paths, cfg.period.tz, cfg.settlement_currency)
    except InputError as exc:
        return _structural(exc.errors, stderr)

    env_provider = os.environ.get("RECON_ADVISOR", "").strip().lower()
    if env_provider and env_provider not in ("mock", "gemini", "anthropic", "openai_compat"):
        return _structural([(str(loaded_cfg.path), None, f"advisor.provider: unsupported RECON_ADVISOR={env_provider!r}")], stderr)
    effective_provider = env_provider or cfg.advisor.provider
    resolved_transport: Transport | None = advisor_transport
    resolved_settings: AdvisorSettings | None = None
    if advisor_transport is None:
        if effective_provider == gemini_advisor.PROVIDER:
            try:
                chosen_model, resolved_transport = gemini_advisor.make_transport(
                    cfg.advisor.model, cfg.advisor.timeout_seconds
                )
            except gemini_advisor.GeminiConfigError as exc:
                return _structural([(str(loaded_cfg.path), None, str(exc))], stderr)
            resolved_settings = AdvisorSettings(gemini_advisor.PROVIDER, chosen_model, cfg.advisor.include_text)
        elif effective_provider == anthropic_advisor.PROVIDER:
            try:
                chosen_model, resolved_transport = anthropic_advisor.make_transport(
                    cfg.advisor.model, cfg.advisor.timeout_seconds
                )
            except anthropic_advisor.AnthropicConfigError as exc:
                return _structural([(str(loaded_cfg.path), None, str(exc))], stderr)
            resolved_settings = AdvisorSettings(anthropic_advisor.PROVIDER, chosen_model, cfg.advisor.include_text)
        elif effective_provider == openai_compat_advisor.PROVIDER:
            try:
                chosen_model, resolved_transport = openai_compat_advisor.make_transport(
                    cfg.advisor.model,
                    cfg.advisor.timeout_seconds,
                    base_url=cfg.advisor.base_url,
                    profile=cfg.advisor.compat_profile,
                )
            except openai_compat_advisor.OpenAICompatConfigError as exc:
                return _structural([(str(loaded_cfg.path), None, str(exc))], stderr)
            resolved_settings = AdvisorSettings(openai_compat_advisor.PROVIDER, chosen_model, cfg.advisor.include_text)
        else:
            resolved_transport = mock.mock_transport
            resolved_settings = AdvisorSettings(mock.PROVIDER, mock.MODEL, cfg.advisor.include_text)
    else:
        resolved_settings = AdvisorSettings(INJECTED, INJECTED, cfg.advisor.include_text)

    # Step 2: run lock.
    state = Path(state_dir)
    try:
        state.mkdir(parents=True, exist_ok=True)
        lock = FileLock(str(state / LOCK_NAME), timeout=0)
        lock.acquire()
    except Timeout:
        print(f"[ERROR] {state / LOCK_NAME}: another recon run holds the lock", file=stderr, flush=True)
        return EXIT_LOCKED
    except OSError as exc:
        print(f"[ERROR] {state}: cannot create state directory or lock: {exc}", file=stderr, flush=True)
        return EXIT_FATAL

    log: RunLog | None = None
    conn = None
    run_id = uuid.uuid4().hex
    step = "start"
    started = False
    try:
        # Step 3: run directory, runs row, RUN_STARTED.
        run_dir = Path(out_root) / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{run_id[:6]}"
        run_dir.mkdir(parents=True, exist_ok=False)
        if outcome is not None:
            outcome.update(run_id=run_id, run_dir=run_dir)
        log = RunLog(run_dir / "run.log", stderr=stderr)
        log.step(f"run {run_id} started; recon {__version__}, {CONTRACT_VERSION}")
        log.info(f"config {loaded_cfg.path} sha256={loaded_cfg.sha256}")
        for source, item in inputs.items():
            log.info(f"input {source}: {item.path} rows={len(item.rows)} sha256={item.sha256}")
            for warning in item.warnings:
                log.warn(warning)
        conn = store.connect(store.db_path(state))
        store.insert_run(conn, run_id, str(run_dir), audit.utc_now())
        started = True
        audit.append(conn, run_id, [audit.NewEvent(ENGINE, "RUN_STARTED", "", {
            "config_sha256": loaded_cfg.sha256,
            "contract_version": CONTRACT_VERSION,
            "recon_version": __version__,
            "inputs": {s: {"path": str(i.path), "rows": len(i.rows), "sha256": i.sha256} for s, i in inputs.items()},
            "generator": _generator_info(paths["processor"], log),
        })])

        # Step 4: reconcile, COMPONENT_CLASSIFIED, CHECK_RESULT.
        step = "reconcile"
        log.step("reconciling")
        result = reconcile(cfg, inputs)
        for tag, msg in result.log:
            (log.warn if tag == "WARN" else log.info)(msg)
        money = result.context.money
        log.info(f"coverage: bank through {result.context.bank_covers_through}, "
                 f"ledger through {result.context.ledger_covers_through}")
        audit.append(conn, run_id, [
            audit.NewEvent(ENGINE, "COMPONENT_CLASSIFIED", c.cid, {
                "status": c.status.value, "rule": c.rule, "match_group": c.match_group,
                "flags": ";".join(sorted(c.flags))})
            for c in sorted(result.components, key=lambda x: x.cid)])
        items = composition_items(result, money)
        audit.append(conn, run_id, [audit.NewEvent(ENGINE, "CHECK_RESULT", i["payout_component"], i) for i in items])

        # Step 5: results.csv, exceptions.csv.
        step = "write_results"
        log.step("writing results")
        results_csv = render_results(result.components, money)
        exceptions_csv = render_exceptions(result.exceptions, money)
        atomic_write(run_dir / "results.csv", results_csv)
        atomic_write(run_dir / "exceptions.csv", exceptions_csv)

        # Step 6: Advisor, one audit event per exception, advice.csv and advice table.
        step = "advisor"
        assert resolved_settings is not None and resolved_transport is not None
        settings = resolved_settings
        log.step(f"advisor {settings.provider}:{settings.model} on {len(result.exceptions)} exception(s)")
        components = {c.cid: c for c in result.components}
        advisor_run = advise(result.exceptions, components, settings, resolved_transport, money)
        audit.append(conn, run_id, [audit.NewEvent(settings.actor, r.event_type, r.exception_id, r.payload)
                                    for r in advisor_run.results])
        advice_rows = advisor_run.advice_rows()
        atomic_write(run_dir / "advice.csv", render_advice(advice_rows))
        store.insert_advice(conn, run_id, advice_rows)
        counts = advisor_run.counts()
        if counts["invalid"] or counts["error"]:
            log.warn(f"advisor: {counts['invalid']} invalid output(s), {counts['error']} provider error(s); "
                     f"no advice recorded for those exceptions")

        # Step 7: summary.json, report.xlsx.
        step = "write_reports"
        log.step("writing summary and report")
        extra = {
            "run_id": run_id,
            "config_sha256": loaded_cfg.sha256,
            "inputs": {s: {"path": str(i.path), "sha256": i.sha256, "rows": len(i.rows)} for s, i in inputs.items()},
            "advisor": advisor_run.summary(),
        }
        summary = build_summary(result, results_csv, exceptions_csv, money, extra)
        atomic_write(run_dir / "summary.json", _json_bytes(summary))
        write_report(run_dir / "report.xlsx", ReportData(
            summary=summary, components=result.components, exceptions=result.exceptions,
            advice={row["exception_id"]: row for row in advice_rows},
            audit_rows=audit.run_events(conn, run_id), money=money, run_id=run_id))

        # Step 8: RUN_FINISHED, runs row, audit_head.json, [DONE].
        step = "finish"
        failed = summary["checks"]["payout_composition"]["failed"]
        if failed:
            log.warn(f"payout composition check failed for {failed} payout(s)")
        head = audit.append(conn, run_id, [audit.NewEvent(ENGINE, "RUN_FINISHED", "", {
            "results_digest": summary["results_digest"],
            "exception_count": len(result.exceptions),
            "counts_by_status": summary["counts_by_status"],
            "advisor": summary["advisor"],
        })])
        store.finish_run(conn, run_id, audit.utc_now(), "finished", summary["results_digest"])
        atomic_write(run_dir / "audit_head.json", head.as_json())
        log.summary(f"components={len(result.components)} exceptions={len(result.exceptions)} "
                    f"advice={counts['suggested']}/{counts['requested']} digest={summary['results_digest']} "
                    f"audit_head_seq={head.seq}")
        log.step("run finished")
        print(f"[DONE] run_dir={run_dir} exceptions={len(result.exceptions)} digest={summary['results_digest']}",
              file=stdout, flush=True)
        return EXIT_OK
    except Exception as exc:  # run-level fatal error: report, never a partial success
        message = f"run failed at step {step}: {type(exc).__name__}: {exc}"
        if log is not None:
            log.error(message)
            log.info(traceback.format_exc())
        else:
            print(f"[ERROR] {message}", file=stderr, flush=True)
        if conn is not None and started:
            try:
                audit.append(conn, run_id, [audit.NewEvent(ENGINE, "RUN_FAILED", "", {
                    "error_type": type(exc).__name__, "step": step})])
                store.finish_run(conn, run_id, audit.utc_now(), "failed", None)
            except Exception as audit_exc:  # best effort only
                if log is not None:
                    log.error(f"could not record RUN_FAILED: {type(audit_exc).__name__}: {audit_exc}")
        return EXIT_FATAL
    finally:
        if conn is not None:
            conn.close()
        if log is not None:
            log.close()
        lock.release()
