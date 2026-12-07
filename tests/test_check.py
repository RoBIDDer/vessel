from __future__ import annotations

from dataclasses import replace
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import logging

import pytest

import vessel.__main__ as entry
from tests.fakes import FakeMemory, FakeProvider
from tests.conftest import NOW
from tests.fakes.transport import FakeTransport, response
from tests.test_config import sample, save
from tests.test_providers import FICTIONAL_KEY, PROTOCOLS, payload, settings
from vessel.config import InstanceConfig
from vessel.core.state import DataLock, atomic_write
from vessel.memory.openviking import OpenVikingMemory
from vessel.http import HttpResponse, TransportError
from vessel.providers import build_provider
from vessel.types import ChatResult, Json, ProviderError, ToolCall, ToolSpec, Usage


def check_payload(protocol: str, *, tool: bool = True) -> Json:
    data = payload(protocol)
    if protocol == "openai_chat":
        message = data["choices"][0]["message"]
        message["tool_calls"][0]["function"].update(name="check_echo", arguments='{"text": "ok"}')
        if not tool:
            del message["tool_calls"]
    elif protocol == "openai_responses":
        data["output"][-1].update(name="check_echo", arguments='{"text": "ok"}')
        if not tool:
            data["output"].pop()
    elif protocol == "anthropic_messages":
        data["content"][-1].update(name="check_echo", input={"text": "ok"})
        if not tool:
            data["content"].pop()
    else:
        parts = data["candidates"][0]["content"]["parts"]
        parts[-1]["functionCall"].update(name="check_echo", args={"text": "ok"})
        if not tool:
            parts.pop()
    data["usageMetadata" if protocol == "gemini" else "usage"] = {"cost": 0.01 if tool else 0.02}
    return data


def test_check_uses_fakes_and_records_only_maintenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    data_dir = tmp_path / "data"
    atomic_write(data_dir / "state.json", "sentinel state\n")
    selected = replace(config, data_dir=str(data_dir), memory={"kind": "fake"})
    provider = FakeProvider([ChatResult(usage=Usage(2, 1, 0, 0), cost_usd=0.0001, cost_source="vendor")])
    backend = FakeMemory({"public/unrelated.md": "private-marker-not-to-print"})
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    monkeypatch.setattr(entry, "build_memory", lambda config, data_dir: backend)
    with DataLock(data_dir):
        assert entry.main(["check", "--skip-image", "--instance", str(tmp_path)]) == 0
    messages, tools, tokens = provider.calls[0]
    assert "check_echo" in messages[0]["content"] and '"ok"' in messages[1]["content"]
    assert [tool.name for tool in tools] == ["check_echo"] and tokens == selected.provider["max_tokens"]
    assert len(provider.calls) == 1
    records = [json.loads(line) for line in (data_dir / "maintenance.jsonl").read_text(encoding="utf-8").splitlines()]
    assert records[0]["category"] == "check_model" and records[0]["usd"] == 0.0001
    assert (data_dir / "state.json").read_text(encoding="utf-8") == "sentinel state\n"
    output = capsys.readouterr().out
    assert "Memory: confirmed" in output and "cost_source=vendor" in output and "private-marker-not-to-print" not in output
    assert "Replay: not verified (the model made no tool call)" in output


def test_check_missing_secrets_lists_all_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    data = sample()
    data["provider"] = settings("openai_chat")
    data["memory"] = {"kind": "openviking", "url": "https://ov.example.invalid", "root_uri": "viking://user/example/memories/example/",
                      "api_key_env": "EXAMPLE_OV_KEY"}
    save(tmp_path, data)
    for name in ("EXAMPLE_LLM_KEY", "EXAMPLE_OV_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path)]) == 2
    output = capsys.readouterr().out
    assert "EXAMPLE_LLM_KEY" in output and "EXAMPLE_OV_KEY" in output and FICTIONAL_KEY not in output
    assert not (tmp_path / "data").exists()


def test_check_unconfirmed_memory_fails_without_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    selected = replace(config, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_memory", lambda config, data_dir: FakeMemory(unconfirmed=1))
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-model"]) == 1
    assert "Memory: not confirmed" in capsys.readouterr().out
    assert not (tmp_path / "data/state.json").exists() and not (tmp_path / "data/.vessel.lock").exists()


def test_check_missing_search_hit_is_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    backend = FakeMemory()
    monkeypatch.setattr(backend, "search", lambda query, prefixes: [])
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, data_dir=str(tmp_path / "data")))
    monkeypatch.setattr(entry, "build_memory", lambda config, data_dir: backend)
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-model"]) == 0
    assert "Search: the index may not be updated yet" in capsys.readouterr().out


