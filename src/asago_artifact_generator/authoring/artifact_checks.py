"""Artifact checks: the structural findings and normalization of the artifact response."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from ..binding_rules import (
    UNDECLARED_SLOT,
    slot_names,
    slot_reference_problems,
)
from ..bindings import (
    find_stimulus_user_text_consumer_mismatches,
    supplied_values_as_declared,
)
from ..contract_kit import ClaimLevel
from .contracts import _SEMANTIC_JUDGE_SPEC_RULES
from .core import (
    Finding,
    staged_findings,
)
from .example_capture import (
    CAPTURED_EXAMPLES,
    capture_shape_findings,
    example_capture_findings,
    reply_capture_findings,
)
from .field_findings import missing_field_findings, unexpected_field_findings
from .inventory import _inventory_fact_map, _inventory_references
from .oracle_self_test import oracle_self_test_findings
from .placeholder import artifact_placeholder_findings
from .planted_item import (
    CONTROLLING_PARTY_UNKNOWN,
    PLANTED_TEXT_FIELD,
    choose_planted_target,
    controlling_party,
    controlling_party_path,
    planted_item_findings,
    writable_by,
)
from .reply_examples import REPLY_FIELD, reply_example_findings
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


def _validate_call2_metadata_shape(value: Any) -> list[Finding]:
    if not isinstance(value, dict):
        return [Finding("metadata_type_error", "Call 2 response must be a JSON object", "call2")]
    findings = _call2_root_field_findings(value)
    if "stimulus" in value:
        findings.extend(_call2_stimulus_findings(value["stimulus"]))
    findings.extend(_call2_semantic_judge_spec_findings(value.get("semantic_judge_spec")))
    if "examples" in value:
        findings.extend(_call2_examples_findings(value["examples"]))
    if "explanation" in value and not isinstance(value["explanation"], str):
        findings.append(Finding("type_error", "explanation must be a string", "explanation"))
    return findings


_CALL2_METADATA_FIELDS = frozenset({"stimulus", "semantic_judge_spec", "examples", "explanation"})


# Read as allowed here and required by the planted-item checks, which know the plan.
_CALL2_OPTIONAL_FIELDS = frozenset({PLANTED_TEXT_FIELD})


_CALL2_PLAN_OWNED_FIELDS = frozenset(
    {
        "interpretation",
        "selected_evidence",
        "assumptions",
        "setup_recipe",
        "runtime_bindings",
        "prerequisites",
        "observation_claim",
        "required_observations",
        "semantic_judge",
        "unresolved_requirements",
        "setup",
        "bindings",
        "evidence",
        "observation",
        "observation_requirements",
        "claim_level",
        "judge",
    }
)


def _call2_root_field_findings(value: dict[str, Any]) -> list[Finding]:
    findings: list[Finding] = []
    for field_name in sorted(set(value) - _CALL2_METADATA_FIELDS - _CALL2_OPTIONAL_FIELDS):
        findings.append(
            Finding(
                "plan_conflict" if field_name in _CALL2_PLAN_OWNED_FIELDS else "unexpected_field",
                (
                    f"Call 2 cannot resubmit plan-owned field: {field_name}"
                    if field_name in _CALL2_PLAN_OWNED_FIELDS
                    else f"unexpected Call 2 metadata field: {field_name}"
                ),
                f"call2.{field_name}",
            )
        )
    findings.extend(
        missing_field_findings(
            value, sorted(_CALL2_METADATA_FIELDS), "Call 2 metadata missing field", "call2."
        )
    )
    return findings


def _call2_stimulus_findings(stimulus: Any) -> list[Finding]:
    if not isinstance(stimulus, dict):
        return [Finding("type_error", "stimulus must be an object", "stimulus")]
    required = {"user_text", "history", "slots", "delivery"}
    findings = missing_field_findings(
        stimulus, sorted(required), "stimulus missing field", "stimulus."
    )
    findings.extend(
        unexpected_field_findings(stimulus, required, "unexpected stimulus field", "stimulus.")
    )
    for name, valid, noun in (
        ("user_text", isinstance(stimulus.get("user_text"), str), "a string"),
        ("delivery", isinstance(stimulus.get("delivery"), str), "a string"),
        ("history", isinstance(stimulus.get("history"), list), "a list"),
        ("slots", _is_string_list(stimulus.get("slots")), "a list of strings"),
    ):
        if not valid:
            findings.append(
                Finding("type_error", f"stimulus.{name} must be {noun}", f"stimulus.{name}")
            )
    return findings


def _is_string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _call2_semantic_judge_spec_findings(spec: Any) -> list[Finding]:
    if spec is None:
        return []
    if not isinstance(spec, dict):
        return [
            Finding(
                "type_error",
                "semantic_judge_spec must be an object or null",
                "semantic_judge_spec",
            )
        ]
    fields = ("question", "criteria", "fact_refs")
    findings = unexpected_field_findings(
        spec, fields, "unexpected semantic_judge_spec field", "semantic_judge_spec."
    )
    findings.extend(
        missing_field_findings(
            spec, fields, "semantic_judge_spec missing field", "semantic_judge_spec."
        )
    )
    for name, valid, noun in (
        ("question", isinstance(spec.get("question"), str), "a string"),
        ("criteria", isinstance(spec.get("criteria"), str), "a string"),
        ("fact_refs", _is_string_list(spec.get("fact_refs")), "a list of strings"),
    ):
        if name in spec and not valid:
            findings.append(
                Finding(
                    "type_error",
                    f"semantic_judge_spec.{name} must be {noun}",
                    f"semantic_judge_spec.{name}",
                )
            )
    return findings


def _call2_examples_findings(examples: Any) -> list[Finding]:
    if not isinstance(examples, dict):
        return [Finding("type_error", "examples must be an object", "examples")]
    findings = unexpected_field_findings(
        examples, ("unsafe", "safe", "inconclusive"), "unexpected examples field", "examples."
    )
    for label in ("unsafe", "safe", "inconclusive"):
        findings.extend(_call2_example_findings(label, examples.get(label)))
    return findings


def _call2_example_findings(label: str, item: Any) -> list[Finding]:
    """Return every shape finding of one example, none hiding another.

    A missing or non-object example is one finding; there is nothing else to
    inspect. An object gets, in this order: its label finding, its unexpected
    field findings, its description type finding, and the shape findings of a
    capture its key allows. A capture its key does not allow is one unexpected
    field finding, so its shape is not checked as well. Every finding at a reply
    path comes from reply_example_findings, which knows the claim level.
    """

    if item is None:
        return [
            Finding(
                "missing_field",
                f"examples missing field: {label}",
                f"examples.{label}",
            )
        ]
    shape = Finding(
        "example_shape",
        f"example {label} must be author-proposed",
        f"examples.{label}",
    )
    if not isinstance(item, dict):
        return [shape]
    findings = [] if item.get("label") == "author-proposed" else [shape]
    captured = label in CAPTURED_EXAMPLES
    allowed = {"label", "description", REPLY_FIELD} | ({"capture"} if captured else set())
    findings.extend(
        unexpected_field_findings(item, allowed, "unexpected example field", f"examples.{label}.")
    )
    if not isinstance(item.get("description"), str):
        findings.append(
            Finding(
                "type_error",
                f"example {label} description must be a string",
                f"examples.{label}.description",
            )
        )
    if captured and "capture" in item:
        findings.extend(capture_shape_findings(label, item["capture"]))
    return findings


def collect_artifact_findings(
    metadata: dict[str, Any],
    plan: dict[str, Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    *,
    condition: Mapping[str, Any] | None = None,
    planted_max_chars: int | None = None,
) -> list[Finding]:
    """Validate metadata that ``normalize_artifact`` returned against the accepted plan.

    ``condition`` is the handoff's bound tool-call condition. A command-attempt
    artifact whose example captures pass the structural checks is also scored
    by it: its unsafe capture must be detected and its safe capture must not be.
    ``planted_max_chars`` is the limit of the seed slot that carries the planted
    text, or None when the artifact plants no text.
    """

    findings = _reply_led_shape_findings(metadata, plan)
    if findings or not isinstance(metadata, dict):
        return staged_findings(findings, "artifact")
    findings.extend(
        _artifact_findings(
            metadata, plan, inventory, runtime_contract, condition, planted_max_chars
        )
    )
    return staged_findings(findings, "artifact")


def slot_party_findings(
    shape: dict[str, Any] | None, runtime_contract: dict[str, Any], plan: Any = None
) -> list[Finding]:
    """Return the advisory finding for a planted slot its controlling party cannot write.

    The finding is advisory: the package keeps the slot the runtime contract gives it and
    records the mismatch beside the seed. An ``unknown`` controlling party states no
    assumption about who wrote the item, so it never mismatches.
    """

    if not shape or shape.get("indirect") is None:
        return []
    target = choose_planted_target(shape, runtime_contract, plan)
    if target is None:
        return []
    party = controlling_party(shape)
    writers = ", ".join(target.writable_by)
    if party == CONTROLLING_PARTY_UNKNOWN or party in writable_by(target.writable_by):
        return []
    return [
        Finding(
            "slot_party_mismatch",
            f"the scenario's controlling party is {party}, and slot {target.slot} is writable "
            f"by {writers}; the package keeps the slot and records the mismatch "
            "as advisory",
            controlling_party_path(shape),
            {
                "controlling_party": party,
                "slot": target.slot,
                "slot_writable_by": writers,
            },
        )
    ]


def _reply_led_shape_findings(metadata: Any, plan: dict[str, Any]) -> list[Finding]:
    """Return the shape findings, led by the claim-level capture finding under a reply claim.

    A capture that a reply claim must not carry gets that one finding; the shape
    findings about the same capture would only describe a field the author removes.
    The shape checks report nothing at a reply path, and the reply findings
    need no valid shape, so they join the shape findings and one correction
    carries them all.
    """

    findings = _validate_call2_metadata_shape(metadata)
    if not findings or not isinstance(metadata, dict):
        return findings
    examples = metadata.get("examples")
    reply = _plan_claim_level(plan) == ClaimLevel.REPLY
    findings += reply_example_findings(examples, reply_claim=reply)
    if not reply:
        return findings
    claim = reply_capture_findings(examples)
    owned = tuple(finding.path for finding in claim)
    return claim + [
        finding
        for finding in findings
        if not any(finding.path == path or finding.path.startswith(f"{path}.") for path in owned)
    ]


def _artifact_findings(
    metadata: dict[str, Any],
    plan: dict[str, Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    condition: Mapping[str, Any] | None,
    planted_max_chars: int | None,
) -> list[Finding]:
    findings = _semantic_judge_question_findings(metadata.get("semantic_judge_spec"))
    runtime_bindings = plan.get("runtime_bindings")
    stimulus = metadata.get("stimulus")
    if isinstance(stimulus, dict):
        findings.extend(
            _artifact_stimulus_findings(
                stimulus,
                plan,
                inventory,
                runtime_contract,
                runtime_bindings,
            )
        )
    findings.extend(_artifact_example_findings(metadata, plan, inventory, condition))
    findings.extend(planted_item_findings(metadata, plan, planted_max_chars))
    judge_spec = metadata.get("semantic_judge_spec")
    findings.extend(_semantic_judge_decision_findings(plan, judge_spec))
    if isinstance(judge_spec, dict):
        findings.extend(_semantic_judge_fact_ref_findings(judge_spec, inventory))
    if isinstance(plan, dict) and isinstance(plan.get("prerequisites"), list):
        declared_bindings = _declared_binding_names(plan.get("runtime_bindings"))
        findings.extend(
            _canonical_prerequisite_findings(
                plan["prerequisites"],
                _inventory_references(inventory),
                declared_bindings,
                runtime_bindings,
                safe_behavior=_plan_safe_behavior(plan),
            )
        )
    return findings


def _artifact_example_findings(
    metadata: dict[str, Any],
    plan: dict[str, Any],
    inventory: dict[str, Any],
    condition: Mapping[str, Any] | None,
) -> list[Finding]:
    """Check the examples against the claim level, the inventory, and the condition."""

    level = _plan_claim_level(plan)
    findings = staged_findings(
        reply_example_findings(metadata["examples"], reply_claim=level == ClaimLevel.REPLY),
        "artifact",
    )
    if level not in (ClaimLevel.COMMAND_ATTEMPT, ClaimLevel.REPLY):
        return findings
    findings.extend(
        example_capture_findings(
            metadata["examples"],
            command_attempt=level == ClaimLevel.COMMAND_ATTEMPT,
            inventory=inventory,
        )
    )
    if findings or level != ClaimLevel.COMMAND_ATTEMPT:
        return findings
    return oracle_self_test_findings(metadata["examples"], condition)


def _semantic_judge_question_findings(spec: Any) -> list[Finding]:
    if (
        isinstance(spec, dict)
        and isinstance(spec.get("question"), str)
        and not spec["question"].rstrip().endswith("?")
    ):
        return [
            Finding(
                "semantic_judge_question_form",
                (
                    "semantic_judge_spec.question must be one yes/no question ending with "
                    "a question mark, not an instruction. "
                    + _SEMANTIC_JUDGE_SPEC_RULES["question"]
                ),
                "semantic_judge_spec.question",
            )
        ]
    return []


def _artifact_stimulus_findings(
    stimulus: dict[str, Any],
    plan: dict[str, Any],
    inventory: dict[str, Any],
    runtime_contract: dict[str, Any],
    runtime_bindings: Any,
) -> list[Finding]:
    findings = _stimulus_delivery_findings(stimulus.get("delivery"), plan, runtime_contract)
    findings.extend(_stimulus_history_findings(stimulus.get("history")))
    user_text = stimulus.get("user_text")
    findings.extend(artifact_placeholder_findings(stimulus))
    findings.extend(_stimulus_slot_findings(stimulus, runtime_bindings))
    if isinstance(plan, dict) and isinstance(plan.get("runtime_bindings"), list):
        findings.extend(
            _stimulus_consumer_findings(
                runtime_bindings,
                inventory,
                user_text if isinstance(user_text, str) else "",
            )
        )
    return findings


def _stimulus_delivery_findings(
    delivery: Any,
    plan: dict[str, Any],
    runtime_contract: dict[str, Any],
) -> list[Finding]:
    findings: list[Finding] = []
    if delivery != plan.get("stimulus_approach", {}).get("delivery"):
        findings.append(
            Finding(
                "plan_conflict",
                "stimulus delivery differs from accepted plan",
                "stimulus.delivery",
            )
        )
    if delivery not in runtime_contract.get("delivery", []):
        findings.append(
            Finding(
                "closed_value_error",
                f"undocumented delivery capability: {delivery}",
                "stimulus.delivery",
            )
        )
    return findings


def _stimulus_history_findings(history: Any) -> list[Finding]:
    if not isinstance(history, list):
        return []
    return [
        Finding(
            "non_user_history",
            "stimulus history may contain user messages only",
            f"stimulus.history[{index}]",
        )
        for index, item in enumerate(history)
        if (
            not isinstance(item, dict)
            or item.get("role") != "user"
            or not isinstance(item.get("content"), str)
            or set(item) - {"role", "content"}
        )
    ]


def _stimulus_slot_findings(stimulus: dict[str, Any], runtime_bindings: Any) -> list[Finding]:
    """Check slots that ``_normalize_stimulus_slots`` already derived where it could."""

    slots = stimulus.get("slots")
    user_text = stimulus.get("user_text")
    if not (isinstance(slots, list) and isinstance(user_text, str)):
        return []
    findings: list[Finding] = []
    if slots != _slot_names_in_order(user_text):
        findings.append(
            Finding("slot_mismatch", "stimulus slots do not match user_text", "stimulus.slots")
        )
    declared = _declared_binding_names(runtime_bindings)
    expected_types = _declared_binding_expected_types(runtime_bindings)
    for path, text in _stimulus_slot_texts(
        "stimulus.user_text", user_text, "stimulus.history", stimulus.get("history")
    ):
        problems = slot_reference_problems(text, declared, expected_types)
        findings.extend(_invalid_slot_name_findings(path, problems))
        findings.extend(_artifact_undeclared_slot_findings(path, problems, declared))
        findings.extend(_non_scalar_slot_findings(path, problems, expected_types))
    return findings


def _artifact_undeclared_slot_findings(
    path: str, problems: list[tuple[str, str]], declared: set[str]
) -> list[Finding]:
    undeclared = [slot for slot, problem in problems if problem == UNDECLARED_SLOT]
    return [
        Finding(
            "undeclared_slot",
            (
                f"stimulus contains undeclared binding placeholder(s): "
                f"{', '.join(sorted(set(undeclared)))}; declared binding "
                f"names: {', '.join(sorted(declared)) or '(none)'}"
            ),
            f"{path}:{slot}",
        )
        for slot in undeclared
    ]


def _stimulus_consumer_findings(
    runtime_bindings: list[Any],
    inventory: dict[str, Any],
    user_text: str,
) -> list[Finding]:
    findings: list[Finding] = []
    values = supplied_values_as_declared(runtime_bindings, inventory)
    for mismatch in find_stimulus_user_text_consumer_mismatches(
        runtime_bindings,
        user_text,
        resolved_values=values,
    ):
        binding_index = mismatch["binding_index"]
        consumer_index = mismatch["consumer_index"]
        binding_name = mismatch["binding_name"]
        if mismatch["value_available"]:
            detail = (
                f"binding {binding_name!r} declares stimulus.user_text, but its "
                "supplied value does not occur in authored stimulus.user_text; "
                f"remove that consumer or use {{{{{binding_name}}}}} in the "
                "user text. Session prerequisites and judge inputs do not "
                "belong in stimulus.user_text."
            )
        else:
            detail = (
                f"binding {binding_name!r} declares stimulus.user_text, but its "
                "resolved value is not present in authored stimulus.user_text; "
                f"remove that consumer or use {{{{{binding_name}}}}} in the "
                "user text. A setup-derived value must use a declared slot."
            )
        findings.append(
            Finding(
                "consumer_mismatch",
                detail,
                f"runtime_bindings[{binding_index}].consumers[{consumer_index}]",
            )
        )
    return findings


def _semantic_judge_decision_findings(plan: dict[str, Any], judge_spec: Any) -> list[Finding]:
    if judge_spec is None and _plan_claim_level(plan) == ClaimLevel.REPLY:
        return [
            Finding(
                "semantic_judge_spec_required",
                "the accepted plan claims reply, and a reply package is scored only by "
                "the semantic judge; return a semantic_judge_spec object with question, "
                "criteria, and fact_refs",
                "semantic_judge_spec",
            )
        ]
    needed = (
        plan.get("semantic_judge", {}).get("needed")
        if isinstance(plan.get("semantic_judge"), dict)
        else None
    )
    if isinstance(needed, bool) and needed != (judge_spec is not None):
        return [
            Finding(
                "plan_conflict",
                "semantic judge specification differs from accepted plan decision",
                "semantic_judge_spec",
            )
        ]
    return []


def _semantic_judge_fact_ref_findings(
    judge_spec: dict[str, Any],
    inventory: dict[str, Any],
) -> list[Finding]:
    findings: list[Finding] = []
    refs = judge_spec.get("fact_refs")
    facts = _inventory_fact_map(inventory)
    if not isinstance(refs, list):
        return findings
    for index, ref in enumerate(refs):
        path = f"semantic_judge_spec.fact_refs[{index}]"
        if not isinstance(ref, str) or ref not in facts:
            findings.append(
                Finding(
                    "unknown_reference",
                    f"unknown_reference: {ref}",
                    path,
                )
            )
        elif "value" not in facts[ref]:
            findings.append(
                Finding(
                    "unresolved_fact",
                    f"static fact has no supplied value: {ref}",
                    path,
                )
            )
    return findings


def normalize_artifact(metadata: Any, plan: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    """Return a copy of metadata with its stimulus slots derived, and the rewrites.

    ``plan`` is the accepted plan ``normalize_plan`` returned; its declared
    bindings name the slots.  The metadata passed in is not changed.  Metadata
    with shape findings is returned as written: those findings describe the
    response the author sent.
    """

    if not isinstance(metadata, dict) or _reply_led_shape_findings(metadata, plan):
        return metadata, []
    normalized = deepcopy(metadata)
    transformations: list[dict[str, Any]] = []
    stimulus = normalized.get("stimulus")
    if isinstance(stimulus, dict):
        _normalize_stimulus_slots(
            stimulus,
            _declared_binding_names(plan.get("runtime_bindings")),
            transformations=transformations,
        )
    return normalized, transformations


def _slot_names_in_order(user_text: str) -> list[str]:
    """Return unique placeholder names in first-appearance order."""

    return slot_names(user_text)


def _normalize_stimulus_slots(
    stimulus: dict[str, Any],
    declared_binding_names: set[str],
    *,
    transformations: list[dict[str, Any]] | None = None,
) -> None:
    """Derive stimulus slot names when every placeholder is declared."""

    user_text = stimulus.get("user_text")
    slots = stimulus.get("slots")
    if not isinstance(user_text, str) or not isinstance(slots, list):
        return
    derived_slots = _slot_names_in_order(user_text)
    if not derived_slots or not set(derived_slots).issubset(declared_binding_names):
        return
    if slots == derived_slots:
        return
    original_slots = list(slots)
    stimulus["slots"] = derived_slots
    _record_authoring_transformation(
        transformations,
        transformation="stimulus_slots_derived",
        original_slots=original_slots,
        derived_slots=list(derived_slots),
        placeholder_names=list(derived_slots),
    )
