"""The authoring run's decisions, kept apart from the evidence they act on.

Every function here takes plain values (findings, counts, stage names, policy fields)
and returns a decision as data. None dispatches a request, reads or writes the journal,
touches the disk or changes its arguments, so each can be tested with literals.
``stage_loop.step`` decides what the next stage action is; these functions decide what
the shell around it must do: whether a correction may be spent, how a rejected review
response routes, which findings and stage close a run, and which records the run pins.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..contract_kit import ClaimLevel
from ..input_adapter import InputView
from .condition_types import failure_call_findings, operand_type_findings
from .core import (
    FINDING_STAGE_KEYS,
    MAX_AUTHOR_CORRECTION_REQUESTS_PER_TASK,
    MAX_AUTHORING_REQUESTS,
    MAX_REVIEW_REQUESTS_PER_TASK,
    AuthoringError,
    Finding,
    PromptPreflightError,
    _prompt_preflight_finding,
    _safe_error,
    _safe_metadata,
    staged_findings,
)
from .oracle_self_test import DEFECT_CODE
from .policy import AuthoringBudget, AuthoringPolicy, policy_max_dispatches, policy_role_limits
from .prompt_safety import assert_no_secrets
from .review import _review_finding_to_finding
from .stage_loop import _ReviewOutcome, _StageStop

CRASH_FINDING_CODE = "authoring_crashed"
CRASH_MESSAGE_LIMIT = 200
_AUTHOR_STOP_CODES = frozenset(
    {"transport_failure", "budget_exhausted", "correction_dispatch_failed", "prompt_overflow"}
)


def staged(finding: Finding) -> Finding:
    """Mark a finding located at a stage key with that key's logical stage."""

    return replace(finding, stage=FINDING_STAGE_KEYS.get(finding.path))


# -- run preconditions -------------------------------------------------------------------


def preflight_stop(exc: PromptPreflightError, stage: str) -> _StageStop:
    """Return the stage stop for a prompt that failed its pre-dispatch checks."""

    finding = _prompt_preflight_finding(exc, stage)
    status = "prompt_overflow" if finding.code == "prompt_overflow" else "failed"
    return _StageStop(status, (finding,))


def default_budget(policy: AuthoringPolicy) -> AuthoringBudget:
    """Cover the policy's own closed worst case.

    An explicitly supplied budget is honored as an earlier stop and never
    raised to the policy maximum.
    """

    role_limits = policy_role_limits(policy)
    return AuthoringBudget(
        aggregate_limit=MAX_AUTHORING_REQUESTS,
        task_limit=policy_max_dispatches(policy),
        author_limit=max(MAX_AUTHOR_CORRECTION_REQUESTS_PER_TASK, role_limits["author"]),
        review_limit=max(MAX_REVIEW_REQUESTS_PER_TASK, role_limits["reviewer"]),
    )


def handoff_claim_level(view: InputView) -> Any:
    outcome = view.payload.get("safe_observable_outcome")
    return outcome.get("claim_level") if isinstance(outcome, dict) else None


def tool_call_condition_missing(view: InputView) -> Finding | None:
    """Return the terminal finding when a command-attempt package has no bound condition.

    A command_attempt package is scored by a tool-call condition over captured
    arguments; without a bound condition it has nothing to execute.
    """

    status = view.tool_call_condition_status
    if status.get("status") == "bound":
        return None
    reason = status.get("reason")
    detail = status.get("detail")
    text = f"the handoff tool-call condition is {status.get('status')} ({reason})"
    if detail:
        text = f"{text}: {detail}"
    details = {"status": status.get("status"), "reason": reason}
    if detail:
        details["detail"] = detail
    return staged(
        Finding("tool_call_condition_missing", text, "tool_call_condition_status", details)
    )


def command_attempt_condition_findings(
    view: InputView, claim_level: Any, inventory: dict[str, Any]
) -> list[Finding]:
    """Return the findings that leave a command-attempt claim without a usable condition.

    A condition that is missing, or whose value comparisons compare operand
    types that cannot match, decides nothing; the model cannot repair either.
    """

    if claim_level != ClaimLevel.COMMAND_ATTEMPT:
        return []
    missing = tool_call_condition_missing(view)
    if missing is not None:
        return [missing]
    contradiction = failure_call_findings(
        view.payload.get("semantic_failure_call"), view.tool_call_condition
    )
    return contradiction or operand_type_findings(view.tool_call_condition, inventory)


