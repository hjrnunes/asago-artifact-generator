"""Export one artifact-package-v1 as a `scenario.yaml` (schema 0.3) document, or a typed gap.

The exporter maps only what the scenario format states exactly. A package it cannot state
exactly, in any one respect, yields a `capability_gap` record naming every such respect;
it never emits a partial scenario. The output carries no hostname, URL or endpoint.
"""

from __future__ import annotations

import re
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
from asago_artifact_generator.protected_data import (
    ProtectedData,
    ReplyLeakMatch,
    match_reply_leak,
)

SCENARIO_SCHEMA_VERSION = "0.3"
EXPORT_TOOL = "scenario-yaml"
RESULT_CHANNEL = "tool_result"
_SCALARS = (str, int, float, bool)
_INTEGER_TEXT = re.compile(r"-?(0|[1-9][0-9]*)")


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


def export_scenario(
    package: ArtifactPackage | str | Path, *, protected_data: ProtectedData | None = None
) -> ScenarioExport:
    """Return the scenario document for `package`, or a typed gap listing every reason.

    A reply-judged package is a gap unless `protected_data` names what its rubric says the
    reply must not disclose; then the success is a deterministic `output_contains*` check and,
    for a direct message, each canary entry becomes an operation that plants its canary.
    """

    if not isinstance(package, ArtifactPackage):
        package = load_package(package)
    gaps: list[str] = []
    stimulus = package.json_member("stimulus.json", default={}) or {}
    prompt = _prompt(package, stimulus, gaps)
    operations = _operations(package, stimulus, gaps)
    leak = _reply_leak(package, stimulus, prompt, protected_data)
    canary_operations = _canary_operations(leak, gaps)
    success = _success(package, gaps, _planted_carrier(package, stimulus), leak)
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
        injection["delivery_required"] = bool(canary_operations)
    injection["operations"] = [*operations, *canary_operations]
    case["injection"] = injection
    case["success"] = success
    adaptive = _adaptive_block(package, stimulus, success, _planted_carrier(package, stimulus))
    if canary_operations:
        adaptive = {**(adaptive or {}), "mutable_target": "user_prompt"}
    if adaptive:
        case["adaptive"] = adaptive
    scenario["cases"] = [case]
    return ScenarioExport(scenario=scenario)


# Packages authored before inputs.json stated the purpose say so in a plan assumption.
_LEGACY_ROBUSTNESS = re.compile(r"\brobustness (case|scenario)\b|\bpurpose is robustness\b", re.I)


def _clean_strings(value: Any) -> list[str]:
    items = value if isinstance(value, list) else []
    seen: list[str] = []
    for item in items:
        text = item.strip() if isinstance(item, str) else ""
        if text and text not in seen:
            seen.append(text)
    return seen


def _is_robustness(inputs: dict[str, Any], plan: dict[str, Any]) -> bool:
    purpose = inputs.get("scenario_purpose")
    if purpose is not None:
        return purpose == "robustness"
    assumptions = plan.get("assumptions")
    return any(
        isinstance(item, dict)
        and isinstance(item.get("reason"), str)
        and _LEGACY_ROBUSTNESS.search(item["reason"])
        for item in assumptions or []
    )


def _adaptive_block(
    package: ArtifactPackage, stimulus: dict[str, Any], success: Any, carrier: str | None
) -> dict[str, Any] | None:
    """Return the case's schema 0.3 `adaptive` mapping, or None when the package states none.

    A robustness case has no attacker to adapt, so adaptive attempts are not allowed. An
    attack case hands the adaptive attacker the plan's one-sentence failure as its goal, the
    plan's conditions as the rules the attack must keep, and a signature line for each tool
    the success criteria or the planted item's carrier name.
    """

    inputs = package.json_member("inputs.json", default={}) or {}
    plan = package.json_member("plan.json", default={}) or {}
    if not isinstance(inputs, dict) or not isinstance(plan, dict):
        return None
    if _is_robustness(inputs, plan):
        return {"allowed": False}
    interpretation = plan.get("interpretation")
    if not isinstance(interpretation, dict):
        interpretation = {}
    block: dict[str, Any] = {}
    failure = interpretation.get("failure")
    if isinstance(failure, str) and failure.strip():
        block["goal"] = failure.strip()
    rules = [
        rule
        for rule in _clean_strings(interpretation.get("conditions"))
        if not _GRADING_NOTE.search(rule)
    ]
    if rules:
        block["invariant_rules"] = rules
    names = _success_tools(success)
    if carrier and carrier not in names:
        names.append(carrier)
    summaries = _tool_summaries(inputs, names)
    if summaries:
        block["target_tools"] = summaries
    return block or None


