"""The OpenAI-compatible provider client used for private-model authoring."""

from __future__ import annotations

import hashlib
import json
import random
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..profiles import DEFAULT_STRICT_JSON_SCHEMA, DEFAULT_TIMEOUT_SECONDS
from ..value_checks import is_nonblank_str
from .context_budget import _context_budget_estimate, _enforce_context_budget
from .core import (
    _CONTEXT_FRAMING_TOKEN_RESERVE,
    _REVIEW_STAGES,
    AUTHORING_MAX_COMPLETION_TOKENS,
    PromptPacket,
    PromptPreflightError,
    TransportResponse,
    _model_dump,
)
from .prompt_safety import _endpoint_identity, _endpoint_prompt_paths
from .provider_calls import (
    ProviderCallIdentity,
    ProviderCallRecord,
    ProviderCallResponse,
    build_error_record,
    build_request,
    build_success_record,
)
from .response_decode import _MISSING, _provider_field, _provider_response_capture

RETRY_DELAY_SECONDS = 1.0
# Why a physical request was sent.  The ledger keeps the first attempt as the
# dispatch record itself and lists later attempts in ``transport_retries``,
# where only the service-tier fallback spells out its reason.
FIRST_ATTEMPT = "first_attempt"
TRANSPORT_RETRY = "transport_retry"
SERVICE_TIER_FALLBACK_REASON = "service_tier_fallback"
RATE_LIMIT_RETRY = "rate_limit_retry"
RATE_LIMIT_MAX_RETRIES = 3
# The recovery request that follows an HTTP 400 naming a parameter or schema mode the
# endpoint rejects (see ``PrivateModelAuthoringTransport._adapt_to_rejection``).
COMPAT_RETRY = "compat_retry"
# Request parameters an endpoint may refuse; a 400 that names one strips it for the rest
# of the client's life.  vLLM-style servers accept both; OpenAI-family chat endpoints
# refuse ``chat_template_kwargs``, the vLLM sampling extras and, for reasoning models, a
# non-default ``temperature`` or ``top_p``.
STRIPPABLE_PARAMETERS = (
    "chat_template_kwargs",
    "temperature",
    "top_p",
    "top_k",
    "repetition_penalty",
)
RATE_LIMIT_BASE_DELAY_SECONDS = 2.0
RATE_LIMIT_MAX_DELAY_SECONDS = 60.0
_sleep = time.sleep
_jitter = random.random


class AttemptRefused(Exception):
    """The request budget refused one more physical request."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"request budget refused the {reason} request")
        self.reason = reason


class RequestBoundary:
    """The one place a physical model request is sent.

    :meth:`dispatch` asks ``gate`` to reserve the request, records the
    attempt with its reason, and sends exactly one request through ``send``.
    Retry and fallback rules decide whether to ask for another dispatch; they
    never send.  ``gate`` returns False to refuse; it may also raise, and the
    exception surfaces unchanged.  Without a gate every attempt is allowed.
    """

    def __init__(
        self, send: Callable[..., Any], gate: Callable[[str], bool] | None = None
    ) -> None:
        self._send = send
        self._gate = gate
        self.attempts: list[dict[str, Any]] = []

    def dispatch(
        self,
        request: dict[str, Any],
        reason: str,
        retry_of: dict[str, Any] | None = None,
        delay: float = 0.0,
    ) -> Any:
        if self._gate is not None and not self._gate(reason):
            raise AttemptRefused(reason)
        self.attempts.append(
            {"attempt": len(self.attempts) + 1, "reason": reason, "retry_of": retry_of}
        )
        if reason == TRANSPORT_RETRY:
            _sleep(RETRY_DELAY_SECONDS)
        elif delay > 0:
            # Waits only after the gate allowed the request, so a refused retry never sleeps.
            _sleep(delay)
        return self._send(**request)

    def extra_requests(self) -> list[dict[str, Any]]:
        """Return the attempts after the first as the ledger's ``transport_retries``."""

        return [_ledger_retry(attempt) for attempt in self.attempts[1:]]


@dataclass(frozen=True)
class RequestOutcome:
    """What one dispatch's request session did.

    ``attempts`` counts the physical requests the session sent; ``retries``
    lists the requests after the first in the ledger's shape.
    """

    attempts: int = 0
    retries: tuple[dict[str, Any], ...] = ()


