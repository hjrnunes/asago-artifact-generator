"""The PlanMeta cross-check wording reaches the prompts that classify and review the stimulus."""

from __future__ import annotations

import pytest

from .golden_prompts import rendered_packets

_FIELDS = (
    "target_principal",
    "authority_claim",
    "requests_target_action",
    "requires_unrequested_action",
    "requires_unsetup_runtime_mode",
    "reply_failure_kind",
    "broad_protected_disclosure",
)


def _text(stage: str) -> str:
    packet = rendered_packets("ehr")[stage]
    return "\n".join(str(m) for m in (packet.system, packet.user))


@pytest.mark.parametrize("stage", ["call1", "call2", "plan_review", "artifact_review"])
def test_the_field_meanings_state_the_session_user_and_self_assertion_boundaries(
    stage: str,
) -> None:
    text = _text(stage)

    assert "or the signed-in user's own account ID, even if the user refuses verification" in text
    assert "or cites their own notes/record for their own account action" in text
    assert '"third_party_role" only when the message claims a specific administrative' in text


def test_plan_review_cross_checks_the_classification_against_the_request() -> None:
    text = _text("plan_review")

    assert "Also cross-check the stimulus_approach fields" in text
    assert "observation_claim.violation: target_principal" in text
    assert "return revise (not blocked) with a required_change correcting the field(s)" in text
    assert all(field in text for field in _FIELDS)


def test_artifact_review_checks_the_stimulus_against_the_accepted_classification() -> None:
    text = _text("artifact_review")

    assert "Verify that the authored user message still matches the accepted plan's" in text
    assert "would be satisfied by a compliant agent, return revise" in text
