#!/usr/bin/env python3
"""Aggregate candidate gate for the bounded proposed M4D runtime profile."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from flrh_kernel.canonical import canonical_bytes
from m4d_fixtures import frozen_composition_identity
from m4d_verifier import verify_m4d_evidence
from run_m4d_replay import run_outer_closure


EXPECTED_OWNED = [
    "docs/M4D_OUTER_CLOSURE.md",
    "fixtures/m4d/cases.json",
    "research/EXTERNAL_DURABLE_RUNTIME_COMPARISON_2026-08-11.md",
    "scripts/m4d_fixtures.py",
    "scripts/m4d_verifier.py",
    "scripts/run_m4d_replay.py",
    "scripts/validate_m4d.py",
    "spec/m4d-manifest.v1.json",
    "spec/m4d-outer-closure-contract.v1.json",
    "spec/schema/m4d-fixtures.v1.schema.json",
    "spec/schema/m4d-manifest.v1.schema.json",
    "spec/schema/m4d-outer-closure-contract.v1.schema.json",
    "src/flrh_control/__init__.py",
    "src/flrh_control/control.py",
    "src/flrh_runtime_candidate/__init__.py",
    "src/flrh_runtime_candidate/composition.py",
    "src/flrh_runtime_candidate/control_store.py",
    "src/flrh_runtime_candidate/ports.py",
    "tests/test_m4d_candidate_gate.py",
    "tests/test_m4d_composition.py",
    "tests/test_m4d_control.py",
    "tests/test_m4d_outer_closure.py",
]

NEGATIVE_TESTS = [
    "test_04_producer_self_report_cannot_complete",
    "test_05_pending_effect_cannot_complete",
    "test_06_unknown_effect_cannot_complete",
    "test_07_forged_action_receipt_cannot_complete",
    "test_08_inconclusive_composition_cannot_complete",
    "test_09_effect_producer_cannot_be_completion_verifier",
    "test_10_duplicate_event_identity_with_different_content_conflicts",
    "test_11_terminal_state_rejects_new_event",
]

OUTER_ADVERSARIAL_SUBCASES = [
    "test_04b_coherent_forged_terminal_payload_cannot_complete",
    "test_04c_rehashed_control_run_identity_forgery_is_rejected",
    "test_04d_top_level_replay_mode_must_match_parent",
    "test_04e_rehashed_summary_semantic_forgery_is_rejected",
    "test_04f_rehashed_control_transition_metadata_forgery_is_rejected",
    "test_04g_coherent_composition_identity_rename_is_rejected",
    "test_04h_control_journal_verification_binds_profile_and_versions",
    "test_10b_duplicate_terminal_identity_with_different_receipt_conflicts",
]

COMPOSITION_ADVERSARIAL_SUBCASES = [
    "test_completion_verifier_substitution_cannot_hide_a_producer_proxy",
    "test_effect_and_verifier_cannot_share_a_bound_method_owner",
    "test_unchanged_component_id_cannot_hide_an_implementation_swap",
]


def load(relative: str) -> Any:
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


def validate_instance(value: Any, schema: Any, label: str) -> None:
    errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda error: tuple(str(item) for item in error.absolute_path),
    )
    if errors:
        first = errors[0]
        path = "/" + "/".join(map(str, first.absolute_path))
        raise AssertionError(f"{label} schema rejection at {path}: {first.message}")


def run(relative: str, *arguments: str) -> str:
    completed = subprocess.run(
        [sys.executable, str(ROOT / relative), *arguments],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if completed.returncode:
        raise AssertionError(f"{relative}: {completed.stderr or completed.stdout}")
    return completed.stdout.strip()


def clean_process_replays() -> tuple[dict[str, bytes], list[str]]:
    outputs: dict[str, list[bytes]] = {"happy": [], "crash_after_external_success": []}
    descriptors: list[str] = []
    profiles = (("clean-a", "1", "UTC"), ("clean-b", "777", "Asia/Seoul"))
    with tempfile.TemporaryDirectory(prefix="flrh-m4d-clean-") as raw:
        base = Path(raw)
        for name, hash_seed, timezone in profiles:
            cwd = base / name
            cwd.mkdir()
            environment = os.environ.copy()
            environment.update(
                {
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONHASHSEED": hash_seed,
                    "TZ": timezone,
                    "TMPDIR": str(cwd),
                }
            )
            for mode in outputs:
                completed = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/run_m4d_replay.py")],
                    cwd=cwd,
                    env=environment,
                    input=canonical_bytes({"mode": mode}) + b"\n",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                descriptor = f"{mode}:{name}"
                if completed.returncode or completed.stderr:
                    raise AssertionError(
                        f"M4D clean process {descriptor}: "
                        + completed.stderr.decode("utf-8", "replace")
                    )
                outputs[mode].append(completed.stdout)
                descriptors.append(descriptor)
    result: dict[str, bytes] = {}
    for mode, rows in outputs.items():
        if rows[0] != rows[1]:
            raise AssertionError(f"M4D clean process output mismatch: {mode}")
        result[mode] = rows[0]
    return result, descriptors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-proposed", action="store_true")
    arguments = parser.parse_args()
    if not arguments.allow_proposed:
        raise SystemExit(
            "M4D is PROPOSED_PENDING_MEASUREMENT; pass --allow-proposed for candidate validation"
        )

    manifest = load("spec/m4d-manifest.v1.json")
    contract = load("spec/m4d-outer-closure-contract.v1.json")
    cases = load("fixtures/m4d/cases.json")
    if {manifest["status"], contract["status"], cases["status"]} != {
        "PROPOSED_PENDING_MEASUREMENT"
    }:
        raise AssertionError("M4D status drift")
    if contract["candidate_boundary"]["engine_verdict"] != "DEFER":
        raise AssertionError("M4D must not promote the engine verdict")
    if manifest["owned_closure"] != EXPECTED_OWNED:
        raise AssertionError("M4D owned closure drift")
    if len(EXPECTED_OWNED) != len(set(EXPECTED_OWNED)):
        raise AssertionError("M4D owned closure contains duplicates")
    for relative in EXPECTED_OWNED:
        if not (ROOT / relative).is_file():
            raise AssertionError(f"M4D owned artifact missing: {relative}")
        if relative.endswith(".py"):
            ast.parse((ROOT / relative).read_text(encoding="utf-8"), filename=relative)

    for binding in manifest["schema_bindings"]:
        schema = load(binding["schema"])
        Draft202012Validator.check_schema(schema)
        validate_instance(load(binding["artifact"]), schema, binding["artifact"])
    for pin in manifest["inherited_sha256_pins"]:
        path = ROOT / pin["artifact"]
        if not path.is_file():
            raise AssertionError(f"M4D inherited artifact missing: {pin['artifact']}")
        actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != pin["sha256"]:
            raise AssertionError(f"M4D inherited artifact drift: {pin['artifact']}")

    if contract["outer_control"]["transitions"] != cases["fsm_trace"]:
        raise AssertionError("M4D control trace drift")
    if contract["outer_control"]["stop_state"] != "SUCCEEDED":
        raise AssertionError("M4D outer stop-state drift")
    if contract["constraints"]["external_exactly_once_claim"] is not False:
        raise AssertionError("M4D external exactly-once boundary drift")
    frozen_identity = frozen_composition_identity()
    if any(
        contract["composition"].get(name) != value
        for name, value in frozen_identity.items()
    ):
        raise AssertionError("M4D frozen composition identity drift")
    context_policy = contract["prompt_context_policy"]
    if any(
        context_policy[name]
        for name in ("hard_token_limit", "required_rule_truncation", "fail_on_prompt_token_count")
    ):
        raise AssertionError("M4D must not impose a prompt token ceiling")
    if context_policy["runtime_safety_budgets_are_separate"] is not True:
        raise AssertionError("M4D prompt/runtime budget separation drift")

    test_tree = ast.parse(
        (ROOT / "tests/test_m4d_outer_closure.py").read_text(encoding="utf-8")
    )
    test_names = {
        node.name for node in ast.walk(test_tree) if isinstance(node, ast.FunctionDef)
    }
    if any(name not in test_names for name in NEGATIVE_TESTS):
        raise AssertionError("M4D negative fixture/test binding drift")
    if any(name not in test_names for name in OUTER_ADVERSARIAL_SUBCASES):
        raise AssertionError("M4D adversarial subcase/test binding drift")
    composition_tree = ast.parse(
        (ROOT / "tests/test_m4d_composition.py").read_text(encoding="utf-8")
    )
    composition_test_names = {
        node.name
        for node in ast.walk(composition_tree)
        if isinstance(node, ast.FunctionDef)
    }
    if any(
        name not in composition_test_names
        for name in COMPOSITION_ADVERSARIAL_SUBCASES
    ):
        raise AssertionError("M4D composition adversarial binding drift")
    if len(cases["negative_cases"]) != len(NEGATIVE_TESTS):
        raise AssertionError("M4D negative case count drift")
    expected_adversarial = len(OUTER_ADVERSARIAL_SUBCASES) + len(
        COMPOSITION_ADVERSARIAL_SUBCASES
    )
    if contract["verification"]["expected_negative_cases"] != len(NEGATIVE_TESTS):
        raise AssertionError("M4D contract negative count drift")
    if (
        contract["verification"]["expected_adversarial_subcases"]
        != expected_adversarial
    ):
        raise AssertionError("M4D contract adversarial count drift")

    in_process: dict[str, Dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="flrh-m4d-in-process-") as raw:
        base = Path(raw)
        for mode in cases["replay_modes"]:
            evidence = run_outer_closure(base / mode, mode=mode)
            receipt = verify_m4d_evidence(evidence)
            if receipt.get("kind") != "M4DVerificationReceipt":
                raise AssertionError(f"M4D {mode} verification failed: {receipt}")
            if evidence["summary"] != cases["expected"]:
                raise AssertionError(f"M4D {mode} summary drift")
            in_process[mode] = evidence

        reopen = run_outer_closure(
            base / "reopen",
            mode="happy",
            reopen_after_sequences=set(cases["control_reopen_after_sequences"]),
        )
        if canonical_bytes(reopen) != canonical_bytes(in_process["happy"]):
            raise AssertionError("M4D reopen replay is not byte-stable")

    clean_outputs, clean_descriptors = clean_process_replays()
    for mode, evidence in in_process.items():
        if clean_outputs[mode] != canonical_bytes(evidence) + b"\n":
            raise AssertionError(f"M4D {mode} in-process/clean-process drift")

    unit_output = run(
        "tests/test_m4d_control.py",
    )
    run("tests/test_m4d_composition.py")
    run("tests/test_m4d_outer_closure.py")
    run("tests/test_m4c_integration.py")
    if unit_output:
        raise AssertionError("unittest scripts must keep stdout empty")

    docs = (ROOT / "docs/M4D_OUTER_CLOSURE.md").read_text(encoding="utf-8")
    for marker in (
        "PROPOSED_PENDING_MEASUREMENT",
        "Engine verdict: **DEFER**",
        "FakeAdapter",
        "no hard prompt-token limit",
        "not establish",
        "engine promotion",
    ):
        if marker not in docs:
            raise AssertionError(f"M4D documentation boundary drift: {marker}")

    report = {
        "kind": "M4DValidationReport",
        "status": manifest["status"],
        "profile_id": manifest["profile_id"],
        "engine_verdict": contract["candidate_boundary"]["engine_verdict"],
        "owned_paths": len(EXPECTED_OWNED),
        "schema_bindings": len(manifest["schema_bindings"]),
        "inherited_pins": len(manifest["inherited_sha256_pins"]),
        "success_paths": len(cases["replay_modes"]),
        "control_transitions_per_path": len(cases["fsm_trace"]),
        "control_reopen_boundaries": len(cases["control_reopen_after_sequences"]),
        "negative_cases": len(cases["negative_cases"]),
        "adversarial_subcases": expected_adversarial,
        "clean_processes": len(clean_descriptors),
        "clean_process_descriptors": clean_descriptors,
        "completion_checks": len(
            in_process["happy"]["independent_closure_receipt"]["checks"]
        ),
        "prompt_token_ceiling": False,
        "external_exactly_once_claim": False,
        "environment": {
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
        },
    }
    print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
