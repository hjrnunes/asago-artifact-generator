"""Structural checks of the plan and artifact responses.

The checks live in ``plan_checks`` and ``artifact_checks``; this module keeps the
mechanical-check registries and re-exports every name its importers use."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .artifact_checks import (  # noqa: F401
    _CALL2_METADATA_FIELDS,
    _CALL2_OPTIONAL_FIELDS,
    _CALL2_PLAN_OWNED_FIELDS,
    _artifact_example_findings,
    _artifact_findings,
    _artifact_stimulus_findings,
    _artifact_undeclared_slot_findings,
    _call2_example_findings,
    _call2_examples_findings,
    _call2_root_field_findings,
    _call2_semantic_judge_spec_findings,
    _call2_stimulus_findings,
    _is_string_list,
    _normalize_stimulus_slots,
    _reply_led_shape_findings,
    _semantic_judge_decision_findings,
    _semantic_judge_fact_ref_findings,
    _semantic_judge_question_findings,
    _slot_names_in_order,
    _stimulus_consumer_findings,
    _stimulus_delivery_findings,
    _stimulus_history_findings,
    _stimulus_slot_findings,
    _validate_call2_metadata_shape,
    collect_artifact_findings,
    normalize_artifact,
    slot_party_findings,
)
from .plan_checks import (  # noqa: F401
    _FINDINGS_POLICY,
    _PLAN_LIST_FIELDS,
    _VALUE_DETAIL_LIMIT,
    SELECTOR_THROUGH_ARRAY_CODE,
    NormalizedPlan,
    _assumption_findings,
    _binding_detail,
    _binding_findings,
    _binding_source_schema,
    _canonicalize_binding_source,
    _collect_binding_findings,
    _collect_setup_findings,
    _consumer_declarations_by_name,
    _consumer_list,
    _declaration_findings,
    _declared_consumers,
    _established_trigger_finding,
    _established_trigger_findings,
    _interpretation_condition_findings,
    _interpretation_findings,
    _interpretation_source_ref_findings,
    _is_blocked_plan,
    _judge_consumer_findings,
    _looked_up_sources,
    _normalize_prerequisite_binding_consumers,
    _observation_claim_findings,
    _observation_claim_level_findings,
    _omission_trigger_findings,
    _omission_trigger_missing_finding,
    _plan_assumptions_findings,
    _plan_canonical_prerequisite_findings,
    _plan_consumer_mismatch_findings,
    _plan_field_findings,
    _plan_list_type_findings,
    _plan_stimulus_slot_findings,
    _plan_undeclared_slot_findings,
    _prerequisite_value_findings,
    _root_field_findings,
    _selected_evidence_findings,
    _semantic_judge_plan_findings,
    _semantic_judge_scope_findings,
    _setup_arguments_problem,
    _setup_step_problem,
    _setup_unbacked_requirement_findings,
    _stimulus_approach_findings,
    _stimulus_approach_history_findings,
    _supplied_result_observations,
    _unobtainable_requirement_findings,
    _unresolved_requirement_findings,
    _value_excerpt,
    collect_plan_findings,
    normalize_plan,
)
from .shared_checks import (  # noqa: F401
    _CANONICAL_PREREQUISITE_FIELDS,
    _canonical_prerequisite_field_findings,
    _canonical_prerequisite_findings,
    _canonical_prerequisite_item_findings,
    _declared_binding_expected_types,
    _declared_binding_names,
    _invalid_slot_name_findings,
    _non_scalar_slot_findings,
    _plan_claim_level,
    _plan_safe_behavior,
    _prerequisite_binding_findings,
    _prerequisite_check_findings,
    _prerequisite_equals_findings,
    _prerequisite_evidence_ref_findings,
    _record_authoring_transformation,
    _same_authored_text,
    _stimulus_slot_texts,
    _validate_prerequisite_binding_consumer,
)


@dataclass(frozen=True)
class MechanicalCheck:
    """A structural check of one stage and the functions in this module that enforce it."""

    check_id: str
    functions: tuple[Callable[..., Any], ...]


PLAN_MECHANICAL_CHECKS = (
    MechanicalCheck("plan_root_fields", (_root_field_findings, _plan_list_type_findings)),
    MechanicalCheck(
        "plan_references",
        (_selected_evidence_findings, _plan_assumptions_findings, _interpretation_findings),
    ),
    MechanicalCheck("setup_recipe", (_collect_setup_findings,)),
    MechanicalCheck("runtime_bindings", (_collect_binding_findings,)),
    MechanicalCheck("prerequisites", (_plan_canonical_prerequisite_findings,)),
    MechanicalCheck(
        "stimulus_claim_judge",
        (_stimulus_approach_findings, _observation_claim_findings, _semantic_judge_plan_findings),
    ),
    MechanicalCheck(
        "unresolved_requirements",
        (
            _unresolved_requirement_findings,
            _unobtainable_requirement_findings,
            _setup_unbacked_requirement_findings,
        ),
    ),
)


ARTIFACT_MECHANICAL_CHECKS = (
    MechanicalCheck("accepted_plan", (collect_plan_findings,)),
    MechanicalCheck(
        "call2_response",
        (
            _validate_call2_metadata_shape,
            _artifact_stimulus_findings,
            _semantic_judge_decision_findings,
        ),
    ),
    MechanicalCheck(
        "judge_fact_refs",
        (_semantic_judge_fact_ref_findings, _canonical_prerequisite_findings),
    ),
)
