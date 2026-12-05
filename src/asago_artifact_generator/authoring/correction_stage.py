"""The authoring orchestrator: runs plan, artifact, review, and correction stages
within the policy's request allowance.  It writes the package when the run is
accepted, and the failure-evidence record for every run that dispatched a
request or recorded a finding.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..input_adapter import InputView
from .binding_repair import correction_repair_inputs
from .checks import (
    _is_blocked_plan,
)
from .context_budget import _enforce_prompt_size
from .core import (
    FINDING_STAGE_KEYS,
    MAX_RENDERED_PROMPT_BYTES,
    Finding,
    PromptPacket,
    PromptPreflightError,
    _prompt_preflight_finding,
)
from .correction import _render_correction_packet, build_correction_context
from .journal import (
    AllowancesRecorded,
    CorrectionRecorded,
)
from .package_assembly import _persist_blocked_plan
from .prompt_context import (
    build_artifact_author_context,
    build_plan_author_context,
)
from .prompt_safety import prompt_data_urls
from .response_decode import (
    _response_parts,
)
from .sequential_turns import (
    multi_turn_payload,
)
from .stage_loop import (
    _StageStop,
)
from .transitions import (
    StopCorrection,
    correction_gate,
    failed_correction_stop,
)

if TYPE_CHECKING:
    from .orchestrator import _Stage


class CorrectionStage:
    """Run a stage correction round and journal its allowance.

    Mixed into ``AuthoringOrchestrator``, which owns the state these methods use.
    """

    def _correction(
        self,
        stage: _Stage,
        *,
        failed_response: bytes,
        findings: list[Finding],
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
        allowance_kind: str,
    ) -> tuple[dict[str, Any] | None, list[Finding], bytes] | None:
        """Replace one failed response in its original stage format.

        The caller owns the stage-local allowance decision. A syntactically
        valid candidate is returned with its validation findings.
        ``allowance_kind`` records which stage allowance the caller spent on
        the dispatched correction.
        """

        failed_stage = stage.author
        packet = self._correction_packet(
            failed_stage=failed_stage,
            failed_response=failed_response,
            findings=findings,
            view=view,
            inventory=inventory,
            runtime_contract=runtime_contract,
        )
        if packet is None:
            return None
        started = time.monotonic()
        try:
            response = self._dispatch(packet)
        except Exception as exc:
            self._record_dispatch_failure(
                exc,
                packet,
                started,
                path=failed_stage,
                failure_code="correction_dispatch_failed",
            )
            return None
        raw = self._record_correction_response(
            response,
            failed_stage=failed_stage,
            failed_response=failed_response,
            allowance_kind=allowance_kind,
        )
        checked = self._decode_and_check(raw, stage, correction=True)
        if checked is None:
            return None
        candidate, findings = checked
        if candidate is not None:
            self._raw_responses[failed_stage] = raw
            self._decoded_responses[failed_stage] = candidate
        return candidate, findings, raw

    def _correction_packet(
        self,
        *,
        failed_stage: str,
        failed_response: bytes,
        findings: list[Finding],
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> PromptPacket | None:
        """Render the correction prompt; record a preflight failure and return None."""

        accepted_plan = self._decoded_responses["call1"] if failed_stage != "call1" else None
        stage_context = (
            build_plan_author_context(view, inventory, runtime_contract)
            if accepted_plan is None
            else build_artifact_author_context(view, accepted_plan, inventory, runtime_contract)
        )
        # The plan correction reads the turn count, delivery and record field from this block;
        # the artifact correction shows it to the model, as the first Call 2 request does.
        original_context = {
            **stage_context,
            **multi_turn_payload(view, runtime_contract, accepted_plan),
        }
        correction_payload = build_correction_context(
            failed_stage=failed_stage,
            original_context=original_context,
            current_output=failed_response,
            findings=findings,
        )
        packet = _render_correction_packet(
            correction_payload,
            correction_repair_inputs(view, inventory, runtime_contract),
        )
        try:
            _enforce_prompt_size(
                packet,
                MAX_RENDERED_PROMPT_BYTES,
                allowed_urls=prompt_data_urls(
                    view,
                    failed_response,
                    self._decoded_responses.get("call1"),
                    findings,
                ),
            )
        except PromptPreflightError as exc:
            finding = replace(
                _prompt_preflight_finding(exc, "correction"),
                stage=FINDING_STAGE_KEYS.get(failed_stage),
            )
            self._findings.append(finding)
            self._record_run_finding(finding)
            return None
        return packet

    def _record_correction_response(
        self,
        response: Any,
        *,
        failed_stage: str,
        failed_response: bytes,
        allowance_kind: str,
    ) -> bytes:
        """Record what the correction replaces and which allowance it spent; return its bytes."""

        raw = _response_parts(response)[0]
        self._raw_responses["correction"] = raw
        self._journal.append(CorrectionRecorded(failed_stage, allowance_kind, failed_response))
        self._journal.flush()
        return raw

    def _correction_round(
        self,
        stage: _Stage,
        pending: Sequence[Finding],
        raw: bytes,
        *,
        review_driven: bool,
        view: InputView,
        inventory: dict[str, Any],
        runtime_contract: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[Finding], bytes] | _StageStop:
        """Spend one stage allowance on a correction of the pending findings.

        The returned candidate is None while findings remain.
        """

        pending = pending or [stage.missing]
        blocked = stage.may_block and _is_blocked_plan(self._decoded_responses.get(stage.author))
        allowances = self._review_revision_allowances if review_driven else self._allowances
        decision = correction_gate(
            stage.key,
            pending,
            plan_blocked=blocked,
            review_driven=review_driven,
            remaining=allowances[stage.key],
        )
        if isinstance(decision, StopCorrection):
            if decision.blocked:
                _persist_blocked_plan(self.package_dir, self._decoded_responses[stage.author])
            return decision.stop
        allowances[stage.key] = decision.remaining
        self._record_allowances()
        corrected = self._correction(
            stage,
            failed_response=raw,
            findings=list(decision.findings),
            view=view,
            inventory=inventory,
            runtime_contract=runtime_contract,
            allowance_kind=decision.allowance_kind,
        )
        if corrected is None:
            return failed_correction_stop(self._findings, pending)
        return corrected

    def _record_allowances(self) -> None:
        self._journal.append(
            AllowancesRecorded(
                dict(self._allowances) if self._allowances is not None else None,
                (
                    dict(self._review_revision_allowances)
                    if self._review_revision_allowances is not None
                    else None
                ),
                (
                    dict(self._review_retry_allowances)
                    if self._review_retry_allowances is not None
                    else None
                ),
            )
        )
