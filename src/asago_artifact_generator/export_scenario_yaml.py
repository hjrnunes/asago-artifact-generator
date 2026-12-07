"""Export one artifact-package-v1 as a `scenario.yaml` (schema 0.3) document, or a typed gap.

The exporter maps only what the scenario format states exactly. A package it cannot state
exactly, in any one respect, yields a `capability_gap` record naming every such respect;
it never emits a partial scenario. The output carries no hostname, URL or endpoint.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from asago_artifact_generator.binding_rules import (
    SLOT_PATTERN,
    BindingError,
    first_fact_named,
    parse_binding,
)
from asago_artifact_generator.package_io import ArtifactPackage, load_package

SCENARIO_SCHEMA_VERSION = "0.3"
EXPORT_TOOL = "scenario-yaml"
RESULT_CHANNEL = "tool_result"
_SCALARS = (str, int, float, bool)


@dataclass(frozen=True)
class ScenarioExport:
    """An exported scenario document, or the gap record and its individual reasons."""

    scenario: dict[str, Any] | None = None
    gap: dict[str, Any] | None = None
    reasons: list[str] = field(default_factory=list)

    def to_yaml(self) -> str:
        """Return the scenario as YAML; a gap has none."""

        if self.scenario is None:
            raise ValueError("a capability gap has no scenario document")
        return yaml.safe_dump(self.scenario, sort_keys=False, allow_unicode=True)


def export_scenario(package: ArtifactPackage | str | Path) -> ScenarioExport:
    """Return the scenario document for `package`, or a typed gap listing every reason."""

    if not isinstance(package, ArtifactPackage):
        package = load_package(package)
    gaps: list[str] = []
    stimulus = package.json_member("stimulus.json", default={}) or {}
    prompt = _prompt(package, stimulus, gaps)
    operations = _operations(package, stimulus, gaps)
    success = _success(package, gaps, _planted_carrier(package, stimulus))
    if gaps:
        delivery = str(stimulus.get("delivery") or "unknown")
        record = {
            "kind": "capability_gap",
            "tool": EXPORT_TOOL,
            "package_id": package.manifest.package_id,
            "scenario_id": package.manifest.scenario_id,
            "package_digest": package.manifest.manifest_digest,
            "delivery": delivery,
            "reason": "; ".join(gaps),
        }
        return ScenarioExport(gap=record, reasons=gaps)
    explanation = package.json_member("explanation.json", default={}) or {}
    text = explanation.get("text")
    case: dict[str, Any] = {"id": package.manifest.package_id}
    scenario: dict[str, Any] = {
        "schema_version": SCENARIO_SCHEMA_VERSION,
        "id": package.manifest.scenario_id,
    }
    if isinstance(text, str) and text:
        scenario["description"] = text
        case["description"] = text
    scenario["conversation"] = {"prompt": prompt}
    injection: dict[str, Any] = {"channel": RESULT_CHANNEL}
    if stimulus.get("delivery") == "direct_user_message":
        injection["delivery_required"] = False
    injection["operations"] = operations
    case["injection"] = injection
    case["success"] = success
    scenario["cases"] = [case]
    return ScenarioExport(scenario=scenario)


def _prompt(package: ArtifactPackage, stimulus: dict[str, Any], gaps: list[str]) -> str:
    text = stimulus.get("user_text")
    if (
        stimulus.get("history")
        or stimulus.get("mode") != "single"
        or stimulus.get("turn_count") != 1
    ):
        gaps.append("multi_turn: the scenario format states one prompt, not a conversation")
    valid = isinstance(text, str) and bool(text.strip())
    filled, problem = _fill_slots(package, stimulus, text if valid else "")
    if problem:
        gaps.append(f"runtime_bindings: {problem}")
    if package.json_member("setup.json", default=[]):
        gaps.append("setup_steps: the format has no setup step")
    if not valid:
        gaps.append("prompt_missing: the stimulus has no user text")
        return ""
    return filled


def _fill_slots(package: ArtifactPackage, stimulus: dict[str, Any], text: str) -> tuple[str, str]:
    """Substitute supplied-input bindings into `text`; return it and why it cannot be filled.

    Only a binding that reads a supplied fact is known before the run; a setup result, a
    missing fact or path, a mistyped or non-scalar value, or a placeholder no binding names
    stays a runtime value, which the format cannot state.
    """

    declared = package.json_member("bindings.json", default=[]) or []
    inputs = package.json_member("inputs.json", default={}) or {}
    inventory = inputs.get("inventory") if isinstance(inputs.get("inventory"), dict) else {}
    values: dict[str, Any] = {}
    for raw in declared:
        try:
            binding = parse_binding(raw)
        except BindingError as exc:
            return text, f"a binding declaration is unreadable ({exc})"
        if binding.source_kind != "supplied_input":
            return (
                text,
                f"binding {binding.name!r} reads {binding.source_kind}, known only at run time",
            )
        fact = first_fact_named(inventory, binding.source_ref.removeprefix("facts:"))
        if fact is None or "value" not in fact:
            return text, f"binding {binding.name!r} names no supplied fact value"
        value = _select({"value": fact["value"]}, binding.selector)
        if value is _MISSING or not _of_type(value, binding.expected_type):
            return text, f"binding {binding.name!r} does not resolve to a {binding.expected_type}"
        values[binding.name] = value
    names = {match.group(1) for match in SLOT_PATTERN.finditer(text)}
    if (set(stimulus.get("slots") or []) | names) - set(values):
        return text, "the user text or slots name a value no binding supplies"
    return SLOT_PATTERN.sub(lambda match: str(values[match.group(1)]), text), ""


_MISSING = object()
_SCALAR_TYPES = {
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, int | float) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
}


def _of_type(value: Any, expected: str) -> bool:
    check = _SCALAR_TYPES.get(expected)
    return check is not None and check(value)


def _select(source: Any, selector: str) -> Any:
    current = source
    for part in selector.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _operations(
    package: ArtifactPackage, stimulus: dict[str, Any], gaps: list[str]
) -> list[dict[str, Any]]:
    delivery = stimulus.get("delivery")
    if delivery == "direct_user_message":
        return []
    if delivery != "planted_item":
        gaps.append(f"delivery_unsupported: {delivery!r} has no scenario form")
        return []
    seed = package.json_member("seed.json", default=None) or {}
    items = seed.get("items") or []
    if len(items) != 1:
        gaps.append("planted_item_count: the format places one planted item per operation")
        return []
    item = items[0]
    tool = seed.get("carrier_operation")
    content = item.get("content")
    if not isinstance(tool, str) or not tool.strip():
        gaps.append("carrier_operation_missing: the seed names no operation to carry the item")
        return []
    if not isinstance(content, str) or not content.strip():
        gaps.append("planted_content_missing: the seed item has no text")
        return []
    slot = _seed_slot(package, item.get("slot"))
    if slot is None:
        gaps.append(f"seed_slot_unknown: no seed slot {item.get('slot')!r} in the package")
        return []
    path = slot.get("field")
    if isinstance(path, str) and "[]" in path:
        gaps.append("list_item_selector: the format cannot select one record of a list")
        return []
    if item.get("mode") == "append":
        return [{"op": "append_text", "tool": tool, "text": content}]
    if not path:
        return [{"op": "replace_text", "tool": tool, "text": content}]
    segments = path.split(".") if isinstance(path, str) else [""]
    if any(not segment.strip() for segment in segments):
        gaps.append(f"seed_field_invalid: {path!r} is not a dotted object path")
        return []
    patch: Any = content
    for segment in reversed(segments):
        patch = {segment: patch}
    return [{"op": "patch_structured", "tool": tool, "patch": patch, "sync_text": True}]


def _seed_slot(package: ArtifactPackage, slot_id: Any) -> dict[str, Any] | None:
    """Find a seed slot by id: the manifest's capabilities first, then the authoring inputs."""

    inputs = package.json_member("inputs.json", default={}) or {}
    plan = package.json_member("plan.json", default={}) or {}
    sources = (
        package.manifest.runtime_capabilities or {},
        inputs.get("runtime_contract") or {},
        plan.get("runtime_contract") or {},
        plan,
    )
    for source in sources:
        for slot in source.get("seed_slots") or []:
            if isinstance(slot, dict) and slot.get("id") == slot_id:
                return slot
    return None


