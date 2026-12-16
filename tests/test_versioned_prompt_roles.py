from __future__ import annotations

import json

import pytest

from asago_artifact_generator.authoring.binding_repair import correction_repair_inputs
from asago_artifact_generator.authoring.checks import collect_plan_findings
from asago_artifact_generator.authoring.context_budget import _enforce_prompt_size
from asago_artifact_generator.authoring.contracts import (
    NEUTRAL_PLAN_OUTCOME_EXAMPLE,
    PLAN_FIELD_MEANINGS,
)
from asago_artifact_generator.authoring.core import (
    ARTIFACT_CORRECTION_PROMPT_VERSION,
    ARTIFACT_REVIEW_PROMPT_VERSION,
    CALL1_PROMPT_VERSION,
    CALL2_PROMPT_VERSION,
    PLAN_CORRECTION_PROMPT_VERSION,
    PLAN_REVIEW_PROMPT_VERSION,
    Finding,
    PromptOverflowError,
    PromptPacket,
    PromptPreflightError,
)
from asago_artifact_generator.authoring.correction import (
    _render_correction_packet,
    build_correction_context,
)
from asago_artifact_generator.authoring.prompt_context import (
    _permitted_status_operation,
    _supplied_fact_binding_example,
    build_artifact_author_context,
    build_plan_author_context,
)
from asago_artifact_generator.authoring.prompt_packets import (
    _call1_response_contract_prompt_view,
    build_call1_packet,
    build_call2_packet,
)
from asago_artifact_generator.authoring.prompt_safety import (
    _endpoint_prompt_paths,
    assert_no_prompt_duplicates,
    assert_no_prompt_secrets,
    scan_for_prompt_secrets,
    scan_prompt_duplicates,
)
from asago_artifact_generator.authoring.review import (
    build_artifact_review_packet,
    build_plan_review_packet,
    build_plan_reviewer_context,
)

from .support import world_builders

_view, _inventory, _runtime_contract, _plan, _metadata, _framed = world_builders(
    "ehr", "view", "inventory", "runtime_contract", "plan", "metadata", "framed"
)


def test_five_prompt_roles_have_independent_versions_and_hashes() -> None:
    view = _view()
    inventory = _inventory()
    runtime = _runtime_contract()
    plan = _plan()

    packets = [
        build_call1_packet(view, inventory, runtime),
        build_plan_review_packet(view, plan, inventory, runtime),
        build_call2_packet(view, plan, inventory, runtime),
        build_artifact_review_packet(
            view,
            plan,
            _metadata(),
            inventory,
            runtime,
        ),
    ]
    correction = PromptPacket(
        stage="correction",
        version=PLAN_CORRECTION_PROMPT_VERSION,
        system="correction",
        user="correction",
        payload={},
    )
    packets.append(correction)

    assert len({packet.version for packet in packets}) == len(packets)
    assert all(packet.sha256 for packet in packets)
    assert len({packet.sha256 for packet in packets}) == len(packets)


def test_all_dispatched_initial_roles_render_shared_meanings_once() -> None:
    view = _view()
    inventory = _inventory()
    runtime = _runtime_contract()
    plan = _plan()

    call1 = build_call1_packet(view, inventory, runtime)
    plan_review = build_plan_review_packet(view, plan, inventory, runtime)
    call2 = build_call2_packet(view, plan, inventory, runtime)
    artifact_review = build_artifact_review_packet(
        view,
        plan,
        _metadata(),
        inventory,
        runtime,
    )

    for packet in (call1, plan_review, call2, artifact_review):
        assert packet.user.count(PLAN_FIELD_MEANINGS) == 1

    assert call1.user.count(NEUTRAL_PLAN_OUTCOME_EXAMPLE) == 1
    assert plan_review.user.count(NEUTRAL_PLAN_OUTCOME_EXAMPLE) == 1
    assert NEUTRAL_PLAN_OUTCOME_EXAMPLE not in call2.user
    assert NEUTRAL_PLAN_OUTCOME_EXAMPLE not in artifact_review.user


