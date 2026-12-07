"""image protocols, usage settlement and shared vendor failures without sockets."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone

import pytest
import yaml

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.images import KEY, PNG, settings
from tests.fakes.transport import FakeTransport, response
from tests.test_config import sample
from tests.test_sessions import reply
from vessel.config import ConfigError, InstanceConfig, images_config, load_config
from vessel.http import HttpResponse, TransportError
from vessel.images import build_image_provider
from vessel.images.gemini import GeminiImageProvider
from vessel.images.openai import OpenAIImageProvider
from vessel.images.xai import XaiImageProvider
from vessel.types import ChatResult, ImageData, ImageError, ImageResult, Json

ENCODED = base64.b64encode(PNG).decode("ascii")
PROTOCOLS = ["xai_images", "openai_images", "gemini_images"]
PRICES = {"in_per_mtok": 2, "out_per_mtok": 8, "image_in_per_mtok": 3}


def image_settings(protocol: str, **changes: object) -> Json:
    option = ({"aspect_ratio": "1:1", "image_size": "1K", "price_per_image": 0.02}
              if protocol == "gemini_images" else {"quality": "low", "price_per_image": 0.02})
    return settings(protocol=protocol, options=[option], **changes)


def image_payload(protocol: str, *, usage: bool = False) -> Json:
    if protocol == "gemini_images":
        result = {"candidates": [{"content": {"parts": [{"inlineData": {"data": ENCODED, "mimeType": "image/png"}}]}}]}
        counters = {"promptTokenCount": 1000, "candidatesTokenCount": 200, "thoughtsTokenCount": 50}
    else:
        result = {"data": [{"b64_json": ENCODED}]}
        counters = {"input_tokens": 1000, "input_tokens_details": {"image_tokens": 400}, "output_tokens": 200}
    if usage:
        result["usageMetadata" if protocol == "gemini_images" else "usage"] = counters
    return result


@pytest.mark.parametrize("protocol,implementation", [("xai_images", XaiImageProvider),
    ("openai_images", OpenAIImageProvider), ("gemini_images", GeminiImageProvider)])
def test_load_all_image_protocols_and_factory(protocol: str, implementation: type) -> None:
    raw = sample()
    raw["images"] = {"models": {"paint": image_settings(protocol, token_prices=PRICES)}}
    config = load_config(text=yaml.safe_dump(raw))
    configured = config.images["models"]["paint"]
    provider = build_image_provider("paint", configured, {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([]))
    assert isinstance(provider, implementation) and KEY not in repr(config)
    with pytest.raises(ConfigError, match="EXAMPLE_IMAGE_KEY"):
        build_image_provider("paint", configured, {}, transport=FakeTransport([]))


@pytest.mark.parametrize("prices", [{}, {"in_per_mtok": 1}, {"out_per_mtok": 2},
    {"in_per_mtok": -1, "out_per_mtok": 2}, {"in_per_mtok": 1, "out_per_mtok": "2"},
    {"in_per_mtok": True, "out_per_mtok": 1}, {"in_per_mtok": float("nan"), "out_per_mtok": 1},
    {**PRICES, "image_in_per_mtok": -1}, {**PRICES, "image_in_per_mtok": "3"},
    {**PRICES, "unknown": 1}, None, []])
def test_invalid_image_token_prices(prices: object) -> None:
    with pytest.raises(ConfigError):
        images_config({"models": {"paint": image_settings("openai_images", token_prices=prices)}})


@pytest.mark.parametrize("protocol", ["xai_images", "openai_images"])
@pytest.mark.parametrize("key", ["model", "prompt", "n", "images", "response_format", "stream"])
def test_reserved_image_options_rejected(protocol: str, key: str) -> None:
    config = image_settings(protocol)
    config["options"][0][key] = "reserved"
    with pytest.raises(ConfigError, match="Reserved"):
        images_config({"models": {"paint": config}})


@pytest.mark.parametrize("change", [{"quality": "low"}, {"image_size": ""}, {"aspect_ratio": 1}, {"image_size": " "}])
def test_gemini_options_reject_unknown_or_nonstring_values(change: Json) -> None:
    config = image_settings("gemini_images")
    config["options"][0].update(change)
    with pytest.raises(ConfigError):
        images_config({"models": {"paint": config}})


@pytest.mark.parametrize("protocol", ["unknown", None, {}, []])
def test_invalid_image_protocol(protocol: object) -> None:
    with pytest.raises(ConfigError):
        images_config({"models": {"paint": settings(protocol=protocol)}})


@pytest.mark.parametrize("reference_count", [0, 2, 17])
def test_openai_routes_and_json_reference_options(reference_count: int) -> None:
    transport = FakeTransport([response(image_payload("openai_images"))])
    config = image_settings("openai_images")
    provider = OpenAIImageProvider(config, KEY, transport)
    option = {"quality": "low", "size": "1024x1024", "background": "transparent", "price_per_image": 0.08}
    references = [ImageData(PNG + bytes([i]), "image/png") for i in range(reference_count)]
    assert provider.generate("example prompt", references, option) == ImageResult(PNG, "image/png")
    method, url, headers, _, timeout = transport.calls[0]
    assert method == "POST" and url == config["base_url"] + ("/images/edits" if references else "/images/generations")
    assert headers == {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"} and timeout == 120
    expected = {"quality": "low", "size": "1024x1024", "background": "transparent", "model": config["model"],
                "prompt": "example prompt", "n": 1}
    if references:
        expected["images"] = [{"image_url": "data:image/png;base64," + base64.b64encode(item.data).decode("ascii")}
                              for item in references]
    assert transport.body() == expected and "response_format" not in transport.body()
    assert provider.estimate(reference_count, option) == pytest.approx(0.08 + reference_count * 0.01)


@pytest.mark.parametrize("format_name,mime", [("png", "image/png"), ("jpeg", "image/jpeg"), ("jpg", "image/jpeg"),
                                             ("webp", "image/webp"), (None, "image/png"), ("unknown", "image/png")])
def test_openai_output_format_and_header_fallback(format_name: str | None, mime: str) -> None:
    data = image_payload("openai_images")
    if format_name is not None:
        data["output_format"] = format_name
    provider = OpenAIImageProvider(image_settings("openai_images"), KEY, FakeTransport([response(data)]))
    assert provider.generate("example", [], {"price_per_image": 0}).mime == mime


@pytest.mark.parametrize("image_price,expected", [(3, 0.004), (None, 0.0036)])
def test_openai_token_prices_split_image_input(image_price: float | None, expected: float) -> None:
    prices = dict(PRICES)
    if image_price is None:
        prices.pop("image_in_per_mtok")
    provider = OpenAIImageProvider(image_settings("openai_images", token_prices=prices), KEY,
                                    FakeTransport([response(image_payload("openai_images", usage=True))]))
    assert provider.generate("example", [], {"price_per_image": 0.02}).cost_usd == pytest.approx(expected)
    assert provider.estimate(0, {"price_per_image": 0.02}) == 0.02


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("usage", [False, True])
def test_unpriced_usage_has_no_amount(protocol: str, usage: bool) -> None:
    config = image_settings(protocol)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY},
                                    transport=FakeTransport([response(image_payload(protocol, usage=usage))]))
    assert provider.generate("example", [], config["options"][0]).cost_usd is None


@pytest.mark.parametrize("option,expected", [({"price_per_image": 0.02}, None),
    ({"price_per_image": 0.02, "aspect_ratio": "3:2"}, {"aspectRatio": "3:2"}),
    ({"price_per_image": 0.02, "aspect_ratio": "1:1", "image_size": "1K"}, {"aspectRatio": "1:1", "imageSize": "1K"})])
def test_gemini_route_headers_contents_and_image_config(option: Json, expected: Json | None) -> None:
    transport = FakeTransport([response(image_payload("gemini_images", usage=True))])
    config = image_settings("gemini_images", model="example/model a", token_prices=PRICES)
    provider = GeminiImageProvider(config, KEY, transport)
    refs = [ImageData(PNG, "image/png"), ImageData(b"\xff\xd8\xffexample", "image/jpeg")]
    result = provider.generate("example", refs, option)
    assert result.data == PNG and result.mime == "image/png" and result.cost_usd == pytest.approx(0.004)
    assert transport.calls[0][1] == config["base_url"] + "/models/example%2Fmodel%20a:generateContent"
    assert transport.calls[0][2] == {"x-goog-api-key": KEY, "Content-Type": "application/json"}
    assert transport.body()["contents"] == [{"role": "user", "parts": [{"text": "example"}, *[
        {"inline_data": {"mime_type": item.mime, "data": base64.b64encode(item.data).decode("ascii")}} for item in refs]]}]
    generation = {"responseModalities": ["TEXT", "IMAGE"]}
    if expected is not None:
        generation["imageConfig"] = expected
    assert transport.body()["generationConfig"] == generation
    assert provider.estimate(2, option) == pytest.approx(0.04)


@pytest.mark.parametrize("inline_key,mime_key", [("inlineData", "mimeType"), ("inline_data", "mime_type")])
@pytest.mark.parametrize("mime", ["image/png", "image/webp", "application/octet-stream", None])
def test_gemini_first_image_case_variants_and_mime(inline_key: str, mime_key: str, mime: str | None) -> None:
    data = {"candidates": [{"content": {"parts": [{"text": "example"},
        {inline_key: {"data": ENCODED, mime_key: mime}}, {inline_key: {"data": "different"}}]}}]}
    result = GeminiImageProvider(image_settings("gemini_images"), KEY, FakeTransport([response(data)])).generate(
        "example", [], {"price_per_image": 0})
    assert result.data == PNG
    assert result.mime == (mime if mime in {"image/png", "image/webp"} else "image/png")


@pytest.mark.parametrize("counters,expected", [({"thoughtsTokenCount": 25}, 0.0002),
    ({"promptTokenCount": 0}, 0), ({}, None)])
def test_gemini_missing_usage_fields(counters: Json, expected: float | None) -> None:
    data = image_payload("gemini_images")
    data["usageMetadata"] = counters
    provider = GeminiImageProvider(image_settings("gemini_images", token_prices=PRICES), KEY, FakeTransport([response(data)]))
    assert provider.generate("example", [], {"price_per_image": 0.02}).cost_usd == expected


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("amount", [0, 0.03])
def test_vendor_amount_precedes_token_prices(protocol: str, amount: float) -> None:
    data = image_payload(protocol, usage=True)
    data.setdefault("usage", {})["cost_in_usd_ticks"] = amount * 1e10
    config = image_settings(protocol, token_prices=PRICES)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([response(data)]))
    assert provider.generate("example", [], config["options"][0]).cost_usd == amount


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_configured_prices_without_usage_leave_amount_unknown(protocol: str) -> None:
    config = image_settings(protocol, token_prices=PRICES)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY},
                                    transport=FakeTransport([response(image_payload(protocol))]))
    assert provider.generate("example", [], config["options"][0]).cost_usd is None


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_invalid_base64_is_a_no_image_failure_with_cost(protocol: str) -> None:
    data = image_payload(protocol, usage=True)
    if protocol == "gemini_images":
        data["candidates"][0]["content"]["parts"][0]["inlineData"]["data"] = "invalid!"
    else:
        data["data"][0]["b64_json"] = "invalid!"
    config = image_settings(protocol, token_prices=PRICES)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([response(data)]))
    with pytest.raises(ImageError) as caught:
        provider.generate("example", [], config["options"][0])
    assert caught.value.status == 200 and "no image was generated" in caught.value.says
    assert caught.value.cost_usd == pytest.approx(0.004)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("status,kind", [(429, "rate_limited"), (401, "auth"), (402, "auth"), (403, "auth"), (500, "rejected")])
def test_shared_http_failures_redact_limit_and_classify(protocol: str, status: int, kind: str) -> None:
    transport = FakeTransport([HttpResponse(status, {"Retry-After": "120"}, (KEY + "x" * 700).encode())])
    config = image_settings(protocol)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY}, transport=transport)
    with pytest.raises(ImageError) as caught:
        provider.generate("example", [], config["options"][0])
    error = caught.value
    assert error.kind == kind and error.status == status and error.cost_usd is None
    assert KEY not in error.says + str(error) and len(error.says) == 500 and "[redacted]" in error.says
    if status == 429:
        assert error.until is not None and 0 < (error.until - datetime.now(timezone.utc)).total_seconds() <= 120
    else:
        assert error.until is None


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("failure,says,status", [(TransportError(KEY), "no response from image vendor", None),
    (HttpResponse(200, {}, b"{"), "unparsable response from image vendor", 200),
    (response([]), "unparsable response from image vendor", 200)])
def test_shared_transport_and_parse_failures(protocol: str, failure: HttpResponse | Exception, says: str, status: int | None) -> None:
    config = image_settings(protocol)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([failure]))
    with pytest.raises(ImageError) as caught:
        provider.generate("example", [], config["options"][0])
    assert caught.value.kind == "unknown" and caught.value.says == says and caught.value.status == status
    assert KEY not in str(caught.value) + caught.value.says


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("quoted", [False, True])
def test_filtered_result_preserves_vendor_or_token_amount(protocol: str, quoted: bool) -> None:
    data = image_payload(protocol, usage=True)
    data["candidates" if protocol == "gemini_images" else "data"] = []
    if quoted:
        data["usage"] = {"cost_in_usd_ticks": 300000000}
    config = image_settings(protocol, token_prices=PRICES)
    provider = build_image_provider("paint", config, {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([response(data)]))
    with pytest.raises(ImageError) as caught:
        provider.generate("example", [], config["options"][0])
    assert caught.value.status == 200 and "no image was generated" in caught.value.says
    assert caught.value.cost_usd == pytest.approx(0.03 if quoted else 0.004)


def test_gemini_text_only_failure_uses_first_text_and_redacts() -> None:
    data = {"candidates": [{"content": {"parts": [{"text": KEY + "x" * 700}, {"text": "second"}]}}],
            "usageMetadata": {"promptTokenCount": 1000}}
    provider = GeminiImageProvider(image_settings("gemini_images", token_prices=PRICES), KEY, FakeTransport([response(data)]))
    with pytest.raises(ImageError) as caught:
        provider.generate("example", [], {"price_per_image": 0.02})
    assert caught.value.says == "[redacted]" + "x" * (500 - len("[redacted]"))
    assert caught.value.cost_usd == 0.002


@pytest.mark.parametrize("protocol", ["openai_images", "gemini_images"])
@pytest.mark.parametrize("usage,large", [(True, False), (False, False), (True, True)])
def test_usage_cost_flows_through_drawing_settlement(runtime: RuntimeFactory, config: InstanceConfig,
                                                    monkeypatch: pytest.MonkeyPatch, protocol: str,
                                                    usage: bool, large: bool) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    configured = image_settings(protocol, token_prices=PRICES)
    data = image_payload(protocol, usage=usage)
    if large:
        data["usageMetadata" if protocol == "gemini_images" else "usage"][
            "promptTokenCount" if protocol == "gemini_images" else "input_tokens"] = 2000000
    raw = {"models": {"paint": configured}, "references": {}}
    provider = build_image_provider("paint", configured, {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([response(data)]))
    run = runtime(settings=replace(config, images=raw), script=[reply("draw", model="paint", prompt="example"), ChatResult()])
    run.engine.sessions.image_providers = {"paint": provider}
    expected = 4.002 if large else (0.004 if usage else 0.02)
    run.engine.run(NOW)
    assert float(run.engine.budget.current(NOW)["spent"]["draw"]) == pytest.approx(expected)
    assert run.engine.drawings.resolve("d0001")["cost_usd"] == pytest.approx(expected)
    assert not run.engine.budget.current(NOW)["reservations"]
