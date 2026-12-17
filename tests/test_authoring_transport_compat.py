"""Auto-recovery from HTTP 400s that refuse a request parameter or a strict JSON schema."""

from __future__ import annotations

from typing import Any

import httpx2
import openai
import pytest

from asago_artifact_generator.authoring.core import AUTHORING_THINKING_EXTRA_BODY
from asago_artifact_generator.authoring.transport import (
    COMPAT_RETRY,
    PrivateModelAuthoringTransport,
    RequestOutcome,
    RequestSession,
)

from .support import chat_completion, private_transport, prompt_packet, scripted_client

_REQUEST = httpx2.Request("POST", "https://private.invalid/v1")


def _bad_request(message: str) -> openai.BadRequestError:
    response = httpx2.Response(400, request=_REQUEST)
    return openai.BadRequestError(message, response=response, body={"error": {"message": message}})


_SCHEMA = {"name": "plan", "schema": {"type": "object", "properties": {"a": {}}}, "strict": True}


def _transport(client: Any, **options: Any) -> PrivateModelAuthoringTransport:
    return private_transport(client=client, extra_body=AUTHORING_THINKING_EXTRA_BODY, **options)


def test_unrecognised_chat_template_kwargs_is_stripped_and_cached() -> None:
    client = scripted_client(
        [
            _bad_request("Unrecognized request argument supplied: chat_template_kwargs"),
            chat_completion("one"),
            chat_completion("two"),
        ]
    )
    transport = _transport(client)
    session = RequestSession()

    first = transport.complete(prompt_packet(), session)
    second = transport.complete(prompt_packet())

    assert first.raw == b"one" and second.raw == b"two"
    assert "extra_body" in client.requests[0]
    assert "extra_body" not in client.requests[1]
    assert "extra_body" not in client.requests[2]
    assert client.requests[1]["temperature"] == 0.0
    assert session.outcome() == RequestOutcome(
        attempts=2,
        retries=(
            {
                "attempt": 2,
                "retry_of": {"type": "BadRequestError", "status_code": 400},
                "reason": COMPAT_RETRY,
            },
        ),
    )
    assert first.controls["stripped_parameters"] == ["chat_template_kwargs"]
    assert "extra_body" not in first.controls


def test_a_temperature_the_model_refuses_is_stripped_once_per_client() -> None:
    client = scripted_client(
        [
            _bad_request("Unsupported value: 'temperature' does not support 0.0 with this model."),
            chat_completion("one"),
            chat_completion("two"),
        ]
    )
    transport = _transport(client)

    transport.complete(prompt_packet())
    transport.complete(prompt_packet())

    assert [("temperature" in r) for r in client.requests] == [True, False, False]
    assert all("extra_body" in r for r in client.requests)
    assert transport.stripped_parameters == {"temperature"}


def test_both_refused_parameters_are_stripped_in_one_retry() -> None:
    client = scripted_client(
        [
            _bad_request("Unknown parameter: temperature and chat_template_kwargs"),
            chat_completion(),
        ]
    )
    transport = _transport(client)

    transport.complete(prompt_packet())

    assert len(client.requests) == 2
    assert "temperature" not in client.requests[1]
    assert "extra_body" not in client.requests[1]


def test_top_p_and_repetition_penalty_in_extra_body_are_stripped() -> None:
    client = scripted_client([_bad_request("Unknown parameter: 'top_p'"), chat_completion()])
    transport = _transport(client)
    transport.extra_body = {**AUTHORING_THINKING_EXTRA_BODY, "top_p": 0.95}

    transport.complete(prompt_packet())

    assert client.requests[0]["extra_body"]["top_p"] == 0.95
    assert client.requests[1]["extra_body"] == AUTHORING_THINKING_EXTRA_BODY
    assert transport.stripped_parameters == {"top_p"}


def test_a_second_rejection_strips_the_next_parameter_only() -> None:
    client = scripted_client(
        [
            _bad_request("Unrecognized request argument supplied: chat_template_kwargs"),
            _bad_request("Unsupported value: 'temperature'"),
            chat_completion(),
        ]
    )
    transport = _transport(client)
    session = RequestSession()

    transport.complete(prompt_packet(), session)

    assert session.outcome().attempts == 3
    assert "temperature" not in client.requests[2]


