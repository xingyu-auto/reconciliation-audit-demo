"""A10 structural errors: exit code 1, every error listed in one go, no run directory created.

Contract 3: stderr carries one `[ERROR] <file>[:<line>]: <message>` line per error. Row-level
XLSX cell handling (dates, float noise, formulas without cached values) is covered by golden G09.
"""

from __future__ import annotations

import importlib.util
import json
import re

import pytest

from conftest import Golden, copy_case, describe_proc, golden_cases, needs_recon, read_csv, run_cli, run_recon, write_csv

pytestmark = needs_recon


def base_case() -> Golden:
    return next(g for g in golden_cases() if g.name.startswith("G01_"))


def error_lines(stderr: str) -> list[str]:
    return [line for line in stderr.splitlines() if line.startswith("[ERROR]")]


def assert_structural_failure(res, *needles: tuple[str, ...]):
    """Exit 1, no run dir, nothing on stdout but status, and each needle group found on one [ERROR] line."""
    assert res.returncode == 1, res.describe()
    assert res.run_dirs == [], "structural errors must not create a run directory"
    assert "[DONE]" not in res.stdout
    lines = error_lines(res.stderr)
    assert lines, res.describe()
    for group in needles:
        assert any(all(n.lower() in line.lower() for n in group) for line in lines), (group, lines)
    assert "Traceback" not in res.stderr


def drop_column(path, column):
    header, rows = read_csv(path)
    header = [h for h in header if h != column]
    write_csv(path, header, [{k: v for k, v in r.items() if k != column} for r in rows])


def test_all_file_errors_listed_at_once(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    case = config.parent
    drop_column(case / "processor.csv", "fee")
    drop_column(case / "ledger.csv", "entry_id")
    text = (case / "bank.csv").read_text(encoding="utf-8").splitlines()
    text[0] = text[0] + ",amount"  # duplicate header
    (case / "bank.csv").write_text("\n".join(line + ("," if i else "") for i, line in enumerate(text)) + "\n",
                                   encoding="utf-8")
    res = run_recon(config, tmp_path)
    assert_structural_failure(res, ("processor.csv", "fee"), ("ledger.csv", "entry_id"), ("bank.csv", "amount"))
    assert len(error_lines(res.stderr)) >= 3


def test_missing_input_file(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    (config.parent / "bank.csv").unlink()
    res = run_recon(config, tmp_path)
    assert_structural_failure(res, ("bank.csv",))


def test_undecodable_file(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    raw = (config.parent / "ledger.csv").read_bytes()
    (config.parent / "ledger.csv").write_bytes(raw.replace(b"Globex", b"Gl\xff\xfeobex"))
    res = run_recon(config, tmp_path)
    assert_structural_failure(res, ("ledger.csv",))


def test_utf8_bom_is_accepted(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    for name in ("processor.csv", "bank.csv", "ledger.csv"):
        p = config.parent / name
        p.write_bytes(b"\xef\xbb\xbf" + p.read_bytes())
    res = run_recon(config, tmp_path)
    assert res.returncode == 0, res.describe()


@pytest.mark.parametrize("edit, needles", [
    pytest.param(lambda t: t.replace('timezone = "America/New_York"', 'timezone = "Mars/Olympus"'),
                 [("timezone",)], id="bad-timezone"),
    pytest.param(lambda t: t.replace('end = "2026-11-30"', 'end = "2026-10-01"'), [("end",)], id="end-before-start"),
    pytest.param(lambda t: t + '\n[matching_extra]\nfoo = 1\n', [("matching_extra",)], id="unknown-section"),
    pytest.param(lambda t: t.replace('bank_keyword = "STRIPE"', 'bank_keyword = "STRIPE"\nbank_keywrd = "X"'),
                 [("bank_keywrd",)], id="unknown-key"),
    pytest.param(lambda t: t.replace('amount_tolerance = "0.00"', 'amount_tolerance = "abc"'),
                 [("amount_tolerance",)], id="bad-decimal"),
    pytest.param(lambda t: re.sub(r"\[accounts\][^\[]*", "", t), [("accounts",)], id="missing-section"),
    pytest.param(lambda t: t + "\n[[[ not toml\n", [("recon.toml",)], id="toml-syntax"),
    # contract 2 / 11 (v1.5): [advisor] section
    # 3-R06: a genuinely unknown provider (anthropic, gemini and openai_compat are supported since batch 2)
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "unknown_llm"\n', [("provider",)], id="advisor-provider-unknown"),
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "openai_compat"\ncompat_profile = "bogus"\n',
                 [("compat_profile",)], id="advisor-compat-profile-unknown"),
    # 3-R05 ruling: the config value is validated whatever the provider, mock included
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "mock"\ncompat_profile = "bogus"\n',
                 [("compat_profile",)], id="advisor-compat-profile-unknown-mock"),
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "mock"\ntimeout_seconds = 0\n', [("timeout_seconds",)],
                 id="advisor-timeout-0"),
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "mock"\ntimeout_seconds = 121\n', [("timeout_seconds",)],
                 id="advisor-timeout-121"),
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "mock"\ntimeout_seconds = "20"\n', [("timeout_seconds",)],
                 id="advisor-timeout-string"),
    pytest.param(lambda t: t + '\n[advisor]\nprovider = "mock"\ninclude_txt = true\n', [("include_txt",)],
                 id="advisor-unknown-key"),
])
def test_invalid_config(tmp_path, edit, needles):
    config = copy_case(base_case(), tmp_path / "case")
    config.write_text(edit(config.read_text(encoding="utf-8")), encoding="utf-8")
    res = run_recon(config, tmp_path, env_extra=NO_ADVISOR_ENV)
    assert_structural_failure(res, *needles)