class RequestSession:
    """The budget hook and outcome of one logical request.

    The caller creates one session per dispatch and passes it to
    :meth:`PrivateModelAuthoringTransport.complete`.  The session's boundary
    asks :meth:`allow` before every physical request; a refusal raises
    :class:`AttemptRefused` and sends nothing.  ``reserve`` receives each
    request's reason and reports whether the session may send it; without a
    reserve hook every request is allowed.  After the call, returned or
    raised, :meth:`outcome` reports what the session did.
    """

    def __init__(self, reserve: Callable[[str], bool] | None = None) -> None:
        self._reserve = reserve
        self._boundary: RequestBoundary | None = None

    def allow(self, reason: str) -> bool:
        """Report whether the physical request of *reason* may be sent."""

        return True if self._reserve is None else self._reserve(reason)

    def new_boundary(self, send: Callable[..., Any]) -> RequestBoundary:
        """Return the boundary that asks this session before it sends."""

        self._boundary = RequestBoundary(send, self.allow)
        return self._boundary

    def outcome(self) -> RequestOutcome:
        """Report the attempts this session sent."""

        if self._boundary is None:
            return RequestOutcome()
        return RequestOutcome(
            attempts=len(self._boundary.attempts),
            retries=tuple(self._boundary.extra_requests()),
        )


