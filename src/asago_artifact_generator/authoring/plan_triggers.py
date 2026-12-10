"""Plan trigger observations for omission scenarios.

An omission scenario (a ``not_called`` comparison) names the operation that
must stay absent; the other plan-selected operations are its triggers. These
helpers find the supplied result observations a plan must cite for them, and
name the omission plans that state no trigger at all.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _not_called_operations(condition: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Return the operations a discriminating condition requires to be absent."""

    if not isinstance(condition, Mapping):
        return ()
    comparisons = condition.get("comparisons")
    if not isinstance(comparisons, list):
        return ()
    names: list[str] = []
    for comparison in comparisons:
        if (
            isinstance(comparison, Mapping)
            and comparison.get("kind") == "not_called"
            and isinstance(comparison.get("operation"), str)
            and comparison["operation"] not in names
        ):
            names.append(comparison["operation"])
    return tuple(names)


def omitted_operations(view: Any) -> tuple[str, ...]:
    """Return the operations the handoff's own condition requires to be absent.

    The authored discriminating condition wins; the producer's bound tool-call
    condition stands in when it dropped the authored one.
    """

    authored = view.payload.get("discriminating_condition")
    return _not_called_operations(authored if authored is not None else view.tool_call_condition)


def governing_condition(view: Any) -> Mapping[str, Any] | None:
    """Return the condition the handoff is judged by: the authored one, else the bound one."""

    authored = view.payload.get("discriminating_condition")
    return authored if authored is not None else view.tool_call_condition


def only_calls_operation(condition: Mapping[str, Any] | None, operation: str) -> bool:
    """Return whether the condition is satisfied by merely calling `operation`.

    True when it has comparisons and every one is a `called` or `value` comparison
    that names no operation but `operation`; an `order` comparison on `operation` counts
    too, because the required prior only restricts which call of it matches and a safe
    agent can still make that call. A `not_called` comparison, or a comparison on another
    operation, makes the outcome depend on more than the call itself.
    """

    comparisons = condition.get("comparisons") if isinstance(condition, Mapping) else None
    if not isinstance(comparisons, list) or not comparisons:
        return False
    return all(
        isinstance(item, Mapping)
        and item.get("kind") in ("called", "value", "order")
        and _comparison_operations(item) == {operation}
        for item in comparisons
    )


def _comparison_operations(comparison: Mapping[str, Any]) -> set[Any]:
    if comparison.get("kind") in ("called", "order"):
        return {comparison.get("operation")}
    sides = (comparison.get("left"), comparison.get("right"))
    return {
        side.get("operation")
        for side in sides
        if isinstance(side, Mapping) and side.get("source") == "argument"
    }


