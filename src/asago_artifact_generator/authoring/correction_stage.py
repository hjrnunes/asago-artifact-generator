"""Run one stage correction round: spend an allowance, dispatch and check the correction."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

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
from .dispatch import dispatch, record_dispatch_failure
from .journal import (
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
from .response_stage import decode_and_check
from .run_record import record_allowances, record_run_finding
from .run_state import RunState, Stage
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


def correction(
    run: RunState,
    stage: Stage,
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
    packet = correction_packet(
        run,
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
        response = dispatch(run, packet)
    except Exception as exc:
        record_dispatch_failure(
            run,
            exc,
            packet,
            started,
            path=failed_stage,
            failure_code="correction_dispatch_failed",
        )
        return None
    raw = record_correction_response(
        run,
        response,
        failed_stage=failed_stage,
        failed_response=failed_response,
        allowance_kind=allowance_kind,
    )
    checked = decode_and_check(run, raw, stage, correction=True)
    if checked is None:
        return None
    candidate, findings = checked
    if candidate is not None:
        run.raw_responses[failed_stage] = raw
        run.decoded_responses[failed_stage] = candidate
    return candidate, findings, raw


def correction_packet(
    run: RunState,
    *,
    failed_stage: str,
    failed_response: bytes,
    findings: list[Finding],
    view: InputView,
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
) -> PromptPacket | None:
    """Render the correction prompt; record a preflight failure and return None."""

    accepted_plan = run.decoded_responses["call1"] if failed_stage != "call1" else None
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
                run.decoded_responses.get("call1"),
                findings,
            ),
        )
    except PromptPreflightError as exc:
        finding = replace(
            _prompt_preflight_finding(exc, "correction"),
            stage=FINDING_STAGE_KEYS.get(failed_stage),
        )
        run.findings.append(finding)
        record_run_finding(run, finding)
        return None
    return packet


def record_correction_response(
    run: RunState,
    response: Any,
    *,
    failed_stage: str,
    failed_response: bytes,
    allowance_kind: str,
) -> bytes:
    """Record what the correction replaces and which allowance it spent; return its bytes."""

    raw = _response_parts(response)[0]
    run.raw_responses["correction"] = raw
    run.journal.append(CorrectionRecorded(failed_stage, allowance_kind, failed_response))
    run.journal.flush()
    return raw


def correction_round(
    run: RunState,
    stage: Stage,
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
    blocked = stage.may_block and _is_blocked_plan(run.decoded_responses.get(stage.author))
    allowances = run.review_revision_allowances if review_driven else run.allowances
    decision = correction_gate(
        stage.key,
        pending,
        plan_blocked=blocked,
        review_driven=review_driven,
        remaining=allowances[stage.key],
    )
    if isinstance(decision, StopCorrection):
        if decision.blocked:
            _persist_blocked_plan(run.package_dir, run.decoded_responses[stage.author])
        return decision.stop
    allowances[stage.key] = decision.remaining
    record_allowances(run)
    corrected = correction(
        run,
        stage,
        failed_response=raw,
        findings=list(decision.findings),
        view=view,
        inventory=inventory,
        runtime_contract=runtime_contract,
        allowance_kind=decision.allowance_kind,
    )
    if corrected is None:
        return failed_correction_stop(run.findings, pending)
    return corrected
