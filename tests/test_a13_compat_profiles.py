"""3-R05: openai_compat `compat_profile` presets, offline (contract 11).

No network, no API key and no `openai` package: every request goes through an injected client that
records the `chat.completions.create` keyword arguments. Test entry points named by the code session:
`resolve_settings(model, base_url, profile)`, `request_params`, `system_prompt` and
`make_transport(..., profile=, client=)` (parameters are still built per profile with an injected client).

Checks per profile: response_format type, exactly one of max_tokens / max_completion_tokens, temperature
present or absent, default model and default base_url; the deepseek JSON example line; priority
config > environment > profile default; unknown profiles; empty or truncated content is
LLM_INVALID_OUTPUT at stage json, and finish_reason is not checked on its own (ruling).
Client construction (max_retries=0, timeout, default base_url) is checked through one stub fixture that
replaces `openai.OpenAI` in the installed package; that is the only dependency on the constructor shape.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import types
from pathlib import Path

import pytest

from conftest import needs_recon
from recon.advisor import openai_compat
from recon.generate import generate, write_outputs
from recon.runner import EXIT_OK, run

pytestmark = needs_recon

FIVE_KEYS = {"category", "explanation", "suggested_action", "confidence", "evidence_fields"}
ENV_KEYS = ("RECON_ADVISOR", "OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_BASE_URL", "OPENAI_COMPAT_PROFILE",
            "GEMINI_API_KEY", "ANTHROPIC_API_KEY")

# Contract 11 table: profile -> (response_format type, token key, token value, temperature, model, base_url)
TABLE = {
    "generic": ("json_schema", "max_tokens", 512, 0, "gpt-4o-mini", None),
    "openai": ("json_schema", "max_completion_tokens", 4096, None, "gpt-4o-mini", None),
    "deepseek": ("json_object", "max_tokens", 1024, 0, "deepseek-chat", "https://api.deepseek.com"),
}

SAMPLE_REQUEST = {
    "prompt_version": "advisor-prompt-v1",
    "exception": {"exception_id": "EX-0001", "exception_type": "FEE_UNRECORDED", "layer": "ledger", "rule": "L2-3",
                  "component_kinds": ["fee"], "expected_amount": None, "actual_amount": None, "diff": None,
                  "proposed_adjustment_amount": "3.50", "local_dates": ["2026-11-03"], "day_gap": None,
                  "candidate_scores": [], "customer_refs": ["CUST_0001"]},
    "allowed": {"category": ["FEE_NOT_BOOKED", "UNKNOWN"], "suggested_action": ["APPROVE_PROPOSED_ADJUSTMENT"],
                "confidence": ["low", "medium", "high"]},
}


def valid_answer(params: dict) -> str:
    request = json.loads(params["messages"][-1]["content"])
    return json.dumps({"category": request["allowed"]["category"][0], "explanation": "Offline stub answer.",
                       "suggested_action": request["allowed"]["suggested_action"][0], "confidence": "low",
                       "evidence_fields": ["exception_type"]})


class StubClient:
    """Injected client; records every create() call. `reply(params)` returns (content, finish_reason)."""

    def __init__(self, reply=None):
        self.calls: list[dict] = []
        self.reply = reply or (lambda params: (valid_answer(params), "stop"))
        self.chat = types.SimpleNamespace(completions=types.SimpleNamespace(create=self._create))

    def _create(self, **params):
        self.calls.append(params)
        content, finish = self.reply(params)
        message = types.SimpleNamespace(content=content, role="assistant")
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message, finish_reason=finish)])


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def call_profile(profile: str | None, **kwargs) -> tuple[str, dict]:
    client = StubClient()
    model, transport = openai_compat.make_transport(profile=profile, client=client, **kwargs)
    assert json.loads(transport(SAMPLE_REQUEST)).keys() == FIVE_KEYS
    (params,) = client.calls
    return model, params


# ---------------------------------------------------------------- request parameters per profile


@pytest.mark.parametrize("profile", sorted(TABLE))
def test_profile_request_parameters(profile):
    fmt, token_key, token_value, temperature, default_model, _ = TABLE[profile]
    model, params = call_profile(profile)
    assert model == params["model"] == default_model
    assert params["response_format"]["type"] == fmt
    if fmt == "json_schema":
        schema = params["response_format"]["json_schema"]
        assert schema["name"] == "recon_advice" and schema["strict"] is True
        assert set(schema["schema"]["properties"]) == FIVE_KEYS
    else:
        assert params["response_format"] == {"type": "json_object"}
    other = {"max_tokens", "max_completion_tokens"} - {token_key}
    assert params[token_key] == token_value and not (other & params.keys()), params.keys()
    if temperature is None:
        assert "temperature" not in params
    else:
        assert params["temperature"] == temperature
    # The user message is exactly the request object, nothing else.
    assert params["messages"][0]["role"] == "system"
    assert json.loads(params["messages"][-1]["content"]) == SAMPLE_REQUEST
    # The pure builder gives the same parameters as the transport.
    assert openai_compat.request_params(profile, default_model, SAMPLE_REQUEST) == params


def test_default_profile_is_generic():
    assert call_profile(None)[1] == call_profile("generic")[1]


def test_deepseek_system_prompt_has_json_example_without_amounts():
    generic, deepseek = openai_compat.system_prompt("generic"), openai_compat.system_prompt("deepseek")
    assert call_profile("deepseek")[1]["messages"][0]["content"] == deepseek
    assert deepseek.startswith(generic), "deepseek appends to the shared prompt"
    extra = deepseek[len(generic):].strip()
    assert extra and "\n" not in extra, f"expected one appended line, got {extra!r}"
    assert "json" in deepseek.lower()
    example = json.loads(extra[extra.index("{"):extra.rindex("}") + 1])
    assert set(example) == FIVE_KEYS
    assert not re.search(r"\d", extra), f"the example line must not contain amounts or numbers: {extra!r}"
    assert openai_compat.system_prompt("openai") == generic


# ---------------------------------------------------------------- defaults and priority


@pytest.mark.parametrize("profile", sorted(TABLE))
def test_default_model_and_base_url(profile):
    *_, default_model, default_url = TABLE[profile]
    assert openai_compat.resolve_settings(None, None, profile) == (profile, default_model, default_url)


@pytest.mark.parametrize("cfg, env, expected", [
    pytest.param("openai", "deepseek", "openai", id="profile-config-wins"),
    pytest.param(None, "deepseek", "deepseek", id="profile-env-over-default"),
    pytest.param(None, None, "generic", id="profile-default"),
])
def test_profile_priority(monkeypatch, cfg, env, expected):
    if env:
        monkeypatch.setenv("OPENAI_COMPAT_PROFILE", env)
    assert openai_compat.resolve_settings(None, None, cfg)[0] == expected
    _, params = call_profile(cfg)
    assert params["response_format"]["type"] == TABLE[expected][0]


@pytest.mark.parametrize("name, env_var", [("model", "OPENAI_MODEL"), ("base_url", "OPENAI_BASE_URL")])
def test_model_and_base_url_priority(monkeypatch, name, env_var):
    def resolve(configured):
        if name == "model":
            return openai_compat.resolve_settings(configured, None, "deepseek")[1]
        return openai_compat.resolve_settings(None, configured, "deepseek")[2]

    default = TABLE["deepseek"][4] if name == "model" else TABLE["deepseek"][5]
    assert resolve(None) == default
    monkeypatch.setenv(env_var, "from-env")
    assert resolve(None) == "from-env"
    assert resolve("from-config") == "from-config"


def test_injected_client_uses_resolved_model(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    assert call_profile("deepseek")[1]["model"] == "env-model"
    assert call_profile("deepseek", model="cfg-model")[1]["model"] == "cfg-model"


def test_unknown_profile_is_config_error(monkeypatch):
    with pytest.raises(openai_compat.OpenAICompatConfigError, match="compat_profile"):
        openai_compat.resolve_settings(None, None, "bogus")
    monkeypatch.setenv("OPENAI_COMPAT_PROFILE", "bogus")
    with pytest.raises(openai_compat.OpenAICompatConfigError, match="compat_profile"):
        openai_compat.make_transport(client=StubClient())


# ---------------------------------------------------------------- client construction (single stub point)


@pytest.fixture()
def recorded_openai_client(monkeypatch):
    """Replace openai.OpenAI with a recorder; no request is sent. Needs the llm extras installed."""
    openai = pytest.importorskip("openai", reason='install with pip install -e ".[test,llm]"')
    made: list[dict] = []

    def fake_openai(**kwargs):
        made.append(kwargs)
        return StubClient()

    monkeypatch.setattr(openai, "OpenAI", fake_openai)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test-key")
    return made


@pytest.mark.parametrize("profile", sorted(TABLE))
def test_client_construction(recorded_openai_client, profile):
    *_, default_model, default_url = TABLE[profile]
    model, transport = openai_compat.make_transport(None, 17, profile=profile)
    (kwargs,) = recorded_openai_client
    assert model == default_model
    assert kwargs["max_retries"] == 0
    assert kwargs["timeout"] == 17.0 and isinstance(kwargs["timeout"], float)
    assert kwargs.get("base_url") == default_url
    assert kwargs["api_key"] == "offline-test-key"


# ---------------------------------------------------------------- end to end through runner.run


def make_inputs(tmp_path: Path, advisor: str) -> Path:
    in_dir = tmp_path / "inputs"
    write_outputs(in_dir, generate(42))
    config = in_dir / "recon.toml"
    text = config.read_text(encoding="utf-8")
    head, sep, tail = text.partition("[advisor]")
    assert sep and "[" not in tail, "expected [advisor] as the last section of the generated config"
    config.write_text(head + "[advisor]\n" + advisor, encoding="utf-8")
    return config


def run_case(tmp_path: Path, advisor: str, transport=None) -> tuple[int, dict, str]:
    config = make_inputs(tmp_path, advisor)
    outcome: dict = {}
    err = io.StringIO()
    rc = run(config, tmp_path / "runs", tmp_path / "state", stdout=io.StringIO(), stderr=err,
             advisor_transport=transport, outcome=outcome)
    return rc, outcome, err.getvalue()


def advisor_events(state_dir: Path) -> list[tuple[str, dict]]:
    con = sqlite3.connect(state_dir / "recon.db")
    try:
        rows = con.execute("SELECT event_type, payload FROM audit_events WHERE event_type IN "
                           "('ADVISOR_SUGGESTED', 'LLM_INVALID_OUTPUT', 'LLM_ERROR') ORDER BY seq").fetchall()
    finally:
        con.close()
    return [(t, json.loads(p)) for t, p in rows]


def test_run_with_unknown_env_profile_exits_1(monkeypatch, tmp_path):
    """openai_compat in effect: the profile is resolved before any package or key check."""
    monkeypatch.setenv("OPENAI_COMPAT_PROFILE", "bogus")
    rc, outcome, err = run_case(tmp_path, 'provider = "openai_compat"\n')
    assert rc == 1, err
    assert "compat_profile" in err and "Traceback" not in err
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())


@pytest.mark.parametrize("reply", [
    pytest.param(lambda params: ("", "stop"), id="empty-content"),
    pytest.param(lambda params: (None, "stop"), id="null-content"),
    pytest.param(lambda params: (valid_answer(params)[:25], "length"), id="truncated-json"),
])
@pytest.mark.parametrize("profile", ["deepseek", "generic"])
def test_empty_or_truncated_content_is_invalid_json(tmp_path, reply, profile):
    client = StubClient(reply)
    _, transport = openai_compat.make_transport(profile=profile, client=client)
    rc, outcome, err = run_case(tmp_path, 'provider = "mock"\n', transport)
    assert rc == EXIT_OK, err
    run_dir = Path(outcome["run_dir"])
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["advisor"]
    assert summary["requested"] > 0
    assert (summary["invalid"], summary["suggested"], summary["error"]) == (summary["requested"], 0, 0)
    events = advisor_events(tmp_path / "state")
    assert len(events) == summary["requested"]
    assert {(t, p["validation"]) for t, p in events} == {("LLM_INVALID_OUTPUT", "json")}
    assert all("advice" not in p for _, p in events)
    assert len(client.calls) == summary["requested"], "no retries"
    assert all(c["response_format"]["type"] == TABLE[profile][0] for c in client.calls)
    with (run_dir / "advice.csv").open(encoding="utf-8-sig", newline="") as fh:
        assert list(csv.DictReader(fh)) == []


def test_finish_reason_length_alone_is_not_a_failure(tmp_path):
    """Ruling: finish_reason is not checked separately; complete valid JSON passes even with 'length'."""
    client = StubClient(lambda params: (valid_answer(params), "length"))
    _, transport = openai_compat.make_transport(profile="deepseek", client=client)
    rc, outcome, err = run_case(tmp_path, 'provider = "mock"\n', transport)
    assert rc == EXIT_OK, err
    summary = json.loads((Path(outcome["run_dir"]) / "summary.json").read_text(encoding="utf-8"))["advisor"]
    assert summary["requested"] > 0
    assert (summary["suggested"], summary["invalid"], summary["error"]) == (summary["requested"], 0, 0)
    assert {t for t, _ in advisor_events(tmp_path / "state")} == {"ADVISOR_SUGGESTED"}


# ---------------------------------------------------------------- openrouter profile (contract 11)

OPENROUTER_URL = "https://openrouter.ai/api/v1"
OPENROUTER_MODEL = "vendor/some-model"


def test_openrouter_request_parameters():
    model, params = call_profile("openrouter", model=OPENROUTER_MODEL)
    assert model == params["model"] == OPENROUTER_MODEL
    schema = params["response_format"]
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["name"] == "recon_advice" and schema["json_schema"]["strict"] is True
    assert set(schema["json_schema"]["schema"]["properties"]) == FIVE_KEYS
    assert params["max_tokens"] == 512 and "max_completion_tokens" not in params
    # Contract 11 (revised after the first live run): openrouter sends no temperature and no identifying headers.
    assert "temperature" not in params
    assert not {"extra_headers", "default_headers", "headers"} & params.keys()
    assert params["extra_body"] == {"provider": {"require_parameters": True}}
    assert params["messages"][0]["content"] == openai_compat.system_prompt("generic")
    assert openai_compat.request_params("openrouter", OPENROUTER_MODEL, SAMPLE_REQUEST) == params


@pytest.mark.parametrize("profile", sorted(TABLE))
def test_other_profiles_send_no_extra_body(profile):
    assert "extra_body" not in call_profile(profile)[1]


def test_openrouter_default_base_url_and_priority(monkeypatch):
    assert openai_compat.resolve_settings(OPENROUTER_MODEL, None, "openrouter") == (
        "openrouter", OPENROUTER_MODEL, OPENROUTER_URL)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://env.example/v1")
    monkeypatch.setenv("OPENAI_MODEL", "env/model")
    assert openai_compat.resolve_settings(None, None, "openrouter")[1:] == ("env/model", "https://env.example/v1")
    assert openai_compat.resolve_settings("cfg/model", "https://cfg.example/v1", "openrouter")[1:] == (
        "cfg/model", "https://cfg.example/v1")
    monkeypatch.setenv("OPENAI_COMPAT_PROFILE", "openrouter")
    assert openai_compat.resolve_settings(OPENROUTER_MODEL, None, None)[0] == "openrouter"
    assert openai_compat.resolve_settings(OPENROUTER_MODEL, None, "generic")[0] == "generic"


def test_openrouter_client_construction(recorded_openai_client):
    model, _ = openai_compat.make_transport(OPENROUTER_MODEL, 17, profile="openrouter")
    (kwargs,) = recorded_openai_client
    assert model == OPENROUTER_MODEL
    assert kwargs["base_url"] == OPENROUTER_URL and kwargs["max_retries"] == 0 and kwargs["timeout"] == 17.0


def test_openrouter_without_model_exits_1(recorded_openai_client, tmp_path):
    """No default model for openrouter: startup fails with exit 1 and no run directory; no request is sent."""
    rc, outcome, err = run_case(tmp_path, 'provider = "openai_compat"\ncompat_profile = "openrouter"\n')
    assert rc == 1, err
    assert "model" in err.lower() and "Traceback" not in err
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())


def test_openrouter_without_model_is_config_error_without_package(monkeypatch):
    """resolve_settings rejects openrouter without a model before any package import."""
    import sys
    monkeypatch.setitem(sys.modules, "openai", None)
    with pytest.raises(openai_compat.OpenAICompatConfigError, match="model"):
        openai_compat.resolve_settings(None, None, "openrouter")
