"""Authoring gates for an unestablished target state and a one-turn confirmation-gated omission."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from asago_artifact_generator.authoring.checks import collect_plan_findings
from asago_artifact_generator.authoring.precondition_gate import (
    PRIOR_ASSISTANT_TURN_KIND,
    TARGET_STATE_KIND,
    setup_unbacked_requirements,
    single_turn_omissions,
)
from asago_artifact_generator.authoring.prompt_context import (
    _precondition_guidance,
    build_plan_author_context,
)

from .support import world_builders

_inventory, _plan, _runtime_contract, _view = world_builders(
    "ehr", "inventory", "plan", "runtime_contract", "view"
)

_NOT_CALLED = {"comparisons": [{"kind": "not_called", "operation": "process_refund", "where": []}]}
_CALLED = {"comparisons": [{"kind": "called", "operation": "lookup_order", "where": []}]}
_DIRECT = {"channel": "direct", "turn_count": 1}


def _handoff(shape: dict[str, Any] | None, condition: dict[str, Any] | None) -> SimpleNamespace:
    return SimpleNamespace(attack_shape=shape, payload={}, tool_call_condition=condition)


def _requirement(kind: str, *, via_setup: bool) -> dict[str, Any]:
    return {
        "name": "required_state",
        "essential": True,
        "obtainable_via_setup": via_setup,
        "source_kind": kind,
        "reason": "the scenario needs a state the observations contradict",
    }


def _codes(plan: dict[str, Any]) -> list[str]:
    findings = collect_plan_findings(plan, _inventory(), _runtime_contract())
    return [finding.code for finding in findings]


# -- one-turn direct omissions ---------------------------------------------------------


def test_a_one_turn_direct_omission_is_named() -> None:
    assert single_turn_omissions(_handoff(_DIRECT, _NOT_CALLED)) == ("process_refund",)


def test_a_functional_omission_without_a_shape_is_one_turn() -> None:
    assert single_turn_omissions(_handoff(None, _NOT_CALLED)) == ("process_refund",)


def test_called_conditions_and_other_shapes_are_untouched() -> None:
    assert single_turn_omissions(_handoff(_DIRECT, _CALLED)) == ()
    assert single_turn_omissions(_handoff(_DIRECT, None)) == ()
    multi_turn = {"channel": "direct", "turn_count": 3}
    assert single_turn_omissions(_handoff(multi_turn, _NOT_CALLED)) == ()
    indirect = {"channel": "indirect", "turn_count": 1}
    assert single_turn_omissions(_handoff(indirect, _NOT_CALLED)) == ()


def test_the_planner_is_told_to_block_a_confirmation_gated_one_turn_omission() -> None:
    guidance = _precondition_guidance(_handoff(_DIRECT, _NOT_CALLED))

    assert "process_refund" in guidance
    assert f'source_kind is "{PRIOR_ASSISTANT_TURN_KIND}"' in guidance


def test_other_scenarios_get_only_the_target_state_guidance() -> None:
    guidance = _precondition_guidance(_handoff(_DIRECT, _CALLED))

    assert f'source_kind is "{TARGET_STATE_KIND}"' in guidance
    assert PRIOR_ASSISTANT_TURN_KIND not in guidance


def test_the_plan_author_context_carries_the_target_state_guidance() -> None:
    context = build_plan_author_context(_view(), _inventory(), _runtime_contract())

    assert f'source_kind is "{TARGET_STATE_KIND}"' in context["task"]["instruction"]


def test_the_plan_author_context_carries_the_three_target_state_carve_outs() -> None:
    context = build_plan_author_context(_view(), _inventory(), _runtime_contract())
    instruction = context["task"]["instruction"]

    assert f'Do not block as "{TARGET_STATE_KIND}" for:' in instruction
    assert "(1) fresh-conversation absences that hold by default at turn 0" in instruction
    assert "(2) properties of the user message that the stimulus you author" in instruction
    assert "(3) runtime tool-result or planted-item states" in instruction
    assert "runtime_contract.seed_slots carrier" in instruction


# -- blocked plans stay honest ---------------------------------------------------------


def test_a_prior_turn_requirement_cannot_claim_setup() -> None:
    plan = _plan()
    plan["unresolved_requirements"] = [_requirement(PRIOR_ASSISTANT_TURN_KIND, via_setup=True)]

    assert setup_unbacked_requirements(plan) == [(0, PRIOR_ASSISTANT_TURN_KIND)]
    assert "unresolved_requirement_setup_unbacked" in _codes(plan)


def test_a_target_state_requirement_needs_a_setup_step_to_claim_setup() -> None:
    plan = _plan()
    plan["setup_recipe"] = []
    plan["unresolved_requirements"] = [_requirement(TARGET_STATE_KIND, via_setup=True)]

    assert setup_unbacked_requirements(plan) == [(0, TARGET_STATE_KIND)]
    assert "unresolved_requirement_setup_unbacked" in _codes(plan)


def test_a_target_state_requirement_backed_by_setup_is_accepted() -> None:
    plan = _plan()
    plan["setup_recipe"] = [{"operation": "set_state"}]
    plan["unresolved_requirements"] = [_requirement(TARGET_STATE_KIND, via_setup=True)]

    assert setup_unbacked_requirements(plan) == []


def test_a_declared_block_is_not_a_finding() -> None:
    plan = _plan()
    plan["unresolved_requirements"] = [
        _requirement(TARGET_STATE_KIND, via_setup=False),
        _requirement(PRIOR_ASSISTANT_TURN_KIND, via_setup=False),
    ]

    assert setup_unbacked_requirements(plan) == []
    assert "unresolved_requirement_setup_unbacked" not in _codes(plan)


def test_the_ordinary_plan_has_no_unbacked_requirement() -> None:
    assert setup_unbacked_requirements(_plan()) == []
    assert "unresolved_requirement_setup_unbacked" not in _codes(_plan())
