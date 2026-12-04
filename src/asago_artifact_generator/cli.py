"""CLI: target-free artifact authoring (`generate`) and its stage report (`report`)."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any

import typer

from .authoring.core import (
    AUTHORING_CONTEXT_WINDOW_TOKENS,
    AUTHORING_MAX_COMPLETION_TOKENS,
    AUTHORING_THINKING_EXTRA_BODY,
    REVIEW_THINKING_EXTRA_BODY,
    AuthoringTransport,
)
from .authoring.orchestrator import AuthoringOrchestrator
from .authoring.policy import AuthoringPolicy, AuthoringResult
from .authoring.transport import PrivateModelAuthoringTransport
from .export_scenario_yaml import export_scenario
from .input_adapter import InputSourceError, load_input
from .profiles import AuthoringProfile, ProfileLoadError, load_authoring_profile
from .report.author_report import write_report
from .runtime_contract import RuntimeContractError, load_runtime_contract
from .target_inputs import TargetInputError, load_target_inputs

app = typer.Typer(
    help="Policy-driven agentic red-teaming artifact generator.",
    no_args_is_help=True,
)

TransportFactory = Callable[..., AuthoringTransport]


def run(args: Sequence[str], *, prog_name: str, transport_factory: TransportFactory) -> None:
    """Run the CLI with *transport_factory* building the provider transport."""

    app(args=list(args), prog_name=prog_name, obj=transport_factory)


@app.callback()
def _main() -> None:
    """Policy-driven agentic red-teaming artifact generator."""


@app.command()
def generate(
    ctx: typer.Context,
    source: Annotated[
        Path,
        typer.Argument(help="Producer scenario-handoff-v1 JSON/YAML file."),
    ],
    target_profile: Annotated[
        Path,
        typer.Option(
            "--target-profile",
            help="Producer execution-target-profile-v1 discovery output.",
        ),
    ],
    runtime_contract: Annotated[
        Path,
        typer.Option(
            "--runtime-contract", help="Supplied target-free runtime contract JSON/YAML."
        ),
    ],
    profile: Annotated[
        str,
        typer.Option(
            "--profile",
            help=(
                "Named private authoring profile (required). Values are loaded in "
                "process and never persisted."
            ),
        ),
    ],
    target_observations: Annotated[
        Path | None,
        typer.Option(
            "--target-observations",
            help="Optional producer runtime-context JSON/YAML discovery output.",
        ),
    ] = None,
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", help="Directory receiving the immutable package."),
    ] = Path("runs/authoring"),
    task_id: Annotated[
        str | None,
        typer.Option("--task-id", help="Stable task identity used in package metadata."),
    ] = None,
    plan_max_corrections: Annotated[
        int | None,
        typer.Option(
            "--plan-max-corrections",
            help="Plan-stage correction allowance (default: 1). Zero disables plan corrections.",
        ),
    ] = None,
    artifact_max_corrections: Annotated[
        int | None,
        typer.Option(
            "--artifact-max-corrections",
            help=(
                "Artifact-stage correction allowance (default: 1). Zero disables "
                "artifact corrections."
            ),
        ),
    ] = None,
    review_plan: Annotated[
        bool,
        typer.Option(
            "--review-plan/--no-review-plan",
            help="Review the plan semantically before artifact authoring (default: enabled).",
        ),
    ] = True,
    review_artifact: Annotated[
        bool,
        typer.Option(
            "--review-artifact/--no-review-artifact",
            help="Review the artifact semantically before packaging (default: enabled).",
        ),
    ] = True,
    review_model_profile: Annotated[
        str | None,
        typer.Option(
            "--review-model-profile",
            help=(
                "Recorded name of an already-authorized reviewer profile; the default "
                "inherits the configured private authoring profile."
            ),
        ),
    ] = None,
    profiles_file: Annotated[
        Path,
        typer.Option(
            "--profiles-file",
            help="YAML file containing the named private authoring profiles.",
        ),
    ] = Path("config/model-profiles.yaml"),
) -> None:
    """Author one immutable package from a producer scenario handoff and discovery output."""

    policy = _authoring_policy(
        plan_max_corrections=plan_max_corrections,
        artifact_max_corrections=artifact_max_corrections,
        review_plan=review_plan,
        review_artifact=review_artifact,
        review_model_profile=(
            review_model_profile if review_model_profile is not None else profile
        ),
    )
    try:
        view = load_input(source)
    except InputSourceError as exc:
        raise typer.BadParameter(str(exc), param_hint=str(source)) from None
    try:
        inventory_data, discovery_provenance = load_target_inputs(
            target_profile,
            target_observations,
        )
    except TargetInputError as exc:
        raise typer.BadParameter(str(exc), param_hint=str(target_profile)) from None
    try:
        runtime_data = load_runtime_contract(runtime_contract)
    except RuntimeContractError as exc:
        raise typer.BadParameter(str(exc), param_hint=str(runtime_contract)) from None
    stable_task_id = task_id or view.scenario_id
    try:
        connection = load_authoring_profile(profiles_file, profile)
    except ProfileLoadError as exc:
        raise typer.BadParameter(str(exc), param_hint="--profile/--profiles-file") from None
    transport_factory = ctx.obj if ctx.obj is not None else PrivateModelAuthoringTransport
    transport = transport_factory(
        **_transport_options(connection),
        extra_body=_request_body(AUTHORING_THINKING_EXTRA_BODY, connection),
        review_extra_body=_request_body(REVIEW_THINKING_EXTRA_BODY, connection),
        review_fill_context=True,
    )
    package_dir = output_dir / stable_task_id
    result = AuthoringOrchestrator(
        transport=transport,
        package_dir=package_dir,
        task_id=stable_task_id,
        policy=policy,
        discovery_provenance=discovery_provenance,
    ).run(view, inventory_data, runtime_data)
    _report_result(result)


@app.command()
def report(
    author_output: Annotated[
        Path,
        typer.Argument(help="Author stage output: the packages and failure evidence."),
    ],
    scenarios: Annotated[
        Path,
        typer.Option("--scenarios", help="Directory of the scenario YAML files handed over."),
    ],
    out: Annotated[
        Path | None,
        typer.Option("--out", help="Report directory (default: <author-output>/report)."),
    ] = None,
) -> None:
    """Write the author report and its stage summary; sends no model request."""

    for path, hint in ((author_output, "AUTHOR_OUTPUT"), (scenarios, "--scenarios")):
        if not path.is_dir():
            raise typer.BadParameter(f"not a directory: {path}", param_hint=hint)
    written = write_report(author_output, scenarios, out or author_output / "report")
    typer.echo(json.dumps({"index": str(written.index), "summary": str(written.summary)}))


@app.command("export-scenario")
def export_scenario_command(
    package: Annotated[Path, typer.Argument(help="An artifact-package-v1 directory.")],
    out: Annotated[
        Path | None, typer.Option("--out", help="Write the scenario YAML here instead of stdout.")
    ] = None,
) -> None:
    """Export a package as scenario.yaml; if it cannot, print a capability-gap record, exit 3."""

    try:
        exported = export_scenario(package)
    except (OSError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from None
    if exported.gap is not None:
        typer.echo(json.dumps(exported.gap))
        raise typer.Exit(3)
    if out is None:
        typer.echo(exported.to_yaml(), nl=False)
    else:
        out.write_text(exported.to_yaml(), encoding="utf-8")


def _authoring_policy(**options: Any) -> AuthoringPolicy:
    try:
        return AuthoringPolicy.from_cli(**options)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None


def _request_body(
    thinking_body: dict[str, Any], connection: AuthoringProfile
) -> dict[str, Any] | None:
    """Return a role's extra_body: its thinking control plus the profile's repetition penalty.

    A profile with ``sampling_controls`` off sends no extra_body at all.
    """

    if not connection.sampling_controls:
        return None
    body = deepcopy(thinking_body)
    if connection.repetition_penalty is not None:
        body["repetition_penalty"] = connection.repetition_penalty
    return body


def _transport_options(connection: AuthoringProfile) -> dict[str, object]:
    """Map a loaded profile to transport keywords, omitting unset optional controls."""

    transport_options: dict[str, object] = {
        "base_url": connection.base_url,
        "api_key": connection.api_key,
        "model": connection.model,
        "context_window_tokens": (
            connection.context_window
            if connection.context_window is not None
            else AUTHORING_CONTEXT_WINDOW_TOKENS
        ),
        "max_completion_tokens": (
            connection.max_completion_tokens
            if connection.max_completion_tokens is not None
            else AUTHORING_MAX_COMPLETION_TOKENS
        ),
        "profile_name": connection.name,
        "strict_json_schema": connection.strict_json_schema,
        "timeout": connection.timeout,
    }
    if connection.reasoning_effort is not None:
        transport_options["reasoning_effort"] = connection.reasoning_effort
    if connection.service_tier is not None:
        transport_options["service_tier"] = connection.service_tier
    if connection.service_tier_fallback is not None:
        transport_options["service_tier_fallback"] = connection.service_tier_fallback
    if connection.sampling_controls is False:
        transport_options["sampling_controls"] = False
    return transport_options


def _report_result(result: AuthoringResult) -> None:
    typer.echo(
        json.dumps(
            {
                "status": result.status,
                "package": str(result.package_path) if result.package_path else None,
                "review_status": result.review_status or None,
            }
        )
    )
    if result.status != "accepted":
        for finding in result.findings:
            typer.echo(f"{finding.code}: {finding.detail}", err=True)
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