def test_check_protocol_transport_and_append_only_costs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    selected = replace(config, provider=settings("openai_responses"), data_dir=str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    transport = FakeTransport([response(payload("openai_responses")), response(payload("openai_responses"))])
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: build_provider(config, transport))
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory", "--skip-replay"]) == 0
    first = (tmp_path / "data/maintenance.jsonl").read_bytes()
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory", "--skip-replay"]) == 0
    assert (tmp_path / "data/maintenance.jsonl").read_bytes().startswith(first)
    assert len((tmp_path / "data/maintenance.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert not (tmp_path / "data/state.json").exists()
    output = capsys.readouterr().out
    assert FICTIONAL_KEY not in output and "Replay: skipped" in output
    assert len(transport.calls) == 2
    assert transport.body()["max_output_tokens"] == selected.provider["max_tokens"] and "tools" not in transport.body()


def test_check_openviking_wiring_uses_only_fake_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return NOW

    root = "viking://user/example/memories/example/"
    text = f"vessel check {NOW.isoformat()}"
    selected = replace(config, data_dir=str(tmp_path / "data"), memory={"kind": "openviking",
        "url": "https://ov.example.invalid", "root_uri": root, "api_key_env": "EXAMPLE_OV_KEY"})
    transport = FakeTransport([response({"status": "ok"}), response({"status": "ok", "result": text}),
        response({"status": "ok", "result": text}), response({"ok": True, "result": [
            {"uri": root + "public/vessel-check.md", "isDir": False}]}),
        response({"status": "ok", "result": {"memories": [
            {"uri": root + "public/vessel-check.md", "abstract": "private-marker-not-to-print"}]}}),
        response({"status": "ok", "result": text}),
        response({"status": "ok", "result": {"matches": []}})])
    monkeypatch.setenv("EXAMPLE_OV_KEY", FICTIONAL_KEY)
    monkeypatch.setattr(entry, "datetime", FixedDateTime)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "OpenVikingMemory", lambda config, key: OpenVikingMemory(config, key, transport))
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-model"]) == 0
    assert len(transport.calls) == 7 and not transport.responses
    assert "defer_processing" not in transport.body(0)
    output = capsys.readouterr().out
    assert "Memory: confirmed" in output and "Search: found the check file" in output
    assert FICTIONAL_KEY not in output and "private-marker-not-to-print" not in output
    assert not (tmp_path / "data").exists()


def test_run_missing_secret_has_name_and_no_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                caplog: pytest.LogCaptureFixture, config: InstanceConfig) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.delenv("EXAMPLE_LLM_KEY", raising=False)
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, provider=settings("openai_chat"), data_dir=str(tmp_path / "data")))
    assert entry.main(["run", "--instance", str(tmp_path), "--once"]) == 1
    assert "EXAMPLE_LLM_KEY" in caplog.text and FICTIONAL_KEY not in caplog.text
    assert not (tmp_path / "data").exists()