def test_all_config_errors_listed_at_once(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    text = config.read_text(encoding="utf-8")
    text = text.replace('timezone = "America/New_York"', 'timezone = "Mars/Olympus"')
    text = text.replace('amount_tolerance = "0.00"', 'amount_tolerance = "abc"')
    text = text.replace('bank_keyword = "STRIPE"', 'bank_keyword = "STRIPE"\nbank_keywrd = "X"')
    config.write_text(text, encoding="utf-8")
    res = run_recon(config, tmp_path)
    assert_structural_failure(res, ("timezone",), ("amount_tolerance",), ("bank_keywrd",))


def test_missing_config_file(tmp_path):
    res = run_recon(tmp_path / "nope.toml", tmp_path)
    assert_structural_failure(res, ("nope.toml",))


def test_xlsx_missing_column_is_structural(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    g9 = next(g for g in golden_cases() if g.name.startswith("G09_"))
    config = copy_case(g9, tmp_path / "case")
    xlsx = config.parent / "ledger.xlsx"
    wb = openpyxl.load_workbook(xlsx)
    wb.worksheets[0].delete_cols(7)  # amount
    wb.save(xlsx)
    res = run_recon(config, tmp_path)
    assert_structural_failure(res, ("ledger.xlsx", "amount"))


def test_extra_column_only_warns(tmp_path):
    """Spec 3.1: extra columns are ignored with a [WARN] in run.log; the run completes."""
    config = copy_case(base_case(), tmp_path / "case")
    p = config.parent / "bank.csv"
    header, rows = read_csv(p)
    write_csv(p, header + ["note"], [dict(r, note="x") for r in rows])
    res = run_recon(config, tmp_path)
    assert res.returncode == 0, res.describe()
    log = res.file("run.log").read_text(encoding="utf-8")
    assert any("[WARN]" in line and "note" in line for line in log.splitlines())


def test_inputs_are_not_modified(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    before = {p.name: p.read_bytes() for p in config.parent.iterdir()}
    res = run_recon(config, tmp_path)
    assert res.returncode == 0, res.describe()
    assert {p.name: p.read_bytes() for p in config.parent.iterdir()} == before



def test_valid_advisor_section_is_accepted(tmp_path):
    """Contract 2 / 11: provider mock, include_text, timeout_seconds 1-120 and an ignored model are all valid."""
    config = copy_case(base_case(), tmp_path / "case")
    config.write_text(config.read_text(encoding="utf-8") + '\n[advisor]\nprovider = "mock"\ninclude_text = false\n'
                      'timeout_seconds = 120\nmodel = "any-model"\n', encoding="utf-8")
    res = run_recon(config, tmp_path)
    assert res.returncode == 0, res.describe()


def test_structural_error_writes_no_audit(tmp_path):
    """Contract 9 step 1: validation failures happen before the lock and before any audit event."""
    config = copy_case(base_case(), tmp_path / "case")
    drop_column(config.parent / "bank.csv", "bank_ref")
    res = run_recon(config, tmp_path)
    assert_structural_failure(res, ("bank.csv", "bank_ref"))
    db = res.state_dir / "recon.db"
    if db.is_file():
        import sqlite3
        con = sqlite3.connect(db)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            count = con.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] if "audit_events" in tables else 0
        finally:
            con.close()
        assert count == 0, "a structural error must not append audit events"


@pytest.mark.parametrize("args", [
    ["run", "--bogus"], ["run"], ["generate", "--out", "g"], ["generate", "--seed", "abc", "--out", "g"],
    ["audit", "verify", "--bogus"], ["demo", "--bogus"], ["nosuch"],
], ids=["run-unknown-arg", "run-missing-config", "generate-missing-seed", "generate-seed-not-int",
        "verify-unknown-arg", "demo-unknown-arg", "unknown-subcommand"])
def test_usage_errors_exit_1(tmp_path, args):
    """Contract 3 revision: usage errors exit 1 (never argparse's 2, which means 'lock held')."""
    proc = run_cli(args, tmp_path, timeout=60)
    assert proc.returncode == 1, describe_proc(proc)
    assert any(ln.startswith("[ERROR] usage:") for ln in proc.stderr.splitlines()), proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize("args", [["--help"], ["run", "--help"], ["generate", "--help"], ["demo", "--help"],
                                  ["audit", "--help"], ["audit", "verify", "--help"]],
                         ids=["recon", "run", "generate", "demo", "audit", "audit-verify"])
def test_help_exits_0(tmp_path, args):
    """Contract 3 revision: --help is not a usage error and still exits 0."""
    proc = run_cli(args, tmp_path, timeout=60)
    assert proc.returncode == 0, describe_proc(proc)
    assert "usage" in proc.stdout.lower(), proc.stdout
    assert not any(ln.startswith("[ERROR]") for ln in proc.stderr.splitlines())


def test_version_exits_0(tmp_path):
    proc = run_cli(["--version"], tmp_path, timeout=60)
    assert proc.returncode == 0, describe_proc(proc)
    assert re.search(r"\d+\.\d+\.\d+", proc.stdout + proc.stderr), describe_proc(proc)


# ---------------------------------------------------------------- 3-R06: provider keys and RECON_ADVISOR override

# Clear every variable that could select a provider or supply a key, so results do not depend on the shell.
NO_ADVISOR_ENV = {"RECON_ADVISOR": "", "GEMINI_API_KEY": "", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "",
                  "OPENAI_MODEL": "", "OPENAI_BASE_URL": "", "OPENAI_COMPAT_PROFILE": ""}

PROVIDER_DEPS = {"gemini": ("google.genai", "GEMINI_API_KEY"), "anthropic": ("anthropic", "ANTHROPIC_API_KEY"),
                 "openai_compat": ("openai", "OPENAI_API_KEY")}


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


def with_provider(config, provider: str) -> None:
    config.write_text(config.read_text(encoding="utf-8") + f'\n[advisor]\nprovider = "{provider}"\n', encoding="utf-8")


def missing_key_needles(provider: str) -> tuple[str, ...]:
    """Contract 11: with the package installed, a missing API key exits 1 at startup and names the key.

    The test environment is `pip install -e ".[test,llm]"`; without the llm extras the key branch is unreachable.
    """
    module, key = PROVIDER_DEPS[provider]
    assert has_module(module), f"{module} not installed: run pip install -e \".[test,llm]\" to cover the key branch"
    return (provider, key)


@pytest.mark.parametrize("provider", sorted(PROVIDER_DEPS))
def test_supported_provider_without_key_is_structural(tmp_path, provider):
    config = copy_case(base_case(), tmp_path / "case")
    with_provider(config, provider)
    res = run_recon(config, tmp_path, env_extra=NO_ADVISOR_ENV)
    assert_structural_failure(res, missing_key_needles(provider))


def test_env_provider_overrides_config_mock(tmp_path):
    """Config says mock, RECON_ADVISOR selects gemini without a key: the override wins, so startup fails."""
    config = copy_case(base_case(), tmp_path / "case")
    with_provider(config, "mock")
    res = run_recon(config, tmp_path, env_extra={**NO_ADVISOR_ENV, "RECON_ADVISOR": "gemini"})
    assert_structural_failure(res, missing_key_needles("gemini"))


def test_env_mock_overrides_configured_real_provider(tmp_path):
    """Config says anthropic (no key), RECON_ADVISOR=mock: the run succeeds with the Mock advisor."""
    config = copy_case(base_case(), tmp_path / "case")
    with_provider(config, "anthropic")
    res = run_recon(config, tmp_path, env_extra={**NO_ADVISOR_ENV, "RECON_ADVISOR": "mock"})
    assert res.returncode == 0, res.describe()
    (run_dir,) = res.run_dirs
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert (summary["advisor"]["provider"], summary["advisor"]["model"]) == ("mock", "mock-v1")


def test_env_compat_profile_ignored_unless_openai_compat(tmp_path):
    """3-R05 ruling: OPENAI_COMPAT_PROFILE is only validated when openai_compat is in effect."""
    config = copy_case(base_case(), tmp_path / "case")
    with_provider(config, "mock")
    res = run_recon(config, tmp_path, env_extra={**NO_ADVISOR_ENV, "OPENAI_COMPAT_PROFILE": "bogus"})
    assert res.returncode == 0, res.describe()


def test_unknown_env_provider_is_structural(tmp_path):
    config = copy_case(base_case(), tmp_path / "case")
    with_provider(config, "mock")
    res = run_recon(config, tmp_path, env_extra={**NO_ADVISOR_ENV, "RECON_ADVISOR": "unknown_llm"})
    assert_structural_failure(res, ("RECON_ADVISOR", "unknown_llm"))


def block_import(monkeypatch, module: str) -> None:
    """Make `import <module>` (and `from <parent> import <leaf>`) raise ImportError for this test only."""
    import sys
    monkeypatch.setitem(sys.modules, module, None)
    parent, _, leaf = module.rpartition(".")
    if parent and parent in sys.modules:
        monkeypatch.delattr(sys.modules[parent], leaf, raising=False)


@pytest.mark.parametrize("provider", sorted(PROVIDER_DEPS))
def test_supported_provider_without_package_is_structural(tmp_path, monkeypatch, provider):
    """Contract 11: a missing optional package exits 1 at startup even with a key set (ImportError simulated)."""
    import io
    from recon.runner import run
    module, key = PROVIDER_DEPS[provider]
    for name, value in NO_ADVISOR_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(key, "offline-test-key")
    block_import(monkeypatch, module)
    config = copy_case(base_case(), tmp_path / "case")
    with_provider(config, provider)
    err = io.StringIO()
    rc = run(config, tmp_path / "runs", tmp_path / "state", stdout=io.StringIO(), stderr=err)
    text = err.getvalue()
    assert rc == 1, text
    lines = error_lines(text)
    assert any(provider in line and "package" in line.lower() for line in lines), lines
    assert "Traceback" not in text
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())
