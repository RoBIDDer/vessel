"""optional image checks, PNG bytes and isolated maintenance billing."""

from __future__ import annotations

import base64
from dataclasses import replace
import json
from pathlib import Path
import struct
import zlib

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW
from tests.fakes import FakeProvider
from tests.fakes.images import FakeImageProvider, KEY, PNG
from tests.fakes.transport import FakeTransport, response
from tests.test_check import check_payload
from tests.test_config import sample, save
from tests.test_image_protocols import image_settings
from tests.test_providers import FICTIONAL_KEY, PROTOCOLS, settings
from vessel.config import InstanceConfig
from vessel.core.state import atomic_write
from vessel.providers import build_provider
from vessel.types import ChatResult, ImageError, ImageResult, Json, ProviderError, ToolSpec


def maintenance(directory: Path) -> list[Json]:
    return [json.loads(line) for line in (directory / "maintenance.jsonl").read_text(encoding="utf-8").splitlines()]


def test_check_png_has_valid_chunks_dimensions_crc_and_all_red_pixels() -> None:
    image = entry.check_image_png()
    assert image[:8] == b"\x89PNG\r\n\x1a\n"
    offset = 8
    chunks: dict[bytes, bytes] = {}
    while offset < len(image):
        length = struct.unpack(">I", image[offset:offset + 4])[0]
        kind = image[offset + 4:offset + 8]
        data = image[offset + 8:offset + 8 + length]
        crc = struct.unpack(">I", image[offset + 8 + length:offset + 12 + length])[0]
        assert crc == zlib.crc32(kind + data)
        chunks[kind] = data
        offset += length + 12
    assert offset == len(image) and chunks[b"IEND"] == b""
    assert struct.unpack(">IIBBBBB", chunks[b"IHDR"]) == (16, 16, 8, 2, 0, 0, 0)
    assert zlib.decompress(chunks[b"IDAT"]) == (b"\0" + b"\xff\0\0" * 16) * 16


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_model_check_then_vision_native_format_and_maintenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              capsys: pytest.CaptureFixture[str],
                                                              config: InstanceConfig, protocol: str) -> None:
    first = check_payload(protocol)
    if protocol == "openai_chat":
        first["choices"][0]["message"]["reasoning_content"] = "opaque thinking"
    transport = FakeTransport([response(first), response(check_payload(protocol, tool=False)),
                               response(check_payload(protocol, tool=False))])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    selected = replace(config, provider=settings(protocol))
    provider = build_provider(selected.provider, transport)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.check_instance(selected, tmp_path, skip_model=False, skip_memory=True, skip_platform=True) == 0
    assert len(transport.calls) == 3 and not transport.responses
    encoded = base64.b64encode(entry.check_image_png()).decode("ascii")
    body = transport.body()
    assert "tools" not in body
    text = "What is the main color of this image?"
    if protocol == "openai_chat":
        assert transport.body(1)["messages"][-2]["reasoning_content"] == "opaque thinking"
        assert body["max_tokens"] == selected.provider["max_tokens"]
        assert body["messages"][0] == {"role": "system", "content": "Answer with one English word."}
        assert body["messages"][1]["content"] == [{"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}}]
    elif protocol == "openai_responses":
        assert body["max_output_tokens"] == selected.provider["max_tokens"] and body["instructions"] == "Answer with one English word."
        assert body["input"][0]["content"] == [{"type": "input_text", "text": text},
            {"type": "input_image", "image_url": "data:image/png;base64," + encoded}]
    elif protocol == "anthropic_messages":
        assert body["max_tokens"] == selected.provider["max_tokens"] and body["system"][0]["text"] == "Answer with one English word."
        assert body["messages"][0]["content"] == [{"type": "text", "text": text},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}}]
    else:
        assert body["generationConfig"] == {"maxOutputTokens": selected.provider["max_tokens"]}
        assert body["systemInstruction"]["parts"] == [{"text": "Answer with one English word."}]
        assert body["contents"][0]["parts"] == [{"text": text}, {"inline_data": {"mime_type": "image/png", "data": encoded}}]
    assert [item["usd"] for item in maintenance(tmp_path)] == [0.01, 0.02, 0.02]
    assert all(item["category"] == "check_model" for item in maintenance(tmp_path))
    output = capsys.readouterr().out
    assert "Image input: passed (answer: OK)" in output and FICTIONAL_KEY not in output and "opaque thinking" not in output
    assert not (tmp_path / "state.json").exists() and not (tmp_path / "drawings.json").exists()


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("skip_replay", [False, True])
@pytest.mark.parametrize("configured_tokens", [2048, 8192])
def test_configured_tokens_apply_to_all_check_requests_and_estimates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                    config: InstanceConfig, protocol: str,
                                                                    skip_replay: bool, configured_tokens: int) -> None:
    selected = replace(config, provider={**settings(protocol), "max_tokens": configured_tokens})
    replies = [check_payload(protocol, tool=not skip_replay)]
    if not skip_replay:
        replies.append(check_payload(protocol, tool=False))
    replies.append(check_payload(protocol, tool=False))
    for data in replies:
        data.pop("usageMetadata" if protocol == "gemini" else "usage")
    transport = FakeTransport([response(data) for data in replies])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    provider = build_provider(selected.provider, transport)
    estimate = provider.estimate_max_cost
    estimates: list[tuple[int, float, float]] = []

    def estimated(messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
        amount = estimate(messages, tools, max_tokens)
        estimates.append((max_tokens, amount, estimate(messages, tools, 16)))
        return amount

    monkeypatch.setattr(provider, "estimate_max_cost", estimated)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.check_instance(selected, tmp_path, skip_model=False, skip_memory=True,
                                skip_platform=True, skip_replay=skip_replay) == 0
    expected_calls = 2 if skip_replay else 3
    assert len(transport.calls) == len(estimates) == expected_calls and not transport.responses
    for index in range(expected_calls):
        body = transport.body(index)
        if protocol == "gemini":
            assert body["generationConfig"]["maxOutputTokens"] == configured_tokens
        else:
            key = "max_output_tokens" if protocol == "openai_responses" else "max_tokens"
            assert body[key] == configured_tokens
    for tokens, amount, baseline in estimates:
        assert tokens == configured_tokens
        assert amount == pytest.approx(baseline + (configured_tokens - 16) * selected.provider["prices"]["out_per_mtok"] / 1e6)
        assert amount > baseline
    assert [item["usd"] for item in maintenance(tmp_path)] == pytest.approx([amount for _, amount, _ in estimates])


@pytest.mark.parametrize("reply,amount,success", [(ChatResult(text="red", cost_usd=0.03), 0.03, True),
    (ChatResult(text="r" * 100), 0.2, True), (ChatResult(), 0.2, False), (ChatResult(text="  "), 0.2, False),
    (ProviderError("auth"), 0, False), (ProviderError("unknown"), 0.2, False), (RuntimeError(KEY), 0.2, False)])
def test_vision_response_failure_and_billing(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                             config: InstanceConfig,
                                             reply: ChatResult | Exception, amount: float, success: bool) -> None:
    provider = FakeProvider([reply], estimate=0.2)
    assert entry.check_image(provider, config, tmp_path, NOW) == success
    assert maintenance(tmp_path)[0]["usd"] == amount
    output = capsys.readouterr().out
    assert ("Image input: passed" if success else "Image input: failed") in output and KEY not in output
    if success and isinstance(reply, ChatResult) and len(reply.text) > 40:
        assert "r" * 40 in output
    assert "r" * 41 not in output
    messages, tools, max_tokens = provider.calls[0]
    assert not tools and max_tokens == config.provider["max_tokens"] and messages[1]["content"][1]["mime"] == "image/png"


@pytest.mark.parametrize("flag,expected_calls", [("--skip-image", 1), ("--skip-model", 0)])
def test_skip_flags_do_not_call_vision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       config: InstanceConfig, flag: str, expected_calls: int) -> None:
    provider = FakeProvider([ChatResult(text="OK")])
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, data_dir=str(tmp_path / "data")))
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-memory", "--skip-platform", flag]) == 0
    assert len(provider.calls) == expected_calls


