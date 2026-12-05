"""The authoring orchestrator: runs plan, artifact, review, and correction stages
within the policy's request allowance.  It writes the package when the run is
accepted, and the failure-evidence record for every run that dispatched a
request or recorded a finding.
"""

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
from .transitions import (
    dispatch_attempt_indices,
    staged,
)
from .transport import RequestSession


class DispatchRecording:
    """Dispatch one request and journal its opening, response and failure.

    Mixed into ``AuthoringOrchestrator``, which owns the state these methods use.
    """

    def _record_dispatch_failure(
        self,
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
        elif isinstance(exc, PromptPreflightError) and not self._journal.dispatches():
            # The first request of the run has no earlier attempt to carry the
            # failure, so it ends like a packet-build preflight failure.
            finding = _prompt_preflight_finding(exc, packet.stage)
        else:
            finding = staged(Finding(failure_code, _safe_error(exc), path))
        self._findings.append(finding)
        if finding.code in {"prompt_overflow", "budget_exhausted", "prompt_preflight"}:
            # These stops happen before dispatch: no ledger record or stage
            # attempt exists to annotate.
            self._record_run_finding(finding)
            return finding
        if self._journal.open_dispatch() is not None:
            if packet.stage in _REVIEW_STAGES:
                self._record_unavailable_review_dispatch(exc, packet)
            else:
                self._journal.append(DispatchErrored(_safe_error(exc)))
        self._record_unavailable_response(
            reason="provider_failure",
            detail=_safe_error(exc),
            finding=finding,
            elapsed_ms=(time.monotonic() - started) * 1000,
        )
        return finding

    def _dispatch(self, packet: PromptPacket) -> TransportResponse | str | bytes:
        self._journal.append(DispatchRequested(packet.stage))
        # Reject an over-budget request before reserving an author/reviewer slot.
        context_preflight = getattr(self.transport, "preflight_context_budget", None)
        if callable(context_preflight):
            context_preflight(packet)
        role = "reviewer" if packet.stage in _REVIEW_STAGES else "author"
        opened: list[int] = []
        session = self._request_session(packet, role, opened)
        try:
            response = self.transport.complete(packet, session=session)
        except Exception:
            self._record_request_outcome(session)
            if opened:
                self._record_transport_failure_controls()
            raise
        self._record_request_outcome(session)
        self._record_dispatch_response(opened[0], response)
        self._journal.flush()
        return response

    def _request_session(
        self, packet: PromptPacket, role: str, opened: list[int]
    ) -> RequestSession:
        """Return this dispatch's session; it reserves every physical request.

        The transport asks the session before each attempt (first attempt,
        transport retry, service-tier fallback).  The first reservation opens
        the dispatch record and appends its index to *opened*, so a budget stop
        before the first request leaves no dispatch event behind.  A later
        request that the budget refuses makes the session refuse it.
        """

        return RequestSession(lambda _reason: self._reserve_physical_request(packet, role, opened))

    def _record_request_outcome(self, session: RequestSession) -> None:
        """Journal the physical requests the session sent after the first."""

        for retry in session.outcome().retries:
            self._journal.append(
                TransportRetried(retry["attempt"], retry["retry_of"], retry.get("reason"))
            )

    def _reserve_physical_request(
        self, packet: PromptPacket, role: str, opened: list[int]
    ) -> bool:
        """Reserve one physical request; report whether a request after the first may go.

        The first request reserves before any ledger or evidence record
        exists, so a budget stop raises and leaves no dispatch event behind;
        its reservation then opens the dispatch.  A later request that the
        budget refuses returns False.
        """

        if not opened:
            self.budget.reserve(self.task_id, role=role)
            opened.append(len(self._journal.dispatches()) + 1)
            self._journal.append(
                BudgetRecorded(self.budget.snapshot(self.task_id)),
                self._dispatch_opened(packet, opened[0], role),
            )
            self._journal.flush()
            return True
        try:
            self.budget.reserve(self.task_id, role=role)
        except BudgetExceeded:
            return False
        self._journal.append(BudgetRecorded(self.budget.snapshot(self.task_id)))
        return True

    def _dispatch_attempt_indices(self, packet: PromptPacket) -> tuple[int, int]:
        """Return the stage attempt index and the per-failed-stage correction index."""

        failed_stage = (
            packet.payload.get("failed_stage") if isinstance(packet.payload, dict) else None
        )
        return dispatch_attempt_indices(
            packet.stage,
            stage_dispatches=sum(
                1 for prior in self._journal.dispatches() if prior.packet.stage == packet.stage
            ),
            stage_corrections=sum(
                1 for prior in self._journal.corrections() if prior.failed_stage == failed_stage
            ),
        )

    def _dispatch_model_identity(self) -> dict[str, Any]:
        """Return the requested model identity before the provider reports its own."""

        profile_alias = getattr(self.transport, "profile_name", None)
        if not isinstance(profile_alias, str) or not profile_alias.strip():
            profile_alias = None
        requested_model = getattr(self.transport, "model", None)
        if not isinstance(requested_model, str) or not requested_model.strip():
            requested_model = None
        return {
            "profile_alias": profile_alias,
            "requested_model": requested_model,
            "returned_model": metadata_record(None, unavailable_reason="not_returned"),
        }

    def _dispatch_opened(
        self, packet: PromptPacket, dispatch_index: int, role: str
    ) -> DispatchOpened:
        """Return the event that opens the ledger record and attempt of a dispatch."""

        stage_attempt_index, correction_index = self._dispatch_attempt_indices(packet)
        reviewed = packet.stage in _REVIEW_STAGES
        return DispatchOpened(
            dispatch_index=dispatch_index,
            attempt_index=stage_attempt_index,
            correction_index=correction_index,
            role=role,
            task_id=self.task_id,
            packet=packet,
            policy=self._effective_policy_record(),
            model_identity=self._dispatch_model_identity(),
            review=self._review_dispatch_fields(packet) if reviewed else None,
            reviewed_candidate=review_packet_candidate(packet) if reviewed else None,
        )

    def _review_dispatch_fields(self, packet: PromptPacket) -> dict[str, Any]:
        """Return the pending review fields that a review dispatch adds to its record."""

        input_digest, candidate_digest = _review_packet_digests(packet)
        effective_controls = self._review_controls(None)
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
                    self._effective_policy_record(),
                ),
                "effective_controls": effective_controls,
            },
        }

    def _record_transport_failure_controls(self) -> None:
        """Keep the controls a transport reports for a request that raised."""

        last_controls = getattr(self.transport, "last_controls", None)
        if isinstance(last_controls, dict):
            self._journal.append(FailureControlsRecorded(last_controls))

    def _record_dispatch_response(
        self,
        dispatch_index: int,
        response: TransportResponse | str | bytes,
    ) -> None:
        """Record the returned model, raw bytes, usage, and controls of a response."""

        provider_model = (
            response.provider_model if isinstance(response, TransportResponse) else None
        )
        raw, usage, controls, response_capture = _response_parts(response)
        raw_key = f"dispatch:{dispatch_index}"
        self._raw_responses[raw_key] = raw
        self._journal.append(
            ResponseReturned(
                raw_response_key=raw_key,
                raw=raw,
                usage=usage,
                controls=controls,
                response_capture=response_capture,
                provider_model=provider_model,
            )
        )
