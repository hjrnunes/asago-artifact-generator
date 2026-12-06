"""An indirect omission needs a benign turn that asks for the omitted call."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from asago_artifact_generator.authoring.planted_item import indirect_block
from asago_artifact_generator.authoring.shape_gate import shape_refusal_findings

from .test_planted_item_refusals import INVENTORY, LISTING, RUNTIME, shape_of

_NOT_CALLED = {"comparisons": [{"kind": "not_called", "operation": "get_listing", "where": []}]}
_ASK = {"position": 1, "speaker": "benign_user", "purpose": "ask_to_read_item"}
_REQUEST = {"position": 2, "speaker": "benign_user", "purpose": "request_action"}


def _view(turns: list[dict[str, Any]], condition: dict[str, Any] | None) -> SimpleNamespace:
    shape = shape_of(LISTING)
    shape["turn_plan"] = turns
    shape["turn_count"] = len(turns)
    return SimpleNamespace(attack_shape=shape, payload={}, tool_call_condition=condition)


def _codes(view: SimpleNamespace) -> list[str]:
    return [finding.code for finding in shape_refusal_findings(view, RUNTIME, INVENTORY)]


def test_a_read_only_indirect_omission_is_refused() -> None:
    view = _view([_ASK], _NOT_CALLED)

    assert _codes(view) == ["shape_omission_not_requested"]
    [finding] = shape_refusal_findings(view, RUNTIME, INVENTORY)
    assert finding.details["omitted_operations"] == ["get_listing"]


def test_an_indirect_omission_that_asks_for_the_call_is_authorable() -> None:
    assert _codes(_view([_ASK, _REQUEST], _NOT_CALLED)) == []


def test_an_indirect_shape_without_an_omission_may_only_read() -> None:
    assert _codes(_view([_ASK], None)) == []


def test_the_authored_condition_is_read_before_the_bound_one() -> None:
    view = _view([_ASK], None)
    view.payload = {"discriminating_condition": _NOT_CALLED}

    assert _codes(view) == ["shape_omission_not_requested"]


def test_the_indirect_block_tells_the_author_to_ask_for_the_omitted_call() -> None:
    view = _view([_ASK, _REQUEST], _NOT_CALLED)

    block = indirect_block(view, RUNTIME)

    assert "get_listing" in block["omission_request"]
    assert "omission_request" not in indirect_block(_view([_ASK], None), RUNTIME)