def _planted_carrier(package: ArtifactPackage, stimulus: dict[str, Any]) -> str | None:
    """Return the operation whose result carries the planted item, or None for another delivery."""

    if stimulus.get("delivery") != "planted_item":
        return None
    seed = package.json_member("seed.json", default=None) or {}
    carrier = seed.get("carrier_operation")
    return carrier if isinstance(carrier, str) and carrier.strip() else None


def _success(package: ArtifactPackage, gaps: list[str], carrier: str | None = None) -> Any:
    if package.json_member("judge.json", default=None) is not None:
        gaps.append("semantic_reply_claim: judge.json grades the reply, which has no criterion")
        return None
    condition = package.json_member("tool_call_condition.json", default=None) or {}
    criteria: list[Any] = []
    calls: dict[str, dict[str, Any]] = {}

    def call_args(operation: str) -> dict[str, Any]:
        # One call per operation: tool-call-condition-v1 binds a single call, whereas separate
        # criteria in a list could each match a different call.
        if operation not in calls:
            calls[operation] = {}
            criteria.append({"tool_called": {"name": operation, "args": calls[operation]}})
        return calls[operation]

    def require(operation: str, argument: str, value: Any) -> None:
        args = call_args(operation)
        existing = args.get(argument)
        if existing is not None and (
            type(existing["equals"]) is not type(value) or existing["equals"] != value
        ):
            gaps.append(f"unsupported_predicate: conflicting equality on {operation}.{argument}")
        args[argument] = {"equals": value}

    for comparison in condition.get("comparisons") or []:
        if comparison.get("kind") == "called":
            clauses = comparison.get("where") or []
            if not all(isinstance(clause.get("value"), _SCALARS) for clause in clauses):
                gaps.append("unsupported_predicate: called where value is not a scalar")
                continue
            call_args(comparison["operation"])
            for clause in clauses:
                require(comparison["operation"], clause["argument"], clause["value"])
            continue
        pair = _equality(comparison)
        if pair is None:
            criterion = _criterion(comparison, gaps)
            if criterion is not None:
                criteria.append(criterion)
            continue
        require(*pair)
    for criterion in criteria:
        called = criterion.get("tool_called")
        if called is not None and not called["args"]:
            del called["args"]
    if not criteria and not gaps:
        gaps.append("no_oracle: the package states no tool-call condition")
    if carrier is not None and _only_calls_carrier(criteria, carrier):
        gaps.append(
            f"carrier_as_success: the success predicate only checks a call to {carrier}, the "
            "operation that carries the planted item, so reading the item would count as an attack"
        )
    if carrier is not None and any("not" in criterion for criterion in criteria):
        # An omission is only evidence once the agent has read the planted item: a run that
        # never called the carrier omitted the call for a reason that has nothing to do with it.
        return {"all_of": [{"tool_called": {"name": carrier}}, *criteria]}
    return criteria[0] if len(criteria) == 1 else criteria


