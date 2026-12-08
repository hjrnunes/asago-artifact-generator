"""One recorded retry after a transport error in the authoring transport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
import openai
import pytest

from asago_artifact_generator.authoring import transport as transport_module
from asago_artifact_generator.authoring.policy import AuthoringBudget
from asago_artifact_generator.authoring.transport import (
    FIRST_ATTEMPT,
    SERVICE_TIER_FALLBACK_REASON,
    TRANSPORT_RETRY,
    PrivateModelAuthoringTransport,
    RequestOutcome,
    RequestSession,
)

from .support import (
    FakeOpenAI,
    chat_completion,
    connection_error,
    load_failure_evidence,
    private_transport,
    prompt_packet,
    scripted_client,
    stage_local_orchestrator,
    status_error,
    world_builders,
)

(_view,) = world_builders("refund-minimal", "view")
_framed, _authoring_inventory, _authoring_plan, _authoring_runtime_contract = world_builders(
    "refund", "framed", "inventory", "plan", "runtime_contract"
)

_REQUEST = httpx2.Request("POST", "https://private.invalid/v1")


def _status(status: int, **headers: str) -> openai.APIStatusError:
    response = httpx2.Response(status, headers=headers, request=_REQUEST)
    cls = {
        401: openai.AuthenticationError,
        403: openai.PermissionDeniedError,
        422: openai.UnprocessableEntityError,
        429: openai.RateLimitError,
    }[status]
    return cls("failed", response=response, body=None)


def _rate_limited(retry_after: str | None = None) -> openai.RateLimitError:
    error = _status(429, **({"retry-after": retry_after} if retry_after is not None else {}))
    assert isinstance(error, openai.RateLimitError)
    return error


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(transport_module, "_sleep", waits.append)
    monkeypatch.setattr(transport_module, "_jitter", lambda: 0.0)
    return waits


def _transport(client: FakeOpenAI, **options: Any) -> PrivateModelAuthoringTransport:
    return private_transport(client=client, **options)


@pytest.mark.parametrize(
    ("failure", "recorded"),
    [
        (connection_error(), {"type": "APIConnectionError", "status_code": None}),
        (status_error(502), {"type": "InternalServerError", "status_code": 502}),
        (status_error(500), {"type": "InternalServerError", "status_code": 500}),
    ],
    ids=["connection", "502", "500"],
)
def test_a_transport_error_is_retried_once_and_recorded(
    failure: BaseException, recorded: dict[str, object]
) -> None:
    client = scripted_client([failure, chat_completion('{"ok": true}')])
    transport = _transport(client)
    session = RequestSession()

    response = transport.complete(prompt_packet(), session)

    assert response.raw == b'{"ok": true}'
    assert len(client.requests) == 2
    assert client.requests[0] == client.requests[1]
    assert session.outcome() == RequestOutcome(
        attempts=2, retries=({"attempt": 2, "retry_of": recorded},)
    )


def test_a_call_without_a_failure_records_no_retry() -> None:
    transport = _transport(scripted_client([chat_completion()]))
    session = RequestSession()

    transport.complete(prompt_packet(), session)

    assert session.outcome() == RequestOutcome(attempts=1)


def test_each_session_reports_only_its_own_requests() -> None:
    client = scripted_client([connection_error(), chat_completion(), chat_completion()])
    transport = _transport(client)

    retried = RequestSession()
    transport.complete(prompt_packet(), retried)
    clean = RequestSession()
    transport.complete(prompt_packet(), clean)

    assert retried.outcome().attempts == 2
    assert [retry["attempt"] for retry in retried.outcome().retries] == [2]
    assert clean.outcome() == RequestOutcome(attempts=1)


@pytest.mark.parametrize(
    "failure",
    [connection_error(), status_error(503)],
    ids=["connection", "503"],
)
def test_two_transport_errors_surface_after_exactly_two_requests(
    failure: BaseException,
) -> None:
    client = scripted_client([failure, failure])
    transport = _transport(client)
    session = RequestSession()

    with pytest.raises(type(failure)):
        transport.complete(prompt_packet(), session)

    assert len(client.requests) == 2
    assert session.outcome().attempts == 2
    assert len(session.outcome().retries) == 1


@pytest.mark.parametrize(
    "failure",
    [
        openai.APITimeoutError(request=_REQUEST),
        status_error(400),
        status_error(404),
        _status(401),
        _status(403),
        _status(422),
    ],
    ids=["timeout", "400", "404", "401", "403", "422"],
)
def test_other_provider_errors_are_never_retried(failure: BaseException) -> None:
    client = scripted_client([failure])
    transport = _transport(client)
    session = RequestSession()

    with pytest.raises(type(failure)):
        transport.complete(prompt_packet(), session)

    assert len(client.requests) == 1
    assert session.outcome() == RequestOutcome(attempts=1)


_RATE_LIMIT_RETRY_OF = {"type": "RateLimitError", "status_code": 429}


def test_a_429_succeeds_on_the_second_retry_and_records_each_attempt(
    slept: list[float],
) -> None:
    client = scripted_client([_rate_limited(), _rate_limited(), chat_completion('{"ok": true}')])
    session = RequestSession()

    response = _transport(client).complete(prompt_packet(), session)

    assert response.raw == b'{"ok": true}'
    assert len(client.requests) == 3
    assert slept == [2.0, 4.0]
    assert session.outcome() == RequestOutcome(
        attempts=3,
        retries=(
            {"attempt": 2, "retry_of": _RATE_LIMIT_RETRY_OF, "reason": "rate_limit_retry"},
            {"attempt": 3, "retry_of": _RATE_LIMIT_RETRY_OF, "reason": "rate_limit_retry"},
        ),
    )


def test_a_429_retry_after_header_sets_the_wait_and_is_capped(slept: list[float]) -> None:
    client = scripted_client(
        [_rate_limited("7"), _rate_limited("500"), _rate_limited("soon"), chat_completion()]
    )

    _transport(client).complete(prompt_packet())

    assert slept == [7.0, 60.0, 8.0]


def test_the_backoff_is_capped_at_sixty_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_module, "_jitter", lambda: 1.0)

    assert transport_module.rate_limit_delay(_rate_limited(), 2) == 9.0
    assert transport_module.rate_limit_delay(_rate_limited(), 10) == 60.0


def test_a_429_that_never_clears_stops_after_three_retries(slept: list[float]) -> None:
    client = scripted_client([_rate_limited() for _ in range(5)])
    session = RequestSession()

    with pytest.raises(openai.RateLimitError):
        _transport(client).complete(prompt_packet(), session)

    assert len(client.requests) == 1 + transport_module.RATE_LIMIT_MAX_RETRIES == 4
    assert len(slept) == 3
    assert session.outcome().attempts == 4


def test_a_refusing_session_surfaces_the_429_without_waiting(slept: list[float]) -> None:
    first = _rate_limited()
    client = scripted_client([first, chat_completion()])
    session = RequestSession(lambda reason: reason == FIRST_ATTEMPT)

    with pytest.raises(openai.RateLimitError) as raised:
        _transport(client).complete(prompt_packet(), session)

    assert raised.value is first
    assert len(client.requests) == 1
    assert slept == []
    assert session.outcome() == RequestOutcome(attempts=1)


def test_a_budget_that_runs_out_mid_backoff_surfaces_the_latest_429(slept: list[float]) -> None:
    client = scripted_client([_rate_limited(), _rate_limited(), chat_completion()])
    allowed = iter([True, True, False])
    session = RequestSession(lambda reason: next(allowed))

    with pytest.raises(openai.RateLimitError):
        _transport(client).complete(prompt_packet(), session)

    assert len(client.requests) == 2
    assert session.outcome().attempts == 2


def test_the_tier_fallback_runs_before_any_rate_limit_retry(slept: list[float]) -> None:
    asked: list[str] = []
    client = scripted_client([_rate_limited(), _rate_limited(), chat_completion()])
    transport = _transport(client, service_tier="flex", service_tier_fallback="default")
    session = RequestSession(lambda reason: asked.append(reason) or True)

    transport.complete(prompt_packet(), session)

    assert asked == [FIRST_ATTEMPT, SERVICE_TIER_FALLBACK_REASON, "rate_limit_retry"]
    assert [request.get("service_tier") for request in client.requests] == [
        "flex",
        "default",
        "default",
    ]
    assert [retry["reason"] for retry in session.outcome().retries] == [
        "service_tier_fallback",
        "rate_limit_retry",
    ]


def test_a_5xx_during_a_rate_limit_retry_keeps_the_single_transport_retry(
    slept: list[float],
) -> None:
    client = scripted_client(
        [_rate_limited(), status_error(502), status_error(502), chat_completion()]
    )

    with pytest.raises(openai.InternalServerError):
        _transport(client).complete(prompt_packet())

    assert len(client.requests) == 3


def test_the_service_tier_fallback_keeps_its_own_rule_and_a_5xx_on_it_retries() -> None:
    client = scripted_client([status_error(429), status_error(502), chat_completion()])
    transport = _transport(client, service_tier="flex", service_tier_fallback="default")
    session = RequestSession()

    response = transport.complete(prompt_packet(), session)

    assert [request.get("service_tier") for request in client.requests] == [
        "flex",
        "default",
        "default",
    ]
    assert response.controls["service_tier_fallback_used"] is True
    assert session.outcome() == RequestOutcome(
        attempts=3,
        retries=(
            {
                "attempt": 2,
                "retry_of": {"type": "RateLimitError", "status_code": 429},
                "reason": "service_tier_fallback",
            },
            {"attempt": 3, "retry_of": {"type": "InternalServerError", "status_code": 502}},
        ),
    )


def test_a_refusing_session_stops_the_tier_fallback_and_surfaces_the_rate_limit() -> None:
    client = scripted_client([status_error(429), chat_completion()])
    transport = _transport(client, service_tier="flex", service_tier_fallback="default")
    session = RequestSession(lambda reason: reason == FIRST_ATTEMPT)

    with pytest.raises(openai.RateLimitError):
        transport.complete(prompt_packet(), session)

    assert len(client.requests) == 1
    assert session.outcome() == RequestOutcome(attempts=1)


def test_the_tier_fallback_is_recorded_with_its_reason_and_asks_the_session_once() -> None:
    asked: list[str] = []
    client = scripted_client([status_error(429), chat_completion()])
    transport = _transport(client, service_tier="flex", service_tier_fallback="default")
    session = RequestSession(lambda reason: asked.append(reason) or True)

    transport.complete(prompt_packet(), session)

    assert asked == [FIRST_ATTEMPT, SERVICE_TIER_FALLBACK_REASON]
    assert session.outcome().retries == (
        {
            "attempt": 2,
            "retry_of": {"type": "RateLimitError", "status_code": 429},
            "reason": "service_tier_fallback",
        },
    )


def test_a_retry_after_the_fallback_is_the_third_attempt_and_is_reserved_too() -> None:
    asked: list[str] = []
    client = scripted_client([status_error(429), status_error(502), chat_completion()])
    transport = _transport(client, service_tier="flex", service_tier_fallback="default")
    session = RequestSession(lambda reason: asked.append(reason) or True)

    transport.complete(prompt_packet(), session)

    assert asked == [FIRST_ATTEMPT, SERVICE_TIER_FALLBACK_REASON, TRANSPORT_RETRY]
    assert [retry["attempt"] for retry in session.outcome().retries] == [2, 3]


def test_a_validation_failure_is_not_a_transport_error() -> None:
    client = scripted_client([chat_completion("not json at all")])
    transport = _transport(client)
    session = RequestSession()

    transport.complete(prompt_packet(), session)

    assert len(client.requests) == 1
    assert session.outcome() == RequestOutcome(attempts=1)


def test_the_retry_waits_the_fixed_delay_once(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(transport_module, "_sleep", slept.append)
    monkeypatch.setattr(transport_module, "RETRY_DELAY_SECONDS", 0.75)

    _transport(scripted_client([connection_error(), chat_completion()])).complete(prompt_packet())

    assert slept == [0.75]


def test_the_default_delay_is_short() -> None:
    assert 0 <= transport_module.RETRY_DELAY_SECONDS <= 2


def test_sdk_retries_stay_off_and_the_controls_say_so() -> None:
    client = scripted_client([connection_error(), chat_completion()])
    transport = _transport(client)

    response = transport.complete(prompt_packet())

    assert transport.max_retries == 0
    assert response.controls["max_retries"] == 0


def test_a_refusing_session_stops_the_retry_and_surfaces_the_first_error() -> None:
    client = scripted_client([connection_error(), chat_completion()])
    transport = _transport(client)
    session = RequestSession(lambda reason: reason == FIRST_ATTEMPT)

    with pytest.raises(openai.APIConnectionError):
        transport.complete(prompt_packet(), session)

    assert len(client.requests) == 1
    assert session.outcome() == RequestOutcome(attempts=1)


def test_an_allowing_session_is_asked_once_per_physical_request() -> None:
    asked: list[str] = []
    client = scripted_client([connection_error(), chat_completion()])
    transport = _transport(client)
    session = RequestSession(lambda reason: asked.append(reason) or True)

    transport.complete(prompt_packet(), session)

    assert asked == [FIRST_ATTEMPT, TRANSPORT_RETRY]


# --- orchestrator: budget, ledger, evidence, package --------------------------------


def _plan_then_artifact(*first: object) -> FakeOpenAI:
    return scripted_client(
        [
            *first,
            chat_completion(json.dumps(_authoring_plan())),
            chat_completion(_framed().decode()),
        ]
    )


def _run(tmp_path: Path, client: FakeOpenAI, **kwargs: Any) -> Any:
    return stage_local_orchestrator(
        transport=_transport(client),
        package_dir=tmp_path / "package",
        task_id="retry-task",
        **kwargs,
    ).run(_view(), _authoring_inventory(), _authoring_runtime_contract())


def test_a_retried_dispatch_still_produces_the_accepted_package(tmp_path: Path) -> None:
    client = _plan_then_artifact(connection_error())

    result = _run(tmp_path, client)

    assert result.status == "accepted"
    assert len(client.requests) == 3
    assert [record["stage"] for record in result.ledger] == ["call1", "call2"]


def test_the_budget_counts_both_attempts(tmp_path: Path) -> None:
    budget = AuthoringBudget(aggregate_limit=10, task_limit=10, author_limit=10, review_limit=10)
    client = _plan_then_artifact(status_error(502))

    result = _run(tmp_path, client, budget=budget)

    assert result.status == "accepted"
    assert budget.total_dispatched == 3
    assert budget.dispatched_by_task["retry-task"] == 3
    assert budget.dispatched_by_task_role["retry-task"]["author"] == 3


def test_the_ledger_and_the_evidence_record_the_retry_on_its_dispatch(
    tmp_path: Path,
) -> None:
    client = _plan_then_artifact(status_error(502))

    result = _run(tmp_path, client)

    expected = [{"attempt": 2, "retry_of": {"type": "InternalServerError", "status_code": 502}}]
    first, second = result.ledger
    assert first["transport_retries"] == expected
    assert "transport_retries" not in second
    evidence = load_failure_evidence(tmp_path / "package.failure-evidence.json")
    assert evidence["attempts"][0]["transport_retries"] == expected
    assert "transport_retries" not in evidence["attempts"][1]
    assert first["controls"]["max_retries"] == 0


def test_an_accepted_run_evidence_carries_the_retry_and_keeps_max_retries_zero(
    tmp_path: Path,
) -> None:
    result = _run(tmp_path, _plan_then_artifact(connection_error()))

    assert result.status == "accepted"
    evidence = load_failure_evidence(tmp_path / "package.failure-evidence.json")
    first = evidence["attempts"][0]
    assert first["transport_retries"][0]["retry_of"]["type"] == "APIConnectionError"
    assert first["controls"]["value"]["max_retries"] == 0
    assert evidence["budget"]["task_spent"] == 3


def test_a_ledger_without_a_retry_has_no_retry_key(tmp_path: Path) -> None:
    result = _run(tmp_path, _plan_then_artifact())

    assert all("transport_retries" not in record for record in result.ledger)


def test_two_transport_errors_fail_the_stage_after_two_requests(tmp_path: Path) -> None:
    failure = connection_error()
    budget = AuthoringBudget(aggregate_limit=10, task_limit=10, author_limit=10, review_limit=10)
    client = scripted_client([failure, failure])

    result = _run(tmp_path, client, budget=budget)

    assert result.status == "transport_failure"
    assert len(client.requests) == 2
    assert budget.total_dispatched == 2
    assert [finding.code for finding in result.findings] == ["transport_failure"]
    assert result.ledger[0]["transport_retries"][0]["retry_of"]["type"] == "APIConnectionError"


def test_a_budget_with_no_request_left_refuses_the_retry(tmp_path: Path) -> None:
    budget = AuthoringBudget(aggregate_limit=1, task_limit=10, author_limit=10, review_limit=10)
    client = scripted_client([connection_error(), chat_completion()])

    result = _run(tmp_path, client, budget=budget)

    assert result.status == "transport_failure"
    assert len(client.requests) == 1
    assert budget.total_dispatched == 1
    assert [finding.code for finding in result.findings] == ["transport_failure"]
    assert "transport_retries" not in result.ledger[0]


def test_a_non_retryable_failure_costs_one_request(tmp_path: Path) -> None:
    budget = AuthoringBudget(aggregate_limit=10, task_limit=10, author_limit=10, review_limit=10)
    client = scripted_client([status_error(400)])

    result = _run(tmp_path, client, budget=budget)

    assert result.status == "transport_failure"
    assert len(client.requests) == 1
    assert budget.total_dispatched == 1


# --- orchestrator: the tier fallback is one more reserved request ---------------------


def _tiered_run(tmp_path: Path, client: FakeOpenAI, budget: AuthoringBudget) -> Any:
    return stage_local_orchestrator(
        transport=_transport(client, service_tier="flex", service_tier_fallback="default"),
        package_dir=tmp_path / "package",
        task_id="retry-task",
        budget=budget,
    ).run(_view(), _authoring_inventory(), _authoring_runtime_contract())


def test_a_rate_limit_with_one_request_left_sends_no_fallback(tmp_path: Path) -> None:
    budget = AuthoringBudget(aggregate_limit=1, task_limit=1, author_limit=1, review_limit=1)
    client = scripted_client([status_error(429), chat_completion(json.dumps(_authoring_plan()))])

    result = _tiered_run(tmp_path, client, budget)

    assert result.status == "transport_failure"
    assert len(client.requests) == 1
    assert budget.total_dispatched == 1
    assert "transport_retries" not in result.ledger[0]


def test_a_rate_limit_with_two_requests_left_counts_both(tmp_path: Path) -> None:
    budget = AuthoringBudget(aggregate_limit=10, task_limit=10, author_limit=10, review_limit=10)
    client = _plan_then_artifact(status_error(429))

    result = _tiered_run(tmp_path, client, budget)

    assert result.status == "accepted"
    assert len(client.requests) == 3
    assert budget.total_dispatched == 3
    assert budget.dispatched_by_task["retry-task"] == 3
    assert result.ledger[0]["transport_retries"] == [
        {
            "attempt": 2,
            "retry_of": {"type": "RateLimitError", "status_code": 429},
            "reason": "service_tier_fallback",
        }
    ]
    assert "transport_retries" not in result.ledger[1]


def test_a_fallback_then_a_transport_error_cannot_pass_the_cap(tmp_path: Path) -> None:
    budget = AuthoringBudget(aggregate_limit=2, task_limit=2, author_limit=2, review_limit=2)
    client = scripted_client(
        [status_error(429), status_error(502), chat_completion(json.dumps(_authoring_plan()))]
    )

    result = _tiered_run(tmp_path, client, budget)

    assert result.status == "transport_failure"
    assert len(client.requests) == 2
    assert budget.total_dispatched == 2
    assert [retry["attempt"] for retry in result.ledger[0]["transport_retries"]] == [2]
