"""Verbatim Stage 4 provider-call log: pure builders, transport seam and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from asago_artifact_generator import cli
from asago_artifact_generator.authoring import transport as transport_module
from asago_artifact_generator.authoring.provider_calls import (
    RECORD_KIND,
    ProviderCallIdentity,
    ProviderCallLog,
    ProviderCallRecord,
    build_error_record,
    build_request,
    build_success_record,
    provider_calls_path,
    request_digest,
    sanitize_parameters,
    serialize_record,
)
from asago_artifact_generator.authoring.transport import RequestSession

from .cli_helpers import PlainCliRunner
from .support import (
    HANDOFF,
    chat_completion,
    connection_error,
    fake_openai,
    private_transport,
    profile_file,
    prompt_packet,
    scripted_client,
    status_error,
    target_inputs,
)

_IDENTITY = ProviderCallIdentity(None, None, "call1", 1, "first_attempt")
_MESSAGES = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _recorded_transport(path: Path, responses: list[Any]) -> Any:
    log = ProviderCallLog(path, task_id="T-1", scenario_id="SCN-1")
    return private_transport(client=scripted_client(responses), call_recorder=log)


def test_sanitize_parameters_strips_secret_keys_case_insensitively_and_recursively() -> None:
    cleaned = sanitize_parameters(
        {
            "temperature": 0.0,
            "API_KEY": "k",
            "Base_Url": "https://x.invalid",
            "extra_body": {"headers": {"a": "b"}, "top_k": 3, "items": [{"Authorization": "t"}]},
            "endpoint": "e",
            "url": "u",
            "extra_headers": {},
        }
    )

    assert cleaned == {"temperature": 0.0, "extra_body": {"top_k": 3, "items": [{}]}}


def test_request_digest_is_deterministic_and_ignores_redacted_keys() -> None:
    first = request_digest(_MESSAGES, "m", {"temperature": 0, "api_key": "a"})

    assert first == request_digest(_MESSAGES, "m", {"api_key": "b", "temperature": 0})
    assert first != request_digest(_MESSAGES, "other", {"temperature": 0})
    assert len(first) == 64


def test_success_record_keeps_content_reasoning_usage_and_finish_reason() -> None:
    from asago_artifact_generator.authoring.transport import _response_record

    response = chat_completion(
        "final", finish_reason="length", usage={"total_tokens": 3}, reasoning_content="why"
    )
    request = build_request("m", _MESSAGES, {"temperature": 0.0, "api_key": "k"})

    record = build_success_record(
        identity=_IDENTITY,
        request=request,
        response=_response_record(response),
        timestamp="t",
        duration_ms=5,
    )
    document = json.loads(serialize_record(record))

    assert document["kind"] == RECORD_KIND
    assert document["outcome"] == "success"
    assert document["error"] is None
    assert document["response"]["content"] == "final"
    assert document["response"]["reasoning"] == "why"
    assert document["response"]["finish_reason"] == "length"
    assert document["response"]["usage"] == {"total_tokens": 3}
    assert document["request"]["parameters"] == {"temperature": 0.0}
    assert document["request"]["messages"] == _MESSAGES
    assert document["request_sha256"] == request_digest(_MESSAGES, "m", {"temperature": 0.0})


def test_error_record_captures_type_status_and_scrubs_endpoints() -> None:
    error = status_error(502)
    error.args = ("failed calling https://private.invalid/v1 with Bearer abc123",)

    record = build_error_record(
        identity=_IDENTITY,
        request=build_request("m", _MESSAGES, {}),
        error=error,
        timestamp="t",
        duration_ms=1,
    )

    assert record.outcome == "error"
    assert record.response is None
    assert record.error is not None
    assert record.error.type == "InternalServerError"
    assert record.error.status_code == 502
    assert "private.invalid" not in record.error.message
    assert "abc123" not in record.error.message


def test_log_creates_the_file_lazily_and_stamps_identity_and_sequence(tmp_path: Path) -> None:
    path = tmp_path / "out" / "T-1.provider-calls.jsonl"
    log = ProviderCallLog(path, task_id="T-1", scenario_id="SCN-1")
    assert not path.exists()
    record = build_error_record(
        identity=_IDENTITY,
        request=build_request("m", _MESSAGES, {}),
        error=RuntimeError("x"),
        timestamp="t",
        duration_ms=0,
    )

    log(record)
    log(record)

    rows = _lines(path)
    assert [row["sequence"] for row in rows] == [1, 2]
    assert rows[0]["identity"]["task_id"] == "T-1"
    assert rows[0]["identity"]["scenario_id"] == "SCN-1"
    log.truncate()
    assert not path.exists()


def test_provider_calls_path_matches_the_failure_evidence_naming() -> None:
    assert provider_calls_path(Path("04-packages/SCN-7")) == Path(
        "04-packages/SCN-7.provider-calls.jsonl"
    )


def test_transport_records_the_verbatim_prompt_and_response(tmp_path: Path) -> None:
    path = tmp_path / "T-1.provider-calls.jsonl"
    transport = _recorded_transport(
        path,
        [chat_completion('{"ok": true}', usage={"total_tokens": 7}, reasoning_content="thinking")],
    )

    transport.complete(prompt_packet("call1", user="the user text"))

    (row,) = _lines(path)
    assert row["identity"] == {
        "task_id": "T-1",
        "scenario_id": "SCN-1",
        "stage": "call1",
        "attempt_number": 1,
        "attempt_reason": "first_attempt",
    }
    assert row["request"]["model"] == "luna"
    assert row["request"]["messages"] == [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "the user text"},
    ]
    assert row["response"]["content"] == '{"ok": true}'
    assert row["response"]["reasoning"] == "thinking"
    assert row["response"]["usage"] == {"total_tokens": 7}
    assert row["response"]["model"] == "returned-model"
    text = path.read_text(encoding="utf-8")
    assert "secret-value" not in text
    assert "private.invalid" not in text


def test_transport_records_every_attempt_across_a_retry_and_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport_module, "_sleep", lambda _: None)
    path = tmp_path / "T-1.provider-calls.jsonl"
    transport = _recorded_transport(
        path, [connection_error(), status_error(429), chat_completion("done")]
    )

    transport.complete(prompt_packet(), RequestSession())

    rows = _lines(path)
    assert [(r["identity"]["attempt_number"], r["identity"]["attempt_reason"]) for r in rows] == [
        (1, "first_attempt"),
        (2, "transport_retry"),
        (3, "rate_limit_retry"),
    ]
    assert [r["outcome"] for r in rows] == ["error", "error", "success"]
    assert rows[1]["error"]["status_code"] == 429
    assert len({r["request_sha256"] for r in rows}) == 1


def test_a_failed_request_is_logged_and_still_raises(tmp_path: Path) -> None:
    path = tmp_path / "T-1.provider-calls.jsonl"
    transport = _recorded_transport(path, [status_error(400)])

    with pytest.raises(Exception, match="bad request"):
        transport.complete(prompt_packet())

    (row,) = _lines(path)
    assert row["outcome"] == "error"
    assert row["error"]["type"] == "BadRequestError"
    assert row["request"]["messages"][1]["content"] == "user"


def test_a_transport_without_a_recorder_sends_the_client_call_unwrapped() -> None:
    client = scripted_client([chat_completion()])
    transport = private_transport(client=client)

    transport.complete(prompt_packet())

    assert transport.call_recorder is None
    assert len(client.requests) == 1


def test_generate_writes_the_task_scoped_log_and_restarts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles_file, _ = profile_file(tmp_path)
    fake_openai(monkeypatch, [chat_completion("first"), chat_completion("second")])

    class Orchestrator:
        def __init__(self, *, transport: Any, **_: Any) -> None:
            self.transport = transport

        def run(self, *_: Any) -> SimpleNamespace:
            self.transport.complete(prompt_packet("plan", user="prompt"))
            return SimpleNamespace(
                status="failed", package_path=None, review_status={}, findings=[]
            )

    monkeypatch.setattr(cli, "AuthoringOrchestrator", Orchestrator)
    target_profile, runtime_contract = target_inputs(tmp_path)
    output = tmp_path / "04-packages"
    arguments = [
        "generate",
        str(HANDOFF),
        "--target-profile",
        str(target_profile),
        "--runtime-contract",
        str(runtime_contract),
        "--profile",
        "profile-a",
        "--profiles-file",
        str(profiles_file),
        "--output-dir",
        str(output),
        "--task-id",
        "SCN-XYZ",
    ]

    PlainCliRunner().invoke(cli.app, arguments)
    first = _lines(output / "SCN-XYZ.provider-calls.jsonl")
    PlainCliRunner().invoke(cli.app, arguments)
    second = _lines(output / "SCN-XYZ.provider-calls.jsonl")

    assert [r["response"]["content"] for r in first] == ["first"]
    assert [r["response"]["content"] for r in second] == ["second"]
    assert second[0]["identity"]["task_id"] == "SCN-XYZ"
    assert second[0]["identity"]["scenario_id"]
    assert second[0]["sequence"] == 1
    assert isinstance(second[0]["timestamp"], str)
    assert ProviderCallRecord.__dataclass_fields__["kind"]
