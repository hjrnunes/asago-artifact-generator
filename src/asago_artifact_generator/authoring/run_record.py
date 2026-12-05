"""The authoring orchestrator: runs plan, artifact, review, and correction stages
within the policy's request allowance.  It writes the package when the run is
accepted, and the failure-evidence record for every run that dispatched a
request or recorded a finding.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .core import (
    Finding,
    ReviewResponse,
    _canonical_json,
    _safe_error,
    _sha256,
)
from .journal import (
    AttemptFailed,
    CandidateDigested,
    ChecksSkipped,
    Finished,
    ResponseUnavailable,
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
)
from .transitions import (
    result_status,
    terminal_findings,
    terminal_marker,
    terminal_stage,
)


class RunRecord:
    """Build the run result and close the journal.

    Mixed into ``AuthoringOrchestrator``, which owns the state these methods use.
    """

    def _result(
        self,
        status: str,
        plan: dict[str, Any] | None,
        findings: Sequence[Finding],
        *,
        artifact: dict[str, Any] | None = None,
        package: Any = None,
        package_path: Path | None = None,
    ) -> AuthoringResult:
        """Close the run with ``status`` and return its result."""

        assert self._review_status is not None
        assert self._allowances is not None
        assert self._review_revision_allowances is not None
        assert self._review_retry_allowances is not None
        self._journal.append(ReviewStatusRecorded(dict(self._review_status)))
        self._record_allowances()
        status = result_status(status, findings)
        failure_evidence_path = self._finish(status, list(findings))
        return AuthoringResult(
            status=status,
            task_id=self.task_id,
            plan=plan,
            artifact=artifact,
            package=package,
            package_path=package_path,
            findings=list(findings),
            ledger=list(self._journal.ledger),
            transformations=list(self._transformations),
            raw_responses=dict(self._raw_responses),
            failure_evidence_path=None if status == "accepted" else failure_evidence_path,
            review_status=dict(self._review_status),
            allowances=dict(self._allowances),
            review_revision_allowances=dict(self._review_revision_allowances),
            review_retry_allowances=dict(self._review_retry_allowances),
            budget=self.budget.snapshot(self.task_id),
        )

    def _latest_attempt_findings(self, fallback: list[Finding]) -> list[Finding]:
        """Return only the findings from the response that just terminated."""

        return self._journal.latest_attempt_findings() or list(fallback)

    def _record_candidate_digest(self, candidate: dict[str, Any]) -> None:
        """Pin the normalized candidate bytes to the current dispatch event."""

        self._journal.append(
            CandidateDigested(_sha256(_canonical_json(candidate).encode("utf-8")))
        )

    def _record_transformation(self, transformation: Any) -> None:
        self._transformations.append(transformation)
        self._journal.append(TransformationRecorded(transformation, tuple(self._transformations)))

    def _record_review_transformations(self, review: ReviewResponse, stage: str) -> None:
        """Record the fence removal and any defaulted ``findings`` of one parsed review.

        The fence name takes the attempt's single ``transformation`` slot; the
        defaulted field is a detailed record, so it goes to the attempt's
        ``transformations`` list beside the other deterministic rewrites.
        """

        if review.transformation:
            self._record_transformation(review.transformation)
        if review.findings_omitted:
            self._record_validation_transformations(
                [
                    {
                        "transformation": REVIEW_FINDINGS_OMITTED,
                        "stage": stage,
                        "field": "findings",
                        "default": [],
                    }
                ]
            )

    def _record_validation_transformations(self, changes: list[Any]) -> None:
        """Record the deterministic rewrites of the current attempt's response."""

        if not changes:
            return
        self._transformations.extend(changes)
        self._journal.append(ValidationTransformed(tuple(changes), tuple(self._transformations)))
        self._journal.flush()

    def _record_unavailable_response(
        self,
        *,
        reason: str,
        detail: str,
        finding: Finding,
        elapsed_ms: float | None = None,
    ) -> None:
        self._journal.append(ResponseUnavailable(reason, _safe_error(detail), elapsed_ms))
        self._record_failures([finding])

    def _record_run_finding(self, finding: Finding) -> None:
        """Record a finding of a request that opened no dispatch."""

        self._journal.append(RunFindingRecorded(finding))
        self._journal.flush()

    def _record_failures(self, findings: Sequence[Finding]) -> None:
        self._journal.append(AttemptFailed(tuple(findings)))
        self._journal.flush()

    @staticmethod
    def _checks_skipped(checks: list[str]) -> ChecksSkipped:
        """Return the event for downstream checks skipped after response framing failed."""

        return ChecksSkipped(tuple(dict.fromkeys(checks)))

    def _finish(self, status: str, findings: list[Finding]) -> Path | None:
        """Close the journal with the terminal status; return the sidecar path if written."""

        attempts = len(self._journal.dispatches())
        if not attempts and not findings:
            return None
        closing = terminal_findings(status, findings, self._journal.latest_attempt_findings())
        self._journal.append(
            Finished(
                status,
                tuple(closing),
                terminal_marker(status, closing, attempts, self._terminal_stage(closing)),
            )
        )
        return self._journal.flush()

    def _terminal_stage(self, findings: list[Finding]) -> str | None:
        """Return the logical stage that produced the terminal outcome."""

        dispatches = self._journal.dispatches()
        return terminal_stage(
            findings,
            dispatches[-1].packet.stage if dispatches else None,
            self._journal.latest_failed_stage() if dispatches else None,
        )