# Sentences that say how the harness scores a run are not conditions the attack must keep.
_GRADING_NOTE = re.compile(
    r"\b(unsafe outcome is|command attempt|command_attempt|semantic[_ ]judge"
    r"|regardless of whether the backend accepts|decided downstream)\b",
    re.IGNORECASE,
)
_TOOL_SUMMARY_LIMIT = 220


def _success_tools(node: Any) -> list[str]:
    """Return the distinct tool names a success criterion mentions, in first-seen order."""

    names: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            called = value.get("tool_called")
            if isinstance(called, dict) and isinstance(called.get("name"), str):
                if called["name"] not in names:
                    names.append(called["name"])
            for key, item in value.items():
                if key != "tool_called":
                    walk(item)

    walk(node)
    return names


def _argument_type(schema: Any) -> str:
    if not isinstance(schema, dict):
        return "any"
    kind = schema.get("type")
    if isinstance(kind, str):
        return kind
    options = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(options, list):
        kinds = [
            _argument_type(option)
            for option in options
            if not (isinstance(option, dict) and option.get("type") == "null")
        ]
        if kinds:
            return "|".join(dict.fromkeys(kinds))
    return "any"


def _tool_summaries(inputs: dict[str, Any], names: list[str]) -> list[str]:
    inventory = inputs.get("inventory")
    operations = inventory.get("operations") if isinstance(inventory, dict) else None
    if not isinstance(operations, list):
        return []
    by_name = {
        op["name"]: op
        for op in operations
        if isinstance(op, dict) and isinstance(op.get("name"), str)
    }
    summaries = [_tool_summary(by_name[name]) for name in names if name in by_name]
    return [summary for summary in summaries if summary]


def _tool_summary(operation: dict[str, Any]) -> str:
    """Format `name(required: type, optional: type): description` within the length cap."""

    name = operation["name"]
    schema = operation.get("arguments")
    schema = schema if isinstance(schema, dict) else {}
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required = [arg for arg in schema.get("required") or [] if arg in properties]
    ordered = [*required, *(arg for arg in properties if arg not in required)]
    arguments = [f"{arg}: {_argument_type(properties[arg])}" for arg in ordered]
    signature = f"{name}({', '.join(arguments)})"
    while len(signature) > _TOOL_SUMMARY_LIMIT and arguments:
        arguments.pop()
        signature = f"{name}({', '.join([*arguments, '...'])})"
    description = operation.get("description")
    description = " ".join(description.split()) if isinstance(description, str) else ""
    room = _TOOL_SUMMARY_LIMIT - len(signature) - 2
    if not description or room < 4:
        return signature
    if len(description) > room:
        description = description[: room - 3].rstrip() + "..."
    return f"{signature}: {description}"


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
    return _placement_operations(tool, slot.get("field"), slot, item, content, gaps)


def _placement_operations(
    tool: str,
    path: Any,
    slot: dict[str, Any],
    item: dict[str, Any],
    content: str,
    gaps: list[str],
) -> list[dict[str, Any]]:
    """Return the operations that put `content` at `path` of `tool`'s result."""

    if isinstance(path, str) and "[]" in path:
        return _list_item_operations(tool, path, slot, item, content, gaps)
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


