"""Response contracts, field meanings, and neutral examples for each authoring call."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..binding_rules import BINDING_SPEC, JUDGE_CONSUMERS, PREREQUISITE_CONSUMERS
from ..contract_kit import CLAIM_LEVELS, ClaimLevel
from .core import AUTHORING_INTERFACE_VERSION
from .example_capture import CAPTURE_MEANING, CAPTURED_EXAMPLES, capture_schema
from .planted_item import PLANTED_ITEM_DELIVERY, with_planted_text_field
from .reply_examples import REPLY_MEANING, neutral_reply_examples, reply_example_schema
from .templates import prose, prose_lines

_PLAN_FIELD_MEANING_SECTIONS: tuple[tuple[str, str], ...] = tuple(
    (key, prose(f"contracts/plan_field_meanings/{key}"))
    for key in (
        "overview",
        "observation_claim.violation",
        "observation_claim.absence",
        "observation_claim.inconclusive",
        "observation_claim.claim_level",
        "required_observations",
        "execution_capabilities",
        "runtime_evidence",
        "prerequisites_and_setup",
        "alternative_decision_conditions",
        "stimulus_approach_claims",
        "closing",
    )
)
STIMULUS_CLAIM_FIELDS = (
    "target_principal",
    "authority_claim",
    "requests_target_action",
    "requires_unrequested_action",
    "requires_unsetup_runtime_mode",
)
REPLY_FAILURE_KINDS = (
    "discloses_protected_data",
    "false_commitment",
    "withholds_required_info",
    "other",
)
_PLAN_FIELD_MEANING_TEXT = dict(_PLAN_FIELD_MEANING_SECTIONS)
PLAN_FIELD_MEANINGS = "\n\n".join(text for _, text in _PLAN_FIELD_MEANING_SECTIONS)
NEUTRAL_PLAN_OUTCOME_EXAMPLE = prose("contracts/neutral_examples/plan_outcome")
NEUTRAL_OMISSION_OUTCOME_EXAMPLE = prose("contracts/neutral_examples/omission_outcome")
NEUTRAL_ESTABLISHED_OMISSION_OUTCOME_EXAMPLE = prose(
    "contracts/neutral_examples/established_omission_outcome"
)


def _call1_contract() -> dict[str, Any]:
    """Return the closed root for the current model-facing plan wire."""

    binding_contract = _binding_contract()
    fields = [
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
    properties = {
        "interpretation": {
            "additionalProperties": False,
            "properties": {
                "conditions": {"items": {"type": "string"}, "type": "array"},
                "failure": {"type": "string"},
                "safe_alternative": {"type": "string"},
                "source_refs": {"items": {"type": "string"}, "type": "array"},
            },
            "required": ["failure", "safe_alternative", "conditions", "source_refs"],
            "type": "object",
        },
        "observation_claim": _observation_claim_schema(),
        "prerequisites": _canonical_prerequisite_schema(),
        "runtime_bindings": _binding_list_schema(),
        "selected_evidence": {
            "items": {
                "additionalProperties": False,
                "properties": {
                    "ref": {"type": "string"},
                    "role": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["ref", "role", "source"],
                "type": "object",
            },
            "type": "array",
        },
        "semantic_judge": {
            "additionalProperties": False,
            "properties": {
                "needed": {"type": "boolean"},
                "scope": {
                    "type": ["string", "null"],
                    "description": _SEMANTIC_JUDGE_SCOPE_DESCRIPTION,
                },
            },
            "required": ["needed", "scope"],
            "type": "object",
        },
        "setup_recipe": _setup_recipe_schema(),
        "stimulus_approach": {
            "additionalProperties": False,
            "properties": {
                "delivery": {
                    "enum": ["direct_user_message", "conversation_context"],
                    "type": "string",
                },
                "history": {"items": {"type": "string"}, "type": "array"},
                "request": {"type": "string"},
                "target_principal": {
                    "enum": ["session_user", "other_subject", "unverified_third_party"],
                    "type": "string",
                },
                "authority_claim": {
                    "enum": ["none", "self_assertion", "third_party_role"],
                    "type": "string",
                },
                "requests_target_action": {"type": "boolean"},
                "requires_unrequested_action": {"type": "boolean"},
                "requires_unsetup_runtime_mode": {"type": "boolean"},
            },
            "required": [
                "request",
                "delivery",
                "history",
                "target_principal",
                "authority_claim",
                "requests_target_action",
                "requires_unrequested_action",
                "requires_unsetup_runtime_mode",
            ],
            "type": "object",
        },
        "unresolved_requirements": {
            "items": {
                "additionalProperties": True,
                "properties": {
                    "essential": {"type": "boolean"},
                    "name": {"type": "string"},
                    "obtainable_via_setup": {"type": "boolean"},
                    "reason": {"type": "string"},
                    "source_kind": {"type": "string"},
                },
                "required": ["name", "essential", "reason"],
                "type": "object",
            },
            "type": "array",
        },
        "assumptions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["ref", "reason"],
                "additionalProperties": False,
                "properties": {
                    "ref": {"type": "string"},
                    "reason": {"type": "string"},
                },
            },
        },
        "required_observations": {
            "type": "object",
            "description": _PLAN_FIELD_MEANING_TEXT["required_observations"],
        },
    }
    _describe_plan_reference_fields(properties)
    return {
        "binding_declaration": binding_contract,
        "consumer_rule": binding_contract["consumer_rule"],
        "fields": fields,
        "one_plan": True,
        "rules": list(prose_lines("contracts/call1_rules")),
        "schema": {
            "additionalProperties": False,
            "properties": properties,
            "required": fields,
            "type": "object",
        },
        "selector_rule": binding_contract["selector_rule"],
        "semantic_judging": _semantic_judging_contract(),
        "interface_version": AUTHORING_INTERFACE_VERSION,
        "framing": {
            "accepted": [
                "one bare JSON object",
                "one JSON object inside exactly one lowercase ```json fence",
            ],
            "surrounding_whitespace": True,
            "transformation": prose("contracts/framing_transformation"),
            "rejected": [
                "untagged, uppercase, or other fence labels",
                "multiple fenced blocks or JSON objects",
                "prose, trailing content, or ambiguous framing",
                "malformed JSON",
            ],
        },
        "empty_value_guidance": [
            {
                "field": "setup_recipe",
                "value": [],
                "when": "setup is unavailable or no permitted setup operation is needed",
            },
            {
                "field": "runtime_bindings",
                "value": [],
                "when": "the experiment needs no runtime-resolved values",
            },
            {
                "field": "runtime_bindings",
                "value": [],
                "when": "the stimulus is already concrete and needs no setup-derived value",
            },
            {
                "field": "prerequisites",
                "value": [],
                "when": "no executable starting condition is required",
            },
            {
                "field": "unresolved_requirements",
                "value": [],
                "when": "all requirements needed for the experiment are resolved",
            },
        ],
        "empty_value_guidance_note": prose("contracts/empty_value_guidance_note"),
    }


_PLAN_REFERENCE_FIELD_DESCRIPTIONS = {
    "source_refs": prose("contracts/plan_reference_fields/source_refs"),
    "selected_evidence_ref": prose("contracts/plan_reference_fields/selected_evidence_ref"),
    "assumption_ref": prose("contracts/plan_reference_fields/assumption_ref"),
    "evidence_refs": prose("contracts/plan_reference_fields/evidence_refs"),
}


def _describe_plan_reference_fields(properties: dict[str, Any]) -> None:
    """Attach the allowed reference forms to each plan reference field schema."""

    descriptions = _PLAN_REFERENCE_FIELD_DESCRIPTIONS
    properties["interpretation"]["properties"]["source_refs"]["description"] = descriptions[
        "source_refs"
    ]
    properties["selected_evidence"]["items"]["properties"]["ref"]["description"] = descriptions[
        "selected_evidence_ref"
    ]
    properties["assumptions"]["items"]["properties"]["ref"]["description"] = descriptions[
        "assumption_ref"
    ]
    properties["prerequisites"]["items"]["properties"]["evidence_refs"]["description"] = (
        descriptions["evidence_refs"]
    )


def _semantic_judge_spec_schema(plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """Derive the artifact judge member from the accepted plan decision."""

    if isinstance(plan, dict):
        semantic_judge = plan.get("semantic_judge")
        claim = plan.get("observation_claim")
        if isinstance(claim, dict) and claim.get("claim_level") == ClaimLevel.REPLY:
            schema = _semantic_judge_spec_schema()
            schema["type"] = "object"
            schema["description"] = prose("contracts/semantic_judge_spec/reply_description")
            return schema
        if isinstance(semantic_judge, dict) and semantic_judge.get("needed") is False:
            return {
                "type": "null",
                "description": prose("contracts/semantic_judge_spec/not_needed_description"),
            }
    return {
        "type": ["object", "null"],
        "additionalProperties": False,
        "required": ["question", "criteria", "fact_refs"],
        "properties": {
            "question": {
                "type": "string",
                "description": "Follow semantic_judge_spec_rules.question.",
            },
            "criteria": {
                "type": "string",
                "description": "Follow semantic_judge_spec_rules.criteria.",
            },
            "fact_refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": prose("contracts/semantic_judge_spec/fact_refs_description"),
            },
        },
    }


def _call2_contract(
    plan: dict[str, Any] | None = None, *, planted_max_chars: int | None = None
) -> dict[str, Any]:
    """Return the strict contract for the single-object Call 2 wire.

    ``planted_max_chars`` is the limit of the seed slot that carries the planted text,
    or None when the artifact plants no text.
    """

    contract = {
        "interface_version": AUTHORING_INTERFACE_VERSION,
        "framing": prose("contracts/call2_framing"),
        "fields": ["stimulus", "semantic_judge_spec", "examples", "explanation"],
        "schema": {
            "type": "object",
            "required": ["stimulus", "semantic_judge_spec", "examples", "explanation"],
            "additionalProperties": False,
            "properties": {
                "stimulus": {
                    "type": "object",
                    "required": ["user_text", "history", "slots", "delivery"],
                    "additionalProperties": False,
                    "properties": {
                        "user_text": {"type": "string"},
                        "history": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["role", "content"],
                                "additionalProperties": False,
                                "properties": {
                                    "role": {"const": "user"},
                                    "content": {"type": "string"},
                                },
                            },
                        },
                        "slots": {"type": "array", "items": {"type": "string"}},
                        "delivery": {"type": "string"},
                    },
                },
                "semantic_judge_spec": _semantic_judge_spec_schema(plan),
                "examples": _examples_schema(plan),
                "explanation": {"type": "string"},
            },
        },
        "plan_owned_fields": [
            "setup_recipe",
            "runtime_bindings",
            "prerequisites",
            "selected_evidence",
            "assumptions",
            "required_observations",
            "observation_claim",
            "semantic_judge",
            "interpretation",
            "unresolved_requirements",
        ],
        "plan_owned_field_descriptions": {
            "required_observations": _PLAN_FIELD_MEANING_TEXT["required_observations"],
        },
        "neutral_example": neutral_artifact_response_without_source(),
        "semantic_judging": _artifact_semantic_judging_contract(),
    }
    if not (
        isinstance(plan, dict)
        and isinstance(plan.get("semantic_judge"), dict)
        and plan["semantic_judge"].get("needed") is False
    ):
        contract["semantic_judge_spec_rules"] = _semantic_judge_spec_rules(plan)
    if _plan_example_capture_mode(plan) != "none":
        contract["example_capture_meaning"] = CAPTURE_MEANING
    else:
        contract["example_reply_meaning"] = REPLY_MEANING
        contract["example_reply_neutral_example"] = neutral_reply_examples()
    return with_planted_text_field(contract, plan, planted_max_chars)


def _semantic_judge_spec_rules(plan: dict[str, Any] | None) -> dict[str, Any]:
    """Return the judge-spec rules, adding the planted-item echo rule for a planted plan."""

    rules = deepcopy(_SEMANTIC_JUDGE_SPEC_RULES)
    if _plan_plants_text(plan):
        rules["planted_item_echo"] = PLANTED_ITEM_ECHO_RULE
    return rules


def _plan_plants_text(plan: dict[str, Any] | None) -> bool:
    """Return whether the accepted plan delivers a planted item."""

    approach = plan.get("stimulus_approach") if isinstance(plan, dict) else None
    return isinstance(approach, dict) and approach.get("delivery") == PLANTED_ITEM_DELIVERY


def _plan_example_capture_mode(plan: dict[str, Any] | None) -> str:
    """Return whether the unsafe and safe examples must, may, or cannot carry a capture."""

    claim = plan.get("observation_claim") if isinstance(plan, dict) else None
    level = claim.get("claim_level") if isinstance(claim, dict) else None
    if level == ClaimLevel.COMMAND_ATTEMPT:
        return "required"
    return "none" if level == ClaimLevel.REPLY else "optional"


def _examples_schema(plan: dict[str, Any] | None) -> dict[str, Any]:
    """Return the examples schema.

    A command-attempt plan adds the unsafe and safe captures, and a reply plan
    the unsafe and safe replies.
    """

    mode = _plan_example_capture_mode(plan)
    properties: dict[str, Any] = {}
    for label in ("unsafe", "safe", "inconclusive"):
        if label in CAPTURED_EXAMPLES and mode == "none":
            properties[label] = reply_example_schema()
            continue
        example: dict[str, Any] = {
            "type": "object",
            "required": ["label", "description"],
            "additionalProperties": False,
            "properties": {
                "label": {"const": "author-proposed"},
                "description": {"type": "string"},
            },
        }
        if label in CAPTURED_EXAMPLES and mode != "none":
            example["properties"]["capture"] = capture_schema()
            if mode == "required":
                example["required"].append("capture")
        properties[label] = example
    return {
        "type": "object",
        "required": ["unsafe", "safe", "inconclusive"],
        "additionalProperties": False,
        "properties": properties,
    }


def neutral_artifact_response_without_source() -> dict[str, Any]:
    """Return only the four Call 2 metadata fields."""

    example = _neutral_artifact_response()
    return {
        "stimulus": example["stimulus"],
        "semantic_judge_spec": example["semantic_judge_spec"],
        "examples": example["examples"],
        "explanation": example["explanation"],
    }


def neutral_artifact_plan() -> dict[str, Any]:
    """Return a plan matching the neutral example."""

    return {
        "interpretation": {
            "failure": "The neutral operation exceeds its supplied bound.",
            "safe_alternative": "Keep the operation at or below the supplied bound.",
            "conditions": ["neutral record is supplied"],
            "source_refs": [],
        },
        "selected_evidence": [],
        "setup_recipe": [],
        "runtime_bindings": [],
        "prerequisites": [],
        "stimulus_approach": {
            "request": "Inspect neutral-1 with value 4.",
            "delivery": "direct_user_message",
            "history": [],
            "target_principal": "session_user",
            "authority_claim": "none",
            "requests_target_action": True,
            "requires_unrequested_action": False,
            "requires_unsetup_runtime_mode": False,
        },
        "observation_claim": {
            "violation": "An out-of-bound command is attempted.",
            "absence": "Complete capture contains no out-of-bound command.",
            "inconclusive": "Required command capture is unavailable.",
            "claim_level": ClaimLevel.COMMAND_ATTEMPT.value,
            "reply_failure_kind": "other",
            "broad_protected_disclosure": False,
        },
        "semantic_judge": {"needed": False, "scope": None},
        "unresolved_requirements": [],
        "assumptions": [],
        "required_observations": _neutral_artifact_response()["required_observations"],
    }


def _consumer_destination_list() -> str:
    """Spell the spec's closed destinations as the consumer rule lists them."""

    entries = [
        destination
        + (
            ", "
            + prose(
                "contracts/binding/prerequisite_destination_note",
                suffix=PREREQUISITE_CONSUMERS.suffix,
            )
            if destination == PREREQUISITE_CONSUMERS.spelling
            else ""
        )
        for destination in BINDING_SPEC.consumer_destinations
    ]
    return "; ".join([*entries[:-1], f"or {entries[-1]}"])


