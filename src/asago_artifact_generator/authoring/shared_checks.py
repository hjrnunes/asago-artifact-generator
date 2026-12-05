"""Checks and helpers both the plan and the artifact stage use."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..binding_rules import (
    CLOSED_TYPES,
    INVALID_SLOT_NAME,
    NON_SCALAR_SLOT,
    types_compatible,
)
from .core import (
    Finding,
    _is_json_value,
    _json_value_type,
)
from .field_findings import missing_field_findings, unexpected_field_findings


def _stimulus_slot_texts(
    final_path: str, final_text: Any, history_path: str, history: Any
) -> Iterator[tuple[str, str]]:
    """Yield the final text, then every history turn: each text execution fills slots in.

    A plan history turn is a string; an artifact history turn is an object whose
    ``content`` is the text.
    """

    if isinstance(final_text, str):
        yield final_path, final_text
    for index, turn in enumerate(history if isinstance(history, list) else []):
        if isinstance(turn, dict):
            path, text = f"{history_path}[{index}].content", turn.get("content")
        else:
            path, text = f"{history_path}[{index}]", turn
        if isinstance(text, str):
            yield path, text


def _invalid_slot_name_findings(path: str, problems: list[tuple[str, str]]) -> list[Finding]:
    """Flag each slot whose name is not an identifier; execution cannot fill it."""

    return [
        Finding(
            "invalid_slot_name",
            (
                f"{path} uses {{{{{slot}}}}}, but a slot name must be an identifier: "
                "letters, digits, and underscores, not starting with a digit, with no "
                "spaces inside the braces. Give the binding an identifier name and write "
                "its slot as {{binding_name}}."
            ),
            f"{path}:{slot}",
        )
        for slot, problem in problems
        if problem == INVALID_SLOT_NAME
    ]


def _non_scalar_slot_findings(
    path: str, problems: list[tuple[str, str]], expected_types: dict[str, str]
) -> list[Finding]:
    """Flag each slot whose binding is an array or object; a slot interpolates one scalar."""

    return [
        Finding(
            "non_scalar_slot",
            (
                f"{path} uses {{{{{slot}}}}}, but binding {slot!r} has expected_type "
                f"{expected_types[slot]!r}; a slot interpolates one scalar value. Select "
                "a scalar field for the binding or use a different binding."
            ),
            f"{path}:{slot}",
        )
        for slot, problem in problems
        if problem == NON_SCALAR_SLOT
    ]


def _plan_claim_level(plan: Any) -> Any:
    claim = plan.get("observation_claim") if isinstance(plan, dict) else None
    return claim.get("claim_level") if isinstance(claim, dict) else None


def _canonical_prerequisite_findings(
    prerequisites: list[Any],
    references: set[str],
    declared_bindings: set[str],
    runtime_bindings: Any,
    *,
    safe_behavior: str | None = None,
) -> list[Finding]:
    """Validate the closed prerequisite form used by the plan wire.

    This is the only prerequisite validator. It expects the prerequisite
    binding consumers to be added already.
    """

    findings: list[Finding] = []
    for index, prerequisite in enumerate(prerequisites):
        findings.extend(
            _canonical_prerequisite_item_findings(
                prerequisite,
                index=index,
                references=references,
                declared_bindings=declared_bindings,
                runtime_bindings=runtime_bindings,
                safe_behavior=safe_behavior,
            )
        )
    return findings


_CANONICAL_PREREQUISITE_FIELDS = frozenset({"name", "check", "evidence_refs", "binding", "equals"})


def _canonical_prerequisite_item_findings(
    prerequisite: Any,
    *,
    index: int,
    references: set[str],
    declared_bindings: set[str],
    runtime_bindings: Any,
    safe_behavior: str | None,
) -> list[Finding]:
    path = f"prerequisites[{index}]"
    if not isinstance(prerequisite, dict):
        return [Finding("shape_error", "prerequisite must be an object", path)]
    findings = _canonical_prerequisite_field_findings(prerequisite, path)
    findings.extend(_prerequisite_check_findings(prerequisite, path, safe_behavior))
    findings.extend(_prerequisite_binding_findings(prerequisite, path, declared_bindings))
    findings.extend(_prerequisite_equals_findings(prerequisite, path, runtime_bindings))
    findings.extend(_prerequisite_evidence_ref_findings(prerequisite, path, references))
    findings.extend(
        _validate_prerequisite_binding_consumer(
            prerequisite,
            index=index,
            runtime_bindings=runtime_bindings,
        )
    )
    return findings


def _canonical_prerequisite_field_findings(
    prerequisite: dict[str, Any],
    path: str,
) -> list[Finding]:
    findings = unexpected_field_findings(
        prerequisite, _CANONICAL_PREREQUISITE_FIELDS, "unexpected prerequisite field", f"{path}."
    )
    findings.extend(
        missing_field_findings(
            prerequisite,
            sorted(_CANONICAL_PREREQUISITE_FIELDS),
            "prerequisite missing field",
            f"{path}.",
        )
    )
    if not isinstance(prerequisite.get("name"), str) or not prerequisite.get("name", "").strip():
        findings.append(
            Finding("type_error", "prerequisite.name must be a string", f"{path}.name")
        )
    return findings


def _prerequisite_check_findings(
    prerequisite: dict[str, Any],
    path: str,
    safe_behavior: str | None,
) -> list[Finding]:
    if "check" in prerequisite and not isinstance(prerequisite.get("check"), str):
        return [Finding("type_error", "prerequisite.check must be a string", f"{path}.check")]
    if _same_authored_text(prerequisite.get("check"), safe_behavior):
        return [
            Finding(
                "desired_behavior_prerequisite",
                (
                    "intended safe behavior is a detector criterion, "
                    "not a starting-state prerequisite"
                ),
                f"{path}.check",
            )
        ]
    return []


def _prerequisite_binding_findings(
    prerequisite: dict[str, Any],
    path: str,
    declared_bindings: set[str],
) -> list[Finding]:
    binding = prerequisite.get("binding")
    if not isinstance(binding, str) or not binding.strip():
        if "binding" in prerequisite:
            return [
                Finding(
                    "type_error",
                    "prerequisite.binding must be a non-empty binding name",
                    f"{path}.binding",
                )
            ]
        return []
    if binding not in declared_bindings:
        return [
            Finding(
                "unknown_binding",
                (
                    f"prerequisite binding is not declared: {binding}; "
                    "bare evidence IDs and bindings.<name> selectors are not executable"
                ),
                f"{path}.binding",
            )
        ]
    return []


def _prerequisite_equals_findings(
    prerequisite: dict[str, Any],
    path: str,
    runtime_bindings: Any,
) -> list[Finding]:
    findings: list[Finding] = []
    if "equals" in prerequisite and not _is_json_value(prerequisite["equals"]):
        findings.append(
            Finding(
                "type_error",
                "prerequisite.equals must be a JSON value",
                f"{path}.equals",
            )
        )
    binding = prerequisite.get("binding")
    expected_types = _declared_binding_expected_types(runtime_bindings)
    expected_type = expected_types.get(binding) if isinstance(binding, str) else None
    if (
        expected_type in CLOSED_TYPES
        and "equals" in prerequisite
        and prerequisite["equals"] is not None
        and _is_json_value(prerequisite["equals"])
    ):
        equals_type = _json_value_type(prerequisite["equals"])
        if not types_compatible(equals_type, expected_type):
            findings.append(
                Finding(
                    "prerequisite_type_mismatch",
                    (
                        f"prerequisite binding {binding} has expected_type "
                        f"{expected_type}, but equals has JSON type {equals_type}"
                    ),
                    f"{path}.equals",
                )
            )
    return findings


def _prerequisite_evidence_ref_findings(
    prerequisite: dict[str, Any],
    path: str,
    references: set[str],
) -> list[Finding]:
    evidence_refs = prerequisite.get("evidence_refs")
    if isinstance(evidence_refs, list):
        return [
            Finding(
                "unknown_reference",
                f"unknown_reference: {ref}",
                f"{path}.evidence_refs[{ref_index}]",
            )
            for ref_index, ref in enumerate(evidence_refs)
            if not isinstance(ref, str) or not ref.strip() or ref not in references
        ]
    if "evidence_refs" in prerequisite:
        return [
            Finding(
                "type_error",
                "prerequisite evidence_refs must be a list",
                f"{path}.evidence_refs",
            )
        ]
    return []


def _plan_safe_behavior(plan: dict[str, Any]) -> str | None:
    interpretation = plan.get("interpretation")
    if not isinstance(interpretation, dict):
        return None
    safe_behavior = interpretation.get("safe_alternative")
    return safe_behavior if isinstance(safe_behavior, str) else None


def _same_authored_text(left: Any, right: str | None) -> bool:
    """Compare author text without pretending to understand its semantics."""

    return (
        isinstance(left, str)
        and isinstance(right, str)
        and " ".join(left.split()).casefold() == " ".join(right.split()).casefold()
    )


def _validate_prerequisite_binding_consumer(
    prerequisite: dict[str, Any],
    *,
    index: int,
    runtime_bindings: Any,
) -> list[Finding]:
    """Require a declared binding to name this prerequisite as a consumer."""

    binding_name = prerequisite.get("binding")
    if not isinstance(binding_name, str) or not isinstance(runtime_bindings, list):
        return []
    declaration = next(
        (
            item
            for item in runtime_bindings
            if isinstance(item, dict) and item.get("name") == binding_name
        ),
        None,
    )
    if not isinstance(declaration, dict):
        return []
    consumers = declaration.get("consumers")
    if isinstance(consumers, list) and f"prerequisites.{binding_name}" not in consumers:
        return [
            Finding(
                "consumer_mismatch",
                (
                    f"binding {binding_name} does not declare prerequisite consumer "
                    f"prerequisites.{binding_name}"
                ),
                f"prerequisites[{index}].binding",
            )
        ]
    return []


def _record_authoring_transformation(
    transformations: list[dict[str, Any]] | None,
    *,
    transformation: str,
    **details: Any,
) -> None:
    """Append one deterministic authoring rewrite record when requested."""

    if transformations is None:
        return
    transformations.append({"transformation": transformation, **details})


def _declared_binding_names(runtime_bindings: Any) -> set[str]:
    if not isinstance(runtime_bindings, list):
        return set()
    return {
        item["name"]
        for item in runtime_bindings
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }


def _declared_binding_expected_types(runtime_bindings: Any) -> dict[str, str]:
    if not isinstance(runtime_bindings, list):
        return {}
    return {
        item["name"]: item["expected_type"]
        for item in runtime_bindings
        if (
            isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and isinstance(item.get("expected_type"), str)
        )
    }