def test_failed_model_check_does_not_call_vision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                config: InstanceConfig) -> None:
    provider = FakeProvider([ProviderError("rejected"), ChatResult(text="red")])
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.check_instance(config, tmp_path, skip_model=False, skip_memory=True, skip_platform=True) == 1
    assert len(provider.calls) == 1


def test_skip_replay_still_checks_vision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: InstanceConfig) -> None:
    provider = FakeProvider([ChatResult(text="OK"), ChatResult(text="red")])
    monkeypatch.setattr(entry, "load_config", lambda path: replace(config, data_dir=str(tmp_path / "data")))
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-memory", "--skip-platform", "--skip-replay"]) == 0
    assert len(provider.calls) == 2 and all(not call[1] and call[2] == config.provider["max_tokens"] for call in provider.calls)
    assert isinstance(provider.calls[1][0][1]["content"], list)


@pytest.mark.parametrize("result,expected,passed", [(ImageResult(PNG, "image/png", 0.03), 0.03, True),
    (ImageResult(PNG, "image/png"), 0.02, True), (ImageError(200, "filtered", cost_usd=0.04), 0.04, False),
    (ImageError(429, KEY), 0, False), (ImageError(None, KEY, kind="unknown"), 0, False)])
def test_draw_each_model_with_first_option_maintenance_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                           capsys: pytest.CaptureFixture[str], config: InstanceConfig,
                                                           result: ImageResult | ImageError,
                                                           expected: float, passed: bool) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    first = image_settings("openai_images")
    second = image_settings("gemini_images")
    first["options"].append({"price_per_image": 0.9})
    selected = replace(config, data_dir=str(tmp_path / "data"), images={"models": {"paint": first, "canvas": second}})
    fakes = {"paint": FakeImageProvider(result), "canvas": FakeImageProvider()}
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_image_provider", lambda name, settings: fakes[name])
    data_dir = tmp_path / "data"
    atomic_write(data_dir / "state.json", "sentinel state\n")
    atomic_write(data_dir / "drawings.json", "sentinel drawings\n")
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory", "--skip-platform", "--draw"]) == (0 if passed else 1)
    assert [item["usd"] for item in maintenance(data_dir)] == [expected, 0.025]
    assert all(item["category"] == "check_draw" for item in maintenance(data_dir))
    for name, fake in fakes.items():
        assert fake.calls == [("A small red circle on a white background.", [], selected.images["models"][name]["options"][0])]
    output = capsys.readouterr().out
    if passed:
        assert f"Drawing paint: passed image/png {len(PNG)} bytes cost=" in output
    else:
        assert f"Drawing paint: failed HTTP {result.status if result.status is not None else 'unavailable'}" in output
    assert "Drawing canvas: passed" in output and KEY not in output
    assert (data_dir / "state.json").read_text(encoding="utf-8") == "sentinel state\n"
    assert (data_dir / "drawings.json").read_text(encoding="utf-8") == "sentinel drawings\n"
    assert sorted(path.name for path in data_dir.iterdir()) == ["drawings.json", "maintenance.jsonl", "state.json"]