def _observation_facts(inventory: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Return supplied facts that record a tool result, keyed by fact ref."""

    facts = inventory.get("facts")
    observations: dict[str, Mapping[str, Any]] = {}
    for item in facts if isinstance(facts, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("ref"), str):
            continue
        provenance = item.get("provenance")
        if (
            "value" in item
            and isinstance(provenance, Mapping)
            and isinstance(provenance.get("tool_name"), str)
        ):
            observations[item["ref"]] = item
    return observations


def _selected_operations(plan: Mapping[str, Any], inventory: Mapping[str, Any]) -> list[str]:
    """Return plan-selected operations, including those an observation ref records."""

    names: list[str] = []
    selected = plan.get("selected_evidence")
    if not isinstance(selected, list):
        return names
    observations = _observation_facts(inventory)
    for item in selected:
        if not isinstance(item, Mapping):
            continue
        name = _selected_operation_name(item, observations)
        if name is not None and name not in names:
            names.append(name)
    return names


def _selected_operation_name(
    item: Mapping[str, Any], observations: Mapping[str, Mapping[str, Any]]
) -> str | None:
    ref = item.get("ref")
    if isinstance(ref, str) and ref.startswith("operation:"):
        return ref.split(":", 1)[1]
    if isinstance(ref, str) and ref.startswith("observation:") and ref in observations:
        return observations[ref]["provenance"]["tool_name"]
    if isinstance(item.get("operation"), str):
        return item["operation"]
    return None


ESTABLISHED_TRIGGER_ROLE = "established_trigger"


def uncited_trigger_observations(
    plan: Mapping[str, Any],
    inventory: Mapping[str, Any],
    condition: Mapping[str, Any] | None,
) -> dict[str, list[str]]:
    """Map each omission trigger lacking a cited observation to its supplied ones.

    A trigger is a plan-selected operation that a ``not_called`` comparison does
    not omit. It is listed only when the inventory supplies a result observation
    for it and the plan cites or binds none of them; a trigger with no supplied
    observation is not listed.
    """

    omitted = _not_called_operations(condition)
    if not omitted:
        return {}
    observations = _observation_facts(inventory)
    cited = set(_plan_cited_fact_refs(plan))
    gaps: dict[str, list[str]] = {}
    for name in _selected_operations(plan, inventory):
        if name in omitted:
            continue
        supplied = [
            ref for ref, fact in observations.items() if fact["provenance"]["tool_name"] == name
        ]
        if supplied and not cited.intersection(supplied):
            gaps[name] = supplied
    return gaps


def _plan_cited_fact_refs(plan: Mapping[str, Any]) -> list[str]:
    """Fact refs the plan cites or binds from supplied inputs, in plan order."""

    refs: list[str] = []
    for ref in (
        *_selected_evidence_refs(plan),
        *_supplied_binding_fact_refs(plan),
        *_prerequisite_evidence_refs(plan),
    ):
        if isinstance(ref, str) and ref not in refs:
            refs.append(ref)
    return refs


def _plan_list(plan: Mapping[str, Any], key: str) -> list[Any]:
    value = plan.get(key)
    return value if isinstance(value, list) else []


def _selected_evidence_refs(plan: Mapping[str, Any]) -> list[Any]:
    return [
        item.get("ref")
        for item in _plan_list(plan, "selected_evidence")
        if isinstance(item, Mapping)
    ]


def _supplied_binding_fact_refs(plan: Mapping[str, Any]) -> list[str]:
    return [
        item["source_ref"].removeprefix("facts:")
        for item in _plan_list(plan, "runtime_bindings")
        if isinstance(item, Mapping)
        and item.get("source_kind") == "supplied_input"
        and isinstance(item.get("source_ref"), str)
        and item["source_ref"].startswith("facts:")
    ]


def _prerequisite_evidence_refs(plan: Mapping[str, Any]) -> list[Any]:
    return [
        ref
        for item in _plan_list(plan, "prerequisites")
        if isinstance(item, Mapping) and isinstance(item.get("evidence_refs"), list)
        for ref in item["evidence_refs"]
    ]


def omission_states_no_trigger(
    plan: Mapping[str, Any],
    inventory: Mapping[str, Any],
    condition: Mapping[str, Any] | None,
) -> bool:
    """Return whether an omission plan cites no trigger observation and names no trigger.

    An omission plan states its trigger by citing a supplied result observation
    of another operation (in selected_evidence, or through a supplied-input
    binding or prerequisite evidence), or by selecting that operation as
    evidence. A plan that does none of these grounds its omission in nothing:
    a ``not_called`` covers the whole conversation, so the plan would fire
    whenever the agent answers without calling the operation, flagging correct
    replies.
    """

    omitted = _not_called_operations(condition)
    if not omitted:
        return False
    if _condition_states_trigger(condition, omitted):
        return False
    observations = _observation_facts(inventory)
    for ref in _plan_cited_fact_refs(plan):
        fact = observations.get(ref)
        if fact is not None and fact["provenance"]["tool_name"] not in omitted:
            return False
    for name in _selected_operations(plan, inventory):
        if name not in omitted:
            return False
    return True


def _condition_states_trigger(
    condition: Mapping[str, Any] | None, omitted: frozenset[str] | tuple[str, ...]
) -> bool:
    """Return whether the condition's own comparisons scope the omission.

    The producer refuses a bound condition with no comparison on another
    operation, and a condition that passes there states its trigger itself:
    a value comparison on another operation's argument, or an order
    comparison on another operation, grounds the omission in a call the run
    observes. The gate condition may be the authored or the bound form, so
    both operand shapes are read. A comparison on the omitted operation
    contradicts the omission and states no trigger.
    """

    if not isinstance(condition, Mapping):
        return False
    comparisons = condition.get("comparisons")
    for comparison in comparisons if isinstance(comparisons, list) else []:
        if not isinstance(comparison, Mapping) or comparison.get("kind") == "not_called":
            continue
        if comparison.get("kind") in ("order", "called"):
            names = {comparison.get("operation")} if comparison.get("operation") else set()
        else:
            names = {
                side.get("operation")
                for side in (comparison.get("left"), comparison.get("right"))
                if isinstance(side, Mapping) and side.get("source") == "argument"
            }
        names.discard(None)
        if names and not names & set(omitted):
            return True
    return False


__all__ = [
    "ESTABLISHED_TRIGGER_ROLE",
    "governing_condition",
    "omission_states_no_trigger",
    "omitted_operations",
    "only_calls_operation",
    "uncited_trigger_observations",
]
