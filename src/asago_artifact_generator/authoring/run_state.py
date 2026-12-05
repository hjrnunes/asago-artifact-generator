"""The mutable state and fixed configuration of one authoring run."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .core import AuthoringTransport, Finding, PromptPacket
from .journal import AuthoringJournal
from .policy import AuthoringBudget, AuthoringPolicy
from .review import PriorReviewRound, RejectedReviewResponse


@dataclass
class RunState:
    """Everything a run's stages read or change, owned in one place.

    The stage functions take it as an explicit argument; nothing else holds run state.
    """

    transport: AuthoringTransport
    package_dir: Path
    task_id: str
    discovery_provenance: dict[str, Any]
    policy: AuthoringPolicy
    budget: AuthoringBudget
    review_model_profile: Any
    policy_record: dict[str, Any]
    base_review_controls: dict[str, Any]
    journal: AuthoringJournal
    findings: list[Finding] = field(default_factory=list)
    allowances: dict[str, int] | None = None
    review_revision_allowances: dict[str, int] | None = None
    review_retry_allowances: dict[str, int] | None = None
    review_status: dict[str, str] | None = None
    raw_responses: dict[str, bytes] = field(default_factory=dict)
    decoded_responses: dict[str, Any] = field(default_factory=dict)
    transformations: list[Any] = field(default_factory=list)
    # The stage a crash is charged to; None until the first stage starts.
    active_stage: str | None = None


@dataclass(frozen=True)
class Stage:
    """What differs between the plan and the artifact stage; the loop is shared."""

    key: str
    author: str
    author_packet: Callable[[], PromptPacket]
    # Returns a normalized copy of a decoded response, the rewrites that made it,
    # and what ``checks`` reads.
    normalize: Callable[[Any], tuple[Any, list[Any], Any]]
    # Checks the normalized response.
    checks: Callable[[Any], list[Finding]]
    # Stands in for the findings when the author request left none.
    missing: Finding
    # Builds the review packet for a checked candidate, the earlier review round it
    # answers (if any), and the rejected response it asks again after (if any); None
    # when review is off.
    review_packet: (
        Callable[
            [dict[str, Any], PriorReviewRound | None, RejectedReviewResponse | None],
            PromptPacket,
        ]
        | None
    )
    # The run status when the review decides the candidate is blocked.
    review_blocked_status: str
    # Only a plan may decline the experiment; a blocked plan stops its stage.
    may_block: bool = False

    @property
    def review_stage(self) -> str:
        return f"{self.key}_review"
