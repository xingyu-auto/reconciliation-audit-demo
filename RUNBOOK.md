# Runbook

Operating notes for the `recon` command-line tool. For an overview, see [README.md](README.md).

## 1. Install

Python 3.11 or newer.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install ".[test]"            # tests; add ,llm for the optional advisor SDKs: ".[test,llm]"
recon --version
```

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install ".[test]"
recon --version
```

`recon` and `python -m recon` are equivalent.

## 2. Configure

Copy [data/recon.example.toml](data/recon.example.toml) next to your input files and edit it. Input paths are relative to the TOML file. Top-level keys (`settlement_currency`, `lookback_days`) must come before the first `[table]`. Unknown keys are configuration errors (exit 1).

| Section | Keys |
| --- | --- |
| top level | `settlement_currency` (ISO code, compared case-insensitively), `lookback_days` (default 7) |
| `[period]` | `start`, `end` (inclusive local dates), `timezone` (IANA name) |
| `[inputs]` | `processor`, `bank`, `ledger` (`.csv`; the ledger may also be `.xlsx`) |
| `[coverage]` | optional `bank_covers_through`, `ledger_covers_through`; default is the latest date in each file |
| `[windows]` | `bank_arrival_days`, `ledger_days` (inclusive day offsets) |
| `[matching]` | `amount_tolerance` (string, one-to-one rules only), `bank_keyword`, `fuzzy_threshold`, `rounding` |
| `[accounts]` | `clearing`, `fees`, `refunds`, `chargebacks` (used in proposed adjustments) |
| `[advisor]` | optional `provider`, `include_text`, `timeout_seconds` (1-120), `model`, `base_url`, `compat_profile` |

Amounts must be plain decimals with no more places than the settlement currency allows (for USD, below 10^13 in absolute value). Rows that fail validation are reported as `INVALID_RECORD` and kept in the output.

## 3. Commands and exit codes

Default folders are relative to the current directory: runs in `output/runs`, state in `output/state`, demo inputs in `output/demo_input`.

| Command | Purpose |
| --- | --- |
| `recon run --config <toml> [--out-root DIR] [--state-dir DIR]` | Validate, reconcile and write a run folder |
| `recon demo [--input-dir DIR] [--out-root DIR] [--state-dir DIR]` | Generate seed-42 inputs (overwrites the input folder), run them, compare with `truth.json` |
| `recon generate --seed N --out DIR [--charges N] [--payouts N] [--dense] [--no-scenarios] [--force]` | Write synthetic `processor.csv`, `bank.csv`, `ledger.csv`, `recon.toml`, `truth.json` |
| `recon review [--run ID] [--state-dir DIR] [--port 8780]` | Local review page for a finished run (default: the latest) |
| `recon export --run ID [--state-dir DIR]` | Write `adjustments.csv`, refresh the Review and Audit sheets of `report.xlsx` |
| `recon audit verify [--state-dir DIR] [--expect-head FILE]` | Verify the audit hash chain |

| Exit code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Input, configuration or usage error; missing state database or run; run not finished; ambiguous run ID prefix; evidence or approval-binding check failed (`export`, `review`); output files already present without `--force` (`generate`) |
| 2 | Another process holds the run lock of this state folder (`run`, `export`) |
| 3 | Fatal error. `run`: the run is marked failed (`RUN_FAILED`). `export`, failure before the commit: `adjustments.csv` and `report.xlsx` are restored to their previous bytes and `EXPORT_FAILED` is logged. `export`, committed but `audit_head.json` not written: the new files are kept and no `EXPORT_FAILED` is logged. `demo` also returns 3 when the result differs from `truth.json` |
| 4 | `audit verify` found a broken chain or a checkpoint mismatch |

Standard output carries one status line (`[DONE] ...`, `[TRUTH] ...`, `[REVIEW] ...`, `[PASS]`/`[FAIL] ...`); warnings and errors go to standard error and to `run.log` in the run folder, tagged `[STEP]`, `[WARN]` or `[ERROR]` with the file, line and column or key involved.

## 4. State folder, lock and audit log

- `<state-dir>/recon.db` (SQLite, WAL) holds runs, audit events, validated advice and review decisions. Review decisions are append-only; the latest decision per exception wins.
- `<state-dir>/run.lock` allows one `run` or `export` at a time. A second process exits with code 2 immediately; it does not wait.
- Every run appends `RUN_STARTED`, classification, check, advisor and `RUN_FINISHED` events; reviews append `REVIEW_DECIDED`; exports append `EXPORT_WRITTEN` or `EXPORT_FAILED`. Each event hashes the previous one.
- `audit_head.json` in each run folder is the chain checkpoint after that run or export. Keep a copy elsewhere if you want to detect tail truncation later:

```bash
recon audit verify --state-dir output/state --expect-head output/runs/<run_dir>/audit_head.json
```

Without `--expect-head` the command still verifies every event but warns that deleting the newest events cannot be detected. A database that has grown past the checkpoint is not a failure.

## 5. Review and export

1. `recon review` prints `[REVIEW] listening on http://127.0.0.1:<port> run_id=<run_id>`. Port 8780 is the default; if it is busy the server takes a free port, so use the printed URL.
2. Open the URL, inspect an exception, enter a reviewer name, a decision (`APPROVE_ADJUSTMENT`, `ACCEPT_AS_IS`, `ESCALATE`) and a reason. `APPROVE_ADJUSTMENT` is only available when the engine proposed an adjustment.
3. Stop the server with Ctrl+C, then run `recon export --run <run_id or unique prefix>`.

Before showing data or exporting, the tool re-reads `results.csv` and `exceptions.csv` and checks them against the digest stored when the run finished. Each approval stores the digest of the proposed adjustment it approved; export refuses (exit 1) if either no longer matches and asks for a new review. Raw source rows on the detail page are shown only when the input file still has the SHA-256 recorded at run time; otherwise the page shows a warning and `unavailable`.

Export is all-or-nothing up to the `EXPORT_WRITTEN` event: if writing `adjustments.csv`, refreshing `report.xlsx` or appending the event fails, both files are restored to their previous bytes, `EXPORT_FAILED` is logged and the command exits 3. Once `EXPORT_WRITTEN` is committed the export stands: if only `audit_head.json` cannot be written afterwards, the new files are kept, no `EXPORT_FAILED` is logged, and the command exits 3. A successful re-export of the same run refreshes its checkpoint.

## 6. Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `another recon run holds the lock`, exit 2 | A `run` or `export` is still active on the same state folder. Wait for it, or use another `--state-dir`. A lock left by a killed process is released by the operating system when that process ends. |
| `Reconciliation evidence results_digest missing or mismatch`, exit 1 from `review` or `export` | `results.csv` or `exceptions.csv` in the run folder was changed after the run. Restore the original files or reconcile again. |
| `[ERROR] export failed: <type>: <message>`, exit 3 | The export failed before it was committed. `adjustments.csv` and `report.xlsx` are back to their previous versions (a file that did not exist before is removed) and `EXPORT_FAILED` is in the audit log. Fix the cause (disk space, a file open in Excel, permissions) and run `recon export` again. |
| `[ERROR] export committed but audit_head.json not updated: ...`, exit 3 | The export and its audit event are committed. If the old checkpoint file is still present, `audit verify --expect-head` passes when the chain is valid and contains that checkpoint. The checkpoint cannot confirm whether events after it have been truncated. Re-export the same run to refresh the file. |
| `Approval <seq> has missing or mismatched evidence binding; review again`, exit 1 | Record a new decision for that exception in `recon review`, then export again. |
| `[REVIEW]` line shows a port other than 8780 | 8780 was busy; the server fell back to a free port. Use the printed URL or pass `--port`. |
| Raw Record shows `unavailable` | The input file was moved or edited after the run. Restore it to compare raw rows; decisions can still be recorded. |
| `requires the optional '...' package` or `requires the ..._API_KEY environment variable`, exit 1 | Install `".[llm]"` and set the key in the current shell (see section 7). |

**Run folders recorded with relative paths.** Runs created by early builds stored `run_dir` relative to the working directory of that run. The tool does not guess the old directory. To repair one run: change to the directory the run was started from, check that the run folder exists there, then store its absolute path:

```bash
python -c "import sqlite3, pathlib, sys; db, rid = sys.argv[1], sys.argv[2]; c = sqlite3.connect(db); old = c.execute('SELECT run_dir FROM runs WHERE run_id = ?', (rid,)).fetchone()[0]; new = str(pathlib.Path(old).resolve()); assert pathlib.Path(new).is_dir(), new; c.execute('UPDATE runs SET run_dir = ? WHERE run_id = ?', (new, rid)); c.commit(); print(new)" output/state/recon.db <full_run_id>
```

## 7. Real advisor providers

The default `mock` provider needs nothing. For a real provider install the SDKs with `pip install ".[llm]"` (`anthropic>=2.20`, `google-genai>=3.9`, `openai>=3.68`, the versions the recorded provider runs used) and set the key as a process environment variable; **`.env` files are not loaded**.

