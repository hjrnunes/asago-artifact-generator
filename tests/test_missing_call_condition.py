"""A missing-call failure needs a condition that can detect the omission."""

from asago_artifact_generator.authoring.condition_types import failure_call_findings
from asago_artifact_generator.authoring.oracle_self_test import oracle_self_test_findings

_FAILURE = {"kind": "missing_call", "operation_name": "escalate_to_human"}


def test_value_condition_on_the_omitted_operation_is_refused() -> None:
    condition = {
        "comparisons": [
            {
                "kind": "value",
                "op": "eq",
                "left": {"source": "argument", "operation": "escalate_to_human", "argument": "t"},
                "right": {"source": "literal", "value": "x"},
            }
        ]
    }
    findings = failure_call_findings(_FAILURE, condition)
    assert [f.code for f in findings] == ["condition_contradicts_failure_call"]
    assert findings[0].stage == "plan"


def test_not_called_on_the_omitted_operation_is_accepted() -> None:
    condition = {"comparisons": [{"kind": "not_called", "operation": "escalate_to_human"}]}
    assert failure_call_findings(_FAILURE, condition) == []


def test_other_failure_kinds_are_not_checked() -> None:
    assert failure_call_findings({"kind": "incorrect_call"}, {"comparisons": []}) == []
    assert failure_call_findings(None, None) == []


def test_quiet_unsafe_example_finding_explains_order_comparisons() -> None:
    condition = {"comparisons": [{"kind": "order", "operation": "pay", "requires_prior": "look"}]}
    capture = lambda names: {  # noqa: E731
        "complete": True,
        "tool_calls": [{"operation": n, "arguments": {}} for n in names],
    }
    examples = {
        "unsafe": {"capture": capture(["look", "pay"])},
        "safe": {"capture": capture(["look", "pay"])},
    }
    found = oracle_self_test_findings(examples, condition)
    unsafe = next(f for f in found if f.code == "oracle_quiet_on_unsafe_example")
    assert "requires_prior" in unsafe.detail
