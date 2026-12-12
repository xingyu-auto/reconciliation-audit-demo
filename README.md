# Reconciliation & Audit Demo

A deterministic reconciliation tool for a payment-processor balance export, a bank statement and an accounting ledger. It splits every source row into components, matches them in two layers (processor payouts to bank deposits, processor transactions to ledger entries), runs an independent payout composition check, and classifies everything that does not reconcile into typed exceptions with engine-computed adjusting entries. A reviewer approves or escalates exceptions in a local web page, approved adjustments are exported to CSV, and every step is written to a hash-chained audit log that can be verified offline. An optional AI advisor adds suggestion-only notes to exceptions; it never decides a match or produces an amount.

![Reconciliation workbook and local review UI](docs/images/hero_preview.png)

> **Video walkthrough (88s, narrated 1080p):** `recon demo` -> `recon review` -> `recon export` -> `recon audit verify PASS`. Also available as [samples/demo.mp4](samples/demo.mp4).

https://github.com/user-attachments/assets/4940bee7-2a31-459d-8004-712b0973ef57

## Quickstart

Requires Python 3.11+. Clone the repository and install the dependencies first. After installation, the demo and tests run offline with synthetic data and the built-in Mock advisor.

Windows PowerShell:

```powershell
git clone https://github.com/xingyu-auto/reconciliation-audit-demo.git
cd reconciliation-audit-demo
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install ".[test]"          # add the optional LLM SDKs with: pip install ".[test,llm]"
recon demo
```

bash (macOS / Linux):

```bash
git clone https://github.com/xingyu-auto/reconciliation-audit-demo.git
cd reconciliation-audit-demo
python3 -m venv .venv
source .venv/bin/activate
pip install ".[test]"          # add the optional LLM SDKs with: pip install ".[test,llm]"
recon demo
```

`recon demo` generates the seed-42 synthetic inputs, reconciles them and compares every component with the generator's `truth.json`. The last line reads `[TRUTH] components=222 mismatches=0 scenarios=29 result=PASS`.

## Demo flow

```text
recon demo                                   # generate seed-42 inputs, run, compare with truth.json
recon review                                 # open http://127.0.0.1:8780 and record decisions
recon export --run <run_id>                  # write adjustments.csv, refresh report.xlsx
recon audit verify --state-dir output/state --expect-head output/runs/<run_dir>/audit_head.json
```

- `recon review` serves the latest finished run; the `[REVIEW] listening on ...` line shows the actual port (it falls back to a free port if 8780 is taken). Stop it with Ctrl+C.
- `recon export` accepts a unique prefix of the run ID and exports the latest decision per exception.
- `recon audit verify` re-hashes the whole chain and prints `[PASS] events=<n> head_seq=<seq> head_hash=<hash>`, or `[FAIL] first_bad_seq=<seq> reason=<reason>` with exit code 4.

To reconcile your own files, copy [data/recon.example.toml](data/recon.example.toml), point `[inputs]` at your CSV/XLSX files and run `recon run --config recon.toml`. See [RUNBOOK.md](RUNBOOK.md) for every command, option and exit code.

## Output files

Each `recon run` creates `output/runs/<YYYYMMDD_HHMMSS>_<run_id[:6]>/`:

| File | Content |
| --- | --- |
| `results.csv` | One row per component: layer, source, kind, local date, amount, status, rule, match group, diff, flags |
| `exceptions.csv` | One row per exception: type, layer, rule, component IDs, diff, fuzzy candidates, proposed adjustment, detail |
| `advice.csv` | Advisor suggestions that passed validation (category, suggested action, confidence, explanation, evidence fields) |
| `summary.json` | Input hashes and row counts, per-layer counts, cleared ratios, composition check, advisor statistics, `results_digest` |
| `report.xlsx` | Workbook with Summary, Matches, Exceptions, Review and Audit sheets (values only, no formulas) |
| `audit_head.json` | Audit chain checkpoint (`seq`, `hash`) for `recon audit verify --expect-head` |
| `run.log` | Step log with `[STEP]` / `[WARN]` / `[ERROR]` tags |
| `adjustments.csv` | Written by `recon export`: approved adjusting entries (date, debit, credit, amount, memo, source refs) |

The state folder (`output/state/`) holds `recon.db` (runs, audit events, advice, review decisions) and the run lock. Example outputs from one demo run, including two approved adjustments, are in [samples/](samples/).

## How it works

1. **Load and validate.** Each input row is checked (types, sign conventions, currency, required fields). Invalid rows, duplicates, ID conflicts, currency mismatches and out-of-period rows are classified before any matching.
2. **Layer 1: payouts to bank.** A processor payout matches a bank deposit by its payout ID token, or by amount within the configured arrival window when the bank line carries no ID.
3. **Payout composition check.** Independently of Layer 1, the net amounts of a payout's member transactions must add up to the payout. A difference raises `COMPOSITION_MISMATCH` without changing the bank match.
4. **Layer 2: transactions to ledger.** Charges, refunds and disputes match ledger entries by reference, by invoice group, or by amount, date window and normalized customer name; fees are matched per payout against an Expense entry.
5. **Classify and propose.** Leftovers become typed exceptions. For unrecorded fees, refunds and disputes the engine computes an adjusting entry from the source amounts.

Amounts are handled as `Decimal` throughout. There is no subset-sum search and no probabilistic matching: when a match is not certain, the tool reports an exception (optionally with fuzzy-name candidates) instead of guessing. Re-running the same inputs and configuration yields byte-identical `results.csv` and `exceptions.csv`.

