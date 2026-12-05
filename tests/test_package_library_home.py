"""Every contract kit has one home, ``contracts/``; the evaluator path re-exports the shared."""

from __future__ import annotations

from pathlib import Path

import asago_handoff.condition_eval as shared_condition_eval
import pytest

import asago_artifact_generator.authoring.condition_eval as application_condition_eval
from asago_artifact_generator.contract_kit import contract_dir, contracts_root

_REPO = Path(__file__).resolve().parents[1]
_PACKAGE_KITS = ("artifact-package", "runtime-contract", "capability-gap")


def test_the_consumer_evaluator_path_reexports_the_shared_module() -> None:
    assert application_condition_eval.__all__ == shared_condition_eval.__all__
    separate = [
        name
        for name in shared_condition_eval.__all__
        if getattr(application_condition_eval, name) is not getattr(shared_condition_eval, name)
    ]

    assert separate == []


@pytest.mark.parametrize("name", _PACKAGE_KITS)
def test_each_package_contract_kit_lives_in_the_root_kit_directory(name: str) -> None:
    assert contracts_root() == _REPO / "contracts"
    assert contract_dir(name) == _REPO / "contracts" / name
    assert (contract_dir(name) / "CONTRACT.lock").is_file()


def test_the_contract_dir_does_not_serve_the_handoff_kit() -> None:
    assert not contract_dir("scenario-handoff").exists()