@pytest.mark.parametrize("draw", [False, True])
def test_image_secret_checked_only_on_draw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str], draw: bool) -> None:
    monkeypatch.delenv("EXAMPLE_IMAGE_KEY", raising=False)
    data = sample()
    data["images"] = {"models": {"paint": image_settings("openai_images")}}
    save(tmp_path, data)
    monkeypatch.setattr(entry, "build_provider", lambda config: FakeProvider([ChatResult(text="OK"), ChatResult(text="red")]))
    args = ["check", "--instance", str(tmp_path), "--skip-memory", "--skip-platform"]
    if draw:
        args.append("--draw")
    assert entry.main(args) == (2 if draw else 0)
    output = capsys.readouterr().out
    assert ("EXAMPLE_IMAGE_KEY" in output) == draw
    assert not (tmp_path / "data/state.json").exists()


def test_draw_default_off_and_empty_models_are_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Image provider must not be constructed")

    monkeypatch.setattr(entry, "build_image_provider", unexpected)
    assert entry.check_instance(config, tmp_path, skip_model=True, skip_memory=True, skip_platform=True) == 0
    assert "Drawing" not in capsys.readouterr().out
    assert entry.check_instance(config, tmp_path, skip_model=True, skip_memory=True, skip_platform=True, draw=True) == 0
    assert "Drawing: no image models configured" in capsys.readouterr().out
    assert not (tmp_path / "maintenance.jsonl").exists()