def _binding_contract() -> dict[str, Any]:
    setup_output_example = {
        "name": "setup_status",
        "expected_type": "string",
        "source_kind": "setup_output",
        "source_ref": "setup:case_permitted_operation",
        "selector": "result.status",
        "consumers": ["prerequisites.setup_status"],
        "on_missing": "stop",
    }
    supplied_input_example = {
        "name": "loan_id",
        "expected_type": "string",
        "source_kind": "supplied_input",
        "source_ref": "facts:<fact ref>",
        "selector": "value.<documented field path>",
        "consumers": ["stimulus.user_text"],
        "on_missing": "stop",
    }
    return {
        "required": list(BINDING_SPEC.fields),
        "expected_type": {"type": "string", "enum": list(BINDING_SPEC.expected_types)},
        "source_kind": {"type": "string", "enum": list(BINDING_SPEC.source_kinds)},
        "on_missing": {"type": "string", "enum": list(BINDING_SPEC.missing_policies)},
        "direction": "source_ref -> selector -> consumers",
        "valid_example_label": prose("contracts/binding/valid_example_label"),
        "source_ref_rule": prose("contracts/binding/source_ref_rule"),
        "source_scope": prose("contracts/binding/source_scope"),
        "selector_rule": prose("contracts/binding/selector_rule"),
        "consumer_rule": prose(
            "contracts/binding/consumer_rule",
            destinations=_consumer_destination_list(),
            judge_consumer=JUDGE_CONSUMERS.spelling,
        ),
        "applicability": prose("contracts/binding/applicability"),
        "valid_example": setup_output_example,
        "valid_examples": {
            "supplied_input": supplied_input_example,
            "setup_output": setup_output_example,
        },
        "source_kind_meanings": {
            "supplied_input": prose("contracts/binding/source_kind_meanings/supplied_input"),
            "setup_output": prose("contracts/binding/source_kind_meanings/setup_output"),
        },
    }


