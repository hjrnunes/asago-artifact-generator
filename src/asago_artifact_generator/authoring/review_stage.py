"""The authoring orchestrator: runs plan, artifact, review, and correction stages
within the policy's request allowance.  It writes the package when the run is
accepted, and the failure-evidence record for every run that dispatched a
request or recorded a finding.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from .checks import (
    _is_blocked_plan,
)
from .core import (
    PromptPacket,
    PromptPreflightError,
    ReviewResponseError,
    TransportResponse,
    _safe_error,
)
from .journal import (
    DispatchErrored,
    LedgerFindingsRecorded,
    ReviewControlsRecorded,
    ReviewDecided,
    ReviewEvidenceRecorded,
    ReviewFailed,
    ReviewRetryRecorded,
    RunFindingRecorded,
)
from .package_assembly import _persist_blocked_plan
from .response_decode import (
    _response_parts,
)
from .review import (
    RejectedReviewResponse,
    _review_configuration_digest,
    _review_contract_digest,
    _review_packet_digests,
    _review_question_ids,
    _scope_review_response,
    parse_review_response,
    review_truncation_findings,
)
from .stage_loop import (
    Review,
    ReviewAnswered,
    ReviewSkipped,
    ReviewStopped,
    StageEvent,
    _ReviewOutcome,
    _StageStop,
)
from .transitions import (
    preflight_stop,
    review_controls,
    review_failure_statuses,
    review_rejection,
    semantic_finding_objects,
)

if TYPE_CHECKING:
    from .orchestrator import _Stage


class ReviewStage:
    """Run a stage review and route a response that failed its checks.

    Mixed into ``AuthoringOrchestrator``, which owns the state these methods use.
    """

    def _review_event(self, action: Review, stage: _Stage) -> StageEvent:
        """Dispatch the review packet ``action`` names and report its closed outcome.

        A blocked plan ends the stage here, before any review packet exists, and
        a stage with no review packet accepts its checked candidate unchanged.
        """

        if stage.may_block and _is_blocked_plan(action.candidate):
            _persist_blocked_plan(self.package_dir, action.candidate)
            return ReviewStopped(_StageStop("blocked"))
        if stage.review_packet is None:
            return ReviewSkipped(action.candidate)
        try:
            packet = stage.review_packet(action.candidate, action.prior_round, action.rejected)
        except PromptPreflightError as exc:
            return ReviewStopped(preflight_stop(exc, stage.review_stage))
        outcome = self._semantic_review(
            stage.key, packet, retries_dispatch=action.rejected_dispatch
        )
        return ReviewAnswered(
            action.candidate, outcome, semantic_finding_objects(outcome, stage.key)
        )

    def _semantic_review(
        self, review_key: str, packet: PromptPacket, *, retries_dispatch: int | None = None
    ) -> _ReviewOutcome:
        """Dispatch one semantic review and classify its closed outcome.

        ``retries_dispatch`` names the dispatch whose rejected response this
        review asks again after.  The retry spends the stage's review-retry
        allowance only once the budget reserved it and its dispatch opened.
        """

        assert self._review_status is not None
        started = time.monotonic()
        try:
            response = self._dispatch(packet)
        except Exception as exc:
            if retries_dispatch is not None and self._journal.open_dispatch() is not None:
                self._record_review_retry(review_key, retries_dispatch)
            finding = self._record_dispatch_failure(exc, packet, started)
            status, self._review_status[review_key] = review_failure_statuses(finding.code)
            return _ReviewOutcome(decision="", stop=_StageStop(status, (finding,)))
        if retries_dispatch is not None:
            self._record_review_retry(review_key, retries_dispatch)
        raw, effective_controls = self._record_review_response(packet, response)
        # A response the provider stopped at its token limit is incomplete even
        # when its text happens to parse, so it is rejected like a malformed one.
        problems = review_truncation_findings(_response_parts(response)[3], effective_controls)
        try:
            review = parse_review_response(raw)
        except ReviewResponseError as exc:
            problems.extend(exc.findings)
        if problems:
            return self._reject_review_response(
                ReviewResponseError(problems), raw, packet, effective_controls, review_key
            )
        decision_after_scope_filter, in_scope_findings, out_of_scope_findings = (
            _scope_review_response(review, stage=packet.stage)
        )
        review_record = {
            "decision": review.decision,
            "original_decision": review.decision,
            "decision_after_scope_filter": decision_after_scope_filter,
            "summary": review.summary,
            "findings": [dict(item) for item in in_scope_findings],
            "out_of_scope_findings": [dict(item) for item in out_of_scope_findings],
            "question_ids": list(_review_question_ids(packet.stage)),
        }
        self._record_review_transformations(review, packet.stage)
        self._journal.append(ReviewDecided(review_record))
        self._set_review_evidence(
            status={
                "accept": "accepted",
                "revise": "revise",
                "blocked": "blocked",
            }[decision_after_scope_filter],
            effective_controls=effective_controls,
            packet=packet,
            review=review_record,
        )
        self._decoded_responses[packet.stage] = self._journal.reviews[review_key]
        self._journal.flush()
        return _ReviewOutcome(
            decision=decision_after_scope_filter,
            findings=in_scope_findings,
            raw=raw,
        )

    def _record_unavailable_review_dispatch(self, exc: Exception, packet: PromptPacket) -> None:
        """Annotate a dispatched review that raised with its error and controls."""

        effective_controls = self._review_controls(self._journal.dispatch_controls())
        self._journal.append(
            DispatchErrored(_safe_error(exc)), ReviewControlsRecorded(effective_controls)
        )
        self._set_review_evidence(
            status="unavailable",
            effective_controls=effective_controls,
            packet=packet,
        )

    def _record_review_response(
        self, packet: PromptPacket, response: TransportResponse | str | bytes
    ) -> tuple[bytes, dict[str, Any]]:
        """Store a review response as pending evidence.

        Return the raw bytes and the effective controls.
        """

        raw, _usage, controls, _response_capture = _response_parts(response)
        self._raw_responses[packet.stage] = raw
        effective_controls = self._review_controls(controls)
        self._journal.append(ReviewControlsRecorded(effective_controls))
        self._set_review_evidence(
            status="pending",
            effective_controls=effective_controls,
            packet=packet,
        )
        self._journal.flush()
        return raw, effective_controls

    def _reject_review_response(
        self,
        exc: ReviewResponseError,
        raw: bytes,
        packet: PromptPacket,
        effective_controls: dict[str, Any],
        review_key: str,
    ) -> _ReviewOutcome:
        """Record a review response that failed its checks; ask again or stop.

        The response's dispatch keeps its exact bytes, every check finding, and
        the failure.  While the stage's review-retry allowance has room the
        outcome carries the rejected response for the next request, and the
        run records no ``review_unavailable`` finding, since the retry may
        still decide the review; otherwise the stage stops as
        ``review_unavailable``, and the dispatch's evidence attempt also
        records that the allowance is exhausted.
        """

        assert self._review_retry_allowances is not None
        decision = review_rejection(
            review_key,
            packet.stage,
            exc,
            exc.findings,
            retries_left=self._review_retry_allowances[review_key],
        )
        finding = decision.finding
        self._journal.append(LedgerFindingsRecorded("review_error", tuple(exc.findings)))
        self._set_review_evidence(
            status="unavailable",
            effective_controls=effective_controls,
            packet=packet,
        )
        attempt_findings = list(decision.attempt_findings)
        self._record_failures(attempt_findings)
        failure = {
            "phase": "post_response",
            "code": finding.code,
            "detail": finding.detail,
        }
        self._journal.append(ReviewFailed(failure))
        if decision.retry:
            self._journal.flush()
            return _ReviewOutcome(
                decision="",
                rejected=RejectedReviewResponse(raw, tuple(exc.findings)),
                rejected_dispatch=self._journal.dispatches()[-1].dispatch_index,
            )
        self._journal.append(RunFindingRecorded(finding))
        self._journal.flush()
        self._findings.append(finding)
        self._review_status[review_key] = "unavailable"
        stop = _StageStop("review_unavailable", (finding, attempt_findings[-1]))
        return _ReviewOutcome(decision="", stop=stop)

    def _record_review_retry(self, stage: str, rejected_dispatch: int) -> None:
        """Mark the open dispatch as a review retry and spend one from the stage's allowance.

        ``_reject_review_response`` only asks again while the allowance has room.
        """

        assert self._review_retry_allowances is not None
        assert self._review_retry_allowances[stage] > 0
        self._review_retry_allowances[stage] -= 1
        self._journal.append(ReviewRetryRecorded(rejected_dispatch))
        self._record_allowances()

    def _effective_policy_record(self) -> dict[str, Any]:
        """Return the effective stage policy and reviewer controls record."""

        return dict(self._policy_record)

    def _review_controls(self, controls: Any) -> dict[str, Any]:
        """Return redacted effective reviewer controls for durable evidence."""

        return review_controls(self._base_review_controls, controls)

    def _set_review_evidence(
        self,
        *,
        status: str,
        effective_controls: dict[str, Any],
        packet: PromptPacket,
        review: dict[str, Any] | None = None,
    ) -> None:
        """Record the durable review evidence of the open review dispatch."""

        input_digest, candidate_digest = _review_packet_digests(packet)
        response = self._journal.latest_response()
        self._journal.append(
            ReviewEvidenceRecorded(
                review_stage="plan" if packet.stage == "plan_review" else "artifact",
                status=status,
                effective_controls=effective_controls,
                prompt_version=packet.version,
                prompt_sha256=packet.sha256,
                input_sha256=input_digest,
                candidate_sha256=candidate_digest,
                contract_sha256=_review_contract_digest(packet),
                configuration_sha256=_review_configuration_digest(
                    effective_controls,
                    self._effective_policy_record(),
                ),
                raw_response_key=response.raw_response_key if response else None,
                raw=response.raw if response else None,
                review=review,
            )
        )
