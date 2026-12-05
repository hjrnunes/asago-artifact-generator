"""The authoring orchestrator: runs plan, artifact, review, and correction stages
within the policy's request allowance.  It writes the package when the run is
accepted, and the failure-evidence record for every run that dispatched a
request or recorded a finding.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from ..input_adapter import InputView
from ..package_io import write_package
from .checks import (
    NormalizedPlan,
    _plan_claim_level,
    collect_artifact_findings,
    collect_plan_findings,
    normalize_artifact,
    normalize_plan,
)
from .core import (
    ArtifactValidationError,
    AuthoringTransport,
    Finding,
    PromptPreflightError,
)
from .correction_stage import correction_round
from .journal import (
    AuthoringJournal,
    BudgetRecorded,
    PolicyRecorded,
    ReviewStatusRecorded,
)
from .oracle_self_test import oracle_defect_findings
from .package_assembly import _package_from_responses
from .planted_item import planted_text_limit
from .policy import (
    AuthoringBudget,
    AuthoringPolicy,
    AuthoringResult,
)
from .prompt_context import (
    _gate_condition,
    scenario_provenance_ids,
)
from .prompt_packets import build_call1_packet, build_call2_packet
from .response_stage import author
from .review import (
    build_artifact_review_packet,
    build_plan_review_packet,
)
from .review_stage import review_event
from .run_record import effective_policy_record, finish, record_allowances, record_failures, result
from .run_state import RunState, Stage
from .sequential_turns import (
    sequential_artifact_findings,
    sequential_plan_findings,
)
from .shape_gate import shape_refusal_findings
from .stage_loop import (
    Author,
    Authored,
    AuthorStopped,
    Correct,
    Corrected,
    CorrectionStopped,
    Halt,
    Review,
    StageAction,
    StageEvent,
    StageLoopState,
    Started,
    _StageStop,
    step,
)
from .transitions import (
    base_review_controls,
    command_attempt_condition_findings,
    crash_finding,
    default_budget,
    handoff_claim_level,
    initial_allowances,
    policy_record,
    preflight_stop,
    staged,
)


def _validate_orchestrator_arguments(
    transport: AuthoringTransport,
    discovery_provenance: dict[str, Any] | None,
    policy: AuthoringPolicy,
) -> None:
    if getattr(transport, "max_retries", None) != 0:
        raise ValueError("authoring transport must set max_retries=0")
    if discovery_provenance is not None and not isinstance(discovery_provenance, dict):
        raise ValueError("discovery_provenance must be a mapping")
    if not isinstance(policy, AuthoringPolicy):
        raise ValueError("policy must be an AuthoringPolicy instance")


class AuthoringOrchestrator:
    """Run target-free authoring under a stage-local correction policy.

    Each stage keeps its own correction allowance, deterministic checks precede every
    semantic review, and review decisions route corrections without shared state. The
    run's state lives in ``state``; the stage functions receive it explicitly.
    """

    def __init__(
        self,
        *,
        transport: AuthoringTransport,
        package_dir: str | Path,
        task_id: str,
        budget: AuthoringBudget | None = None,
        policy: AuthoringPolicy,
        discovery_provenance: dict[str, Any] | None = None,
    ) -> None:
        _validate_orchestrator_arguments(transport, discovery_provenance, policy)
        package_path = Path(package_dir)
        profile = policy.review_model_profile
        # Policy and transport controls are fixed for the run.
        sampling = getattr(transport, "sampling_controls", True)
        budget = default_budget(policy) if budget is None else budget
        journal = AuthoringJournal(task_id, package_path)
        journal.append(BudgetRecorded(budget.snapshot(task_id)))
        self.state = RunState(
            transport=transport,
            package_dir=package_path,
            task_id=task_id,
            discovery_provenance=deepcopy(discovery_provenance or {}),
            policy=policy,
            budget=budget,
            review_model_profile=profile,
            policy_record=policy_record(policy, profile, sampling),
            base_review_controls=base_review_controls(
                profile, sampling, getattr(transport, "model", None)
            ),
            journal=journal,
        )

    def run(
        self,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> AuthoringResult:
        """Run the stage-local correction and review state machine.

        Each stage owns its correction allowance; deterministic checks precede
        every semantic review; and review decisions
        route corrections without shared state or hidden retries. An exception
        the machine does not handle ends the sidecar as ``failed`` with an
        ``authoring_crashed`` finding, then propagates unchanged.
        """

        try:
            return self._run(view, inventory, runtime_contract)
        except Exception as exc:
            self._record_crash(exc)
            raise

    def _record_crash(self, exc: Exception) -> None:
        """Close the journal for an unhandled exception without masking it."""

        finding = crash_finding(exc, self.state.active_stage)
        try:
            finish(self.state, "failed", [finding])
        except Exception:  # noqa: BLE001 - the original exception is the one to surface
            pass

    def _run(
        self,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> AuthoringResult:
        (
            self.state.allowances,
            self.state.review_revision_allowances,
            self.state.review_retry_allowances,
        ) = initial_allowances(self.state.policy)
        record_allowances(self.state)
        self.state.review_status = {"plan": "not_requested", "artifact": "not_requested"}
        self.state.journal.append(
            PolicyRecorded(effective_policy_record(self.state)),
            ReviewStatusRecorded(dict(self.state.review_status)),
        )
        self.state.journal.flush()
        unusable = shape_refusal_findings(view, runtime_contract, inventory) or (
            command_attempt_condition_findings(view, handoff_claim_level(view), inventory)
        )
        if unusable:
            return result(self.state, "failed", None, unusable)
        plan = self._run_stage(
            self._plan_stage(view, inventory, runtime_contract), view, inventory, runtime_contract
        )
        if isinstance(plan, _StageStop):
            return result(self.state, plan.status, None, plan.findings)
        unusable = command_attempt_condition_findings(view, _plan_claim_level(plan), inventory)
        if unusable:
            record_failures(self.state, unusable)
            return result(self.state, "failed", plan, unusable)
        artifact = self._run_stage(
            self._artifact_stage(plan, view, inventory, runtime_contract),
            view,
            inventory,
            runtime_contract,
        )
        if isinstance(artifact, _StageStop):
            return result(self.state, artifact.status, plan, artifact.findings)
        return self._accept_package(view, plan, artifact, inventory, runtime_contract)

    def _accept_package(
        self,
        view: InputView,
        plan: dict[str, Any],
        artifact: dict[str, Any],
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> AuthoringResult:
        """Assemble and write the accepted package, or fail with the finding."""

        try:
            package = _package_from_responses(
                view=view,
                plan=plan,
                artifact={
                    **artifact,
                    # Copied from the accepted plan; Call 2 and its corrections
                    # never rewrite them.
                    "setup_recipe": plan["setup_recipe"],
                    "runtime_bindings": plan["runtime_bindings"],
                    "prerequisites": plan["prerequisites"],
                    "required_observations": plan["required_observations"],
                },
                task_id=self.state.task_id,
                inventory=inventory,
                runtime_contract=runtime_contract,
                discovery_provenance=self.state.discovery_provenance,
                review_status=dict(self.state.review_status),
                terminal_status="accepted",
            )
        except ArtifactValidationError as exc:
            return result(
                self.state,
                "failed",
                plan,
                [Finding("assembly_validation", exc.message, exc.path, stage="artifact")],
            )
        try:
            path = write_package(self.state.package_dir, package)
        except Exception as exc:
            finding = Finding("package_write_failed", str(exc), stage="artifact")
            return result(self.state, "failed", plan, [finding])
        return result(
            self.state, "accepted", plan, [], artifact=artifact, package=package, package_path=path
        )

    def _plan_stage(
        self, view: InputView, inventory: dict[str, Any], runtime_contract: dict[str, Any]
    ) -> Stage:
        def normalize(decoded: Any) -> tuple[Any, list[Any], NormalizedPlan]:
            normalized = normalize_plan(decoded, inventory, runtime_contract)
            return normalized.plan, normalized.transformations, normalized

        def checks(normalized: NormalizedPlan) -> list[Finding]:
            return collect_plan_findings(
                normalized.plan,
                inventory,
                runtime_contract,
                provenance_ids=scenario_provenance_ids(view),
                condition=_gate_condition(view),
                declarations=normalized.declarations,
                source_refs=normalized.source_refs,
                declaration_findings=normalized.findings,
            ) + sequential_plan_findings(view, normalized.plan, runtime_contract)

        return Stage(
            key="plan",
            author="call1",
            author_packet=lambda: build_call1_packet(view, inventory, runtime_contract),
            normalize=normalize,
            checks=checks,
            missing=staged(Finding("call1_failed", "Call 1 did not return a plan", "call1")),
            review_packet=(
                (
                    lambda candidate, prior, rejected: build_plan_review_packet(
                        view,
                        candidate,
                        inventory,
                        runtime_contract,
                        prior_round=prior,
                        rejected=rejected,
                    )
                )
                if self.state.policy.review_plan
                else None
            ),
            review_blocked_status="blocked",
            may_block=True,
        )

    def _artifact_stage(
        self,
        plan: dict[str, Any],
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> Stage:
        planted_max_chars = planted_text_limit(view, runtime_contract, plan)

        def normalize(decoded: Any) -> tuple[Any, list[Any], Any]:
            candidate, changes = normalize_artifact(decoded, plan)
            return candidate, changes, candidate

        def checks(decoded: Any) -> list[Finding]:
            findings = collect_artifact_findings(
                decoded,
                plan,
                inventory,
                runtime_contract,
                condition=view.tool_call_condition,
                planted_max_chars=planted_max_chars,
            ) + sequential_artifact_findings(view, decoded)
            return findings + oracle_defect_findings(findings, decoded, view.tool_call_condition)

        return Stage(
            key="artifact",
            author="call2",
            author_packet=lambda: build_call2_packet(view, plan, inventory, runtime_contract),
            normalize=normalize,
            checks=checks,
            missing=staged(
                Finding("call2_failed", "Call 2 did not return a valid artifact", "call2")
            ),
            review_packet=(
                (
                    lambda candidate, _prior, rejected: build_artifact_review_packet(
                        view, plan, candidate, inventory, runtime_contract, rejected=rejected
                    )
                )
                if self.state.policy.review_artifact
                else None
            ),
            # The accepted plan itself must change; never recurse back into
            # plan authoring.
            review_blocked_status="needs_plan_revision",
        )

    def _run_stage(
        self,
        stage: Stage,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> dict[str, Any] | _StageStop:
        """Author, check, correct, and review one stage within its allowances.

        ``step`` decides the next action from the loop state and the last event;
        this method performs each action and records its evidence.
        """

        self.state.active_stage = stage.key
        state = StageLoopState(review_blocked_status=stage.review_blocked_status)
        event: StageEvent = Started()
        while True:
            state, action = step(state, event)
            if isinstance(action, (Correct, Halt)) and action.review_status is not None:
                self.state.review_status[stage.key] = action.review_status
            if isinstance(action, Halt):
                return action.result
            event = self._stage_event(action, stage, view, inventory, runtime_contract)

    def _stage_event(
        self,
        action: StageAction,
        stage: Stage,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> StageEvent:
        """Perform one stage action and report what happened to ``step``."""

        assert not isinstance(action, Halt)
        if isinstance(action, Author):
            try:
                packet = stage.author_packet()
            except PromptPreflightError as exc:
                return AuthorStopped(preflight_stop(exc, stage.author))
            candidate, pending, raw = author(self.state, packet, stage)
            return Authored(candidate, tuple(pending), raw)
        if isinstance(action, Correct):
            corrected = correction_round(
                self.state,
                stage,
                action.findings,
                action.raw,
                review_driven=action.review_driven,
                view=view,
                inventory=inventory,
                runtime_contract=runtime_contract,
            )
            if isinstance(corrected, _StageStop):
                return CorrectionStopped(corrected)
            candidate, pending, raw = corrected
            return Corrected(candidate, tuple(pending), raw)
        assert isinstance(action, Review)
        return review_event(self.state, action, stage)

    @property
    def _journal(self) -> AuthoringJournal:
        return self.state.journal

    @property
    def _findings(self) -> list[Finding]:
        return self.state.findings

    @property
    def _decoded_responses(self) -> dict[str, Any]:
        return self.state.decoded_responses