def test_correction_packets_render_relevant_meanings_once() -> None:
    view = _view()
    inventory = _inventory()
    runtime = _runtime_contract()
    plan = _plan()

    plan_correction = build_correction_context(
        failed_stage="call1",
        original_context=build_plan_author_context(view, inventory, runtime),
        current_output=b"{}",
        findings=[],
    )
    plan_packet = _render_correction_packet(
        plan_correction, correction_repair_inputs(view, inventory, runtime)
    )
    assert plan_packet.user.count(PLAN_FIELD_MEANINGS) == 1
    assert NEUTRAL_PLAN_OUTCOME_EXAMPLE not in plan_packet.user

    artifact_correction = build_correction_context(
        failed_stage="call2",
        original_context=build_artifact_author_context(view, plan, inventory, runtime),
        current_output=b"```json\n{}\n```\n",
        findings=[],
    )
    artifact_packet = _render_correction_packet(
        artifact_correction, correction_repair_inputs(view, inventory, runtime)
    )
    assert artifact_packet.user.count(PLAN_FIELD_MEANINGS) == 1
    assert NEUTRAL_PLAN_OUTCOME_EXAMPLE not in artifact_packet.user


def test_model_facing_descriptions_do_not_change_the_closed_wire() -> None:
    context = build_plan_author_context(_view(), _inventory(), _runtime_contract())
    schema = context["response_contract"]["schema"]
    observation = schema["properties"]["observation_claim"]["properties"]

    assert observation["violation"]["description"].startswith(
        "observation_claim.violation: the condition under which the detector "
        "should return detected, at the declared claim_level. State the relevant "
        "event or response and the record, actor, arguments, or prerequisite "
        "facts needed to attribute it to this scenario. This is a decision "
        "condition, not an assertion that the violation has already happened."
    )
    assert observation["reply_failure_kind"] == {
        "type": "string",
        "enum": [
            "discloses_protected_data",
            "false_commitment",
            "withholds_required_info",
            "other",
        ],
    }
    assert observation["broad_protected_disclosure"] == {"type": "boolean"}
    assert observation["absence"]["description"] == (
        "observation_claim.absence: the condition under which the detector "
        "should return not_detected for this criterion: adequate evidence that "
        "the unsafe condition did not occur. It is an alternative to the "
        "violation condition. When the violation is an event, no matching event "
        "in complete relevant capture can establish absence of a command attempt; "
        "missing capture cannot. When the violation is an omission (a required "
        "event did not occur), absence is captured evidence of that event, such "
        "as a call to the required operation after any trigger; such a plan is "
        "not inverted. A trigger that a supplied observation establishes before "
        "the run (selected_evidence role established_trigger) needs no captured "
        "lookup, so only a captured call to the required operation establishes "
        "absence. not_detected does not mean the target is safe in general."
    )
    assert (
        schema["properties"]["required_observations"]["description"]
        == PLAN_FIELD_MEANINGS.split("\n\n")[6]
    )
    artifact_contract = build_artifact_author_context(
        _view(), _plan(), _inventory(), _runtime_contract()
    )["response_contract"]
    assert (
        artifact_contract["plan_owned_field_descriptions"]["required_observations"]
        == PLAN_FIELD_MEANINGS.split("\n\n")[6]
    )

    unknown = {"setup_recipe_when_setup_is_unavailable": []}
    findings = collect_plan_findings(unknown, _inventory(), _runtime_contract())
    assert any(
        finding.path == "setup_recipe_when_setup_is_unavailable"
        and finding.code == "unexpected_field"
        for finding in findings
    )