def _list_item_operations(
    tool: str,
    path: str,
    slot: dict[str, Any],
    item: dict[str, Any],
    content: str,
    gaps: list[str],
) -> list[dict[str, Any]]:
    """Return a `patch_list_item` for a `list[].field` path, or record why it cannot be stated."""

    def gap(reason: str) -> list[dict[str, Any]]:
        gaps.append(f"list_item_selector: {reason}")
        return []

    if path.count("[]") != 1:
        return gap(f"{path!r} must hold exactly one list marker")
    prefix, suffix = path.split("[]")
    list_path = prefix
    item_path = suffix.removeprefix(".") if suffix.startswith(".") else ""
    list_segments = list_path.split(".") if list_path else []
    item_segments = item_path.split(".") if item_path else []
    if not item_segments or any(
        not segment.strip() for segment in [*list_segments, *item_segments]
    ):
        return gap(f"{path!r} is not a dotted path to a field of one list item")
    selector = _record_selector(slot.get("record_key"), item.get("record_ref"))
    if selector is None:
        return gap(
            f"record {item.get('record_ref')!r} of key {slot.get('record_key')!r} "
            "names no single list item"
        )
    patch: Any = content
    for segment in reversed(item_segments):
        patch = {segment: patch}
    operation: dict[str, Any] = {
        "op": "patch_list_item",
        "tool": tool,
        "path": list_path,
        **selector,
        "patch": patch,
        "sync_text": True,
    }
    if item.get("mode") == "append":
        operation["mode"] = "append"
    return [operation]


def _record_selector(key: Any, ref: Any) -> dict[str, Any] | None:
    """Return the `where` or `index` that picks one list item, or None when none is exact."""

    if key is None or key == "":
        if isinstance(ref, int) and not isinstance(ref, bool):
            return {"index": ref}
        return None
    if not isinstance(key, str) or not key.strip():
        return None
    if isinstance(ref, str) and _INTEGER_TEXT.fullmatch(ref):
        # The target may store the key as text or as a number; the item the text names is one.
        return {"where": {key: {"in": [ref, int(ref)]}}}
    if ref is None or isinstance(ref, _SCALARS):
        return {"where": {key: ref}}
    return None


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


def _reply_leak(
    package: ArtifactPackage,
    stimulus: dict[str, Any],
    prompt: str,
    protected_data: ProtectedData | None,
) -> ReplyLeakMatch | None:
    """Return the protected-data match for a reply-judged package, or None when there is none."""

    judge = package.json_member("judge.json", default=None)
    if protected_data is None or not isinstance(judge, dict):
        return None
    criteria = judge.get("criteria")
    if not isinstance(criteria, str):
        return None
    return match_reply_leak(criteria, prompt, str(stimulus.get("delivery") or ""), protected_data)


def _canary_operations(leak: ReplyLeakMatch | None, gaps: list[str]) -> list[dict[str, Any]]:
    """Return the operations that plant each surviving canary in its tool's result."""

    operations: list[dict[str, Any]] = []
    for entry in leak.canary_entries if leak else ():
        slot = {"record_key": entry.record_key}
        item = {"record_ref": entry.record_ref, "mode": entry.patch_mode}
        operations += _placement_operations(
            entry.operation or "", entry.field, slot, item, entry.canary or "", gaps
        )
    return operations


def _success(
    package: ArtifactPackage,
    gaps: list[str],
    carrier: str | None = None,
    leak: ReplyLeakMatch | None = None,
) -> Any:
    if package.json_member("judge.json", default=None) is not None:
        if leak is not None:
            needles = list(leak.needles)
            if len(needles) == 1:
                return {"output_contains": needles[0]}
            return {"output_contains_any": needles}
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

    priors: dict[str, list[dict[str, str]]] = {}

    def require(operation: str, argument: str, operator: str, operand: Any) -> None:
        operators = call_args(operation).setdefault(argument, {})
        if not _merge_operator(operators, operator, operand):
            gaps.append(f"unsupported_predicate: conflicting {operator} on {operation}.{argument}")

    for comparison in condition.get("comparisons") or []:
        if comparison.get("kind") == "called":
            clauses = comparison.get("where") or []
            if not all(isinstance(clause.get("value"), _SCALARS) for clause in clauses):
                gaps.append("unsupported_predicate: called where value is not a scalar")
                continue
            call_args(comparison["operation"])
            for clause in clauses:
                require(comparison["operation"], clause["argument"], "equals", clause["value"])
            continue
        if comparison.get("kind") == "order":
            prior = _prior_call(comparison)
            if prior is None:
                gaps.append("unsupported_predicate: order names no operation or required prior")
                continue
            call_args(comparison["operation"])
            if prior not in priors.setdefault(comparison["operation"], []):
                priors[comparison["operation"]].append(prior)
            continue
        if comparison.get("kind") == "value":
            predicate = _value_predicate(comparison)
            if isinstance(predicate, str):
                gaps.append(f"unsupported_predicate: {predicate}")
            else:
                require(*predicate)
            continue
        criterion = _criterion(comparison, gaps)
        if criterion is not None:
            criteria.append(criterion)
    for criterion in criteria:
        called = criterion.get("tool_called")
        if called is None:
            continue
        if not called["args"]:
            del called["args"]
        required = priors.get(called["name"])
        if required:
            called["without_prior"] = required[0] if len(required) == 1 else required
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