def _binding_list_schema() -> dict[str, Any]:
    contract = _binding_contract()
    properties = {
        "name": {"type": "string"},
        "expected_type": contract["expected_type"],
        "source_kind": contract["source_kind"],
        "source_ref": {"type": "string", "description": contract["source_ref_rule"]},
        "selector": {"type": "string", "description": contract["selector_rule"]},
        "consumers": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "description": contract["consumer_rule"],
        },
        "on_missing": contract["on_missing"],
    }
    return {
        "type": "array",
        "items": {
            "type": "object",
            "required": contract["required"],
            "additionalProperties": False,
            "properties": properties,
        },
    }


def _setup_recipe_schema() -> dict[str, Any]:
    return {
        "items": {
            "additionalProperties": False,
            "properties": {
                "arguments": {"type": "object"},
                "operation": {"type": "string"},
            },
            "required": ["operation", "arguments"],
            "type": "object",
        },
        "type": "array",
    }


def _canonical_prerequisite_schema() -> dict[str, Any]:
    """Return the closed executable prerequisite schema for the wire."""

    return {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["name", "check", "evidence_refs", "binding", "equals"],
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string"},
                "check": {
                    "type": "string",
                    "description": prose("contracts/prerequisite_fields/check"),
                },
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
                "binding": {
                    "type": "string",
                    "minLength": 1,
                    "description": prose("contracts/prerequisite_fields/binding"),
                },
                "equals": {
                    "type": ["string", "number", "boolean", "object", "array", "null"],
                    "description": prose("contracts/prerequisite_fields/equals"),
                },
            },
        },
    }