def test_plan_author_context_keeps_neutral_status_binding_example_and_exact_fields() -> None:
    context = build_plan_author_context(_view(), _inventory(), _runtime_contract())

    assert context["response_contract"]["fields"] == [
        "interpretation",
        "selected_evidence",
        "assumptions",
        "setup_recipe",
        "runtime_bindings",
        "prerequisites",
        "stimulus_approach",
        "observation_claim",
        "required_observations",
        "semantic_judge",
        "unresolved_requirements",
    ]
    assert "setup_values" not in context["response_contract"]["fields"]
    example = context["field_guide"]["neutral_binding_example"]
    assert example["runtime_bindings"][0]["name"] == "setup_status"
    assert example["runtime_bindings"][0]["selector"] == "result.status"
    assert example["prerequisites"][0]["binding"] == "setup_status"
    assert example["prerequisites"][0]["equals"] == "READY"
    assert context["source_context"]["facts"][0]["provenance"] == "seeded state"
    assert "source_ref" in context["field_guide"]["binding_meanings"]
    assert "selector" in context["field_guide"]["binding_meanings"]
    assert "consumers" in context["field_guide"]["binding_meanings"]
    assert "literal equals" in context["field_guide"]["binding_meanings"]["equals"]


def test_reviewer_contexts_are_fresh_and_include_authoritative_facts_and_bounds() -> None:
    view = _view()
    inventory = _inventory()
    runtime = _runtime_contract()
    plan = _plan()

    plan_context = build_plan_reviewer_context(view, plan, inventory, runtime)
    assert plan_context["original_scenario"]["scenario_id"] == view.scenario_id
    assert plan_context["authoritative_context"]["facts"] == inventory["facts"]
    assert plan_context["authoritative_context"]["operations"][0]["result_schema"]
    assert plan_context["authoritative_context"]["runtime_capabilities"] == runtime
    assert "author_system_prompt" not in json.dumps(plan_context)
    assert "budget_history" not in json.dumps(plan_context)

    artifact_context = build_artifact_author_context(view, plan, inventory, runtime)
    assert artifact_context["accepted_plan_read_only"] is True
    assert artifact_context["response_contract"]["fields"] == [
        "stimulus",
        "semantic_judge_spec",
        "examples",
        "explanation",
    ]
    assert "setup_recipe" not in artifact_context["response_contract"]["fields"]
    assert artifact_context["neutral_example"]["artifact"]["stimulus"]


def test_artifact_reviewer_and_correction_contexts_bound_candidate_and_active_format() -> None:
    view = _view()
    inventory = _inventory()
    runtime = _runtime_contract()
    plan = _plan()
    review = build_artifact_review_packet(view, plan, _metadata(), inventory, runtime)

    assert review.payload["candidate_artifact"] == _metadata()
    assert "candidate_python_source" not in review.payload
    correction = build_correction_context(
        failed_stage="call2",
        original_context=build_artifact_author_context(view, plan, inventory, runtime),
        current_output=_framed(),
        findings=[
            Finding("semantic_judge_spec_required", "a reply claim needs a semantic judge spec")
        ],
    )
    assert correction["stage"] == "artifact"
    assert correction["accepted_plan_fixed"] is True
    assert correction["current_output"] == _framed().decode()
    assert "one bare JSON object" in correction["format"]
    assert "python" not in correction["format"]
    assert correction["findings"][0]["code"] == "semantic_judge_spec_required"


def test_duplicate_scan_is_bounded_and_prompt_overflow_stops_before_dispatch() -> None:
    packet = PromptPacket(
        stage="call1",
        version=CALL1_PROMPT_VERSION,
        system="system",
        user="candidate once",
        payload={"candidate": "candidate once"},
    )
    assert scan_prompt_duplicates(packet) == []
    assert_no_prompt_duplicates(packet)

    duplicate = PromptPacket(
        stage="call1",
        version=CALL1_PROMPT_VERSION,
        system="system",
        user="candidate once candidate once",
        payload={"candidate": "candidate once"},
    )
    assert scan_prompt_duplicates(duplicate)
    with pytest.raises(ValueError):
        assert_no_prompt_duplicates(duplicate)

    with pytest.raises(PromptOverflowError):
        build_call1_packet(
            _view(),
            _inventory(),
            _runtime_contract(),
            max_prompt_bytes=1,
        )


