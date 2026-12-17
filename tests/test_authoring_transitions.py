"""The authoring run's decisions, tested with literals: no transport, journal or disk."""

from __future__ import annotations

import pytest

from asago_artifact_generator.authoring.core import Finding
from asago_artifact_generator.authoring.policy import AuthoringPolicy
from asago_artifact_generator.authoring.transitions import (
    CRASH_FINDING_CODE,
    SpendCorrection,
    StopCorrection,
    allowance_exhausted_finding,
    attempt_terminal_stage,
    correction_gate,
    crash_finding,
    dispatch_attempt_indices,
    initial_allowances,
    result_status,
    review_failure_statuses,
    review_rejection,
    staged,
    terminal_findings,
    terminal_marker,
    terminal_stage,
)

_PENDING = (Finding("plan_validation", "bad", "interpretation"),)


def test_gate_spends_a_correction_allowance() -> None:
    decision = correction_gate(
        "plan", _PENDING, plan_blocked=False, review_driven=False, remaining=2
    )

    assert decision == SpendCorrection(_PENDING, "correction", 1)


def test_gate_spends_a_review_revision_when_review_driven() -> None:
    decision = correction_gate(
        "artifact", _PENDING, plan_blocked=False, review_driven=True, remaining=1
    )

    assert decision == SpendCorrection(_PENDING, "review_revision", 0)


def test_gate_stops_unresolved_with_an_exhaustion_finding() -> None:
    decision = correction_gate(
        "plan", _PENDING, plan_blocked=False, review_driven=False, remaining=0
    )

    assert isinstance(decision, StopCorrection)
    assert decision.stop.status == "unresolved"
    assert decision.stop.findings == (
        *_PENDING,
        allowance_exhausted_finding("plan", review_revision=False),
    )


def test_gate_a_blocked_plan_stops_and_asks_to_persist() -> None:
    decision = correction_gate(
        "plan", _PENDING, plan_blocked=True, review_driven=False, remaining=3
    )

    assert isinstance(decision, StopCorrection)
    assert (decision.stop.status, decision.blocked) == ("blocked", True)


def test_gate_a_transport_failure_stops_before_spending() -> None:
    pending = (Finding("transport_failure", "down", "call1"),)

    decision = correction_gate(
        "plan", pending, plan_blocked=False, review_driven=False, remaining=3
    )

    assert isinstance(decision, StopCorrection)
    assert decision.stop.status == "transport_failure"


def test_review_rejection_retries_while_allowance_remains() -> None:
    error_findings = [Finding("review_shape", "bad", "review")]

    decision = review_rejection(
        "plan", "plan_review", ValueError("bad"), error_findings, retries_left=1
    )

    assert decision.retry is True
    assert [f.code for f in decision.attempt_findings] == ["review_shape"]
    assert decision.finding.code == "review_unavailable"


def test_review_rejection_stop_records_the_exhausted_allowance() -> None:
    decision = review_rejection("plan", "plan_review", ValueError("bad"), [], retries_left=0)

    assert decision.retry is False
    assert [f.code for f in decision.attempt_findings] == ["review_retry_limit_exhausted"]


def test_dispatch_indices_count_from_one_and_only_corrections_index() -> None:
    assert dispatch_attempt_indices("call1", stage_dispatches=0, stage_corrections=5) == (1, 0)
    assert dispatch_attempt_indices("correction", stage_dispatches=2, stage_corrections=1) == (
        3,
        2,
    )


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("prompt_overflow", ("prompt_overflow", "prompt_overflow")),
        ("budget_exhausted", ("budget_exhausted", "unavailable")),
        ("transport_failure", ("review_unavailable", "unavailable")),
    ],
)
def test_review_failure_statuses(code: str, expected: tuple[str, str]) -> None:
    assert review_failure_statuses(code) == expected


def test_result_status_promotes_a_prompt_overflow_finding() -> None:
    assert result_status("failed", [Finding("prompt_overflow", "x", "call1")]) == "prompt_overflow"
    assert result_status("failed", []) == "failed"


def test_initial_allowances_follow_the_policy() -> None:
    policy = AuthoringPolicy()

    corrections, revisions, retries = initial_allowances(policy)

    assert corrections == {
        "plan": policy.plan_max_corrections,
        "artifact": policy.artifact_max_corrections,
    }
    assert revisions["plan"] == policy.plan_review_revisions
    assert retries["artifact"] == policy.artifact_review_retries


def test_terminal_findings_by_status() -> None:
    crash = Finding(CRASH_FINDING_CODE, "boom", "run")
    overflow = Finding("prompt_overflow", "big", "call1")
    other = Finding("plan_validation", "x", "interpretation")
    latest = [Finding("artifact_validation", "y", "call2")]

    assert terminal_findings("accepted", [other], latest) == []
    assert terminal_findings("failed", [other, crash], latest) == [crash]
    assert terminal_findings("prompt_overflow", [other, overflow], latest) == [overflow]
    assert terminal_findings("failed", [other], latest) == latest
    assert terminal_findings("failed", [other], []) == [other]


def test_terminal_stage_prefers_the_latest_staged_finding() -> None:
    findings = [staged(Finding("c", "d", "call1")), staged(Finding("c", "d", "call2"))]

    assert terminal_stage(findings, "call1", None) == "artifact"
    assert terminal_stage([], "correction", "call1") == "plan"
    assert terminal_stage([], None, None) is None
    assert attempt_terminal_stage("correction", "call2") == "artifact"


def test_terminal_marker_names_the_last_attempt_and_reason() -> None:
    finding = Finding("plan_validation", "x", "interpretation")

    assert terminal_marker("failed", [finding], 3, "plan") == {
        "stage": "plan",
        "attempt_index": 2,
        "reason": "plan_validation",
    }
    assert terminal_marker("failed", [], 0, None) == {
        "stage": None,
        "attempt_index": None,
        "reason": "failed",
    }


def test_crash_finding_truncates_the_message_and_keeps_the_stage() -> None:
    finding = crash_finding(RuntimeError("x" * 500), "plan")

    assert finding.code == CRASH_FINDING_CODE
    assert finding.stage == "plan"
    assert len(finding.detail) <= len("RuntimeError: ") + 200 + 5
