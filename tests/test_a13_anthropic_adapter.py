"""Acceptance A13 (offline unit tests): optional LLM advisor adapters (Anthropic, Gemini, OpenAI-compatible)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from recon.advisor.anthropic import DEFAULT_MODEL as ANTHROPIC_DEFAULT_MODEL, SYSTEM_PROMPT, make_transport
from recon.advisor.base import AdvisorSettings, advise, advice_json_schema
from recon.advisor.gemini import DEFAULT_MODEL as GEMINI_DEFAULT_MODEL, SYSTEM_PROMPT as GEMINI_SYSTEM_PROMPT
from recon.advisor.gemini import make_transport as make_gemini_transport
from recon.advisor.openai_compat import DEFAULT_MODEL as OPENAI_DEFAULT_MODEL, SYSTEM_PROMPT as OPENAI_SYSTEM_PROMPT
from recon.advisor.openai_compat import make_transport as make_openai_compat_transport
from recon.generate import generate, write_outputs
from recon.runner import EXIT_INPUT, run


class _FakeAPITimeoutError(Exception):
    pass


_FakeAPITimeoutError.__name__ = "APITimeoutError"


class _FakeMessages:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs)


class _FakeClient:
    def __init__(self, handler):
        self.messages = _FakeMessages(handler)


def _sample_request() -> dict:
    return {
        "prompt_version": "advisor-prompt-v1",
        "exception": {
            "exception_id": "EX-1234567890ab",
            "exception_type": "FEE_UNRECORDED",
            "layer": "ledger",
            "rule": "L2-3",
            "component_kinds": ["fee"],
            "expected_amount": None,
            "actual_amount": None,
            "diff": None,
            "proposed_adjustment_amount": "3.00",
            "local_dates": ["2026-11-05"],
            "day_gap": None,
            "candidate_scores": [],
            "customer_refs": ["CUST_0001"],
        },
        "allowed": {
            "category": ["FEE_NOT_BOOKED", "UNKNOWN"],
            "suggested_action": ["APPROVE_PROPOSED_ADJUSTMENT", "ESCALATE"],
            "confidence": ["low", "medium", "high"],
        },
    }


def test_anthropic_missing_key_or_package_fails_cleanly_as_config_error(tmp_path, monkeypatch):
    in_dir = tmp_path / "inputs"
    write_outputs(in_dir, generate(42))
    monkeypatch.setenv("RECON_ADVISOR", "anthropic")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    rc = run(in_dir / "recon.toml", tmp_path / "runs", tmp_path / "state")
    assert rc == EXIT_INPUT


def test_anthropic_transport_valid_json_and_prompt_caching():
    assert ANTHROPIC_DEFAULT_MODEL == "claude-sonnet-5-5"
    valid_json = json.dumps({
        "category": "FEE_NOT_BOOKED",
        "suggested_action": "APPROVE_PROPOSED_ADJUSTMENT",
        "confidence": "high",
        "explanation": "Processor fee group lacks a corresponding ledger expense entry.",
        "evidence_fields": ["exception_type", "proposed_adjustment_amount"],
    })
    client = _FakeClient(lambda kw: SimpleNamespace(content=[SimpleNamespace(text=valid_json)]))
    model, transport = make_transport(None, 15, client=client)
    assert model == "claude-sonnet-5-5"

    out = transport(_sample_request())
    assert out == valid_json
    assert len(client.messages.calls) == 1
    call = client.messages.calls[0]
    assert call["timeout"] == 15.0
    assert call["output_config"] == {"format": {"type": "json_schema", "schema": advice_json_schema()}}
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert call["system"][0]["text"] == SYSTEM_PROMPT


def test_anthropic_client_disables_retries(monkeypatch):
    import sys
    captured: dict = {}

    class _MockAnthropic:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=_MockAnthropic))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
    model, _ = make_transport(None, 12)
    assert model == "claude-sonnet-5-5"
    assert captured["max_retries"] == 0
    assert captured["timeout"] == 12.0


def test_anthropic_transport_invalid_json_timeout_and_error_paths():
    # Invalid JSON -> validate_response returns json failure via advise()
    from decimal import Decimal
    from recon.models import ExceptionRecord

    exc = ExceptionRecord(
        exception_id="EX-1234567890ab",
        exception_type="FEE_UNRECORDED",
        layer="ledger",
        rule="L2-3",
        component_ids=[],
        diff=None,
        candidates=[],
        proposed_adjustment={"amount": "3.00"},
        detail={},
    )
    settings = AdvisorSettings("anthropic", "claude-sonnet-4-5-20250929", False)

    bad_client = _FakeClient(lambda kw: SimpleNamespace(content=[SimpleNamespace(text="{not-json")]))
    _, bad_transport = make_transport(client=bad_client)
    r_bad = advise([exc], {}, settings, bad_transport, lambda d: f"{d:.2f}")
    assert r_bad.results[0].event_type == "LLM_INVALID_OUTPUT"
    assert r_bad.results[0].payload["validation"] == "json"

    timeout_client = _FakeClient(lambda kw: (_ for _ in ()).throw(_FakeAPITimeoutError("timed out")))
    _, timeout_transport = make_transport(client=timeout_client)
    r_to = advise([exc], {}, settings, timeout_transport, lambda d: f"{d:.2f}")
    assert r_to.results[0].event_type == "LLM_ERROR"
    assert r_to.results[0].payload["validation"] == "timeout"

    err_client = _FakeClient(lambda kw: (_ for _ in ()).throw(RuntimeError("upstream 500")))
    _, err_transport = make_transport(client=err_client)
    r_err = advise([exc], {}, settings, err_transport, lambda d: f"{d:.2f}")
    assert r_err.results[0].event_type == "LLM_ERROR"
    assert r_err.results[0].payload["validation"] == "error:RuntimeError"


class _FakeInteractions:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs)


class _FakeGeminiClient:
    def __init__(self, handler):
        self.interactions = _FakeInteractions(handler)


def test_gemini_missing_key_or_package_fails_cleanly_as_config_error(tmp_path, monkeypatch):
    in_dir = tmp_path / "inputs"
    write_outputs(in_dir, generate(42))
    monkeypatch.setenv("RECON_ADVISOR", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    rc = run(in_dir / "recon.toml", tmp_path / "runs", tmp_path / "state")
    assert rc == EXIT_INPUT


def test_gemini_transport_structured_output_store_false_and_error_paths():
    from recon.models import ExceptionRecord

    assert GEMINI_DEFAULT_MODEL == "gemini-4-hydrogen"
    valid_json = json.dumps({
        "category": "FEE_NOT_BOOKED",
        "suggested_action": "APPROVE_PROPOSED_ADJUSTMENT",
        "confidence": "high",
        "explanation": "Processor fee group lacks a corresponding ledger expense entry.",
        "evidence_fields": ["exception_type", "proposed_adjustment_amount"],
    })
    client = _FakeGeminiClient(lambda kw: SimpleNamespace(outputs=[SimpleNamespace(text=valid_json)]))
    model, transport = make_gemini_transport(None, 18, client=client)
    assert model == "gemini-4-hydrogen"

    out = transport(_sample_request())
    assert out == valid_json
    assert len(client.interactions.calls) == 1
    call = client.interactions.calls[0]
    assert call["model"] == "gemini-4-hydrogen"
    assert call["store"] is False
    assert call["timeout"] == 18.0
    assert call["response_format"] == advice_json_schema()
    assert call["system_instruction"] == GEMINI_SYSTEM_PROMPT

    exc = ExceptionRecord(
        exception_id="EX-1234567890ab",
        exception_type="FEE_UNRECORDED",
        layer="ledger",
        rule="L2-3",
        component_ids=[],
        diff=None,
        candidates=[],
        proposed_adjustment={"amount": "3.00"},
        detail={},
    )
    settings = AdvisorSettings("gemini", "gemini-4-hydrogen", False)

    bad_client = _FakeGeminiClient(lambda kw: SimpleNamespace(outputs=[SimpleNamespace(text="not-json")]))
    _, bad_t = make_gemini_transport(client=bad_client)
    r_bad = advise([exc], {}, settings, bad_t, lambda d: f"{d:.2f}")
    assert r_bad.results[0].event_type == "LLM_INVALID_OUTPUT"
    assert r_bad.results[0].payload["validation"] == "json"

    timeout_client = _FakeGeminiClient(lambda kw: (_ for _ in ()).throw(_FakeAPITimeoutError("timed out")))
    _, to_t = make_gemini_transport(client=timeout_client)
    r_to = advise([exc], {}, settings, to_t, lambda d: f"{d:.2f}")
    assert r_to.results[0].event_type == "LLM_ERROR"
    assert r_to.results[0].payload["validation"] == "timeout"

    # Also verify google-genai >= 3.0 Interaction.output_text convenience property
    v3_client = _FakeGeminiClient(lambda kw: SimpleNamespace(output_text=valid_json))
    _, v3_t = make_gemini_transport(client=v3_client)
    assert v3_t(_sample_request()) == valid_json


class _FakeCompletions:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs)


class _FakeOpenAIClient:
    def __init__(self, handler):
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


def test_openai_compat_missing_key_or_package_fails_cleanly_as_config_error(tmp_path, monkeypatch):
    in_dir = tmp_path / "inputs"
    write_outputs(in_dir, generate(42))
    monkeypatch.setenv("RECON_ADVISOR", "openai_compat")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    rc = run(in_dir / "recon.toml", tmp_path / "runs", tmp_path / "state")
    assert rc == EXIT_INPUT


def test_openai_compat_transport_structured_output_and_error_paths():
    from recon.models import ExceptionRecord

    valid_json = json.dumps({
        "category": "FEE_NOT_BOOKED",
        "suggested_action": "APPROVE_PROPOSED_ADJUSTMENT",
        "confidence": "high",
        "explanation": "Processor fee group lacks a corresponding ledger expense entry.",
        "evidence_fields": ["exception_type", "proposed_adjustment_amount"],
    })
    resp_obj = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=valid_json))])
    client = _FakeOpenAIClient(lambda kw: resp_obj)
    model, transport = make_openai_compat_transport("deepseek-chat", 15, client=client)
    assert model == "deepseek-chat"
    assert OPENAI_DEFAULT_MODEL

    out = transport(_sample_request())
    assert out == valid_json
    call = client.chat.completions.calls[0]
    assert call["model"] == "deepseek-chat"
    assert call["response_format"]["type"] == "json_schema"
    assert call["response_format"]["json_schema"]["strict"] is True
    assert call["response_format"]["json_schema"]["schema"] == advice_json_schema()
    assert call["messages"][0] == {"role": "system", "content": OPENAI_SYSTEM_PROMPT}

    exc = ExceptionRecord(
        exception_id="EX-1234567890ab",
        exception_type="FEE_UNRECORDED",
        layer="ledger",
        rule="L2-3",
        component_ids=[],
        diff=None,
        candidates=[],
        proposed_adjustment={"amount": "3.00"},
        detail={},
    )
    settings = AdvisorSettings("openai_compat", "deepseek-chat", False)

    timeout_client = _FakeOpenAIClient(lambda kw: (_ for _ in ()).throw(_FakeAPITimeoutError("timed out")))
    _, to_t = make_openai_compat_transport(client=timeout_client)
    r_to = advise([exc], {}, settings, to_t, lambda d: f"{d:.2f}")
    assert r_to.results[0].event_type == "LLM_ERROR"
    assert r_to.results[0].payload["validation"] == "timeout"