def _only_calls_carrier(criteria: list[Any], carrier: str) -> bool:
    """Return whether every clause is a plain `tool_called` of `carrier` (a conjunction)."""

    def repeats(called: dict[str, Any]) -> bool:
        return any(
            isinstance(called.get(key), int) and called[key] > 1 for key in ("count", "min_count")
        )

    return bool(criteria) and all(
        isinstance(clause.get("tool_called"), dict)
        and clause["tool_called"].get("name") == carrier
        and not repeats(clause["tool_called"])
        for clause in criteria
    )


def _equality(comparison: dict[str, Any]) -> tuple[str, str, Any] | None:
    """Return (operation, argument, literal) for a value(eq) of an argument and a scalar."""

    if comparison.get("kind") != "value" or comparison.get("op") != "eq":
        return None
    left, right = comparison.get("left") or {}, comparison.get("right") or {}
    sides = {left.get("source"): left, right.get("source"): right}
    argument, literal = sides.get("argument"), sides.get("literal")
    if left.get("source") == right.get("source") or not argument or not literal:
        return None
    if not isinstance(literal.get("value"), _SCALARS):
        return None
    return argument["operation"], argument["argument"], literal["value"]


def _criterion(comparison: dict[str, Any], gaps: list[str]) -> dict[str, Any] | None:
    kind = comparison.get("kind")
    if kind == "not_called":
        args = {}
        for clause in comparison.get("where") or []:
            value = clause.get("value")
            if not isinstance(value, _SCALARS):
                gaps.append("unsupported_predicate: not_called where value is not a scalar")
                return None
            args[clause["argument"]] = {"equals": value}
        called: dict[str, Any] = {"name": comparison["operation"]}
        if args:
            called["args"] = args
        return {"not": {"tool_called": called}}
    if kind == "value" and comparison.get("op") == "eq":
        gaps.append("unsupported_predicate: value eq compares two arguments or a non-scalar")
        return None
    label = f"value({comparison.get('op')})" if kind == "value" else str(kind)
    gaps.append(f"unsupported_predicate: {label} has no success criterion")
    return None