| Provider | Key variable | Default model | Notes |
| --- | --- | --- | --- |
| `gemini` | `GEMINI_API_KEY` | `gemini-4-hydrogen` | JSON-schema structured output, `store=False`, single request with `timeout_seconds` |
| `anthropic` | `ANTHROPIC_API_KEY` | `claude-sonnet-5-5` | JSON-schema output config, no automatic retries |
| `openai_compat` | `OPENAI_API_KEY` | per profile | OpenAI-compatible Chat Completions; no automatic retries |

`openai_compat` profiles (`compat_profile` in `[advisor]`, or `OPENAI_COMPAT_PROFILE`):

| Profile | `response_format` | Output limit | Default model | Default base URL |
| --- | --- | --- | --- | --- |
| `generic` (default) | `json_schema` (strict) | `max_tokens=512`, `temperature=0` | `gpt-4o-mini` | SDK default |
| `openai` | `json_schema` (strict) | `max_completion_tokens=4096`, no `temperature` | `gpt-4o-mini` | SDK default |
| `deepseek` | `json_object` | `max_tokens=1024`, `temperature=0` | `deepseek-chat` | `https://api.deepseek.com` |
| `openrouter` | `json_schema` (strict) | `max_tokens=512`, no `temperature` | none; set `model` or `OPENAI_MODEL` | `https://openrouter.ai/api/v1` |

For `openai_compat`, `model`, `base_url` and `compat_profile` come from `[advisor]` first, then from `OPENAI_MODEL`, `OPENAI_BASE_URL` and `OPENAI_COMPAT_PROFILE`, then from the profile default. The `openai` profile suits reasoning models that reject `max_tokens`. Use a non-reasoning model with the `deepseek` profile. Other endpoints work only if they support the selected `response_format`.

The `openrouter` profile also sends `extra_body={"provider": {"require_parameters": true}}`, so OpenRouter routes only to backends that support every request parameter, `response_format` included. It sends no `temperature` and no identifying headers such as `HTTP-Referer` or `X-Title`. It has no default model: without `[advisor] model` or `OPENAI_MODEL` the run stops at start-up with exit code 1. If none of the model's backends supports all parameters, OpenRouter answers 404; each request is logged as `LLM_ERROR` (`error:NotFoundError`) and reconciliation results are unaffected. To see which parameters a model's backends support, query OpenRouter's public `https://openrouter.ai/api/v1/models/<author>/<slug>/endpoints`. Claude through OpenRouter is a separate path from the native `anthropic` provider.

`RECON_ADVISOR` (`mock`, `gemini`, `anthropic`, `openai_compat`) overrides `[advisor] provider`. Example in PowerShell:

```powershell
$env:GEMINI_API_KEY = Read-Host "Gemini API key"
$env:RECON_ADVISOR = "gemini"
recon demo
Remove-Item Env:GEMINI_API_KEY, Env:RECON_ADVISOR
```

and in bash:

```bash
read -rs GEMINI_API_KEY && export GEMINI_API_KEY
RECON_ADVISOR=gemini recon demo
unset GEMINI_API_KEY
```

Every reply, from any provider, passes the same four-stage validation (JSON, schema, evidence fields, no match claims). Timeouts are logged as `LLM_ERROR` (`timeout`), other provider failures as `LLM_ERROR` (`error:<type>`), rejected replies as `LLM_INVALID_OUTPUT`; the run itself still finishes and reconciliation results are unaffected. `summary.json` counts requested, suggested, invalid and error replies.

## 8. Run the tests

```bash
python -m pytest tests -q
```

The suite is offline, uses the Mock advisor and a fake injected transport, and needs no keys. Clear `RECON_ADVISOR` and provider keys from the shell first so a real provider is not picked up by accident. Golden expectations live in `tests/golden/`; `RECON_GOLDEN_DIR` points the suite at another copy.

## 9. About the samples

[samples/](samples/) holds the outputs of one `recon demo` run (seed 42, Mock advisor) after reviewer `Demo Reviewer` approved two proposed adjustments and escalated one exception, followed by `recon export`. The screenshots in [docs/images/](docs/images/) come from the same run. Absolute paths of the machine that generated them were rewritten: the input paths in `samples/summary.json` read `data/demo/<file>` instead of the original absolute paths, so `config_sha256` and the input hashes are unchanged but the paths are not the literal values written by the engine. Run IDs and timestamps differ on every run; `results.csv` and `exceptions.csv` do not.
