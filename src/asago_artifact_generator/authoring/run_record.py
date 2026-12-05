"""Record what a run did: journal entries, findings, review evidence, the result and the close."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .core import (
    Finding,
    PromptPacket,
    ReviewResponse,
    _canonical_json,
    _safe_error,
    _sha256,
)
from .journal import (
    AllowancesRecorded,
    AttemptFailed,
    CandidateDigested,
    ChecksSkipped,
    Finished,
    ResponseUnavailable,
    ReviewEvidenceRecorded,
    ReviewStatusRecorded,
    RunFindingRecorded,
    TransformationRecorded,
    ValidationTransformed,
)
from .policy import (
    AuthoringResult,
)
from .review import (
    REVIEW_FINDINGS_OMITTED,
    _review_configuration_digest,
    _review_contract_digest,
    _review_packet_digests,
)
from .run_state import RunState
from .transitions import (
    result_status,
    review_controls,
    terminal_findings,
    terminal_marker,
    terminal_stage,
)


def record_allowances(run: RunState) -> None:
    run.journal.append(
        AllowancesRecorded(
            dict(run.allowances) if run.allowances is not None else None,
            (
                dict(run.review_revision_allowances)
                if run.review_revision_allowances is not None
                else None
            ),
            (
                dict(run.review_retry_allowances)
                if run.review_retry_allowances is not None
                else None
            ),
        )
    )


def effective_policy_record(run: RunState) -> dict[str, Any]:
    """Return the effective stage policy and reviewer controls record."""

    return dict(run.policy_record)


def effective_review_controls(run: RunState, controls: Any) -> dict[str, Any]:
    """Return redacted effective reviewer controls for durable evidence."""

    return review_controls(run.base_review_controls, controls)


def set_review_evidence(
    run: RunState,
    *,
    status: str,
    effective_controls: dict[str, Any],
    packet: PromptPacket,
    review: dict[str, Any] | None = None,
) -> None:
    """Record the durable review evidence of the open review dispatch."""

    input_digest, candidate_digest = _review_packet_digests(packet)
    response = run.journal.latest_response()
    run.journal.append(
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
                effective_policy_record(run),
            ),
            raw_response_key=response.raw_response_key if response else None,
            raw=response.raw if response else None,
            review=review,
        )
    )


def result(
    run: RunState,
    status: str,
    plan: dict[str, Any] | None,
    findings: Sequence[Finding],
    *,
    artifact: dict[str, Any] | None = None,
    package: Any = None,
    package_path: Path | None = None,
) -> AuthoringResult:
    """Close the run with ``status`` and return its result."""

    assert run.review_status is not None
    assert run.allowances is not None
    assert run.review_revision_allowances is not None
    assert run.review_retry_allowances is not None
    run.journal.append(ReviewStatusRecorded(dict(run.review_status)))
    record_allowances(run)
    status = result_status(status, findings)
    failure_evidence_path = finish(run, status, list(findings))
    return AuthoringResult(
        status=status,
        task_id=run.task_id,
        plan=plan,
        artifact=artifact,
        package=package,
        package_path=package_path,
        findings=list(findings),
        ledger=list(run.journal.ledger),
        transformations=list(run.transformations),
        raw_responses=dict(run.raw_responses),
        failure_evidence_path=None if status == "accepted" else failure_evidence_path,
        review_status=dict(run.review_status),
        allowances=dict(run.allowances),
        review_revision_allowances=dict(run.review_revision_allowances),
        review_retry_allowances=dict(run.review_retry_allowances),
        budget=run.budget.snapshot(run.task_id),
    )


def latest_attempt_findings(run: RunState, fallback: list[Finding]) -> list[Finding]:
    """Return only the findings from the response that just terminated."""

    return run.journal.latest_attempt_findings() or list(fallback)


def record_candidate_digest(run: RunState, candidate: dict[str, Any]) -> None:
    """Pin the normalized candidate bytes to the current dispatch event."""

    run.journal.append(CandidateDigested(_sha256(_canonical_json(candidate).encode("utf-8"))))


def record_transformation(run: RunState, transformation: Any) -> None:
    run.transformations.append(transformation)
    run.journal.append(TransformationRecorded(transformation, tuple(run.transformations)))


def record_review_transformations(run: RunState, review: ReviewResponse, stage: str) -> None:
    """Record the fence removal and any defaulted ``findings`` of one parsed review.

    The fence name takes the attempt's single ``transformation`` slot; the
    defaulted field is a detailed record, so it goes to the attempt's
    ``transformations`` list beside the other deterministic rewrites.
    """

    if review.transformation:
        record_transformation(run, review.transformation)
    if review.findings_omitted:
        record_validation_transformations(
            run,
            [
                {
                    "transformation": REVIEW_FINDINGS_OMITTED,
                    "stage": stage,
                    "field": "findings",
                    "default": [],
                }
            ],
        )


def record_validation_transformations(run: RunState, changes: list[Any]) -> None:
    """Record the deterministic rewrites of the current attempt's response."""

    if not changes:
        return
    run.transformations.extend(changes)
    run.journal.append(ValidationTransformed(tuple(changes), tuple(run.transformations)))
    run.journal.flush()


def record_unavailable_response(
    run: RunState,
    *,
    reason: str,
    detail: str,
    finding: Finding,
    elapsed_ms: float | None = None,
) -> None:
    run.journal.append(ResponseUnavailable(reason, _safe_error(detail), elapsed_ms))
    record_failures(run, [finding])


def record_run_finding(run: RunState, finding: Finding) -> None:
    """Record a finding of a request that opened no dispatch."""

    run.journal.append(RunFindingRecorded(finding))
    run.journal.flush()


def record_failures(run: RunState, findings: Sequence[Finding]) -> None:
    run.journal.append(AttemptFailed(tuple(findings)))
    run.journal.flush()


def checks_skipped(checks: list[str]) -> ChecksSkipped:
    """Return the event for downstream checks skipped after response framing failed."""

    return ChecksSkipped(tuple(dict.fromkeys(checks)))


def finish(run: RunState, status: str, findings: list[Finding]) -> Path | None:
    """Close the journal with the terminal status; return the sidecar path if written."""

    attempts = len(run.journal.dispatches())
    if not attempts and not findings:
        return None
    closing = terminal_findings(status, findings, run.journal.latest_attempt_findings())
    run.journal.append(
        Finished(
            status,
            tuple(closing),
            terminal_marker(status, closing, attempts, journal_terminal_stage(run, closing)),
        )
    )
    return run.journal.flush()


def journal_terminal_stage(run: RunState, findings: list[Finding]) -> str | None:
    """Return the logical stage that produced the terminal outcome."""

    dispatches = run.journal.dispatches()
    return terminal_stage(
        findings,
        dispatches[-1].packet.stage if dispatches else None,
        run.journal.latest_failed_stage() if dispatches else None,
    )
