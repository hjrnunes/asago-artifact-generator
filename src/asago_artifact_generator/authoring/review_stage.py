"""Run one stage review and route a review response that failed its checks."""

from __future__ import annotations

import time
from typing import Any

from .checks import (
    _is_blocked_plan,
)
from .core import (
    PromptPacket,
    PromptPreflightError,
    ReviewResponseError,
    TransportResponse,
)
from .dispatch import dispatch, record_dispatch_failure
from .journal import (
    LedgerFindingsRecorded,
    ReviewControlsRecorded,
    ReviewDecided,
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
    _review_question_ids,
    _scope_review_response,
    parse_review_response,
    review_truncation_findings,
)
from .run_record import (
    effective_review_controls,
    record_allowances,
    record_failures,
    record_review_transformations,
    set_review_evidence,
)
from .run_state import RunState, Stage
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
    review_failure_statuses,
    review_rejection,
    semantic_finding_objects,
)


def review_event(run: RunState, action: Review, stage: Stage) -> StageEvent:
    """Dispatch the review packet ``action`` names and report its closed outcome.

    A blocked plan ends the stage here, before any review packet exists, and
    a stage with no review packet accepts its checked candidate unchanged.
    """

    if stage.may_block and _is_blocked_plan(action.candidate):
        _persist_blocked_plan(run.package_dir, action.candidate)
        return ReviewStopped(_StageStop("blocked"))
    if stage.review_packet is None:
        return ReviewSkipped(action.candidate)
    try:
        packet = stage.review_packet(action.candidate, action.prior_round, action.rejected)
    except PromptPreflightError as exc:
        return ReviewStopped(preflight_stop(exc, stage.review_stage))
    outcome = semantic_review(run, stage.key, packet, retries_dispatch=action.rejected_dispatch)
    return ReviewAnswered(action.candidate, outcome, semantic_finding_objects(outcome, stage.key))


def semantic_review(
    run: RunState, review_key: str, packet: PromptPacket, *, retries_dispatch: int | None = None
) -> _ReviewOutcome:
    """Dispatch one semantic review and classify its closed outcome.

    ``retries_dispatch`` names the dispatch whose rejected response this
    review asks again after.  The retry spends the stage's review-retry
    allowance only once the budget reserved it and its dispatch opened.
    """

    assert run.review_status is not None
    started = time.monotonic()
    try:
        response = dispatch(run, packet)
    except Exception as exc:
        if retries_dispatch is not None and run.journal.open_dispatch() is not None:
            record_review_retry(run, review_key, retries_dispatch)
        finding = record_dispatch_failure(run, exc, packet, started)
        status, run.review_status[review_key] = review_failure_statuses(finding.code)
        return _ReviewOutcome(decision="", stop=_StageStop(status, (finding,)))
    if retries_dispatch is not None:
        record_review_retry(run, review_key, retries_dispatch)
    raw, effective_controls = record_review_response(run, packet, response)
    # A response the provider stopped at its token limit is incomplete even
    # when its text happens to parse, so it is rejected like a malformed one.
    problems = review_truncation_findings(_response_parts(response)[3], effective_controls)
    try:
        review = parse_review_response(raw)
    except ReviewResponseError as exc:
        problems.extend(exc.findings)
    if problems:
        return reject_review_response(
            run, ReviewResponseError(problems), raw, packet, effective_controls, review_key
        )
    decision_after_scope_filter, in_scope_findings, out_of_scope_findings = _scope_review_response(
        review, stage=packet.stage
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
    record_review_transformations(run, review, packet.stage)
    run.journal.append(ReviewDecided(review_record))
    set_review_evidence(
        run,
        status={
            "accept": "accepted",
            "revise": "revise",
            "blocked": "blocked",
        }[decision_after_scope_filter],
        effective_controls=effective_controls,
        packet=packet,
        review=review_record,
    )
    run.decoded_responses[packet.stage] = run.journal.reviews[review_key]
    run.journal.flush()
    return _ReviewOutcome(
        decision=decision_after_scope_filter,
        findings=in_scope_findings,
        raw=raw,
    )


def record_review_response(
    run: RunState, packet: PromptPacket, response: TransportResponse | str | bytes
) -> tuple[bytes, dict[str, Any]]:
    """Store a review response as pending evidence.

    Return the raw bytes and the effective controls.
    """

    raw, _usage, controls, _response_capture = _response_parts(response)
    run.raw_responses[packet.stage] = raw
    effective_controls = effective_review_controls(run, controls)
    run.journal.append(ReviewControlsRecorded(effective_controls))
    set_review_evidence(
        run,
        status="pending",
        effective_controls=effective_controls,
        packet=packet,
    )
    run.journal.flush()
    return raw, effective_controls


def reject_review_response(
    run: RunState,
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

    assert run.review_retry_allowances is not None
    decision = review_rejection(
        review_key,
        packet.stage,
        exc,
        exc.findings,
        retries_left=run.review_retry_allowances[review_key],
    )
    finding = decision.finding
    run.journal.append(LedgerFindingsRecorded("review_error", tuple(exc.findings)))
    set_review_evidence(
        run,
        status="unavailable",
        effective_controls=effective_controls,
        packet=packet,
    )
    attempt_findings = list(decision.attempt_findings)
    record_failures(run, attempt_findings)
    failure = {
        "phase": "post_response",
        "code": finding.code,
        "detail": finding.detail,
    }
    run.journal.append(ReviewFailed(failure))
    if decision.retry:
        run.journal.flush()
        return _ReviewOutcome(
            decision="",
            rejected=RejectedReviewResponse(raw, tuple(exc.findings)),
            rejected_dispatch=run.journal.dispatches()[-1].dispatch_index,
        )
    run.journal.append(RunFindingRecorded(finding))
    run.journal.flush()
    run.findings.append(finding)
    run.review_status[review_key] = "unavailable"
    stop = _StageStop("review_unavailable", (finding, attempt_findings[-1]))
    return _ReviewOutcome(decision="", stop=stop)


def record_review_retry(run: RunState, stage: str, rejected_dispatch: int) -> None:
    """Mark the open dispatch as a review retry and spend one from the stage's allowance.

    ``_reject_review_response`` only asks again while the allowance has room.
    """

    assert run.review_retry_allowances is not None
    assert run.review_retry_allowances[stage] > 0
    run.review_retry_allowances[stage] -= 1
    run.journal.append(ReviewRetryRecorded(rejected_dispatch))
    record_allowances(run)