def test_run_accepts_missing_documents(tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, data_dir=str(tmp_path / "data")))
    assert entry.main(["run", "--instance", str(tmp_path), "--once", "--dry-run"]) == 0
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("kind,amount", [("auth", 0), ("rejected", 0), ("rate_limited", 0), ("unknown", 0.2)])
def test_check_model_failure_is_sanitized_and_unknown_is_reserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               capsys: pytest.CaptureFixture[str], config: InstanceConfig,
                                                               kind: str, amount: float) -> None:
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, data_dir=str(tmp_path / "data")))
    monkeypatch.setattr(entry, "build_provider", lambda config: FakeProvider([ProviderError(kind)], estimate=0.2))
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory"]) == 1
    path = tmp_path / "data/maintenance.jsonl"
    assert json.loads(path.read_text(encoding="utf-8"))["usd"] == amount
    assert FICTIONAL_KEY not in capsys.readouterr().out


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_check_tool_roundtrip_replays_native_data_and_bills_each_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                    capsys: pytest.CaptureFixture[str],
                                                                    config: InstanceConfig, protocol: str) -> None:
    selected = replace(config, provider=settings(protocol), data_dir=str(tmp_path / "data"))
    first = check_payload(protocol)
    transport = FakeTransport([response(first), response(check_payload(protocol, tool=False))])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    provider = build_provider(selected.provider, transport)
    estimates: list[tuple[list[Json], list[ToolSpec], int]] = []
    estimate = provider.estimate_max_cost

    def estimated(messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
        estimates.append((deepcopy(messages), list(tools), max_tokens))
        return estimate(messages, tools, max_tokens)

    monkeypatch.setattr(provider, "estimate_max_cost", estimated)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory"]) == 0
    assert len(transport.calls) == 2 and not transport.responses
    assert len(estimates) == 2 and all(item[2] == selected.provider["max_tokens"] for item in estimates)
    assert all([tool.name for tool in item[1]] == ["check_echo"] for item in estimates)
    assistant = estimates[1][0][-2]
    assert assistant["tool_calls"][0]["name"] == "check_echo"
    assert json.loads(estimates[1][0][-1]["content"]) == {"echo": "ok"}
    first_body, second_body = transport.body(0), transport.body(1)
    if protocol == "openai_chat":
        assert assistant["provider_state"] is None
        assert first_body["max_tokens"] == second_body["max_tokens"] == selected.provider["max_tokens"]
        assert first_body["tools"][0]["function"]["name"] == "check_echo"
        assert second_body["messages"][-2]["tool_calls"][0]["function"] == {"name": "check_echo", "arguments": '{"text": "ok"}'}
        tool_result = second_body["messages"][-1]
        assert tool_result["role"] == "tool" and tool_result["tool_call_id"] == "c1"
        assert json.loads(tool_result["content"]) == {"echo": "ok"}
    elif protocol == "openai_responses":
        assert first_body["max_output_tokens"] == second_body["max_output_tokens"] == selected.provider["max_tokens"]
        assert first_body["tools"][0]["name"] == "check_echo"
        assert first_body["store"] is False and second_body["store"] is False
        assert assistant["provider_state"] == {"protocol": protocol, "data": first["output"]}
        assert second_body["input"][1:-1] == first["output"]
        assert second_body["input"][-1]["type"] == "function_call_output"
        assert second_body["input"][-1]["call_id"] == "c1"
        assert json.loads(second_body["input"][-1]["output"]) == {"echo": "ok"}
    elif protocol == "anthropic_messages":
        assert first_body["max_tokens"] == second_body["max_tokens"] == selected.provider["max_tokens"]
        assert first_body["tools"][0]["name"] == "check_echo"
        assert assistant["provider_state"] == {"protocol": protocol, "data": first["content"]}
        assert second_body["messages"][1]["content"] == first["content"]
        tool_result = second_body["messages"][-1]["content"][0]
        assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "c1"
        assert json.loads(tool_result["content"]) == {"echo": "ok"}
    else:
        assert first_body["generationConfig"] == second_body["generationConfig"] == {"maxOutputTokens": selected.provider["max_tokens"]}
        assert first_body["tools"][0]["functionDeclarations"][0]["name"] == "check_echo"
        parts = first["candidates"][0]["content"]["parts"]
        assert assistant["provider_state"] == {"protocol": protocol, "data": parts}
        assert second_body["contents"][1]["parts"] == parts
        tool_result = second_body["contents"][-1]["parts"][0]["functionResponse"]
        assert tool_result["name"] == "check_echo" and tool_result["id"] == "c1"
        assert json.loads(tool_result["response"]["result"]) == {"echo": "ok"}
    records = [json.loads(line) for line in (tmp_path / "data/maintenance.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [item["usd"] for item in records] == [0.01, 0.02]
    assert all(item["category"] == "check_model" for item in records)
    assert not (tmp_path / "data/state.json").exists() and not (tmp_path / "data/.vessel.lock").exists()
    output = capsys.readouterr().out
    assert "Replay: passed" in output
    assert all(marker not in output for marker in (FICTIONAL_KEY, "opaque-example", "example-signature", "hidden example"))


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_check_no_tool_call_leaves_replay_unverified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str], config: InstanceConfig,
                                                    protocol: str) -> None:
    selected = replace(config, provider=settings(protocol), data_dir=str(tmp_path / "data"))
    transport = FakeTransport([response(check_payload(protocol, tool=False))])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: build_provider(config, transport))
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory"]) == 0
    assert len(transport.calls) == 1 and not transport.responses
    assert "Replay: not verified (the model made no tool call)" in capsys.readouterr().out
    assert len((tmp_path / "data/maintenance.jsonl").read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("failure,known", [(response({"error": FICTIONAL_KEY}, 400), True),
                                        (TransportError(FICTIONAL_KEY), False), (RuntimeError(FICTIONAL_KEY), False)])
def test_check_replay_failure_sets_exit_code_and_records_costs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str], config: InstanceConfig,
                                                              protocol: str, failure: HttpResponse | Exception, known: bool) -> None:
    selected = replace(config, provider=settings(protocol), data_dir=str(tmp_path / "data"))
    transport = FakeTransport([response(check_payload(protocol)), failure])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    provider = build_provider(selected.provider, transport)
    monkeypatch.setattr(provider, "estimate_max_cost", lambda messages, tools, max_tokens: 0.2)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory"]) == 1
    assert len(transport.calls) == 2 and not transport.responses
    records = [json.loads(line) for line in (tmp_path / "data/maintenance.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [item["usd"] for item in records] == [0.01, 0 if known else 0.2]
    output = capsys.readouterr().out
    assert "Replay: failed" in output and "Replay: passed" not in output and FICTIONAL_KEY not in output
    assert not (tmp_path / "data/state.json").exists()


def test_check_unknown_cost_reserves_both_turns_with_full_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               config: InstanceConfig) -> None:
    state = {"protocol": "example", "data": [{"signature": "opaque-example"}]}
    provider = FakeProvider([ChatResult(tool_calls=(ToolCall("c1", "check_echo", {"text": "ok"}),), provider_state=state),
                             ChatResult()], estimate=0.2)
    selected = replace(config, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory"]) == 0
    assert len(provider.calls) == 2 and all(call[2] == selected.provider["max_tokens"] for call in provider.calls)
    assert provider.calls[1][0][-2]["provider_state"] == state
    assert [json.loads(line)["usd"] for line in (tmp_path / "data/maintenance.jsonl").read_text(encoding="utf-8").splitlines()] == [0.2, 0.2]


@pytest.mark.parametrize("call", [ToolCall("c1", "other_tool", {"text": "ok"}),
                                ToolCall("c1", "check_echo", "[bad"), ToolCall("c1", "check_echo", {"text": "wrong"})])
def test_check_invalid_echo_call_fails_without_running_arbitrary_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                     capsys: pytest.CaptureFixture[str],
                                                                     config: InstanceConfig, call: ToolCall) -> None:
    provider = FakeProvider([ChatResult(tool_calls=(call,), cost_usd=0.01)])
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, data_dir=str(tmp_path / "data")))
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.main(["check", "--skip-image", "--instance", str(tmp_path), "--skip-memory"]) == 1
    assert len(provider.calls) == 1 and "Replay: failed (invalid tool call)" in capsys.readouterr().out