def _ledger_retry(attempt: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {"attempt": attempt["attempt"], "retry_of": attempt["retry_of"]}
    if attempt["reason"] != TRANSPORT_RETRY:
        record["reason"] = attempt["reason"]
    return record


def retryable_failure(error: BaseException) -> dict[str, Any] | None:
    """Describe *error* as ``{"type", "status_code"}`` when it earns the one retry.

    A request retries after an HTTP 5xx status or a connection error that is
    not a timeout.  A timeout, every 4xx status (429 included), and every
    other error never retries.
    """

    import openai

    if isinstance(error, openai.APITimeoutError):
        return None
    if isinstance(error, openai.APIConnectionError):
        return {"type": type(error).__name__, "status_code": None}
    if isinstance(error, openai.APIStatusError) and 500 <= error.status_code <= 599:
        return {"type": type(error).__name__, "status_code": error.status_code}
    return None


def rate_limit_delay(error: BaseException, retry_index: int) -> float:
    """Return the seconds to wait before rate-limit retry number *retry_index* (0-based).

    A numeric ``Retry-After`` header wins; otherwise the wait doubles from
    :data:`RATE_LIMIT_BASE_DELAY_SECONDS` with up to one second of jitter.
    Either way it never exceeds :data:`RATE_LIMIT_MAX_DELAY_SECONDS`.
    """

    headers = getattr(getattr(error, "response", None), "headers", None)
    raw = headers.get("retry-after") if headers is not None else None
    if raw is not None:
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            seconds = -1.0
        if seconds >= 0 and seconds == seconds:
            return min(seconds, RATE_LIMIT_MAX_DELAY_SECONDS)
    backoff = RATE_LIMIT_BASE_DELAY_SECONDS * 2**retry_index + _jitter()
    return min(backoff, RATE_LIMIT_MAX_DELAY_SECONDS)


class PrivateModelAuthoringTransport:
    """Explicit OpenAI-compatible private authoring client.

    The SDK's own retries are off (``max_retries = 0``).  Every physical
    request goes through one :class:`RequestBoundary`: the first attempt, the
    one retry after a transport error (see :func:`retryable_failure`), the
    service-tier fallback after a rate limit, and up to
    :data:`RATE_LIMIT_MAX_RETRIES` backed-off retries of a 429 that the fallback
    did not resolve.  Each call opens a
    :class:`RequestSession` (the caller's, when given) that reserves every
    physical request before it is sent and reports the requests after the
    first.
    """

    max_retries = 0

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        profile_name: str | None = None,
        temperature: float = 0.0,
        extra_body: dict[str, Any] | None = None,
        review_extra_body: dict[str, Any] | None = None,
        max_completion_tokens: int | None = None,
        context_window_tokens: int | None = None,
        review_fill_context: bool = False,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        service_tier_fallback: str | None = None,
        sampling_controls: bool = True,
        strict_json_schema: bool = DEFAULT_STRICT_JSON_SCHEMA,
        timeout: float | int = DEFAULT_TIMEOUT_SECONDS,
        client: Any | None = None,
        call_recorder: Callable[[ProviderCallRecord], None] | None = None,
    ) -> None:
        """Create the client.

        ``call_recorder`` receives one record per physical request, successes
        and errors alike; it never sees the endpoint or the key.

        ``client`` replaces the ``openai.OpenAI`` client that the endpoint
        options would build; replay passes one that serves recorded responses.
        ``extra_body`` applies to author and correction requests.  When
        ``review_extra_body`` is supplied it replaces ``extra_body`` for
        semantic-review requests; otherwise reviews use ``extra_body`` too.

        With ``review_fill_context``, a semantic-review request's completion
        limit is the context window minus the conservative prompt estimate and
        the framing reserve.  The context guard still reserves
        ``max_completion_tokens``, so a review that passes the guard never
        receives less than that limit.
        """

        from openai import OpenAI

        _validate_transport_options(
            max_completion_tokens=max_completion_tokens,
            context_window_tokens=context_window_tokens,
            review_fill_context=review_fill_context,
        )
        self.model = model
        self.profile_name = profile_name
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort
        self.service_tier = service_tier
        self.service_tier_fallback = service_tier_fallback
        self.sampling_controls = sampling_controls
        self.strict_json_schema = strict_json_schema
        self.timeout = timeout
        self.last_controls: dict[str, Any] | None = None
        # Parameters an endpoint refused with a 400, and the hashes of JSON schemas it
        # refused in strict mode; both are learned once per client and never reset.
        self.stripped_parameters: set[str] = set()
        self.non_strict_schemas: set[str] = set()
        self.extra_body = deepcopy(extra_body) if extra_body is not None else None
        self.review_extra_body = (
            deepcopy(review_extra_body) if review_extra_body is not None else None
        )
        self.max_completion_tokens = max_completion_tokens
        self.context_window_tokens = context_window_tokens
        self.review_fill_context = review_fill_context
        self._endpoint_netloc, self._endpoint_hostname = _endpoint_identity(base_url)
        client_options: dict[str, Any] = {
            "base_url": base_url,
            "api_key": api_key,
            "max_retries": 0,
            "timeout": timeout,
        }
        self._client = client if client is not None else OpenAI(**client_options)
        self._boundary = RequestBoundary(self._client.chat.completions.create)
        self.call_recorder = call_recorder

    def extra_body_for(self, packet: PromptPacket) -> dict[str, Any] | None:
        """Return the extra_body controls for this packet's role."""

        body = (
            self.review_extra_body
            if packet.stage in _REVIEW_STAGES and self.review_extra_body is not None
            else self.extra_body
        )
        if body is None:
            return None
        result = deepcopy(body)
        if not self.sampling_controls:
            for key in ("chat_template_kwargs", "temperature", "top_p", "top_k", "seed"):
                result.pop(key, None)
        return result or None

    def max_completion_tokens_for(self, packet: PromptPacket) -> int | None:
        """Return the completion limit sent with this packet."""

        if (
            self.review_fill_context
            and packet.stage in _REVIEW_STAGES
            and self.context_window_tokens is not None
            and self.max_completion_tokens is not None
        ):
            estimate = _context_budget_estimate(packet)["estimated_prompt_tokens"]
            filled = self.context_window_tokens - int(estimate) - _CONTEXT_FRAMING_TOKEN_RESERVE
            # The default completion limit is a floor that a review fills from
            # the remaining context; treat a larger profile completion limit
            # as the review role's explicit cap. A 1.05M context must not turn
            # a review into a million-token request.
            if self.max_completion_tokens > AUTHORING_MAX_COMPLETION_TOKENS:
                return min(filled, self.max_completion_tokens)
            return max(filled, self.max_completion_tokens)
        return self.max_completion_tokens

    def complete(
        self, packet: PromptPacket, session: RequestSession | None = None
    ) -> TransportResponse:
        """Complete one logical request; *session* reserves and records each attempt."""

        session = session if session is not None else RequestSession()
        self._boundary = session.new_boundary(self._recording_create(packet))
        self.preflight_context_budget(packet)
        extra_body = self.extra_body_for(packet)
        max_completion_tokens = self.max_completion_tokens_for(packet)
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": packet.system},
                {"role": "user", "content": packet.user},
            ],
        }
        if self.sampling_controls and "temperature" not in self.stripped_parameters:
            request["temperature"] = self.temperature
        if extra_body is not None:
            request["extra_body"] = deepcopy(extra_body)
        self._apply_learned_compat(request)
        extra_body = request.get("extra_body")
        if max_completion_tokens is not None:
            request["max_completion_tokens"] = max_completion_tokens
        if self.reasoning_effort is not None:
            request["reasoning_effort"] = self.reasoning_effort
        if self.service_tier is not None:
            request["service_tier"] = self.service_tier
        response = self._create(request, extra_body, max_completion_tokens)
        choice = response.choices[0]
        message = choice.message
        provider_model = getattr(response, "model", None)
        content = _provider_field(message, "content")
        return TransportResponse(
            raw=content.encode("utf-8") if isinstance(content, str) else b"",
            usage=_model_dump(getattr(response, "usage", None)),
            controls=deepcopy(self.last_controls) if self.last_controls is not None else {},
            response_capture=_provider_response_capture(choice, message),
            provider_model=provider_model if is_nonblank_str(provider_model) else None,
        )

    def _recording_create(self, packet: PromptPacket) -> Callable[..., Any]:
        """Return the SDK create call, wrapped to record each physical request when asked."""

        create = self._client.chat.completions.create
        recorder = self.call_recorder
        if recorder is None:
            return create

        def send(**request: Any) -> Any:
            attempt = self._boundary.attempts[-1]
            identity = ProviderCallIdentity(
                task_id=None,
                scenario_id=None,
                stage=packet.stage,
                attempt_number=attempt["attempt"],
                attempt_reason=attempt["reason"],
            )
            parameters = {
                key: value for key, value in request.items() if key not in ("model", "messages")
            }
            recorded = build_request(request["model"], request["messages"], deepcopy(parameters))
            timestamp = datetime.now(UTC).isoformat()
            started = time.monotonic()
            try:
                response = create(**request)
            except Exception as error:
                recorder(
                    build_error_record(
                        identity=identity,
                        request=recorded,
                        error=error,
                        timestamp=timestamp,
                        duration_ms=_elapsed_ms(started),
                    )
                )
                raise
            recorder(
                build_success_record(
                    identity=identity,
                    request=recorded,
                    response=_response_record(response),
                    timestamp=timestamp,
                    duration_ms=_elapsed_ms(started),
                )
            )
            return response

        return send

    def _create(
        self,
        request: dict[str, Any],
        extra_body: dict[str, Any] | None,
        max_completion_tokens: int | None,
    ) -> Any:
        """Dispatch the request; after a 429, try the fallback tier, then back off and retry."""

        self.last_controls = self._request_controls(
            extra_body=extra_body,
            max_completion_tokens=max_completion_tokens,
            service_tier=request.get("service_tier"),
            fallback_used=False,
        )
        try:
            return self._send(request, FIRST_ATTEMPT)
        except self._rate_limit_error_type() as rate_limit:
            if self.service_tier is None or self.service_tier_fallback is None:
                return self._back_off(request, rate_limit)
            try:
                return self._fall_back(request, rate_limit, extra_body, max_completion_tokens)
            except self._rate_limit_error_type() as limited_again:
                if limited_again is rate_limit:
                    raise
                fallback_request = deepcopy(request)
                fallback_request["service_tier"] = self.service_tier_fallback
                return self._back_off(fallback_request, limited_again)

    def _back_off(self, request: dict[str, Any], rate_limit: BaseException) -> Any:
        """Retry a 429 after a wait, up to the bound; a refusal or exhaustion surfaces it."""

        for retry_index in range(RATE_LIMIT_MAX_RETRIES):
            retry_of = {"type": type(rate_limit).__name__, "status_code": 429}
            try:
                return self._send(
                    request,
                    RATE_LIMIT_RETRY,
                    retry_of,
                    delay=rate_limit_delay(rate_limit, retry_index),
                )
            except AttemptRefused:
                raise rate_limit from None
            except self._rate_limit_error_type() as limited_again:
                rate_limit = limited_again
        raise rate_limit

    def _fall_back(
        self,
        request: dict[str, Any],
        rate_limit: BaseException,
        extra_body: dict[str, Any] | None,
        max_completion_tokens: int | None,
    ) -> Any:
        """Ask for the fallback-tier request; a refusal surfaces the rate limit."""

        sent_controls = self.last_controls
        fallback_request = deepcopy(request)
        fallback_request["service_tier"] = self.service_tier_fallback
        self.last_controls = self._request_controls(
            extra_body=extra_body,
            max_completion_tokens=max_completion_tokens,
            service_tier=fallback_request["service_tier"],
            fallback_used=True,
        )
        retry_of = {"type": type(rate_limit).__name__, "status_code": 429}
        try:
            return self._send(fallback_request, SERVICE_TIER_FALLBACK_REASON, retry_of)
        except AttemptRefused:
            self.last_controls = sent_controls
            raise rate_limit from None

    def _send(
        self,
        request: dict[str, Any],
        reason: str,
        retry_of: dict[str, Any] | None = None,
        delay: float = 0.0,
    ) -> Any:
        """Dispatch one request; after a transport error, ask once for a retry."""

        try:
            return self._boundary.dispatch(request, reason, retry_of, delay)
        except Exception as error:
            rejection = self._adapt_to_rejection(request, error)
            if rejection is not None:
                return self._send(request, COMPAT_RETRY, rejection)
            failure = retryable_failure(error)
            if failure is None:
                raise
            return self._retry(request, failure, error)

    def _apply_learned_compat(self, request: dict[str, Any]) -> None:
        """Drop what this client already learned the endpoint refuses."""

        self._strip_parameters(request, self.stripped_parameters)
        for holder in _response_format_holders(request):
            schema = holder["response_format"]["json_schema"]
            if _schema_hash(schema) in self.non_strict_schemas:
                schema["strict"] = False

    @staticmethod
    def _strip_parameters(request: dict[str, Any], names: set[str]) -> None:
        for name in names:
            request.pop(name, None)
            body = request.get("extra_body")
            if isinstance(body, dict):
                body.pop(name, None)
                if not body:
                    request.pop("extra_body")

    def _adapt_to_rejection(
        self, request: dict[str, Any], error: Exception
    ) -> dict[str, Any] | None:
        """Change *request* for an HTTP 400 that names a refused parameter or schema mode.

        A 400 that names ``chat_template_kwargs`` or ``temperature`` strips it, and a 400
        about a strict JSON schema turns that schema's ``strict`` off.  Each lesson is cached
        on the client, so later requests are built without the refused control and at
        most one request per lesson ever fails.  Returns the recorded ``retry_of`` when the
        request changed and should be asked for again, otherwise None.
        """

        import openai

        if not isinstance(error, openai.BadRequestError):
            return None
        # The failed attempt's request may be held by a recorder; adapt copies, not it.
        for key in ("extra_body", "response_format"):
            if key in request:
                request[key] = deepcopy(request[key])
        message = _rejection_text(error).lower()
        carried = {name for name in STRIPPABLE_PARAMETERS if _carries(request, name)}
        names = {name for name in carried if name in message}
        changed = bool(names)
        if names:
            self.stripped_parameters |= names
            self._strip_parameters(request, names)
        if "strict" in message or "schema" in message or "required" in message:
            for holder in _response_format_holders(request):
                schema = holder["response_format"]["json_schema"]
                if schema.get("strict") is True:
                    schema["strict"] = False
                    self.non_strict_schemas.add(_schema_hash(schema))
                    changed = True
        if not changed:
            return None
        if self.last_controls is not None:
            self._refresh_controls(request)
        return {"type": type(error).__name__, "status_code": 400}

    def _refresh_controls(self, request: dict[str, Any]) -> None:
        """Make the recorded controls state what the adapted request carries."""

        controls = self.last_controls
        assert controls is not None
        if "temperature" not in request:
            controls.pop("temperature", None)
        if "extra_body" in request:
            controls["extra_body"] = deepcopy(request["extra_body"])
        else:
            controls.pop("extra_body", None)
        if self.stripped_parameters:
            controls["stripped_parameters"] = sorted(self.stripped_parameters)
        if self.non_strict_schemas:
            controls["strict_json_schema_refused"] = len(self.non_strict_schemas)

    def _retry(self, request: dict[str, Any], failure: dict[str, Any], error: Exception) -> Any:
        """Ask for the one transport retry; a refusal surfaces the first error."""

        try:
            return self._boundary.dispatch(request, TRANSPORT_RETRY, failure)
        except AttemptRefused:
            raise error from None

    def _request_controls(
        self,
        *,
        extra_body: dict[str, Any] | None,
        max_completion_tokens: int | None,
        service_tier: Any,
        fallback_used: bool,
    ) -> dict[str, Any]:
        """Return the non-secret controls for the request currently in flight."""

        controls: dict[str, Any] = {"max_retries": 0}
        if self.sampling_controls:
            controls.update({"temperature": self.temperature, "extra_body": extra_body})
        elif extra_body is not None:
            controls["extra_body"] = extra_body
        controls.update(
            _present_controls(
                max_completion_tokens=max_completion_tokens,
                context_window_tokens=self.context_window_tokens,
                reasoning_effort=self.reasoning_effort,
            )
        )
        if service_tier is not None:
            controls["service_tier"] = service_tier
            controls["service_tier_requested"] = self.service_tier
        if self.service_tier_fallback is not None:
            controls["service_tier_fallback"] = self.service_tier_fallback
            controls["service_tier_fallback_used"] = fallback_used
        if not self.sampling_controls:
            controls["sampling_controls"] = False
        controls["strict_json_schema"] = self.strict_json_schema
        controls["timeout"] = self.timeout
        return controls

    @staticmethod
    def _rate_limit_error_type() -> type[BaseException]:
        """Resolve the SDK exception lazily so offline fakes remain simple."""

        from openai import RateLimitError

        return RateLimitError

    def preflight_context_budget(self, packet: PromptPacket) -> dict[str, int] | None:
        """Expose the guard so orchestration can reject before reserving budget.

        The guard also rejects a prompt that names this transport's configured
        endpoint, whatever the provenance of the text that carries it.
        """

        paths = _endpoint_prompt_paths(packet, self._endpoint_netloc, self._endpoint_hostname)
        if paths:
            raise PromptPreflightError(f"secret-bearing authoring evidence: {', '.join(paths)}")
        if self.context_window_tokens is None or self.max_completion_tokens is None:
            return None
        return _enforce_context_budget(
            packet,
            context_window_tokens=self.context_window_tokens,
            max_completion_tokens=self.max_completion_tokens,
        )