def test_endpoints_that_accept_the_parameters_are_untouched() -> None:
    client = scripted_client([chat_completion("a"), chat_completion("b")])
    transport = _transport(client)
    session = RequestSession()

    transport.complete(prompt_packet(), session)
    transport.complete(prompt_packet())

    assert session.outcome() == RequestOutcome(attempts=1)
    for request in client.requests:
        assert request["temperature"] == 0.0
        assert request["extra_body"] == AUTHORING_THINKING_EXTRA_BODY
    assert transport.stripped_parameters == set()


def test_an_unrelated_400_is_not_retried() -> None:
    client = scripted_client([_bad_request("This model's maximum context length is exceeded")])
    transport = _transport(client)

    with pytest.raises(openai.BadRequestError):
        transport.complete(prompt_packet())

    assert len(client.requests) == 1
    assert transport.stripped_parameters == set()


def test_a_400_naming_a_parameter_the_request_never_sent_is_not_retried() -> None:
    client = scripted_client([_bad_request("Unknown parameter: temperature")])
    transport = _transport(client, sampling_controls=False)

    with pytest.raises(openai.BadRequestError):
        transport.complete(prompt_packet())

    assert len(client.requests) == 1


def test_a_persistent_rejection_surfaces_after_the_one_recovery() -> None:
    client = scripted_client(
        [
            _bad_request("Unknown parameter: temperature"),
            _bad_request("Unknown parameter: temperature"),
        ]
    )
    transport = _transport(client)

    with pytest.raises(openai.BadRequestError):
        transport.complete(prompt_packet())

    assert len(client.requests) == 2


def _schema_request(transport: PrivateModelAuthoringTransport, schema: dict[str, Any]) -> None:
    transport.extra_body = {
        **AUTHORING_THINKING_EXTRA_BODY,
        "response_format": {"type": "json_schema", "json_schema": schema},
    }


def test_a_strict_schema_the_endpoint_refuses_falls_back_to_non_strict_once() -> None:
    client = scripted_client(
        [
            _bad_request(
                "Invalid schema for response_format 'plan': 'required' is required to be "
                "supplied and to be an array including every key in properties."
            ),
            chat_completion("one"),
            chat_completion("two"),
        ]
    )
    transport = _transport(client)
    _schema_request(transport, dict(_SCHEMA))
    session = RequestSession()

    transport.complete(prompt_packet(), session)
    transport.complete(prompt_packet())

    strict = [r["extra_body"]["response_format"]["json_schema"]["strict"] for r in client.requests]
    assert strict == [True, False, False]
    assert session.outcome().attempts == 2
    assert len(transport.non_strict_schemas) == 1


def test_the_strict_fallback_is_cached_per_schema() -> None:
    client = scripted_client(
        [
            _bad_request("Invalid schema: 'required' must list every property"),
            chat_completion(),
            chat_completion(),
            _bad_request("Invalid schema: 'required' must list every property"),
            chat_completion(),
        ]
    )
    transport = _transport(client)
    other = {
        "name": "other",
        "schema": {"type": "object", "properties": {"b": {}}},
        "strict": True,
    }

    _schema_request(transport, dict(_SCHEMA))
    transport.complete(prompt_packet())
    transport.complete(prompt_packet())
    _schema_request(transport, dict(other))
    transport.complete(prompt_packet())

    strict = [r["extra_body"]["response_format"]["json_schema"]["strict"] for r in client.requests]
    assert strict == [True, False, False, True, False]
    assert len(transport.non_strict_schemas) == 2


def test_a_non_strict_schema_is_never_flipped_or_retried() -> None:
    client = scripted_client([_bad_request("Invalid schema: bad properties")])
    transport = _transport(client)
    _schema_request(transport, {**_SCHEMA, "strict": False})

    with pytest.raises(openai.BadRequestError):
        transport.complete(prompt_packet())

    assert len(client.requests) == 1
