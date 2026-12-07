"""Offline key recovery regressions with M10's fixed event read sizes."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.chat_crypto import FakeChatCrypto
from tests.fakes.transport import response
from tests.test_x_chat import (
    SCOPE, encrypted, platform, public, query, send,
)
from vessel.adapters.x.chat_crypto import ChatCryptoError
from vessel.adapters.x.errors import XError
from vessel.http import HttpResponse, TransportError


def test_key_recovery_expands_read_before_changing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state"), ChatCryptoError("invalid_state"), None])
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        response({"data": [encrypted()], "meta": {"conversation_key_events": ["small-key"]}}),
        response({"data": [encrypted(), encrypted("3000000")], "meta": {"conversation_key_events": ["full-key"]}}),
        response({"data": {}}, 201)], fake)
    result = x.execute(send(), SCOPE)
    assert result.cost_usd == pytest.approx(0.045)
    assert [query(transport, index)["max_results"] for index in (1, 2)] == [["1"], ["10"]]
    assert [name for name, _ in fake.calls if name in {"encrypt_text", "decrypt", "key_change"}] == [
        "encrypt_text", "decrypt", "encrypt_text", "decrypt", "encrypt_text"]
    assert ("decrypt", ["encoded-3000001", "small-key"]) in fake.calls
    assert ("decrypt", ["encoded-3000001", "encoded-3000000", "full-key"]) in fake.calls
    assert len(transport.calls) == 4 and not transport.responses


@pytest.mark.parametrize("failure,extra", [(response({}, 403), 0), (TransportError("offline"), 0.10),
    (response({"data": None}), 0.10), (response({"data": [encrypted()], "errors": [{}]}), 0.01)])
def test_expanded_key_read_failure_bills_actual_or_requested_size(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                failure: HttpResponse | Exception, extra: float) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state")] * 2)
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({"data": [encrypted()]}), failure], fake)
    with pytest.raises(XError) as caught:
        x.execute(send(), SCOPE)
    assert caught.value.cost_usd == pytest.approx(0.01 + extra) and not caught.value.writes
    assert [query(transport, index)["max_results"] for index in (1, 2)] == [["1"], ["10"]]
    assert not any(name == "key_change" for name, _ in fake.calls)
    assert len(transport.calls) == 3 and not transport.responses


@pytest.mark.parametrize("kind", ["invalid_input", "parse", "decryption", "verification", "invalid_pin", "juicebox"])
@pytest.mark.parametrize("stage", [1, 2])
def test_other_encrypt_errors_during_recovery_do_not_trigger_more_reads_or_key_change(tmp_path: Path,
                                                                                    monkeypatch: pytest.MonkeyPatch,
                                                                                    kind: str, stage: int) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state")] * stage + [ChatCryptoError(kind)])
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), *[response({"data": []}) for _ in range(stage)]], fake)
    with pytest.raises(XError) as caught:
        x.execute(send(), SCOPE)
    assert caught.value.cost_usd == 0 and not caught.value.writes
    assert not any(name == "key_change" for name, _ in fake.calls)
    assert len(transport.calls) == stage + 1 and not transport.responses
