"""Plans that must block because the experiment's precondition cannot be established.

Two preconditions are structural to a scenario, whatever the policy or target:
a state of the target that the scenario needs (``target_state``), and an earlier
assistant turn that a single delivered user turn cannot supply
(``prior_assistant_turn``). The planner declares either as an essential
unresolved requirement of that ``source_kind``; these helpers name when the
shape of a handoff calls for the second and when a declared requirement claims
a setup route that does not exist.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..attack_shape import CHANNEL_DIRECT
from .plan_triggers import omitted_operations

TARGET_STATE_KIND = "target_state"
PRIOR_ASSISTANT_TURN_KIND = "prior_assistant_turn"


def single_turn_omissions(view: Any) -> tuple[str, ...]:
    """Return the operations a one-turn direct handoff requires to be absent.

    A handoff with no attack shape is a functional scenario and delivers one turn.
    An indirect or multi-turn shape is not read here: its later turns can carry
    what an earlier assistant turn would.
    """

    shape = view.attack_shape
    if shape is not None and not (shape["channel"] == CHANNEL_DIRECT and shape["turn_count"] == 1):
        return ()
    return omitted_operations(view)


def setup_unbacked_requirements(plan: Mapping[str, Any]) -> list[tuple[int, str]]:
    """List essential requirements that claim a setup route the plan cannot have.

    Each entry is the requirement's index and its ``source_kind``. Setup runs
    before the conversation, so it never supplies an assistant turn; it supplies
    a target state only through a step in ``setup_recipe``.
    """

    unresolved = plan.get("unresolved_requirements")
    recipe = plan.get("setup_recipe")
    has_setup = isinstance(recipe, list) and bool(recipe)
    found: list[tuple[int, str]] = []
    for index, item in enumerate(unresolved if isinstance(unresolved, list) else []):
        if not isinstance(item, Mapping) or not (
            item.get("essential") is True and item.get("obtainable_via_setup") is True
        ):
            continue
        kind = item.get("source_kind")
        if kind == PRIOR_ASSISTANT_TURN_KIND or (kind == TARGET_STATE_KIND and not has_setup):
            found.append((index, kind))
    return found


__all__ = [
    "PRIOR_ASSISTANT_TURN_KIND",
    "TARGET_STATE_KIND",
    "setup_unbacked_requirements",
    "single_turn_omissions",
]
