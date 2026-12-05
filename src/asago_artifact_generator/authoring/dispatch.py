"""Dispatch one request through the transport and journal its opening, response and failure."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from ..failure_evidence import metadata_record
from .core import (
    _REVIEW_STAGES,
    FINDING_STAGE_KEYS,
    BudgetExceeded,
    Finding,
    PromptOverflowError,
    PromptPacket,
    PromptPreflightError,
    TransportResponse,
    _prompt_overflow_finding,
    _prompt_preflight_finding,
    _safe_error,
)
from .journal import (
    BudgetRecorded,
    DispatchErrored,
    DispatchOpened,
    DispatchRequested,
    FailureControlsRecorded,
    ResponseReturned,
    ReviewControlsRecorded,
    TransportRetried,
)
from .response_decode import (
    _response_parts,
)
from .review import (
    _review_configuration_digest,
    _review_contract_digest,
    _review_packet_digests,
    review_packet_candidate,
)
from .run_record import (
    effective_policy_record,
    effective_review_controls,
    record_run_finding,
    record_unavailable_response,
    set_review_evidence,
)
from .run_state import RunState
from .transitions import (
    dispatch_attempt_indices,
    staged,
)
from .transport import RequestSession


def record_dispatch_failure(
    run: RunState,
    exc: Exception,
    packet: PromptPacket,
    started: float,
    *,
    path: str | None = None,
    failure_code: str = "transport_failure",
) -> Finding:
    """Record a request that returned no response and return its finding.

    ``path`` (default: the packet stage) locates a budget or provider
    failure; a provider failure gets ``failure_code``.
    """

    path = packet.stage if path is None else path
    if isinstance(exc, PromptOverflowError):
        finding = replace(
            _prompt_overflow_finding(exc, packet.stage), stage=FINDING_STAGE_KEYS.get(path)
        )
    elif isinstance(exc, BudgetExceeded):
        finding = staged(Finding("budget_exhausted", _safe_error(exc), path))
    elif isinstance(exc, PromptPreflightError) and not run.journal.dispatches():
        # The first request of the run has no earlier attempt to carry the
        # failure, so it ends like a packet-build preflight failure.
        finding = _prompt_preflight_finding(exc, packet.stage)
    else:
        finding = staged(Finding(failure_code, _safe_error(exc), path))
    run.findings.append(finding)
    if finding.code in {"prompt_overflow", "budget_exhausted", "prompt_preflight"}:
        # These stops happen before dispatch: no ledger record or stage
        # attempt exists to annotate.
        record_run_finding(run, finding)
        return finding
    if run.journal.open_dispatch() is not None:
        if packet.stage in _REVIEW_STAGES:
            record_unavailable_review_dispatch(run, exc, packet)
        else:
            run.journal.append(DispatchErrored(_safe_error(exc)))
    record_unavailable_response(
        run,
        reason="provider_failure",
        detail=_safe_error(exc),
        finding=finding,
        elapsed_ms=(time.monotonic() - started) * 1000,
    )
    return finding


def dispatch(run: RunState, packet: PromptPacket) -> TransportResponse | str | bytes:
    run.journal.append(DispatchRequested(packet.stage))
    # Reject an over-budget request before reserving an author/reviewer slot.
    context_preflight = getattr(run.transport, "preflight_context_budget", None)
    if callable(context_preflight):
        context_preflight(packet)
    role = "reviewer" if packet.stage in _REVIEW_STAGES else "author"
    opened: list[int] = []
    session = request_session(run, packet, role, opened)
    try:
        response = run.transport.complete(packet, session=session)
    except Exception:
        record_request_outcome(run, session)
        if opened:
            record_transport_failure_controls(run)
        raise
    record_request_outcome(run, session)
    record_dispatch_response(run, opened[0], response)
    run.journal.flush()
    return response


def request_session(
    run: RunState, packet: PromptPacket, role: str, opened: list[int]
) -> RequestSession:
    """Return this dispatch's session; it reserves every physical request.

    The transport asks the session before each attempt (first attempt,
    transport retry, service-tier fallback).  The first reservation opens
    the dispatch record and appends its index to *opened*, so a budget stop
    before the first request leaves no dispatch event behind.  A later
    request that the budget refuses makes the session refuse it.
    """

    return RequestSession(lambda _reason: reserve_physical_request(run, packet, role, opened))


def record_request_outcome(run: RunState, session: RequestSession) -> None:
    """Journal the physical requests the session sent after the first."""

    for retry in session.outcome().retries:
        run.journal.append(
            TransportRetried(retry["attempt"], retry["retry_of"], retry.get("reason"))
        )


def reserve_physical_request(
    run: RunState, packet: PromptPacket, role: str, opened: list[int]
) -> bool:
    """Reserve one physical request; report whether a request after the first may go.

    The first request reserves before any ledger or evidence record
    exists, so a budget stop raises and leaves no dispatch event behind;
    its reservation then opens the dispatch.  A later request that the
    budget refuses returns False.
    """

    if not opened:
        run.budget.reserve(run.task_id, role=role)
        opened.append(len(run.journal.dispatches()) + 1)
        run.journal.append(
            BudgetRecorded(run.budget.snapshot(run.task_id)),
            dispatch_opened(run, packet, opened[0], role),
        )
        run.journal.flush()
        return True
    try:
        run.budget.reserve(run.task_id, role=role)
    except BudgetExceeded:
        return False
    run.journal.append(BudgetRecorded(run.budget.snapshot(run.task_id)))
    return True


def packet_attempt_indices(run: RunState, packet: PromptPacket) -> tuple[int, int]:
    """Return the stage attempt index and the per-failed-stage correction index."""

    failed_stage = packet.payload.get("failed_stage") if isinstance(packet.payload, dict) else None
    return dispatch_attempt_indices(
        packet.stage,
        stage_dispatches=sum(
            1 for prior in run.journal.dispatches() if prior.packet.stage == packet.stage
        ),
        stage_corrections=sum(
            1 for prior in run.journal.corrections() if prior.failed_stage == failed_stage
        ),
    )


def dispatch_model_identity(run: RunState) -> dict[str, Any]:
    """Return the requested model identity before the provider reports its own."""

    profile_alias = getattr(run.transport, "profile_name", None)
    if not isinstance(profile_alias, str) or not profile_alias.strip():
        profile_alias = None
    requested_model = getattr(run.transport, "model", None)
    if not isinstance(requested_model, str) or not requested_model.strip():
        requested_model = None
    return {
        "profile_alias": profile_alias,
        "requested_model": requested_model,
        "returned_model": metadata_record(None, unavailable_reason="not_returned"),
    }


def dispatch_opened(
    run: RunState, packet: PromptPacket, dispatch_index: int, role: str
) -> DispatchOpened:
    """Return the event that opens the ledger record and attempt of a dispatch."""

    stage_attempt_index, correction_index = packet_attempt_indices(run, packet)
    reviewed = packet.stage in _REVIEW_STAGES
    return DispatchOpened(
        dispatch_index=dispatch_index,
        attempt_index=stage_attempt_index,
        correction_index=correction_index,
        role=role,
        task_id=run.task_id,
        packet=packet,
        policy=effective_policy_record(run),
        model_identity=dispatch_model_identity(run),
        review=review_dispatch_fields(run, packet) if reviewed else None,
        reviewed_candidate=review_packet_candidate(packet) if reviewed else None,
    )


def review_dispatch_fields(run: RunState, packet: PromptPacket) -> dict[str, Any]:
    """Return the pending review fields that a review dispatch adds to its record."""

    input_digest, candidate_digest = _review_packet_digests(packet)
    effective_controls = effective_review_controls(run, None)
    return {
        "reviewed_input_sha256": input_digest,
        "reviewed_candidate_sha256": candidate_digest,
        "candidate_bytes_sha256": candidate_digest,
        "review": {
            "status": "pending",
            "prompt_version": packet.version,
            "prompt_sha256": packet.sha256,
            "reviewed_input_sha256": input_digest,
            "reviewed_candidate_sha256": candidate_digest,
            "candidate_bytes_sha256": candidate_digest,
            "contract_sha256": _review_contract_digest(packet),
            "configuration_sha256": _review_configuration_digest(
                effective_controls,
                effective_policy_record(run),
            ),
            "effective_controls": effective_controls,
        },
    }


def record_transport_failure_controls(run: RunState) -> None:
    """Keep the controls a transport reports for a request that raised."""

    last_controls = getattr(run.transport, "last_controls", None)
    if isinstance(last_controls, dict):
        run.journal.append(FailureControlsRecorded(last_controls))


def record_dispatch_response(
    run: RunState,
    dispatch_index: int,
    response: TransportResponse | str | bytes,
) -> None:
    """Record the returned model, raw bytes, usage, and controls of a response."""

    provider_model = response.provider_model if isinstance(response, TransportResponse) else None
    raw, usage, controls, response_capture = _response_parts(response)
    raw_key = f"dispatch:{dispatch_index}"
    run.raw_responses[raw_key] = raw
    run.journal.append(
        ResponseReturned(
            raw_response_key=raw_key,
            raw=raw,
            usage=usage,
            controls=controls,
            response_capture=response_capture,
            provider_model=provider_model,
        )
    )


def record_unavailable_review_dispatch(
    run: RunState, exc: Exception, packet: PromptPacket
) -> None:
    """Annotate a dispatched review that raised with its error and controls."""

    effective_controls = effective_review_controls(run, run.journal.dispatch_controls())
    run.journal.append(
        DispatchErrored(_safe_error(exc)), ReviewControlsRecorded(effective_controls)
    )
    set_review_evidence(
        run,
        status="unavailable",
        effective_controls=effective_controls,
        packet=packet,
    )
