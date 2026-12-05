"""Author a stage response, decode it and run its deterministic checks."""

from __future__ import annotations

import time
from typing import Any

from .core import (
    Finding,
    FramingError,
    PromptPacket,
)
from .dispatch import dispatch, record_dispatch_failure
from .journal import (
    DecodedOutputRecorded,
    LedgerFindingsRecorded,
    ParseFailed,
    ValidationPassed,
)
from .response_decode import (
    _decode_stage_response,
    _response_parts,
)
from .run_record import (
    checks_skipped,
    record_candidate_digest,
    record_failures,
    record_transformation,
    record_validation_transformations,
)
from .run_state import RunState, Stage
from .transitions import (
    correction_checks_not_run,
    secret_in,
    staged,
)


def author(
    run: RunState, packet: PromptPacket, stage: Stage
) -> tuple[dict[str, Any] | None, list[Finding], bytes]:
    """Dispatch one stage author request and check its response.

    The returned candidate is None while findings remain.
    """

    started = time.monotonic()
    try:
        response = dispatch(run, packet)
    except Exception as exc:
        return None, [record_dispatch_failure(run, exc, packet, started)], b""
    # ``_dispatch`` already journaled the response on its dispatch.
    raw = _response_parts(response)[0]
    run.raw_responses[packet.stage] = raw
    run.journal.flush()
    checked = decode_and_check(run, raw, stage, correction=False)
    assert checked is not None
    return (*checked, raw)


def decode_and_check(
    run: RunState, raw: bytes, stage: Stage, *, correction: bool
) -> tuple[dict[str, Any] | None, list[Finding]] | None:
    """Decode one author or correction response of ``stage``, normalize it once, and check it.

    Return the normalized candidate (None while findings remain) and the
    recorded findings.  A correction that fails to decode or carries a
    secret returns None: its stage stops.  The two paths differ in finding
    codes and journal events; both are part of the failure evidence.
    """

    author_stage = stage.author
    try:
        decoded, transformation = _decode_stage_response(author_stage, raw)
    except (FramingError, UnicodeDecodeError) as exc:
        findings = reject_undecodable(run, exc, author_stage, correction=correction)
        return None if correction else (None, findings)
    if transformation:
        record_transformation(run, transformation)
    secret = record_decoded(run, decoded, author_stage, correction=correction)
    if secret is not None:
        return None if correction else (None, [secret])
    candidate, changes, checked = stage.normalize(decoded)
    record_normalized(run, candidate, author_stage, correction=correction)
    record_validation_transformations(run, changes)
    findings = stage.checks(checked)
    if findings:
        reject(run, findings, LedgerFindingsRecorded("findings", tuple(findings)))
        return None, findings
    run.journal.append(ValidationPassed())
    run.journal.flush()
    return candidate, []


def reject_undecodable(
    run: RunState, exc: FramingError | UnicodeDecodeError, author_stage: str, *, correction: bool
) -> list[Finding]:
    """Record a response that did not decode and return its findings."""

    checks_not_run = checks_skipped(correction_checks_not_run(author_stage))
    if isinstance(exc, FramingError):
        findings = [staged(finding) for finding in exc.findings]
        reject(
            run,
            findings,
            LedgerFindingsRecorded("framing_findings", tuple(findings)),
            checks_not_run,
        )
        return findings
    if correction:
        finding = staged(Finding("correction_failed", str(exc), author_stage))
        reject(
            run,
            [finding],
            LedgerFindingsRecorded("findings", (finding,)),
            ParseFailed(str(exc)),
            checks_not_run,
        )
        return [finding]
    finding = staged(Finding("response_parse_error", str(exc), author_stage))
    reject(run, [finding], ParseFailed(str(exc)), checks_not_run)
    return [finding]


def record_decoded(
    run: RunState, decoded: dict[str, Any], author_stage: str, *, correction: bool
) -> Finding | None:
    """Record a decoded response; return the finding that rejects it for a secret.

    A correction is rejected before its decoded output is recorded; an
    author response after.
    """

    secret = secret_in(decoded)
    if correction:
        if secret is not None:
            finding = staged(Finding("correction_failed", secret, author_stage))
            reject(run, [finding], LedgerFindingsRecorded("findings", (finding,)))
            return finding
        run.decoded_responses[f"correction-{author_stage}"] = decoded
        run.journal.append(DecodedOutputRecorded(decoded, on_ledger=False))
        record_candidate_digest(run, decoded)
        run.journal.flush()
        return None
    run.decoded_responses[author_stage] = decoded
    run.journal.append(DecodedOutputRecorded(decoded, on_ledger=True))
    record_candidate_digest(run, decoded)
    if secret is None:
        return None
    finding = staged(Finding("secret_in_response", secret, author_stage))
    reject(run, [finding])
    return finding


def record_normalized(
    run: RunState, candidate: dict[str, Any], author_stage: str, *, correction: bool
) -> None:
    """Record the normalized candidate as the decoded output of the current dispatch.

    The candidate digest stays the digest of the response as decoded.
    """

    key = f"correction-{author_stage}" if correction else author_stage
    run.decoded_responses[key] = candidate
    run.journal.append(DecodedOutputRecorded(candidate, on_ledger=not correction))


def reject(run: RunState, findings: list[Finding], *events: Any) -> None:
    """Record the findings that reject a response, after the events that explain them."""

    run.findings.extend(findings)
    run.journal.append(*events)
    record_failures(run, findings)