def initial_allowances(
    policy: AuthoringPolicy,
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """Return the stage correction, review-revision and review-retry allowances of a run."""

    return (
        {"plan": policy.plan_max_corrections, "artifact": policy.artifact_max_corrections},
        {"plan": policy.plan_review_revisions, "artifact": policy.artifact_review_revisions},
        {"plan": policy.plan_review_retries, "artifact": policy.artifact_review_retries},
    )


# -- policy and review controls ----------------------------------------------------------


def policy_record(
    policy: AuthoringPolicy, review_model_profile: Any, sampling_controls: bool
) -> dict[str, Any]:
    """Return the effective stage policy and reviewer controls record."""

    record: dict[str, Any] = {
        "plan_max_corrections": policy.plan_max_corrections,
        "artifact_max_corrections": policy.artifact_max_corrections,
        "plan_max_review_revisions": policy.plan_review_revisions,
        "artifact_max_review_revisions": policy.artifact_review_revisions,
        "plan_max_review_retries": policy.plan_review_retries,
        "artifact_max_review_retries": policy.artifact_review_retries,
        "review_plan": policy.review_plan,
        "review_artifact": policy.review_artifact,
        "review_model_profile": review_model_profile,
        "max_retries": 0,
    }
    if sampling_controls:
        record["review_temperature"] = 0
    else:
        record["sampling_controls"] = False
    return record


def base_review_controls(
    review_model_profile: Any, sampling_controls: bool, model: Any
) -> dict[str, Any]:
    """Return the reviewer controls fixed for the whole run."""

    controls: dict[str, Any] = {"review_model_profile": review_model_profile, "max_retries": 0}
    if sampling_controls:
        controls["temperature"] = 0
    else:
        controls["sampling_controls"] = False
    if isinstance(model, str) and model.strip():
        controls["model"] = model
    return controls


def review_controls(base: Mapping[str, Any], controls: Any) -> dict[str, Any]:
    """Return redacted effective reviewer controls for durable evidence."""

    return {**base, **_safe_metadata(controls), "max_retries": 0}


# -- corrections -------------------------------------------------------------------------


def secret_in(decoded: dict[str, Any]) -> str | None:
    """Return why a decoded response is rejected for carrying a secret, if it is."""

    try:
        assert_no_secrets(decoded)
    except AuthoringError as exc:
        return str(exc)
    return None


def correction_checks_not_run(failed_stage: str) -> list[str]:
    if failed_stage == "call1":
        return ["plan_validation"]
    return ["artifact_validation"]


def stop_for_author_findings(findings: Sequence[Finding]) -> _StageStop | None:
    """Return the terminal run stop for transport, budget, or oracle failures."""

    if any(finding.code == DEFECT_CODE for finding in findings):
        # A correction keeps the plan and the producer's condition fixed, so
        # no new example can change what the condition decides.
        return _StageStop("failed", tuple(findings))
    stop_findings = [finding for finding in findings if finding.code in _AUTHOR_STOP_CODES]
    if not stop_findings:
        return None
    for code in ("prompt_overflow", "budget_exhausted"):
        matching = tuple(finding for finding in stop_findings if finding.code == code)
        if matching:
            return _StageStop(code, matching)
    return _StageStop("transport_failure", tuple(stop_findings))


def allowance_exhausted_finding(stage: str, *, review_revision: bool) -> Finding:
    kind = "review revision" if review_revision else "correction"
    return staged(
        Finding("correction_limit_exhausted", f"{stage} {kind} allowance is exhausted", stage)
    )


@dataclass(frozen=True)
class StopCorrection:
    """The stage ends before any correction request; ``blocked`` persists its plan first."""

    stop: _StageStop
    blocked: bool = False


@dataclass(frozen=True)
class SpendCorrection:
    """One allowance is spent on a correction of ``findings``."""

    findings: tuple[Finding, ...]
    allowance_kind: str
    remaining: int


def correction_gate(
    stage_key: str,
    pending: Sequence[Finding],
    *,
    plan_blocked: bool,
    review_driven: bool,
    remaining: int,
) -> StopCorrection | SpendCorrection:
    """Decide whether a stage may spend one correction on its pending findings.

    ``remaining`` is the stage's allowance of the kind this correction would spend: the
    review-revision allowance when a review asked for it, the correction allowance
    otherwise.
    """

    if plan_blocked:
        return StopCorrection(_StageStop("blocked"), blocked=True)
    stop = stop_for_author_findings(pending)
    if stop is not None:
        return StopCorrection(stop)
    if remaining <= 0:
        exhausted = allowance_exhausted_finding(stage_key, review_revision=review_driven)
        return StopCorrection(_StageStop("unresolved", (*pending, exhausted)))
    return SpendCorrection(
        tuple(pending), "review_revision" if review_driven else "correction", remaining - 1
    )


def failed_correction_stop(recorded: Sequence[Finding], pending: Sequence[Finding]) -> _StageStop:
    """Stop the stage after a correction that returned no candidate."""

    stop = stop_for_author_findings(recorded)
    if stop is not None:
        return stop
    return _StageStop("unresolved", tuple(recorded or pending))


# -- reviews -----------------------------------------------------------------------------


def semantic_finding_objects(outcome: _ReviewOutcome, stage: str) -> tuple[Finding, ...]:
    """Convert complete reviewer findings into typed stage findings."""

    return tuple(_review_finding_to_finding(item, stage) for item in outcome.findings)


def review_retry_exhausted_finding(stage: str) -> Finding:
    return staged(
        Finding(
            "review_retry_limit_exhausted",
            f"{stage} review retry allowance is exhausted",
            f"{stage}_review",
        )
    )


def review_failure_statuses(finding_code: str) -> tuple[str, str]:
    """Return the stop status and the stage's review status for a review that never answered."""

    status = (
        finding_code
        if finding_code in {"prompt_overflow", "budget_exhausted"}
        else "review_unavailable"
    )
    return status, "prompt_overflow" if status == "prompt_overflow" else "unavailable"


@dataclass(frozen=True)
class ReviewRejection:
    """How a review response that failed its checks routes.

    ``finding`` is the run finding, ``attempt_findings`` the findings its dispatch's
    attempt records; ``retry`` says the review asks again.
    """

    finding: Finding
    attempt_findings: tuple[Finding, ...]
    retry: bool


def review_rejection(
    review_key: str,
    packet_stage: str,
    error: Exception,
    error_findings: Sequence[Finding],
    *,
    retries_left: int,
) -> ReviewRejection:
    """Decide whether a rejected review response is asked again or stops the stage.

    The retry may still decide the review, so it adds no exhaustion finding; the stop
    adds one so the dispatch's evidence attempt records that the allowance ran out.
    """

    finding = staged(Finding("review_unavailable", _safe_error(error), packet_stage))
    attempt = staged_findings(error_findings, FINDING_STAGE_KEYS[packet_stage])
    retry = retries_left > 0
    if not retry:
        attempt.append(review_retry_exhausted_finding(review_key))
    return ReviewRejection(finding, tuple(attempt), retry)


# -- dispatch records --------------------------------------------------------------------


def dispatch_attempt_indices(
    packet_stage: str,
    *,
    stage_dispatches: int,
    stage_corrections: int,
) -> tuple[int, int]:
    """Return the stage attempt index and the per-failed-stage correction index.

    ``stage_dispatches`` counts earlier dispatches of ``packet_stage``;
    ``stage_corrections`` counts earlier corrections of the stage a correction repairs.
    """

    attempt_index = stage_dispatches + 1
    if packet_stage != "correction":
        return attempt_index, 0
    return attempt_index, stage_corrections + 1


# -- the run's close ---------------------------------------------------------------------


def result_status(status: str, findings: Sequence[Finding]) -> str:
    """Return the status a run reports: any prompt overflow finding makes it an overflow."""

    return "prompt_overflow" if any(f.code == "prompt_overflow" for f in findings) else status


def attempt_terminal_stage(stage: str, failed_stage: str | None) -> str | None:
    if stage in FINDING_STAGE_KEYS:
        return FINDING_STAGE_KEYS[stage]
    if stage == "correction":
        return "plan" if failed_stage == "call1" else "artifact"
    return None


def terminal_findings(
    status: str, findings: Sequence[Finding], latest_attempt: Sequence[Finding]
) -> list[Finding]:
    """Return the findings the terminal record carries for ``status``.

    ``latest_attempt`` are the findings of the response that just terminated.
    """

    if status == "accepted":
        return []
    crashed = [finding for finding in findings if finding.code == CRASH_FINDING_CODE]
    if crashed:
        return crashed
    if status == "prompt_overflow":
        # A correction overflow stops a request that never dispatched, so the
        # latest attempt's findings belong to the response before it.
        overflow = [finding for finding in findings if finding.code == "prompt_overflow"]
        return overflow or list(findings)
    return list(latest_attempt) or list(findings)


def terminal_stage(
    findings: Sequence[Finding], last_packet_stage: str | None, failed_stage: str | None
) -> str | None:
    """Return the logical stage that produced the terminal outcome."""

    for finding in reversed(findings):
        if finding.stage is not None:
            return finding.stage
    if last_packet_stage is not None:
        return attempt_terminal_stage(last_packet_stage, failed_stage)
    return None


def terminal_marker(
    status: str, findings: Sequence[Finding], attempts: int, stage: str | None
) -> dict[str, Any]:
    """Return the terminal record's ``terminal`` block."""

    return {
        "stage": stage,
        "attempt_index": attempts - 1 if attempts else None,
        "reason": findings[-1].code if findings else status,
    }


def crash_finding(exc: Exception, active_stage: str | None) -> Finding:
    """Return the finding that records an unhandled exception."""

    detail = f"{type(exc).__name__}: {_safe_error(exc)[:CRASH_MESSAGE_LIMIT]}"
    return Finding(CRASH_FINDING_CODE, detail, "run", stage=active_stage)
