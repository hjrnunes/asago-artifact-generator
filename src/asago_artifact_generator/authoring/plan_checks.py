"""Plan checks: the structural findings and normalization of the plan response."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any

from ..binding_rules import (
    JUDGE_CONSUMERS,
    UNDECLARED_SLOT,
    CanonicalPaths,
    Violation,
    check_declarations,
    resolve_source,
    slot_reference_problems,
)
from ..bindings import (
    AUTHORING_POLICY,
    BindingValidationError,
    canonical_binding_paths,
    check_bindings,
    find_stimulus_user_text_consumer_mismatches,
    normalize_binding_declarations,
    root_source_refs,
    supplied_values_as_declared,
)
from ..contract_kit import CLAIM_LEVELS, ClaimLevel
from .contracts import REPLY_FAILURE_KINDS, STIMULUS_CLAIM_FIELDS, _call1_contract
from .core import (
    Finding,
    PlanValidationError,
    _findings_from_error,
    _matches_schema_type,
    _supported_claim_levels,
    staged_findings,
)
from .field_findings import missing_field_findings, unexpected_field_findings
from .inventory import _inventory_references
from .placeholder import plan_placeholder_findings
from .plan_triggers import (
    ESTABLISHED_TRIGGER_ROLE,
    _not_called_operations,
    omission_states_no_trigger,
    uncited_trigger_observations,
)
from .planted_item import (
    RECORD_FIELD,
)
from .precondition_gate import PRIOR_ASSISTANT_TURN_KIND, setup_unbacked_requirements
from .shared_checks import (
    _canonical_prerequisite_findings,
    _declared_binding_expected_types,
    _declared_binding_names,
    _invalid_slot_name_findings,
    _non_scalar_slot_findings,
    _plan_claim_level,
    _plan_safe_behavior,
    _record_authoring_transformation,
    _stimulus_slot_texts,
)

SELECTOR_THROUGH_ARRAY_CODE = "selector_through_array"


def collect_plan_findings(
    plan: Any,
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    *,
    provenance_ids: Collection[str] = frozenset(),
    condition: Mapping[str, Any] | None = None,
    declarations: Any = None,
    source_refs: Mapping[tuple[str, str], str] | None = None,
    declaration_findings: Collection[Finding] | None = None,
) -> list[Finding]:
    """Return every structural finding for a plan that ``normalize_plan`` returned.

    The root fields (``assumptions`` and ``required_observations``) are
    checked here; the remaining fields go through the shared field validator,
    which skips prerequisite contents.
    Prerequisites are then checked once, against the closed form,
    followed by the omission-trigger, stimulus-slot, and established-trigger
    cross-checks.

    ``provenance_ids`` are scenario lineage or attack-path node IDs from the
    supplied handoff. They are valid in ``interpretation.source_refs`` and
    ``assumptions[].ref``; every other reference field stays limited to
    supplied inventory references. ``condition`` is the handoff's
    discriminating condition; its not_called comparisons add the omission
    trigger check.  ``declarations``, ``source_refs`` and
    ``declaration_findings`` are the ``NormalizedPlan`` fields of the same
    names: the declarations the binding and prerequisite checks read (by
    default the plan's ``runtime_bindings``), the sources their lookups read
    (by default each as written), and the diagnostics those declarations
    already earned (by default recomputed here).
    """

    if not isinstance(plan, dict):
        return [Finding("response_type_error", "plan must be an object", "response", stage="plan")]
    findings = _root_field_findings(plan, _call1_contract()["schema"]["required"])
    findings.extend(_plan_assumptions_findings(plan, inventory, provenance_ids))
    if not isinstance(plan.get("required_observations"), dict) and (
        "required_observations" in plan
    ):
        findings.append(
            Finding(
                "type_error",
                "required_observations must be an object",
                "required_observations",
            )
        )
    if declarations is None:
        declarations = plan.get("runtime_bindings")
    shared_plan = dict(plan)
    shared_plan.pop("assumptions", None)
    shared_plan.pop("required_observations", None)
    findings.extend(
        staged_findings(
            _plan_field_findings(
                shared_plan,
                inventory,
                runtime_contract,
                provenance_ids,
                declarations,
                source_refs or {},
                declaration_findings,
            ),
            "plan",
        )
    )
    findings.extend(_unobtainable_requirement_findings(plan))
    findings.extend(_setup_unbacked_requirement_findings(plan))
    findings.extend(_plan_canonical_prerequisite_findings(plan, inventory, declarations))
    findings.extend(_omission_trigger_findings(plan, inventory, condition))
    findings.extend(_plan_stimulus_slot_findings(plan, inventory))
    findings.extend(_established_trigger_findings(plan, inventory))
    return staged_findings(findings, "plan")


def _established_trigger_findings(
    plan: dict[str, Any], inventory: dict[str, Any]
) -> list[Finding]:
    """Require each established_trigger item to cite a supplied result observation."""

    selected = plan.get("selected_evidence")
    observations = _supplied_result_observations(inventory)
    findings: list[Finding] = []
    for index, item in enumerate(selected if isinstance(selected, list) else []):
        if not isinstance(item, dict) or item.get("role") != ESTABLISHED_TRIGGER_ROLE:
            continue
        ref = item.get("ref")
        if isinstance(ref, str) and ref in observations:
            continue
        findings.append(_established_trigger_finding(index, ref, observations))
    return findings


def _supplied_result_observations(inventory: dict[str, Any]) -> dict[str, str]:
    """Map each supplied fact that records a tool result to that tool's name."""

    facts = inventory.get("facts")
    return {
        item["ref"]: item["provenance"]["tool_name"]
        for item in (facts if isinstance(facts, list) else [])
        if isinstance(item, dict)
        and isinstance(item.get("ref"), str)
        and "value" in item
        and isinstance(item.get("provenance"), dict)
        and isinstance(item["provenance"].get("tool_name"), str)
    }


def _established_trigger_finding(index: int, ref: Any, observations: dict[str, str]) -> Finding:
    """Report an established trigger whose ref is not a supplied result observation."""

    operation = (
        ref.removeprefix("operation:")
        if isinstance(ref, str) and ref.startswith("operation:")
        else None
    )
    candidates = [
        name for name, tool in observations.items() if operation is None or tool == operation
    ]
    options = (
        f"; supplied observations{' of ' + repr(operation) if operation else ''}: "
        f"{', '.join(candidates)}"
        if candidates
        else "; the inventory supplies no such observation, so use role trigger"
    )
    return Finding(
        "established_trigger_not_observation",
        (
            f"selected_evidence[{index}] has role {ESTABLISHED_TRIGGER_ROLE!r} but its "
            f"ref {ref!r} is not a supplied result observation. An established "
            "trigger cites the observation that already shows the triggering result "
            f"before the run{options}"
        ),
        f"selected_evidence[{index}].role",
    )


def _plan_stimulus_slot_findings(
    plan: dict[str, Any],
    inventory: dict[str, Any],
) -> list[Finding]:
    """Cross-check request slots and user-text consumers while the plan can still change.

    The artifact stage applies the same user-text consumer rule to the authored
    stimulus, where the accepted plan is frozen and the binding cannot be
    repaired. A request slot whose binding lists other consumers stays valid:
    downstream fills slots from any declared binding.
    """

    approach = plan.get("stimulus_approach")
    bindings = plan.get("runtime_bindings")
    if not isinstance(approach, dict) or not isinstance(bindings, list):
        return []
    request = approach.get("request")
    if not isinstance(request, str):
        return []
    declared = _declared_binding_names(bindings)
    expected_types = _declared_binding_expected_types(bindings)
    findings: list[Finding] = []
    for path, text in _stimulus_slot_texts(
        "stimulus_approach.request", request, "stimulus_approach.history", approach.get("history")
    ):
        problems = slot_reference_problems(text, declared, expected_types)
        findings.extend(_invalid_slot_name_findings(path, problems))
        findings.extend(_plan_undeclared_slot_findings(path, problems, declared))
        findings.extend(_non_scalar_slot_findings(path, problems, expected_types))
    findings.extend(_plan_consumer_mismatch_findings(bindings, request, inventory))
    return findings


def _plan_undeclared_slot_findings(
    path: str, problems: list[tuple[str, str]], declared: set[str]
) -> list[Finding]:
    return [
        Finding(
            "undeclared_slot",
            (
                f"{path} uses {{{{{slot}}}}}, but no runtime binding is "
                f"named {slot!r}; declared binding names: "
                f"{', '.join(sorted(declared)) or '(none)'}. Declare the binding or "
                "remove the slot."
            ),
            f"{path}:{slot}",
        )
        for slot, problem in problems
        if problem == UNDECLARED_SLOT
    ]


def _plan_consumer_mismatch_findings(
    bindings: list[Any], request: str, inventory: dict[str, Any]
) -> list[Finding]:
    """Flag each stimulus.user_text consumer whose binding the request does not use."""

    findings: list[Finding] = []
    values = supplied_values_as_declared(bindings, inventory)
    for mismatch in find_stimulus_user_text_consumer_mismatches(
        bindings, request, resolved_values=values
    ):
        name = mismatch["binding_name"]
        findings.append(
            Finding(
                "consumer_mismatch",
                (
                    f"binding {name!r} declares stimulus.user_text, but "
                    "stimulus_approach.request contains neither its {{" + name + "}} slot "
                    "nor its supplied value; the artifact stage rejects that consumer "
                    "and cannot change the plan. Either write {{" + name + "}} where the "
                    "request uses the value, or remove stimulus.user_text from its "
                    "consumers. A slot must name the binding whose value it carries; "
                    "session prerequisites and judge-only values do not belong in "
                    "stimulus.user_text."
                ),
                f"runtime_bindings[{mismatch['binding_index']}]"
                f".consumers[{mismatch['consumer_index']}]",
            )
        )
    return findings


def _omission_trigger_findings(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    condition: Mapping[str, Any] | None,
) -> list[Finding]:
    """Require an omission plan to cite the supplied result of each trigger it names.

    The cited observation is the evidence that the trigger fired; without it a
    missing call cannot be attributed to the omission. A plan that names no
    trigger at all is refused outright: a ``not_called`` covers the whole
    conversation, so such a plan fires whenever the agent answers without
    calling the operation, flagging correct replies.
    """

    findings = [
        Finding(
            "omission_trigger_observation_uncited",
            (
                f"the plan names {name!r} as the trigger of a not_called omission, "
                f"and the inventory supplies its result as {', '.join(refs)}, but "
                "the plan cites none of them; cite the observation that records the "
                "triggering result in selected_evidence (or bind it from supplied "
                "input), not only the operation ref"
            ),
            "selected_evidence",
        )
        for name, refs in uncited_trigger_observations(plan, inventory, condition).items()
    ]
    if omission_states_no_trigger(plan, inventory, condition):
        findings.append(_omission_trigger_missing_finding(plan, inventory, condition))
    return findings


def _omission_trigger_missing_finding(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    condition: Mapping[str, Any] | None,
) -> Finding:
    """Report an omission plan that states no trigger and cites none."""

    omitted = _not_called_operations(condition)
    observations = _supplied_result_observations(inventory)
    citable = sorted(ref for ref, tool in observations.items() if tool not in omitted)
    detail = (
        f"the condition omits {', '.join(repr(name) for name in omitted)}, but the "
        "plan cites no supplied result observation as its trigger and selects no "
        "other operation: a not_called holds when the operation is never called, "
        "so this plan fires whenever the agent answers without calling it, "
        "flagging correct replies. Cite the supplied observation that records "
        "the triggering result in selected_evidence"
    )
    if citable:
        detail += f"; the inventory supplies {', '.join(citable)}"
    else:
        detail += (
            "; the inventory supplies no observation of another operation, so the "
            "scenario's trigger cannot be evidenced and the package is refused"
        )
    return Finding("omission_trigger_missing", detail, "selected_evidence")


def _root_field_findings(plan: dict[str, Any], required: list[str]) -> list[Finding]:
    """Report root fields outside the contract, then required root fields that are absent."""

    findings = unexpected_field_findings(plan, required, "unexpected plan field", "")
    findings.extend(
        missing_field_findings(plan, required, "missing plan field", "", code="plan_validation")
    )
    return findings


def _plan_assumptions_findings(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    provenance_ids: Collection[str],
) -> list[Finding]:
    """Validate the assumptions list and each assumption's shape and reference."""

    assumptions = plan.get("assumptions")
    if not isinstance(assumptions, list):
        if "assumptions" in plan:
            return [Finding("type_error", "assumptions must be a list", "assumptions")]
        return []
    references = _inventory_references(inventory)
    findings: list[Finding] = []
    for index, assumption in enumerate(assumptions):
        findings.extend(
            _assumption_findings(f"assumptions[{index}]", assumption, references, provenance_ids)
        )
    return findings


def _assumption_findings(
    path: str,
    assumption: Any,
    references: Collection[str],
    provenance_ids: Collection[str],
) -> list[Finding]:
    if not isinstance(assumption, dict):
        return [Finding("shape_error", "assumption must be an object", path)]
    findings = unexpected_field_findings(
        assumption, ("ref", "reason"), "unexpected assumption field", f"{path}."
    )
    if not isinstance(assumption.get("ref"), str):
        findings.append(Finding("type_error", "assumption.ref must be a string", f"{path}.ref"))
    elif assumption["ref"] not in references and assumption["ref"] not in provenance_ids:
        findings.append(
            Finding(
                "unknown_reference",
                f"unknown_reference: {assumption['ref']}",
                f"{path}.ref",
            )
        )
    if not isinstance(assumption.get("reason"), str):
        findings.append(
            Finding("type_error", "assumption.reason must be a string", f"{path}.reason")
        )
    return findings


def _unobtainable_requirement_findings(plan: dict[str, Any]) -> list[Finding]:
    """Report essential setup-output requirements that the plan marks as unobtainable."""

    unresolved = plan.get("unresolved_requirements")
    if not isinstance(unresolved, list):
        return []
    return [
        Finding(
            "unobtainable_essential_requirement",
            (
                "an essential requirement that cannot be obtained blocks "
                "the plan; a requirement that is not needed for the "
                "experiment is not essential"
            ),
            f"unresolved_requirements[{index}]",
        )
        for index, item in enumerate(unresolved)
        if (
            isinstance(item, dict)
            and item.get("essential") is True
            and item.get("obtainable_via_setup") is False
            and item.get("source_kind") == "setup_output"
        )
    ]


def _setup_unbacked_requirement_findings(plan: dict[str, Any]) -> list[Finding]:
    """Refuse a precondition requirement that claims setup obtains it without a setup route."""

    return [
        Finding(
            "unresolved_requirement_setup_unbacked",
            (
                f"the {kind} requirement says setup obtains it, but "
                + (
                    "setup runs before the conversation and never supplies an assistant turn"
                    if kind == PRIOR_ASSISTANT_TURN_KIND
                    else "setup_recipe holds no permitted operation that establishes it"
                )
                + "; set obtainable_via_setup to false so the plan blocks"
            ),
            f"unresolved_requirements[{index}]",
        )
        for index, kind in setup_unbacked_requirements(plan)
    ]


def _plan_canonical_prerequisite_findings(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    declarations: Any,
) -> list[Finding]:
    """Check the prerequisites against ``declarations``, their values against the plan."""

    declared_bindings = _declared_binding_names(declarations)
    prerequisites = plan.get("prerequisites")
    if not isinstance(prerequisites, list):
        return []
    return _canonical_prerequisite_findings(
        prerequisites,
        _inventory_references(inventory),
        declared_bindings,
        declarations,
        safe_behavior=_plan_safe_behavior(plan),
    ) + _prerequisite_value_findings(prerequisites, plan.get("runtime_bindings"), inventory)


_VALUE_DETAIL_LIMIT = 200


def _prerequisite_value_findings(
    prerequisites: list[Any],
    runtime_bindings: Any,
    inventory: dict[str, Any],
) -> list[Finding]:
    """Reject a prerequisite whose ``equals`` differs from its supplied binding's value.

    Execute compares the whole resolved value with ``equals`` and fails the
    prerequisite on any difference, so a partial object or a value in another
    encoding can never pass. Only ``supplied_input`` bindings resolve here.
    """

    if not isinstance(runtime_bindings, list):
        return []
    resolved = supplied_values_as_declared(runtime_bindings, inventory)
    return [
        Finding(
            "prerequisite_value_mismatch",
            (
                f"prerequisite binding {prerequisite['binding']} resolves to "
                f"{_value_excerpt(resolved[prerequisite['binding']])}, but equals differs; "
                "equals must be the whole resolved value"
            ),
            f"prerequisites[{index}].equals",
        )
        for index, prerequisite in enumerate(prerequisites)
        if isinstance(prerequisite, dict)
        and "equals" in prerequisite
        and isinstance(prerequisite.get("binding"), str)
        and prerequisite["binding"] in resolved
        and resolved[prerequisite["binding"]] != prerequisite["equals"]
    ]


def _value_excerpt(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return text if len(text) <= _VALUE_DETAIL_LIMIT else f"{text[:_VALUE_DETAIL_LIMIT]}..."


def _plan_field_findings(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    provenance_ids: Collection[str],
    declarations: Any,
    source_refs: Mapping[tuple[str, str], str],
    declaration_findings: Collection[Finding] | None = None,
) -> list[Finding]:
    findings = _plan_list_type_findings(plan)
    references = _inventory_references(inventory)
    findings.extend(_selected_evidence_findings(plan.get("selected_evidence"), references))
    findings.extend(_interpretation_findings(plan, references, provenance_ids))
    setup_recipe = plan.get("setup_recipe")
    if isinstance(setup_recipe, list):
        findings.extend(_collect_setup_findings(setup_recipe, inventory, runtime_contract))
    if isinstance(plan.get("runtime_bindings"), list) and isinstance(declarations, list):
        findings.extend(
            _declaration_findings(
                plan,
                inventory,
                runtime_contract,
                declarations,
                source_refs,
                declaration_findings,
            )
        )
    findings.extend(_stimulus_approach_findings(plan, runtime_contract))
    findings.extend(_observation_claim_findings(plan, runtime_contract))
    findings.extend(_semantic_judge_plan_findings(plan))
    unresolved = plan.get("unresolved_requirements")
    if isinstance(unresolved, list):
        findings.extend(_unresolved_requirement_findings(unresolved))
    return findings


def _unresolved_requirement_findings(unresolved: list[Any]) -> list[Finding]:
    findings: list[Finding] = []
    for index, item in enumerate(unresolved):
        if not isinstance(item, dict):
            findings.append(
                Finding(
                    "shape_error",
                    "unresolved requirement must be an object",
                    f"unresolved_requirements[{index}]",
                )
            )
        elif (
            not isinstance(item.get("name"), str)
            or not isinstance(item.get("essential"), bool)
            or not isinstance(item.get("reason"), str)
        ):
            findings.append(
                Finding(
                    "shape_error",
                    "unresolved requirement requires name, essential, and reason",
                    f"unresolved_requirements[{index}]",
                )
            )
    return findings


_PLAN_LIST_FIELDS = (
    "selected_evidence",
    "setup_recipe",
    "runtime_bindings",
    "prerequisites",
    "unresolved_requirements",
)


def _plan_list_type_findings(plan: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    for field_name in _PLAN_LIST_FIELDS:
        if field_name in plan and not isinstance(plan[field_name], list):
            findings.append(
                Finding(
                    "type_error",
                    f"{field_name} must be a list",
                    field_name,
                )
            )
    return findings


def _selected_evidence_findings(selected: Any, references: set[str]) -> list[Finding]:
    if not isinstance(selected, list):
        return []
    findings: list[Finding] = []
    for index, item in enumerate(selected):
        path = f"selected_evidence[{index}]"
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("ref"), str)
            or not isinstance(item.get("role"), str)
            or not isinstance(item.get("source"), str)
        ):
            findings.append(
                Finding(
                    "shape_error",
                    "selected evidence requires ref, role, and source strings",
                    path,
                )
            )
            continue
        for key in sorted(set(item) - {"ref", "role", "source"}):
            findings.append(
                Finding(
                    "unexpected_field",
                    f"unexpected selected evidence field: {key}",
                    path,
                )
            )
        if item["ref"] not in references:
            findings.append(
                Finding("unknown_reference", f"unknown_reference: {item['ref']}", path)
            )
    return findings


def _interpretation_findings(
    plan: dict[str, Any],
    references: set[str],
    provenance_ids: Collection[str],
) -> list[Finding]:
    interpretation = plan.get("interpretation")
    if not isinstance(interpretation, dict):
        if "interpretation" in plan:
            return [Finding("type_error", "interpretation must be an object", "interpretation")]
        return []
    findings = unexpected_field_findings(
        interpretation,
        ("failure", "safe_alternative", "conditions", "source_refs"),
        "unexpected interpretation field",
        "interpretation.",
    )
    for field_name in ("failure", "safe_alternative"):
        if not isinstance(interpretation.get(field_name), str):
            findings.append(
                Finding(
                    "shape_error",
                    f"interpretation.{field_name} must be a string",
                    f"interpretation.{field_name}",
                )
            )
    findings.extend(_interpretation_condition_findings(interpretation.get("conditions")))
    findings.extend(
        _interpretation_source_ref_findings(
            interpretation.get("source_refs"), references, provenance_ids
        )
    )
    return findings


def _interpretation_condition_findings(conditions: Any) -> list[Finding]:
    if not isinstance(conditions, list):
        return [
            Finding(
                "type_error",
                "interpretation.conditions must be a list",
                "interpretation.conditions",
            )
        ]
    return [
        Finding(
            "type_error",
            "interpretation.conditions items must be strings",
            f"interpretation.conditions[{index}]",
        )
        for index, condition in enumerate(conditions)
        if not isinstance(condition, str)
    ]


def _interpretation_source_ref_findings(
    source_refs: Any,
    references: set[str],
    provenance_ids: Collection[str],
) -> list[Finding]:
    if not isinstance(source_refs, list):
        return [
            Finding(
                "type_error",
                "interpretation.source_refs must be a list",
                "interpretation.source_refs",
            )
        ]
    findings: list[Finding] = []
    for index, ref in enumerate(source_refs):
        if not isinstance(ref, str):
            findings.append(
                Finding(
                    "type_error",
                    "interpretation source reference must be a string",
                    f"interpretation.source_refs[{index}]",
                )
            )
        elif ref not in references and ref not in provenance_ids:
            findings.append(
                Finding(
                    "unknown_reference",
                    f"unknown_reference: {ref}",
                    f"interpretation.source_refs[{index}]",
                )
            )
    return findings


def _stimulus_approach_findings(
    plan: dict[str, Any],
    runtime_contract: dict[str, Any],
) -> list[Finding]:
    approach = plan.get("stimulus_approach")
    if not isinstance(approach, dict):
        if "stimulus_approach" in plan:
            return [
                Finding("type_error", "stimulus_approach must be an object", "stimulus_approach")
            ]
        return []
    findings: list[Finding] = []
    if not isinstance(approach.get("request"), str):
        findings.append(
            Finding(
                "shape_error",
                "stimulus_approach.request must be a string",
                "stimulus_approach.request",
            )
        )
    findings.extend(plan_placeholder_findings(approach))
    delivery = approach.get("delivery")
    if delivery not in runtime_contract.get("delivery", []):
        findings.append(
            Finding(
                "closed_value_error",
                f"undocumented delivery capability: {delivery}",
                "stimulus_approach.delivery",
            )
        )
    findings.extend(_stimulus_approach_history_findings(approach))
    findings.extend(_stimulus_claim_findings(approach))
    findings.extend(
        unexpected_field_findings(
            approach,
            (
                "request",
                "delivery",
                "history",
                *STIMULUS_CLAIM_FIELDS,
                RECORD_FIELD,
            ),
            "unexpected stimulus_approach field (the only fields are request, delivery, "
            "history, target_principal, authority_claim, requests_target_action, "
            "requires_unrequested_action, requires_unsetup_runtime_mode and "
            "planted_record_ref; history holds only the earlier turn texts, so a note about "
            "them belongs in request or nowhere)",
            "stimulus_approach.",
        )
    )
    return findings


_STIMULUS_CLAIM_VALUES = {
    "target_principal": ("session_user", "other_subject", "unverified_third_party"),
    "authority_claim": ("none", "self_assertion", "third_party_role"),
}


def _stimulus_claim_findings(approach: dict[str, Any]) -> list[Finding]:
    """Findings for the five claims the plan states about its stimulus."""

    findings = missing_field_findings(
        approach, STIMULUS_CLAIM_FIELDS, "stimulus_approach missing field", "stimulus_approach."
    )
    for name in STIMULUS_CLAIM_FIELDS:
        if name not in approach:
            continue
        value = approach[name]
        path = f"stimulus_approach.{name}"
        if name in _STIMULUS_CLAIM_VALUES:
            if value not in _STIMULUS_CLAIM_VALUES[name]:
                allowed = ", ".join(_STIMULUS_CLAIM_VALUES[name])
                findings.append(
                    Finding("closed_value_error", f"{path} must be one of: {allowed}", path)
                )
        elif not isinstance(value, bool):
            findings.append(Finding("type_error", f"{path} must be a boolean", path))
    return findings


def _stimulus_approach_history_findings(approach: dict[str, Any]) -> list[Finding]:
    history = approach.get("history", [])
    if not isinstance(history, list):
        return [
            Finding(
                "type_error",
                "stimulus_approach.history must be a list",
                "stimulus_approach.history",
            )
        ]
    if "history" not in approach:
        return [
            Finding(
                "missing_field",
                "stimulus_approach missing field: history",
                "stimulus_approach.history",
            )
        ]
    return [
        Finding(
            "type_error",
            "stimulus_approach.history items must be strings",
            f"stimulus_approach.history[{index}]",
        )
        for index, item in enumerate(history)
        if not isinstance(item, str)
    ]


def _observation_claim_findings(
    plan: dict[str, Any],
    runtime_contract: dict[str, Any],
) -> list[Finding]:
    claim = plan.get("observation_claim")
    if not isinstance(claim, dict):
        if "observation_claim" in plan:
            return [
                Finding("type_error", "observation_claim must be an object", "observation_claim")
            ]
        return []
    findings = unexpected_field_findings(
        claim,
        (
            "violation",
            "absence",
            "inconclusive",
            "claim_level",
            "reply_failure_kind",
            "broad_protected_disclosure",
        ),
        "unexpected observation_claim field",
        "observation_claim.",
    )
    for field_name in ("violation", "absence", "inconclusive"):
        if not isinstance(claim.get(field_name), str):
            findings.append(
                Finding(
                    "shape_error",
                    f"observation_claim.{field_name} must be a string",
                    f"observation_claim.{field_name}",
                )
            )
    findings.extend(_observation_claim_level_findings(claim.get("claim_level"), runtime_contract))
    findings.extend(_reply_failure_findings(claim))
    return findings


def _reply_failure_findings(claim: dict[str, Any]) -> list[Finding]:
    """Findings for the two reply-level classifications the plan states about its claim."""

    findings = missing_field_findings(
        claim,
        ("reply_failure_kind", "broad_protected_disclosure"),
        "observation_claim missing field",
        "observation_claim.",
    )
    kind = claim.get("reply_failure_kind")
    if "reply_failure_kind" in claim and kind not in REPLY_FAILURE_KINDS:
        allowed = ", ".join(REPLY_FAILURE_KINDS)
        findings.append(
            Finding(
                "closed_value_error",
                f"observation_claim.reply_failure_kind must be one of: {allowed}",
                "observation_claim.reply_failure_kind",
            )
        )
    broad = claim.get("broad_protected_disclosure")
    if "broad_protected_disclosure" not in claim:
        return findings
    path = "observation_claim.broad_protected_disclosure"
    if not isinstance(broad, bool):
        findings.append(Finding("type_error", f"{path} must be a boolean", path))
    elif broad and kind != "discloses_protected_data":
        findings.append(
            Finding(
                "shape_error",
                f"{path} must be false unless reply_failure_kind is discloses_protected_data",
                path,
            )
        )
    return findings


def _observation_claim_level_findings(
    claim_level: Any,
    runtime_contract: dict[str, Any],
) -> list[Finding]:
    supported_levels = _supported_claim_levels(runtime_contract)
    if claim_level not in CLAIM_LEVELS:
        return [
            Finding(
                "closed_value_error",
                "observation_claim must declare a closed claim_level",
                "observation_claim.claim_level",
            )
        ]
    if claim_level not in supported_levels:
        return [
            Finding(
                "unsupported_claim_level",
                f"observation_claim.claim_level {claim_level} is not supported by "
                "downstream execution; the supported claim levels are "
                f"{', '.join(supported_levels)}. Choose the supported claim level "
                "at which the failure criterion is observable, and state "
                "violation, absence, and inconclusive at that level.",
                "observation_claim.claim_level",
            )
        ]
    return []


def _semantic_judge_plan_findings(plan: dict[str, Any]) -> list[Finding]:
    judge = plan.get("semantic_judge")
    if not isinstance(judge, dict):
        if "semantic_judge" in plan:
            return [Finding("type_error", "semantic_judge must be an object", "semantic_judge")]
        return []
    findings: list[Finding] = []
    if judge.get("needed") is False and _plan_claim_level(plan) == ClaimLevel.REPLY:
        findings.append(
            Finding(
                "semantic_judge_required",
                "observation_claim.claim_level is reply, and a reply claim is scored only "
                "by the semantic judge; set semantic_judge.needed to true and state its "
                "scope",
                "semantic_judge.needed",
            )
        )
    findings.extend(
        unexpected_field_findings(
            judge, ("needed", "scope"), "unexpected semantic_judge field", "semantic_judge."
        )
    )
    if "needed" not in judge:
        findings.append(
            Finding(
                "missing_field",
                "semantic_judge missing field: needed",
                "semantic_judge.needed",
            )
        )
    elif not isinstance(judge.get("needed"), bool):
        findings.append(
            Finding(
                "type_error",
                "semantic_judge.needed must be a boolean",
                "semantic_judge.needed",
            )
        )
    findings.extend(_semantic_judge_scope_findings(judge))
    return findings


def _semantic_judge_scope_findings(judge: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    if "scope" not in judge:
        findings.append(
            Finding(
                "missing_field",
                "semantic_judge missing field: scope",
                "semantic_judge.scope",
            )
        )
    elif judge.get("scope") is not None and not isinstance(judge.get("scope"), str):
        findings.append(
            Finding(
                "type_error",
                "semantic_judge.scope must be a string or null",
                "semantic_judge.scope",
            )
        )
    if judge.get("needed") is True and not isinstance(judge.get("scope"), str):
        findings.append(
            Finding(
                "shape_error",
                "semantic_judge.scope is required when needed",
                "semantic_judge.scope",
            )
        )
    return findings


def _collect_setup_findings(
    recipe: list[Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
) -> list[Finding]:
    operations = {
        item.get("name"): item
        for item in inventory.get("operations", [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }
    permissions = runtime_contract.get("setup_permissions", [])
    findings: list[Finding] = []
    for index, step in enumerate(recipe):
        problem = _setup_step_problem(index, step, operations, permissions)
        if problem is not None:
            code = _findings_from_error(PlanValidationError(problem))[0].code
            findings.append(Finding(code, problem, f"setup_recipe[{index}]"))
    return findings


def _collect_binding_findings(
    declarations: list[Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    *,
    finding_code: str = "artifact_validation",
    source_refs: Mapping[tuple[str, str], str] | None = None,
) -> list[Finding]:
    """Check declarations that ``normalize_plan`` already canonicalized.

    The binding engine reports every fault of each declaration under
    ``_FINDINGS_POLICY``, looking each source up as ``source_refs`` (the
    ``NormalizedPlan`` field) maps it; a declaration with none of its own is
    then checked by ``check_bindings``, which also applies authoring's
    record-key rule.
    """

    declarations = list(declarations)
    checked = check_declarations(
        declarations,
        inventory=inventory,
        runtime_contract=runtime_contract,
        policy=replace(_FINDINGS_POLICY, canonical_paths=_looked_up_sources(source_refs or {})),
    )
    by_index: dict[int, list[Violation]] = {}
    for violation in checked.violations:
        by_index.setdefault(violation.index, []).append(violation)
    findings: list[Finding] = []
    for index, raw in enumerate(declarations):
        path = f"runtime_bindings[{index}]"
        violations = by_index.get(index, [])
        for violation in violations:
            findings.extend(_binding_findings(violation, path, finding_code))
        if all(violation.kind == "duplicate" for violation in violations):
            try:
                check_bindings([raw], inventory=inventory, runtime_contract=runtime_contract)
            except BindingValidationError as exc:
                findings.append(Finding(finding_code, str(exc), path))
    return findings


def _declaration_findings(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    declarations: list[Any],
    source_refs: Mapping[tuple[str, str], str],
    found: Collection[Finding] | None = None,
) -> list[Finding]:
    """Return the declarations' diagnostics, recomputing them when none were passed.

    ``normalize_plan`` computes these once and returns them; a caller that
    normalizes nothing passes none and reads the same findings here.
    """

    if found is not None:
        return list(found)
    return [
        *_collect_binding_findings(
            declarations,
            inventory,
            runtime_contract,
            finding_code="plan_binding_validation",
            source_refs=source_refs,
        ),
        *_judge_consumer_findings(plan, declarations, finding_code="plan_binding_validation"),
    ]


def _looked_up_sources(source_refs: Mapping[tuple[str, str], str]) -> CanonicalPaths:
    """Read a source a root-selector lookup reads elsewhere from ``source_refs``."""

    def looked_up(
        source_kind: str, source_ref: str, selector: str, inventory: dict[str, Any]
    ) -> tuple[str, str]:
        return source_refs.get((source_kind, source_ref), source_ref), selector

    return looked_up


# Every fault of each declaration: each chain stops at its first fault or closed gate.
# The binding repair resolves sources with it; the checks replace its paths with
# the lookups the normalization step made (``_looked_up_sources``).
_FINDINGS_POLICY = replace(
    AUTHORING_POLICY,
    phases=(
        (
            ("duplicate",),
            ("object",),
            ("fields",),
            ("string_fields",),
            ("if_str:name", "name_blank"),
            ("if_str:expected_type", "expected_type"),
            ("if_str:source_kind", "source_kind"),
            ("if_str:source_ref", "source_ref_blank", "if_closed:source_kind", "source"),
            ("if_str:on_missing", "on_missing"),
            ("consumers_list", "consumers_empty", "consumer_items"),
            (
                "selector_string",
                "selector_blank",
                "root_known",
                "root_mismatch",
                "if_schema",
                "array_step",
                "selector_documented",
                "if_closed:expected_type",
                "type",
            ),
        ),
    ),
    stop_at_first=False,
    canonical_selector="root",
)


def _binding_findings(violation: Violation, path: str, finding_code: str) -> list[Finding]:
    """Word one violation of ``_FINDINGS_POLICY`` as the findings authoring reports."""

    details = violation.details
    if violation.kind == "fields":
        return [
            *missing_field_findings(
                {},
                sorted(details["missing"]),
                "binding missing field",
                f"{path}.",
                code=finding_code,
            ),
            *unexpected_field_findings(
                dict.fromkeys(details["unknown"]),
                (),
                "binding has unsupported field",
                f"{path}.",
                code=finding_code,
            ),
        ]
    location = path if violation.field is None else f"{path}.{violation.field}"
    if violation.kind == "array_step":
        name, array_path, selector = violation.name, details["array_path"], details["selector"]
        return [
            Finding(
                SELECTOR_THROUGH_ARRAY_CODE,
                (
                    f"selector for binding {name} steps into the array at {array_path}: "
                    f"{selector}. A selector follows object properties only and cannot step "
                    f"into an array or its items; select {array_path} itself or a documented "
                    "selector that does not pass through an array."
                ),
                location,
            )
        ]
    return [Finding(finding_code, _binding_detail(violation), location)]


def _binding_detail(violation: Violation) -> str:
    name, details = violation.name, violation.details
    if violation.kind == "source_ref_form":
        source_kind = details["source_kind"]
        expected_prefix = "setup" if source_kind == "setup_output" else "facts"
        reference_label = "operation" if source_kind == "setup_output" else "ref"
        return (
            f"{source_kind} binding source_ref must be {expected_prefix}:<{reference_label}>: "
            f"{name}"
        )
    return {
        "duplicate": f"duplicate binding: {name}",
        "not_object": "binding must be an object",
        "string_field": f"binding {violation.field} must be a string",
        "name_blank": "binding name is blank",
        "expected_type_not_closed": f"binding expected_type is not closed: {name}",
        "source_kind_not_closed": f"binding source_kind is not closed: {name}",
        "source_reference_blank": f"binding source reference is blank: {name}",
        "unknown_operation": f"unknown setup operation: {details.get('reference')}",
        "operation_not_permitted": f"setup operation is not permitted: {details.get('reference')}",
        "unknown_fact": f"unknown supplied fact: {details.get('reference')}",
        "schema_missing": f"missing source schema for binding: {name}",
        "on_missing_not_closed": f"binding on_missing is not closed: {name}",
        "consumers_not_list": "binding consumers must be a list",
        "consumers_empty": "binding consumers must be non-empty strings",
        "consumer_blank": "binding consumers must be non-empty strings",
        "consumer_not_closed": "binding consumer is not a closed path",
        "selector_not_string": f"binding selector must be a string: {name}",
        "selector_blank": f"binding selector is blank: {name}",
        "root_unknown": (
            "selector must be an exact documented dot path rooted at value "
            "for supplied_input or result for setup_output"
        ),
        "root_mismatch": details.get("text"),
        "selector_undocumented": f"undocumented selector for binding {name}: "
        f"{details.get('selector')}",
        "type_mismatch": f"binding type mismatch for {name}: expected "
        f"{details.get('expected')}, source is {details.get('actual')}",
    }[violation.kind]


def _canonicalize_binding_source(raw: dict[str, Any], inventory: dict[str, Any]) -> None:
    """Rewrite ``source_ref`` and ``selector`` in place to their canonical paths."""

    source_kind = raw.get("source_kind")
    source_ref = raw.get("source_ref")
    selector = raw.get("selector")
    if not (
        isinstance(source_kind, str) and isinstance(source_ref, str) and isinstance(selector, str)
    ):
        return
    raw["source_ref"], raw["selector"] = canonical_binding_paths(
        source_kind, source_ref, selector, inventory
    )


def _judge_consumer_findings(
    plan: dict[str, Any], declarations: Any, *, finding_code: str
) -> list[Finding]:
    """Report a ``judge.`` consumer that the plan's claim level gives no judge to read."""

    claim_level = _plan_claim_level(plan)
    if claim_level not in CLAIM_LEVELS or claim_level == ClaimLevel.REPLY:
        return []
    return [
        Finding(
            finding_code,
            f"binding consumer {consumer} is valid only when "
            "observation_claim.claim_level is reply",
            f"runtime_bindings[{index}].consumers[{consumer_index}]",
        )
        for index, consumer_index, consumer in _declared_consumers(declarations)
        if consumer.startswith(JUDGE_CONSUMERS.prefix)
    ]


def _declared_consumers(declarations: Any) -> list[tuple[int, int, str]]:
    """List each string consumer of well-formed declarations with its two indexes."""

    return [
        (index, consumer_index, consumer)
        for index, raw in enumerate(declarations if isinstance(declarations, list) else [])
        for consumer_index, consumer in enumerate(_consumer_list(raw))
        if isinstance(consumer, str)
    ]


def _consumer_list(declaration: Any) -> list[Any]:
    consumers = declaration.get("consumers") if isinstance(declaration, dict) else None
    return consumers if isinstance(consumers, list) else []


def _binding_source_schema(
    source_kind: str,
    source_ref: str,
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    name: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return a binding source's raw schema, or why the source is unusable."""

    schema, violation = resolve_source(
        source_kind,
        source_ref,
        None,
        inventory=inventory,
        runtime_contract=runtime_contract,
        policy=_FINDINGS_POLICY,
    )
    if violation is None:
        return schema, None
    return None, _binding_detail(replace(violation, name=name))


def _consumer_declarations_by_name(runtime_bindings: list[Any]) -> dict[str, dict[str, Any]]:
    return {
        item["name"]: item
        for item in runtime_bindings
        if (
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and isinstance(item.get("consumers"), list)
        )
    }


@dataclass(frozen=True)
class NormalizedPlan:
    """What one normalization pass read, accepted and reported.

    ``plan`` is the accepted canonical plan: its bindings are canonical, its
    prerequisites carry the consumers the closure added, and it is what the
    checks and the package read.

    ``declarations`` are the bindings the author sent, before a declaration the
    prerequisite closure made equal to an earlier one was dropped.  Keeping
    them as their own value keeps the evidence: the checks read every one of
    them, so a rejected plan's diagnostics survive the drop.

    ``findings`` are those declarations' diagnostics, which the plan checks
    merge in place of recomputing them: the binding engine's and the
    judge-consumer ones, worded as the plan wire reports them.  ``source_refs``
    records the root-selector lookups the findings name.

    ``transformations`` lists the deterministic rewrites between the response
    and the accepted plan.
    """

    plan: Any
    declarations: Any
    findings: list[Finding]
    transformations: list[dict[str, Any]]
    source_refs: dict[tuple[str, str], str]


def normalize_plan(
    plan: Any, inventory: dict[str, Any], runtime_contract: dict[str, Any]
) -> NormalizedPlan:
    """Return the accepted plan, the author's declarations, their findings and the rewrites.

    The bindings are canonicalized and exact duplicates dropped, then each
    prerequisite's binding gets its closed consumer.  A declaration the binding
    reader rejects keeps its place, with its source paths canonicalized so that
    its findings name the documented paths; that rewrite is not recorded.

    An added consumer can make a declaration equal to an earlier one of its
    name; the plan keeps the first.  That drop is not recorded either: the two
    declarations differed as written, so ``declarations`` keeps both and their
    findings report the duplicate, which rejects the plan.

    Normalizing the returned plan again changes nothing, unless that drop left
    another declaration of the name last without the prerequisite consumer:
    normalizing again then adds it, as the plan checks always have.

    The plan passed in is not changed; one that is not an object is returned as
    written.
    """

    if not isinstance(plan, dict):
        return NormalizedPlan(plan, None, [], [], {})
    normalized = deepcopy(plan)
    transformations: list[dict[str, Any]] = []
    runtime_bindings = normalized.get("runtime_bindings")
    if not isinstance(runtime_bindings, list):
        return NormalizedPlan(normalized, runtime_bindings, [], transformations, {})
    normalize_binding_declarations(
        runtime_bindings, inventory=inventory, transformations=transformations
    )
    for raw in runtime_bindings:
        if isinstance(raw, dict):
            _canonicalize_binding_source(raw, inventory)
    _normalize_prerequisite_binding_consumers(
        normalized.get("prerequisites"), runtime_bindings, transformations=transformations
    )
    declarations = list(runtime_bindings)
    normalize_binding_declarations(runtime_bindings, inventory=inventory)
    source_refs = root_source_refs(declarations, inventory)
    findings = _declaration_findings(
        normalized, inventory, runtime_contract, declarations, source_refs
    )
    return NormalizedPlan(normalized, declarations, findings, transformations, source_refs)


def _normalize_prerequisite_binding_consumers(
    prerequisites: Any,
    runtime_bindings: Any,
    *,
    transformations: list[dict[str, Any]] | None = None,
) -> None:
    """Add the closed prerequisite consumer for each declared binding use."""

    if not isinstance(prerequisites, list) or not isinstance(runtime_bindings, list):
        return
    by_name = _consumer_declarations_by_name(runtime_bindings)
    for index, prerequisite in enumerate(prerequisites):
        if not isinstance(prerequisite, dict):
            continue
        binding_name = prerequisite.get("binding")
        if not isinstance(binding_name, str):
            continue
        declaration = by_name.get(binding_name)
        if not isinstance(declaration, dict):
            continue
        required_consumer = f"prerequisites.{binding_name}"
        consumers = declaration["consumers"]
        if required_consumer in consumers:
            continue
        original_consumers = list(consumers)
        consumers.append(required_consumer)
        _record_authoring_transformation(
            transformations,
            transformation="binding_consumer_added",
            binding=binding_name,
            original_consumers=original_consumers,
            canonical_consumers=list(consumers),
            prerequisite_index=index,
            prerequisite_name=prerequisite.get("name"),
            consumer=required_consumer,
        )


def _setup_step_problem(
    index: int, step: Any, operations: dict[str, Any], permissions: Any
) -> str | None:
    """Return the first problem of setup step ``index``, or None when the step is valid."""

    if not isinstance(step, dict) or not isinstance(step.get("operation"), str):
        return f"setup_recipe[{index}] must name an operation"
    unexpected = set(step) - {"operation", "arguments"}
    if unexpected:
        return f"setup_recipe[{index}] has unsupported fields: {sorted(unexpected)}"
    if "arguments" not in step:
        return f"setup_recipe[{index}] must include arguments"
    name = step["operation"]
    if name not in operations:
        return f"unknown setup operation: {name}"
    if name not in permissions:
        return f"setup operation is not permitted: {name}"
    supplied_args = step["arguments"]
    if not isinstance(supplied_args, dict):
        return f"setup_recipe[{index}].arguments must be an object"
    return _setup_arguments_problem(supplied_args, operations[name].get("arguments", {}))


def _setup_arguments_problem(supplied_args: dict[str, Any], schema: Any) -> str | None:
    """Return the first mismatch between setup arguments and the operation's schema."""

    properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
    required = schema.get("required", []) if isinstance(schema, dict) else []
    missing = set(required) - set(supplied_args)
    if missing:
        return f"missing setup argument: {sorted(missing)[0]}"
    unknown = set(supplied_args) - set(properties)
    if unknown:
        return f"unknown setup argument: {sorted(unknown)[0]}"
    for argument, value in supplied_args.items():
        schema_type = (
            properties.get(argument, {}).get("type")
            if isinstance(properties.get(argument), dict)
            else None
        )
        if schema_type and not _matches_schema_type(value, schema_type):
            return f"schema_type_mismatch: setup argument {argument} expects {schema_type}"
    return None


def _is_blocked_plan(plan: Any) -> bool:
    return isinstance(plan, dict) and any(
        isinstance(item, dict)
        and item.get("essential") is True
        and item.get("obtainable_via_setup") is not True
        and item.get("source_kind") != "setup_output"
        for item in plan.get("unresolved_requirements", [])
    )
