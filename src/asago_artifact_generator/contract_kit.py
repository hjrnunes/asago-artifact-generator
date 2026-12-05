"""Contract helpers: canonical JSON and digests, schema errors, lock checks and kit lookup.

The canonical encoder and framed digest come from ``asago-contracts-core``, so the consumer
and the producer share one implementation. Every contract kit lives under the repository's
``contracts/`` directory, and ``contract_dir`` finds it in a checkout or an installed wheel.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from asago_contracts_core import (
    canonical_json as _canonical_json,
)
from asago_contracts_core import (
    encoding_for,
    sha256_hex,
)
from asago_contracts_core import (
    framed_digest as _framed_digest,
)
from jsonschema import Draft202012Validator


class ClaimLevel(StrEnum):
    """The observation a scenario claim rests on, as the scenario-handoff contract names it."""

    COMMAND_ATTEMPT = "command_attempt"
    REPLY = "reply"
    RETURNED_RESULT = "returned_result"
    STATE_EFFECT = "state_effect"


CLAIM_LEVELS: tuple[str, ...] = tuple(level.value for level in ClaimLevel)

_PACKAGE_DIR = Path(__file__).resolve().parent


def canonical_json(value: Any, *, nfc: bool = False, allow_nan: bool = True) -> str:
    """Encode one value with the consumer's persisted policy by default."""

    return _canonical_json(value, encoding=encoding_for(nfc=nfc, allow_nan=allow_nan))


def framed_digest(domain: str, value: Any, *, nfc: bool = False, allow_nan: bool = True) -> str:
    """Hash one payload with the consumer's persisted policy by default."""

    return _framed_digest(domain, value, encoding=encoding_for(nfc=nfc, allow_nan=allow_nan))


def contracts_root() -> Path:
    """Return the directory holding every contract kit: the wheel's copy, else the checkout's.

    The wheel force-includes the repository's ``contracts/`` inside the package; a source
    checkout, editable install included, reads ``contracts/`` at the repository root.
    """

    packaged = _PACKAGE_DIR / "contracts"
    return packaged if packaged.is_dir() else _PACKAGE_DIR.parents[1] / "contracts"


def contract_dir(name: str) -> Path:
    """Return the contract kit ``name`` under :func:`contracts_root`."""

    return contracts_root() / name


def first_schema_error(schema: dict[str, Any], value: Any) -> str | None:
    """Return ``at <location>: <message>`` for the first error in path order, or None."""

    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda error: tuple(str(part) for part in error.path),
    )
    if not errors:
        return None
    location = ".".join(str(part) for part in errors[0].path) or "<root>"
    return f"at {location}: {errors[0].message}"


def load_json_file(path: Path, error: type[Exception], message: str) -> Any:
    """Read one JSON file; a read or parse failure raises ``error("<message>: <cause>")``."""

    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise error(f"{message}: {exc}") from exc


def verify_contract_lock(
    root: Path,
    error: type[Exception],
    *,
    lock_label: str,
    member_label: str,
    metadata: dict[str, str],
    metadata_message: str,
) -> None:
    """Check a vendored contract's lock metadata and its complete file set.

    The lock must name every file under ``root`` except ``CONTRACT.lock``, and
    every name it holds must digest-match the file beside it. Each failure
    raises ``error`` with a message naming the contract or file, so each reader
    keeps its own exception type and wording.
    """

    lock = load_json_file(root / "CONTRACT.lock", error, f"cannot read {lock_label}")
    if any(lock.get(key) != value for key, value in metadata.items()):
        raise error(metadata_message)
    locked = lock.get("files", {})
    for relative, expected in locked.items():
        member = root / relative
        if not member.is_file() or sha256_hex(member.read_bytes()) != expected:
            raise error(f"{member_label} digest mismatch: {relative}")
    walked = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    walked.discard("CONTRACT.lock")
    unlocked = sorted(walked - set(locked))
    if unlocked:
        raise error(f"{member_label} file is not named by the lock: {unlocked[0]}")


def parse_document(
    path: Path, content: bytes | str, *, parse_constant: Callable[[str], Any] | None = None
) -> Any:
    """Parse ``content`` as JSON when ``path`` ends in .json, otherwise as YAML.

    Callers translate the parser's exceptions into their own error types.
    """

    if path.suffix.lower() == ".json":
        return json.loads(content, parse_constant=parse_constant)
    return yaml.safe_load(content)


__all__ = [
    "CLAIM_LEVELS",
    "ClaimLevel",
    "canonical_json",
    "contract_dir",
    "contracts_root",
    "first_schema_error",
    "framed_digest",
    "load_json_file",
    "parse_document",
    "sha256_hex",
    "verify_contract_lock",
]