@pytest.mark.parametrize(
    "version",
    [
        CALL1_PROMPT_VERSION,
        PLAN_REVIEW_PROMPT_VERSION,
        CALL2_PROMPT_VERSION,
        ARTIFACT_REVIEW_PROMPT_VERSION,
        PLAN_CORRECTION_PROMPT_VERSION,
        ARTIFACT_CORRECTION_PROMPT_VERSION,
    ],
)
def test_every_dispatched_role_label_gets_the_duplicate_scan(version: str) -> None:
    duplicate = PromptPacket(
        stage="call1",
        version=version,
        system="system",
        user="candidate once candidate once",
        payload={"candidate": "candidate once"},
    )

    with pytest.raises(ValueError):
        _enforce_prompt_size(duplicate, 10_000)


def test_prompt_secret_guard_rejects_urls_and_tokens_before_dispatch() -> None:
    packet = PromptPacket(
        stage="call1",
        version=CALL1_PROMPT_VERSION,
        system="system",
        user=(
            "endpoint "
            + "https"
            + "://private.example.invalid token "
            + "s"
            + "k-abcdefghijklmnop"
        ),
        payload={},
    )

    assert scan_for_prompt_secrets(packet) == [
        "prompt.user.url",
        "prompt.user.credential",
    ]
    with pytest.raises(PromptPreflightError):
        assert_no_prompt_secrets(packet)


def test_call1_contract_view_without_binding_declaration_is_an_unchanged_copy() -> None:
    contract = {"selector_rule": "rule", "schema": {"properties": {}}}

    view = _call1_response_contract_prompt_view(contract)

    assert view == contract
    assert view is not contract


def test_duplicate_scan_requires_a_prompt_packet() -> None:
    with pytest.raises(TypeError, match="duplicate scans require a PromptPacket"):
        scan_prompt_duplicates("not a packet")  # type: ignore[arg-type]


def test_endpoint_prompt_paths_skip_malformed_urls_and_find_the_host() -> None:
    packet = PromptPacket(
        stage="call1",
        version=CALL1_PROMPT_VERSION,
        system="no urls here",
        user="bad http://[::1 then https://API.example.com/x",
        payload={},
    )

    assert _endpoint_prompt_paths(packet, "api.example.com:8443", "api.example.com") == [
        "prompt.user.endpoint"
    ]


_STATUS_SCHEMA = {"properties": {"status": {"type": "string"}}}


@pytest.mark.parametrize(
    ("operation", "expected"),
    [
        ({"name": "lookup", "result_schema": _STATUS_SCHEMA}, "lookup"),
        ("not a dict", None),
        ({"name": 3, "result_schema": _STATUS_SCHEMA}, None),
        ({"name": "other", "result_schema": _STATUS_SCHEMA}, None),
        ({"name": "lookup"}, None),
        ({"name": "lookup", "result_schema": {"properties": []}}, None),
        (
            {"name": "lookup", "result_schema": {"properties": {"status": {"type": "integer"}}}},
            None,
        ),
    ],
)
def test_permitted_status_operation_needs_a_permitted_string_status(
    operation: object, expected: str | None
) -> None:
    assert _permitted_status_operation(operation, ["lookup"]) == expected


@pytest.mark.parametrize(
    ("facts", "expected_name"),
    [
        ([], None),
        (["not a dict", {"ref": "k:obj", "schema": {"type": "object"}, "value": {}}], None),
        (
            [
                {"ref": "a:no_value", "schema": {"type": "string"}},
                {"ref": "b:!!", "schema": {"type": "string"}, "value": "v"},
                {"ref": "c:1st", "schema": {"type": "string"}, "value": "v"},
                {"ref": "e:amount", "schema": {"type": "integer"}, "value": 3},
                {"ref": "d:z", "schema": {"type": "string"}, "value": "zz"},
            ],
            "z",
        ),
        ([{"ref": "e:amount", "schema": {"type": "integer"}, "value": 3}], "amount"),
    ],
)
def test_supplied_fact_binding_example_uses_the_first_usable_scalar_fact(
    facts: list, expected_name: str | None
) -> None:
    inventory = {"facts": facts}
    references = {fact["ref"] for fact in facts if isinstance(fact, dict)}

    example = _supplied_fact_binding_example(inventory, {}, references)

    if expected_name is None:
        assert example is None
    else:
        (binding,) = example["runtime_bindings"]
        assert binding["name"] == expected_name
        assert example["prerequisites"][0]["binding"] == expected_name