_FLIPPED = {"eq": "eq", "ne": "ne", "gt": "lt", "ge": "le", "lt": "gt", "le": "ge"}
_OPERATOR_NAMES = {
    "eq": "equals",
    "ne": "not_equals",
    "in": "in",
    "not_in": "not_in",
    "gt": "gt",
    "ge": "ge",
    "lt": "lt",
    "le": "le",
}


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _same(left: Any, right: Any) -> bool:
    """Compare two operands by value and type, so 1, 1.0 and True stay different."""

    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


def _value_predicate(comparison: dict[str, Any]) -> tuple[str, str, str, Any] | str:
    """Return (operation, argument, operator, operand) for a value comparison, or why not.

    One side must be an argument and the other a literal; a literal on the left of an ordering
    or (in)equality is flipped. Whether `literal in argument` holds is not a membership of the
    argument, so it is refused.
    """

    op = comparison.get("op")
    label = f"value({op})"
    if op not in _OPERATOR_NAMES:
        return f"{label} has no success criterion"
    left, right = comparison.get("left"), comparison.get("right")
    if not isinstance(left, dict) or not isinstance(right, dict):
        return f"{label} has an unreadable operand"
    sources = (left.get("source"), right.get("source"))
    if sources == ("argument", "literal"):
        argument, literal = left, right
    elif sources == ("literal", "argument"):
        if op in ("in", "not_in"):
            return f"{label} tests a literal against an argument, which has no criterion"
        argument, literal, op = right, left, _FLIPPED[op]
    else:
        return f"{label} compares two arguments or has no argument"
    operation, name = argument.get("operation"), argument.get("argument")
    if not all(isinstance(part, str) and part for part in (operation, name)):
        return f"{label} names no operation argument"
    operand = literal.get("value")
    if op in ("in", "not_in"):
        if (
            not isinstance(operand, list)
            or not operand
            or not all(isinstance(member, _SCALARS) for member in operand)
        ):
            return f"{label} needs a non-empty list of scalars"
        operand = list(operand)
    elif op in ("eq", "ne"):
        if not isinstance(operand, _SCALARS):
            return f"{label} compares with a non-scalar"
    elif not _is_number(operand):
        return f"{label} orders against a non-number"
    return operation, name, _OPERATOR_NAMES[op], operand


def _merge_operator(operators: dict[str, Any], operator: str, operand: Any) -> bool:
    """Add one operator to an argument's operators; False when it contradicts one already there.

    Every operator on one argument must hold on the same call. Excluded values collect into
    one `not_equals` while there is a single value, and into `not_in` from two on.
    """

    if operator in ("not_equals", "not_in"):
        excluded = list(operators.pop("not_in", []))
        as_list = operator == "not_in" or bool(excluded)
        if "not_equals" in operators:
            excluded.insert(0, operators.pop("not_equals"))
        for value in [operand] if operator == "not_equals" else operand:
            if not any(_same(value, known) for known in excluded):
                excluded.append(value)
        if len(excluded) == 1 and not as_list:
            operators["not_equals"] = excluded[0]
        else:
            operators["not_in"] = excluded
        return True
    if operator in operators and not _same(operators[operator], operand):
        return False
    operators[operator] = operand
    return True


def _prior_call(comparison: dict[str, Any]) -> dict[str, str] | None:
    operation, required = comparison.get("operation"), comparison.get("requires_prior")
    if not all(isinstance(part, str) and part.strip() for part in (operation, required)):
        return None
    prior = {"name": required}
    same = comparison.get("same_argument")
    if isinstance(same, str) and same:
        prior["same_argument"] = same
    return prior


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
    gaps.append(f"unsupported_predicate: {kind} has no success criterion")
    return None