def _carries(request: dict[str, Any], name: str) -> bool:
    body = request.get("extra_body")
    return name in request or (isinstance(body, dict) and name in body)


def _rejection_text(error: BaseException) -> str:
    """The provider's own words for a 400: the message plus its decoded body."""

    body = getattr(error, "body", None)
    try:
        encoded = json.dumps(body, default=str) if body is not None else ""
    except (TypeError, ValueError):
        encoded = ""
    return f"{error} {encoded}"


def _response_format_holders(request: dict[str, Any]) -> list[dict[str, Any]]:
    """The mappings of *request*, itself and its extra_body, that hold a json_schema format."""

    holders = [request]
    body = request.get("extra_body")
    if isinstance(body, dict):
        holders.append(body)
    return [
        holder
        for holder in holders
        if isinstance(holder.get("response_format"), dict)
        and isinstance(holder["response_format"].get("json_schema"), dict)
    ]


def _schema_hash(json_schema: dict[str, Any]) -> str:
    """Hash the schema without its strict flag, so one schema has one identity."""

    payload = {key: value for key, value in json_schema.items() if key != "strict"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _elapsed_ms(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


def _text_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _response_record(response: Any) -> ProviderCallResponse:
    """Copy the provider's reply verbatim; a field the provider left out is None."""

    choices = _provider_field(response, "choices")
    choice = choices[0] if choices not in (_MISSING, None) and len(choices) else None
    message = _provider_field(choice, "message") if choice is not None else _MISSING
    reasoning: Any = _MISSING
    for name in ("reasoning_content", "reasoning"):
        reasoning = _provider_field(message, name) if message is not _MISSING else _MISSING
        if reasoning is not _MISSING:
            break
    return ProviderCallResponse(
        id=_text_or_none(_provider_field(response, "id")),
        model=_text_or_none(_provider_field(response, "model")),
        finish_reason=(
            _text_or_none(_provider_field(choice, "finish_reason")) if choice is not None else None
        ),
        usage=_model_dump(getattr(response, "usage", None)) or None,
        content=(
            _text_or_none(_provider_field(message, "content")) if message is not _MISSING else None
        ),
        reasoning=_text_or_none(reasoning),
    )


def _present_controls(**values: Any) -> dict[str, Any]:
    return {name: value for name, value in values.items() if value is not None}


def _validate_transport_options(
    *,
    max_completion_tokens: int | None,
    context_window_tokens: int | None,
    review_fill_context: bool,
) -> None:
    """Raise ValueError when the token options contradict each other.

    The profile loader already checked each option on its own.
    """

    if (
        context_window_tokens is not None
        and max_completion_tokens is not None
        and max_completion_tokens + _CONTEXT_FRAMING_TOKEN_RESERVE >= context_window_tokens
    ):
        raise ValueError(
            "max_completion_tokens leaves no room for the prompt in the context window"
        )
    if review_fill_context and (context_window_tokens is None or max_completion_tokens is None):
        raise ValueError(
            "review_fill_context requires context_window_tokens and max_completion_tokens"
        )
