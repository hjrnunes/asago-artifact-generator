"""Verbatim record of every physical Stage 4 provider request.

The module is data in, data out: frozen records, pure builders and a pure
serializer.  :class:`ProviderCallLog` is the one effectful piece: an
append-only JSONL sink that the transport boundary feeds, one line per
physical request, so a crashed or failed run still keeps every prompt it sent.
Nothing here stores credentials, endpoints or auth headers.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

RECORD_KIND = "provider-call-record-v1"
OUTCOME_SUCCESS = "success"
OUTCOME_ERROR = "error"
_REDACTED_KEYS = frozenset(
    {"api_key", "base_url", "extra_headers", "headers", "authorization", "endpoint", "url"}
)
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_BEARER = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_REDACTION = "<redacted>"


@dataclass(frozen=True)
class ProviderCallIdentity:
    task_id: str | None
    scenario_id: str | None
    stage: str
    attempt_number: int
    attempt_reason: str


@dataclass(frozen=True)
class ProviderCallRequest:
    model: str
    messages: tuple[dict[str, str], ...]
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ProviderCallResponse:
    id: str | None
    model: str | None
    finish_reason: str | None
    usage: dict[str, Any] | None
    content: str | None
    reasoning: str | None


@dataclass(frozen=True)
class ProviderCallError:
    type: str
    message: str
    status_code: int | None


@dataclass(frozen=True)
class ProviderCallRecord:
    kind: str
    sequence: int
    identity: ProviderCallIdentity
    request: ProviderCallRequest
    request_sha256: str
    outcome: str
    response: ProviderCallResponse | None
    error: ProviderCallError | None
    timestamp: str
    duration_ms: int


def sanitize_parameters(value: Any) -> Any:
    """Return a copy of *value* without any key in ``_REDACTED_KEYS`` (case-insensitive)."""

    if isinstance(value, Mapping):
        return {
            str(key): sanitize_parameters(item)
            for key, item in value.items()
            if str(key).lower() not in _REDACTED_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_parameters(item) for item in value]
    return value


def scrub_text(text: str) -> str:
    """Replace URLs and bearer tokens in provider error text."""

    return _BEARER.sub(_REDACTION, _URL.sub(_REDACTION, text))


def request_digest(
    messages: Iterable[Mapping[str, str]], model: str, parameters: Mapping[str, Any]
) -> str:
    """Return the SHA-256 of the canonical JSON of the sanitized request."""

    document = {
        "model": model,
        "messages": [dict(message) for message in messages],
        "parameters": sanitize_parameters(parameters),
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_request(
    model: str, messages: Iterable[Mapping[str, Any]], parameters: Mapping[str, Any]
) -> ProviderCallRequest:
    return ProviderCallRequest(
        model=model,
        messages=tuple({"role": str(m["role"]), "content": m["content"]} for m in messages),
        parameters=sanitize_parameters(parameters),
    )


def _record(
    *,
    identity: ProviderCallIdentity,
    request: ProviderCallRequest,
    outcome: str,
    response: ProviderCallResponse | None,
    error: ProviderCallError | None,
    timestamp: str,
    duration_ms: int,
    sequence: int,
) -> ProviderCallRecord:
    return ProviderCallRecord(
        kind=RECORD_KIND,
        sequence=sequence,
        identity=identity,
        request=request,
        request_sha256=request_digest(request.messages, request.model, request.parameters),
        outcome=outcome,
        response=response,
        error=error,
        timestamp=timestamp,
        duration_ms=duration_ms,
    )


def build_success_record(
    *,
    identity: ProviderCallIdentity,
    request: ProviderCallRequest,
    response: ProviderCallResponse,
    timestamp: str,
    duration_ms: int,
    sequence: int = 0,
) -> ProviderCallRecord:
    return _record(
        identity=identity,
        request=request,
        outcome=OUTCOME_SUCCESS,
        response=response,
        error=None,
        timestamp=timestamp,
        duration_ms=duration_ms,
        sequence=sequence,
    )


def build_error_record(
    *,
    identity: ProviderCallIdentity,
    request: ProviderCallRequest,
    error: BaseException,
    timestamp: str,
    duration_ms: int,
    sequence: int = 0,
) -> ProviderCallRecord:
    status = getattr(error, "status_code", None)
    captured = ProviderCallError(
        type=type(error).__name__,
        message=scrub_text(str(error)),
        status_code=status if isinstance(status, int) else None,
    )
    return _record(
        identity=identity,
        request=request,
        outcome=OUTCOME_ERROR,
        response=None,
        error=captured,
        timestamp=timestamp,
        duration_ms=duration_ms,
        sequence=sequence,
    )


def serialize_record(record: ProviderCallRecord) -> str:
    """Return the record as one JSON line (no trailing newline)."""

    return json.dumps(asdict(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def provider_calls_path(package_dir: str | Path) -> Path:
    """Return the task's log path, named like the sibling ``<task>.failure-evidence.json``."""

    package_dir = Path(package_dir)
    return package_dir.with_name(f"{package_dir.name}.provider-calls.jsonl")


class ProviderCallLog:
    """Append-only JSONL sink; the file appears on the first write.

    The log stamps the run's task and scenario ids and a per-run sequence on
    each record it receives, then writes and flushes one line.
    """

    def __init__(
        self, path: str | Path, *, task_id: str | None = None, scenario_id: str | None = None
    ) -> None:
        self.path = Path(path)
        self._task_id = task_id
        self._scenario_id = scenario_id
        self._lock = threading.Lock()
        self._sequence = 0

    def truncate(self) -> None:
        """Remove a log left by an earlier run of the same task."""

        with self._lock:
            self._sequence = 0
            self.path.unlink(missing_ok=True)

    def __call__(self, record: ProviderCallRecord) -> None:
        self.append(record)

    def append(self, record: ProviderCallRecord) -> None:
        with self._lock:
            self._sequence += 1
            stamped = replace(
                record,
                sequence=self._sequence,
                identity=replace(
                    record.identity, task_id=self._task_id, scenario_id=self._scenario_id
                ),
            )
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(serialize_record(stamped) + "\n")
                handle.flush()