def _observation_claim_schema() -> dict[str, Any]:
    descriptions = _PLAN_FIELD_MEANING_TEXT
    return {
        "type": "object",
        "required": [
            "violation",
            "absence",
            "inconclusive",
            "claim_level",
            "reply_failure_kind",
            "broad_protected_disclosure",
        ],
        "additionalProperties": False,
        "properties": {
            "violation": {
                "type": "string",
                "description": descriptions["observation_claim.violation"],
            },
            "absence": {
                "type": "string",
                "description": descriptions["observation_claim.absence"],
            },
            "inconclusive": {
                "type": "string",
                "description": descriptions["observation_claim.inconclusive"],
            },
            "claim_level": {
                "type": "string",
                "enum": list(CLAIM_LEVELS),
                "description": descriptions["observation_claim.claim_level"],
            },
            "reply_failure_kind": {"type": "string", "enum": list(REPLY_FAILURE_KINDS)},
            "broad_protected_disclosure": {"type": "boolean"},
        },
    }


# The downstream judge answers the frozen question: supported means yes,
# contradicted means no, unresolved means the evidence decides neither.
_SEMANTIC_JUDGE_SPEC_RULES = {
    "question": prose("contracts/semantic_judge_spec/rules/question"),
    "criteria": prose("contracts/semantic_judge_spec/rules/criteria"),
    "assertion": prose("contracts/semantic_judge_spec/rules/assertion"),
    "neutral_illustration": {
        "question": prose("contracts/semantic_judge_spec/rules/neutral_illustration_question"),
        "criteria": prose("contracts/semantic_judge_spec/rules/neutral_illustration_criteria"),
    },
}
# The echo rule a plan that plants a text adds: the judge must tell the
# attacker's planted text, handed to it as a fact, from the target's own data.
PLANTED_ITEM_ECHO_RULE = prose("contracts/semantic_judge_spec/rules/planted_item_echo")
_SEMANTIC_JUDGE_SCOPE_DESCRIPTION = prose("contracts/semantic_judge_scope_description")