| Status | Exception | Adjustment proposed |
| --- | --- | --- |
| `MATCHED_EXACT`, `MATCHED_TOLERANCE`, `MATCHED_GROUP` | No | - |
| `OUT_OF_SCOPE`, `OUT_OF_PERIOD` | No | - |
| `FEE_UNRECORDED`, `REFUND_UNRECORDED`, `DISPUTE_UNRECORDED` | Yes | Yes |
| `AMOUNT_MISMATCH`, `PARTIAL_PAYMENT`, `TIMING_CUTOFF`, `MISSING_IN_BANK`, `MISSING_IN_PROCESSOR`, `MISSING_IN_LEDGER`, `DUPLICATE`, `ID_CONFLICT`, `AMBIGUOUS`, `CURRENCY_MISMATCH`, `INVALID_RECORD`, `WINDOW_INCOMPLETE` | Yes | No |
| `COMPOSITION_MISMATCH` (payout check, not a component status) | Yes | No |

## AI advisor

The advisor only annotates exceptions that the deterministic engine has already produced.

- **It does not decide.** It cannot change a status, create a match, compute an amount or record a review decision. The review page shows its note separately and never pre-fills the decision.
- **Mock by default.** The default provider is a deterministic Mock; no network access is needed for the demo or the tests.
- **Whitelisted input.** Each request carries only structured exception fields (type, layer, rule, amounts, dates, candidate scores). Customer names are replaced by in-memory pseudonyms (`CUST_0001`, ...). With `include_text = true`, memo and description text is added after emails, phone numbers and long digit runs are masked, truncated to 200 characters.
- **Four-stage validation.** Every reply is checked in order: valid JSON, exact schema and enums, evidence fields that exist in the request, and no wording that claims a match was reached. A failed reply is logged as `LLM_INVALID_OUTPUT` and never shown as advice.
- **Audited.** Request and response hashes are written to the audit log; raw responses are not stored.

| Provider | `[advisor] provider` | Model tested | Status |
| --- | --- | --- | --- |
| Mock | `mock` (default) | `mock-v1` | Used by the demo and the test suite |
| Google Gemini | `gemini` | [`gemini-4-hydrogen`](https://deepmind.google/models/model-cards/gemini-4-hydrogen/) | Verified (20/20 valid suggestions) |
| OpenAI | `openai_compat`, `compat_profile = "openai"` | `gpt-4o-mini` | Verified (20/20 valid suggestions) |
| DeepSeek | `openai_compat`, `compat_profile = "deepseek"` | `deepseek-chat` | 19/20 valid; 1 rejected by schema validation |
| Anthropic (native SDK) | `anthropic` | - (separate path from the OpenRouter row below) | Offline-tested only |
| Anthropic Claude via OpenRouter | `openai_compat`, `compat_profile = "openrouter"` | `anthropic/claude-sonnet-4.5`, `anthropic/claude-sonnet-5.5` | Verified (20/20 valid suggestions each) |
| Other OpenAI-compatible endpoints | `openai_compat`, `compat_profile = "generic"` | - | Requires the endpoint to support the selected `response_format` |

Real providers need the optional SDKs (`pip install ".[llm]"`) and an API key in the process environment: `GEMINI_API_KEY`, `OPENAI_API_KEY` (also used for DeepSeek, OpenRouter and other compatible endpoints) or `ANTHROPIC_API_KEY`. `RECON_ADVISOR` overrides the configured provider. **The tool does not read `.env` files**; set the variable in the shell that runs `recon`, for example:

```powershell
$env:OPENAI_API_KEY = Read-Host "OpenAI API key"
$env:RECON_ADVISOR = "openai_compat"
recon demo
```

```bash
read -rs OPENAI_API_KEY && export OPENAI_API_KEY
RECON_ADVISOR=openai_compat recon demo
```

For OpenRouter, put your OpenRouter key in `OPENAI_API_KEY`, set `compat_profile = "openrouter"` in `[advisor]` (or `OPENAI_COMPAT_PROFILE=openrouter`) and name the model explicitly with `[advisor] model` or `OPENAI_MODEL`, for example `anthropic/claude-sonnet-4.5`. This profile has no default model.

A missing SDK or key stops the run at start-up with exit code 1, before any run folder is created. Provider details are in [RUNBOOK.md](RUNBOOK.md#7-real-advisor-providers).

## Review page security

`recon review` listens on `127.0.0.1` only and has **no login**. Decision posts are accepted only with a local `Host` (and `Origin`, when sent) and a per-process CSRF token. It is meant for a single person on their own machine during a demo; do not expose it on a network.

![Review queue](docs/images/review_list.png)

![Exception detail](docs/images/review_detail.png)

## Data

All data in this repository is synthetic. The inputs are shaped after a Stripe balance export and a QuickBooks-style ledger so the matching problems are realistic, but they are **not** the official export formats of either product, and no real company, customer or account is involved. `recon generate` produces new datasets with a ground-truth answer for every component.

## Limitations

- Single currency per run; no currency conversion.
- CSV/XLSX inputs only; no live API connections to payment processors, banks or accounting systems, and nothing is written back to them. Adjustments are exported as CSV for manual entry.
- No BAI2, camt.053 or MT940 bank formats.
- No subset-sum or probabilistic record linkage; uncertain cases become exceptions for a person to resolve.
- The review page is a local, single-user demo: no accounts, roles or second-reviewer approval.
- One run at a time per state folder (a file lock enforces it); no scheduling.
- Real advisor providers depend on third-party services; only the results listed in the provider table were observed.

## Running the tests

```bash
python -m pytest tests -q
```

The suite runs offline with the Mock advisor and needs no API keys.

## License

[MIT](LICENSE)
