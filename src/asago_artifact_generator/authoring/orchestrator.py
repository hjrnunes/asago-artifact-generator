"""The authoring orchestrator: runs plan, artifact, review, and correction stages
within the policy's request allowance.  It writes the package when the run is
accepted, and the failure-evidence record for every run that dispatched a
request or recorded a finding.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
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
    FramingError,
    PromptPacket,
    PromptPreflightError,
)
from .correction_stage import CorrectionStage
from .dispatch import DispatchRecording
from .journal import (
    AuthoringJournal,
    BudgetRecorded,
    DecodedOutputRecorded,
    LedgerFindingsRecorded,
    ParseFailed,
    PolicyRecorded,
    ReviewStatusRecorded,
    ValidationPassed,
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
from .response_decode import (
    _decode_stage_response,
    _response_parts,
)
from .review import (
    PriorReviewRound,
    RejectedReviewResponse,
    build_artifact_review_packet,
    build_plan_review_packet,
)
from .review_stage import ReviewStage
from .run_record import RunRecord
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
    correction_checks_not_run,
    crash_finding,
    default_budget,
    handoff_claim_level,
    initial_allowances,
    policy_record,
    preflight_stop,
    secret_in,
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


@dataclass(frozen=True)
class _Stage:
    """What differs between the plan and the artifact stage; the loop is shared."""

    key: str
    author: str
    author_packet: Callable[[], PromptPacket]
    # Returns a normalized copy of a decoded response, the rewrites that made it,
    # and what ``checks`` reads.
    normalize: Callable[[Any], tuple[Any, list[Any], Any]]
    # Checks the normalized response.
    checks: Callable[[Any], list[Finding]]
    # Stands in for the findings when the author request left none.
    missing: Finding
    # Builds the review packet for a checked candidate, the earlier review round it
    # answers (if any), and the rejected response it asks again after (if any); None
    # when review is off.
    review_packet: (
        Callable[
            [dict[str, Any], PriorReviewRound | None, RejectedReviewResponse | None],
            PromptPacket,
        ]
        | None
    )
    # The run status when the review decides the candidate is blocked.
    review_blocked_status: str
    # Only a plan may decline the experiment; a blocked plan stops its stage.
    may_block: bool = False

    @property
    def review_stage(self) -> str:
        return f"{self.key}_review"


class AuthoringOrchestrator(DispatchRecording, CorrectionStage, ReviewStage, RunRecord):
    """Run target-free authoring under a stage-local correction policy.

    Each stage keeps its own correction allowance, deterministic checks
    precede every semantic review, and review decisions
    route corrections without shared state.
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
        self.transport = transport
        self.package_dir = Path(package_dir)
        self.task_id = task_id
        self.discovery_provenance = deepcopy(discovery_provenance or {})
        self.policy = policy
        self.review_model_profile = policy.review_model_profile
        # Policy and transport controls are fixed for the run.
        sampling = getattr(transport, "sampling_controls", True)
        self._policy_record = policy_record(policy, self.review_model_profile, sampling)
        self._base_review_controls = base_review_controls(
            self.review_model_profile, sampling, getattr(transport, "model", None)
        )
        if budget is None:
            budget = default_budget(policy)
        self.budget = budget
        self._journal = AuthoringJournal(task_id, self.package_dir)
        self._journal.append(BudgetRecorded(self.budget.snapshot(self.task_id)))
        self._findings: list[Finding] = []
        self._allowances: dict[str, int] | None = None
        self._review_revision_allowances: dict[str, int] | None = None
        self._review_retry_allowances: dict[str, int] | None = None
        self._review_status: dict[str, str] | None = None
        self._raw_responses: dict[str, bytes] = {}
        self._decoded_responses: dict[str, Any] = {}
        self._transformations: list[Any] = []
        # The stage a crash is charged to; None until the first stage starts.
        self._active_stage: str | None = None

    def _author(
        self, packet: PromptPacket, stage: _Stage
    ) -> tuple[dict[str, Any] | None, list[Finding], bytes]:
        """Dispatch one stage author request and check its response.

        The returned candidate is None while findings remain.
        """

        started = time.monotonic()
        try:
            response = self._dispatch(packet)
        except Exception as exc:
            return None, [self._record_dispatch_failure(exc, packet, started)], b""
        # ``_dispatch`` already journaled the response on its dispatch.
        raw = _response_parts(response)[0]
        self._raw_responses[packet.stage] = raw
        self._journal.flush()
        checked = self._decode_and_check(raw, stage, correction=False)
        assert checked is not None
        return (*checked, raw)

    def _decode_and_check(
        self, raw: bytes, stage: _Stage, *, correction: bool
    ) -> tuple[dict[str, Any] | None, list[Finding]] | None:
        """Decode one author or correction response of ``stage``, normalize it once, and check it.

        Return the normalized candidate (None while findings remain) and the
        recorded findings.  A correction that fails to decode or carries a
        secret returns None: its stage stops.  The two paths differ in finding
        codes and journal events; both are part of the failure evidence.
        """

        author_stage = stage.author
        try:
            decoded, transformation = _decode_stage_response(author_stage, raw)
        except (FramingError, UnicodeDecodeError) as exc:
            findings = self._reject_undecodable(exc, author_stage, correction=correction)
            return None if correction else (None, findings)
        if transformation:
            self._record_transformation(transformation)
        secret = self._record_decoded(decoded, author_stage, correction=correction)
        if secret is not None:
            return None if correction else (None, [secret])
        candidate, changes, checked = stage.normalize(decoded)
        self._record_normalized(candidate, author_stage, correction=correction)
        self._record_validation_transformations(changes)
        findings = stage.checks(checked)
        if findings:
            self._reject(findings, LedgerFindingsRecorded("findings", tuple(findings)))
            return None, findings
        self._journal.append(ValidationPassed())
        self._journal.flush()
        return candidate, []

    def _reject_undecodable(
        self, exc: FramingError | UnicodeDecodeError, author_stage: str, *, correction: bool
    ) -> list[Finding]:
        """Record a response that did not decode and return its findings."""

        checks_not_run = self._checks_skipped(correction_checks_not_run(author_stage))
        if isinstance(exc, FramingError):
            findings = [staged(finding) for finding in exc.findings]
            self._reject(
                findings,
                LedgerFindingsRecorded("framing_findings", tuple(findings)),
                checks_not_run,
            )
            return findings
        if correction:
            finding = staged(Finding("correction_failed", str(exc), author_stage))
            self._reject(
                [finding],
                LedgerFindingsRecorded("findings", (finding,)),
                ParseFailed(str(exc)),
                checks_not_run,
            )
            return [finding]
        finding = staged(Finding("response_parse_error", str(exc), author_stage))
        self._reject([finding], ParseFailed(str(exc)), checks_not_run)
        return [finding]

    def _record_decoded(
        self, decoded: dict[str, Any], author_stage: str, *, correction: bool
    ) -> Finding | None:
        """Record a decoded response; return the finding that rejects it for a secret.

        A correction is rejected before its decoded output is recorded; an
        author response after.
        """

        secret = secret_in(decoded)
        if correction:
            if secret is not None:
                finding = staged(Finding("correction_failed", secret, author_stage))
                self._reject([finding], LedgerFindingsRecorded("findings", (finding,)))
                return finding
            self._decoded_responses[f"correction-{author_stage}"] = decoded
            self._journal.append(DecodedOutputRecorded(decoded, on_ledger=False))
            self._record_candidate_digest(decoded)
            self._journal.flush()
            return None
        self._decoded_responses[author_stage] = decoded
        self._journal.append(DecodedOutputRecorded(decoded, on_ledger=True))
        self._record_candidate_digest(decoded)
        if secret is None:
            return None
        finding = staged(Finding("secret_in_response", secret, author_stage))
        self._reject([finding])
        return finding

    def _record_normalized(
        self, candidate: dict[str, Any], author_stage: str, *, correction: bool
    ) -> None:
        """Record the normalized candidate as the decoded output of the current dispatch.

        The candidate digest stays the digest of the response as decoded.
        """

        key = f"correction-{author_stage}" if correction else author_stage
        self._decoded_responses[key] = candidate
        self._journal.append(DecodedOutputRecorded(candidate, on_ledger=not correction))

    def _reject(self, findings: list[Finding], *events: Any) -> None:
        """Record the findings that reject a response, after the events that explain them."""

        self._findings.extend(findings)
        self._journal.append(*events)
        self._record_failures(findings)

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

        finding = crash_finding(exc, self._active_stage)
        try:
            self._finish("failed", [finding])
        except Exception:  # noqa: BLE001 - the original exception is the one to surface
            pass

    def _run(
        self,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> AuthoringResult:
        (
            self._allowances,
            self._review_revision_allowances,
            self._review_retry_allowances,
        ) = initial_allowances(self.policy)
        self._record_allowances()
        self._review_status = {"plan": "not_requested", "artifact": "not_requested"}
        self._journal.append(
            PolicyRecorded(self._effective_policy_record()),
            ReviewStatusRecorded(dict(self._review_status)),
        )
        self._journal.flush()
        unusable = shape_refusal_findings(view, runtime_contract, inventory) or (
            command_attempt_condition_findings(view, handoff_claim_level(view), inventory)
        )
        if unusable:
            return self._result("failed", None, unusable)
        plan = self._run_stage(
            self._plan_stage(view, inventory, runtime_contract), view, inventory, runtime_contract
        )
        if isinstance(plan, _StageStop):
            return self._result(plan.status, None, plan.findings)
        unusable = command_attempt_condition_findings(view, _plan_claim_level(plan), inventory)
        if unusable:
            self._record_failures(unusable)
            return self._result("failed", plan, unusable)
        artifact = self._run_stage(
            self._artifact_stage(plan, view, inventory, runtime_contract),
            view,
            inventory,
            runtime_contract,
        )
        if isinstance(artifact, _StageStop):
            return self._result(artifact.status, plan, artifact.findings)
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
                task_id=self.task_id,
                inventory=inventory,
                runtime_contract=runtime_contract,
                discovery_provenance=self.discovery_provenance,
                review_status=dict(self._review_status),
                terminal_status="accepted",
            )
        except ArtifactValidationError as exc:
            return self._result(
                "failed",
                plan,
                [Finding("assembly_validation", exc.message, exc.path, stage="artifact")],
            )
        try:
            path = write_package(self.package_dir, package)
        except Exception as exc:
            finding = Finding("package_write_failed", str(exc), stage="artifact")
            return self._result("failed", plan, [finding])
        return self._result(
            "accepted", plan, [], artifact=artifact, package=package, package_path=path
        )

    def _plan_stage(
        self, view: InputView, inventory: dict[str, Any], runtime_contract: dict[str, Any]
    ) -> _Stage:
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

        return _Stage(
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
                if self.policy.review_plan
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
    ) -> _Stage:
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

        return _Stage(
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
                if self.policy.review_artifact
                else None
            ),
            # The accepted plan itself must change; never recurse back into
            # plan authoring.
            review_blocked_status="needs_plan_revision",
        )

    def _run_stage(
        self,
        stage: _Stage,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> dict[str, Any] | _StageStop:
        """Author, check, correct, and review one stage within its allowances.

        ``step`` decides the next action from the loop state and the last event;
        this method performs each action and records its evidence.
        """

        self._active_stage = stage.key
        state = StageLoopState(review_blocked_status=stage.review_blocked_status)
        event: StageEvent = Started()
        while True:
            state, action = step(state, event)
            if isinstance(action, (Correct, Halt)) and action.review_status is not None:
                self._review_status[stage.key] = action.review_status
            if isinstance(action, Halt):
                return action.result
            event = self._stage_event(action, stage, view, inventory, runtime_contract)

    def _stage_event(
        self,
        action: StageAction,
        stage: _Stage,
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
            candidate, pending, raw = self._author(packet, stage)
            return Authored(candidate, tuple(pending), raw)
        if isinstance(action, Correct):
            corrected = self._correction_round(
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
        return self._review_event(action, stage)