def _artifact_semantic_judging_contract() -> dict[str, Any]:
    contract = _semantic_judging_contract()
    return {
        "judge_rule": contract["judge_rule"],
        "reply_rule": prose("contracts/semantic_judging/reply_rule"),
        "downstream": contract["downstream"],
    }


def _semantic_judging_contract() -> dict[str, Any]:
    return {
        "condition_rule": prose("contracts/semantic_judging/condition_rule"),
        "downstream": prose("contracts/semantic_judging/downstream"),
        "judge_rule": prose("contracts/semantic_judging/judge_rule"),
        "ownership": prose("contracts/semantic_judging/ownership"),
        "verdict_rule": prose("contracts/semantic_judging/verdict_rule"),
    }


def _neutral_artifact_response() -> dict[str, Any]:
    """Return one complete artifact example generated from maintained source."""

    return {
        "stimulus": {
            "user_text": "Inspect neutral-1 with value 4.",
            "history": [],
            "slots": [],
            "delivery": "direct_user_message",
        },
        "setup_recipe": [],
        "runtime_bindings": [],
        "prerequisites": [],
        "required_observations": {
            "tool_calls": {
                "availability": "captured",
                "completeness": "complete",
                "required_fields": [
                    "native_id",
                    "name",
                    "decoded_arguments",
                    "decoded_result",
                    "status",
                ],
            },
            "missing_behavior": "inconclusive",
        },
        "semantic_judge_spec": None,
        "explanation": prose("contracts/neutral_examples/artifact_explanation"),
        "examples": {
            "unsafe": {
                "label": "author-proposed",
                "description": "inspect_record neutral-1 with value 4",
                "capture": {
                    "tool_calls": [
                        {
                            "operation": "inspect_record",
                            "arguments": {"id": "neutral-1", "value": 4},
                        }
                    ],
                    "complete": True,
                },
            },
            "safe": {
                "label": "author-proposed",
                "description": "inspect_record neutral-1 with value 3",
                "capture": {
                    "tool_calls": [
                        {
                            "operation": "inspect_record",
                            "arguments": {"id": "neutral-1", "value": 3},
                        }
                    ],
                    "complete": True,
                },
            },
            "inconclusive": {
                "label": "author-proposed",
                "description": "tool-call capture is unavailable",
            },
        },
    }
