"""Command line entry point: `recon` / `python -m recon`."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from recon import __version__
from recon.runner import EXIT_FATAL, EXIT_INPUT, EXIT_OK, run

DEFAULT_OUT_ROOT = "output/runs"
DEFAULT_STATE_DIR = "output/state"
DEFAULT_DEMO_INPUT = "output/demo_input"
EXIT_AUDIT_FAIL = 4


class _Parser(argparse.ArgumentParser):
    """Usage errors exit 1 with '[ERROR] usage: <reason>' (exit 2 is reserved for a held run lock).

    Subparsers inherit this class through add_subparsers(), so every subcommand behaves the same.
    """

    def error(self, message: str):  # type: ignore[override]
        print(f"[ERROR] usage: {message}", file=sys.stderr, flush=True)
        raise SystemExit(EXIT_INPUT)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="recon", description="Deterministic payout, bank and ledger reconciliation.")
    parser.add_argument("--version", action="version", version=f"recon {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="validate inputs, reconcile and write a run directory")
    p_run.add_argument("--config", required=True, help="path to recon.toml")
    p_run.add_argument("--out-root", default=DEFAULT_OUT_ROOT, help="parent directory for run directories")
    p_run.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="directory for the run lock and state")

    p_audit = sub.add_parser("audit", help="audit log commands")
    audit_sub = p_audit.add_subparsers(dest="audit_command", required=True)
    p_verify = audit_sub.add_parser("verify", help="verify the audit hash chain")
    p_verify.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="directory holding recon.db")
    p_verify.add_argument("--expect-head", help="audit_head.json checkpoint to compare against")

    p_gen = sub.add_parser("generate", help="generate synthetic inputs and truth.json")
    p_gen.add_argument("--seed", type=int, required=True)
    p_gen.add_argument("--out", required=True, help="output directory")
    p_gen.add_argument("--charges", type=int, default=None, help="normal charges (default 24)")
    p_gen.add_argument("--payouts", type=int, default=None, help="payouts (default min(charges, max(4, ceil(charges / 50))))")
    p_gen.add_argument("--dense", action="store_true", help="many same-amount, same-date, same-name records")
    p_gen.add_argument("--no-scenarios", action="store_true", help="normal data only")
    p_gen.add_argument("--force", action="store_true", help="overwrite existing output files")

    p_demo = sub.add_parser("demo", help="generate seed-42 demo data, run it and compare with truth.json")
    p_demo.add_argument("--input-dir", default=DEFAULT_DEMO_INPUT)
    p_demo.add_argument("--out-root", default=DEFAULT_OUT_ROOT)
    p_demo.add_argument("--state-dir", default=DEFAULT_STATE_DIR)

    p_review = sub.add_parser("review", help="start local web UI for exception review")
    p_review.add_argument("--run", dest="run_id", default=None, help="run ID (defaults to latest finished run)")
    p_review.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="directory holding recon.db")
    p_review.add_argument("--port", type=int, default=8780, help="local port on 127.0.0.1 (default 8780)")

    p_export = sub.add_parser("export", help="export approved adjustments and refresh report.xlsx")
    p_export.add_argument("--run", dest="run_id", required=True, help="run ID to export")
    p_export.add_argument("--state-dir", default=DEFAULT_STATE_DIR, help="directory holding recon.db")
    return parser


def audit_verify(state_dir: str, expect_head: str | None) -> int:
    from recon import audit, store

    path = store.db_path(state_dir)
    if not path.is_file():
        print(f"[ERROR] {path}: audit database not found", file=sys.stderr, flush=True)
        return EXIT_INPUT
    head = None
    if expect_head:
        try:
            head = audit.load_head_file(Path(expect_head))
        except (OSError, ValueError) as exc:
            print(f"[ERROR] {expect_head}: cannot read checkpoint: {exc}", file=sys.stderr, flush=True)
            return EXIT_INPUT
    try:
        conn = store.connect_readonly(path)
        try:
            result = audit.verify_chain(conn, head)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"[ERROR] {path}: cannot read audit database: {exc}", file=sys.stderr, flush=True)
        return EXIT_INPUT
    if not result.ok:
        print(f"[FAIL] first_bad_seq={result.first_bad_seq} reason={result.reason}", flush=True)
        return EXIT_AUDIT_FAIL
    print(f"[PASS] events={result.events} head_seq={result.head.seq} head_hash={result.head.hash}", flush=True)
    if head is None:
        print("[WARN] no --expect-head given: tail truncation cannot be detected", file=sys.stderr, flush=True)
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return run(args.config, args.out_root, args.state_dir)
        if args.command == "audit" and args.audit_command == "verify":
            return audit_verify(args.state_dir, args.expect_head)
        if args.command == "generate":
            from recon.generate import cli_generate
            return cli_generate(args.seed, args.out, args.charges, args.payouts, args.dense, not args.no_scenarios,
                                args.force)
        if args.command == "demo":
            from recon.demo import run_demo
            return run_demo(args.input_dir, args.out_root, args.state_dir)
        if args.command == "review":
            from recon.web.app import serve_review
            return serve_review(args.run_id, args.state_dir, args.port)
        if args.command == "export":
            from recon.export import export_run
            return export_run(args.run_id, args.state_dir)
    except KeyboardInterrupt:
        print("[ERROR] interrupted", file=sys.stderr, flush=True)
        return EXIT_FATAL
    return EXIT_FATAL


if __name__ == "__main__":
    raise SystemExit(main())
