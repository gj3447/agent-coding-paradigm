from __future__ import annotations

import json
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from flrh_control import step_control
from flrh_kernel.canonical import canonical_digest
from flrh_runtime_candidate import (
    ControlConflictError,
    ControlJournal,
    ControlJournalError,
    RuntimePort,
    RuntimePorts,
    resolve_composition,
)
from run_m4d_replay import DESCRIPTORS, run_outer_closure
from m4d_fixtures import M4D_CONTRACT, load_control_profile
from m4d_verifier import verify_completion_gate, verify_m4d_evidence


class M4DOuterClosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(
            (ROOT / "fixtures/m4d/cases.json").read_text(encoding="utf-8")
        )
        with tempfile.TemporaryDirectory(prefix="flrh-m4d-negative-base-") as raw:
            cls.happy = run_outer_closure(Path(raw), mode="happy")

    def assert_completion_rejected(self, evidence) -> None:
        result = verify_completion_gate(
            evidence["m4c_evidence"],
            evidence["receipt_reingestion"],
            evidence["composition"],
            evidence["preterminal_control_receipt"],
        )
        self.assertEqual("M4DVerificationFailure", result["kind"])

    def rehash_evidence(self, evidence) -> None:
        body = copy.deepcopy(evidence)
        body.pop("evidence_digest", None)
        evidence["evidence_digest"] = canonical_digest(
            {
                "kind": "M4DReplayEvidencePreimage",
                "contract_version": M4D_CONTRACT,
                "evidence": body,
            }
        )

    def rehash_prefix(self, evidence) -> None:
        prefix = evidence["preterminal_control_receipt"]
        body = copy.deepcopy(prefix)
        body.pop("prefix_digest", None)
        prefix["prefix_digest"] = canonical_digest(
            {
                "kind": "M4DPreterminalControlPreimage",
                "contract_version": M4D_CONTRACT,
                "receipt": body,
            }
        )

    def rehash_closure(self, evidence) -> None:
        closure = evidence["independent_closure_receipt"]
        closure["preterminal_control_digest"] = evidence[
            "preterminal_control_receipt"
        ]["prefix_digest"]
        body = copy.deepcopy(closure)
        body.pop("closure_receipt_digest", None)
        closure["closure_receipt_digest"] = canonical_digest(
            {
                "kind": "M4DClosureReceiptPreimage",
                "contract_version": M4D_CONTRACT,
                "receipt": body,
            }
        )

    def rebuild_composition_receipt(self, composition) -> None:
        implementations = {}

        def ports(component_ids):
            def implementation(name, component_id):
                key = (name, component_id)
                if key not in implementations:

                    def unavailable(*args, **kwargs):
                        raise RuntimeError("detached coherent-rename stub is not executable")

                    implementations[key] = SimpleNamespace(
                        **{
                            capability: unavailable
                            for capability in DESCRIPTORS[name].capabilities
                        }
                    )
                return implementations[key]

            return RuntimePorts(
                **{
                    name: RuntimePort(
                        DESCRIPTORS[name],
                        component_ids[name],
                        implementation(name, component_ids[name]),
                    )
                    for name in DESCRIPTORS
                }
            )

        substitutions = {
            name: tuple(pair)
            for name, pair in composition["substitutions"].items()
        }
        resolved = resolve_composition(
            ports(composition["production_component_ids"]),
            ports(composition["runtime_component_ids"]),
            substitutions,
        )
        composition["receipt"] = resolved.receipt_dict()

    def test_01_happy_profile_executes_outer_reducer_to_succeeded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="flrh-m4d-test-") as raw:
            evidence = run_outer_closure(Path(raw), mode="happy")
        self.assertEqual(self.fixture["expected"], evidence["summary"])
        self.assertEqual(self.fixture["fsm_trace"], [
            {"from": row["source_state"], "event": row["event"]["type"], "to": row["target_state"]}
            for row in evidence["control_journal"]
        ])

    def test_02_external_success_crash_reconciles_then_outer_closes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="flrh-m4d-test-") as raw:
            evidence = run_outer_closure(Path(raw), mode="crash_after_external_success")
        self.assertEqual("SUCCEEDED", evidence["summary"]["outer_fsm_stop_state"])
        self.assertEqual(1, evidence["summary"]["destination_mutation_count"])

    def test_03_control_journal_reopens_at_frozen_boundaries(self) -> None:
        for sequence in self.fixture["control_reopen_after_sequences"]:
            with self.subTest(sequence=sequence), tempfile.TemporaryDirectory(prefix="flrh-m4d-test-") as raw:
                evidence = run_outer_closure(Path(raw), mode="happy", reopen_after_sequences={sequence})
            self.assertEqual("SUCCEEDED", evidence["summary"]["outer_fsm_stop_state"])
            self.assertEqual(12, evidence["summary"]["control_transition_count"])

    def test_04_producer_self_report_cannot_complete(self) -> None:
        mutant = copy.deepcopy(self.happy)
        components = mutant["composition"]["runtime_component_ids"]
        components["completion_verifier"] = components["effect"]
        self.assert_completion_rejected(mutant)

    def test_04b_coherent_forged_terminal_payload_cannot_complete(self) -> None:
        mutant = copy.deepcopy(self.happy)
        row = mutant["control_journal"][-1]
        row["event"]["payload"] = {
            "independent_closure_receipt": {"kind": "ForgedClosure"},
            "empty_unknown_effect_ledger": {
                "kind": "M4DUnknownEffectLedger",
                "entries": [{"outcome": "outcome_unknown"}],
            },
        }
        row["result"] = step_control(
            load_control_profile(),
            "VERIFY_COMPLETION",
            row["event"],
            {"completion_closed": True},
        )
        row["event_digest"] = canonical_digest(row["event"])
        row["result_digest"] = canonical_digest(row["result"])
        body = copy.deepcopy(mutant)
        body.pop("evidence_digest")
        mutant["evidence_digest"] = canonical_digest(
            {
                "kind": "M4DReplayEvidencePreimage",
                "contract_version": "flrh-m4d-outer-closure/1",
                "evidence": body,
            }
        )
        self.assertEqual("M4DVerificationFailure", verify_m4d_evidence(mutant)["kind"])

    def test_04c_rehashed_control_run_identity_forgery_is_rejected(self) -> None:
        mutant = copy.deepcopy(self.happy)
        mutant["control_run_id"] = "run:m4d:forged"
        mutant["control_journal_verification"]["run_id"] = "run:m4d:forged"
        self.rehash_evidence(mutant)
        result = verify_m4d_evidence(mutant)
        self.assertEqual("M4DVerificationFailure", result["kind"])
        self.assertEqual("/control_run_id", result["path"])

    def test_04d_top_level_replay_mode_must_match_parent(self) -> None:
        mutant = copy.deepcopy(self.happy)
        mutant["replay_mode"] = "crash_after_external_success"
        self.rehash_evidence(mutant)
        result = verify_m4d_evidence(mutant)
        self.assertEqual("M4DVerificationFailure", result["kind"])
        self.assertEqual("/replay_mode", result["path"])

    def test_04e_rehashed_summary_semantic_forgery_is_rejected(self) -> None:
        for field, forged in (
            ("unknown_effect_count", 1),
            ("exactly_once_external_claim", True),
            ("outer_reducer_executed", False),
        ):
            with self.subTest(field=field):
                mutant = copy.deepcopy(self.happy)
                mutant["summary"][field] = forged
                self.rehash_evidence(mutant)
                result = verify_m4d_evidence(mutant)
                self.assertEqual("M4DVerificationFailure", result["kind"])
                self.assertEqual(f"/summary/{field}", result["path"])

    def test_04f_rehashed_control_transition_metadata_forgery_is_rejected(self) -> None:
        mutant = copy.deepcopy(self.happy)
        forged_transition_id = "forged-transition-metadata"
        mutant["preterminal_control_receipt"]["history"][0][
            "transition_id"
        ] = forged_transition_id
        mutant["control_journal"][0]["transition_id"] = forged_transition_id
        self.rehash_prefix(mutant)
        self.rehash_closure(mutant)

        closure = mutant["independent_closure_receipt"]
        final = mutant["control_journal"][-1]
        final["event"]["payload"]["independent_closure_receipt"] = copy.deepcopy(
            closure
        )
        final["result"] = step_control(
            load_control_profile(),
            "VERIFY_COMPLETION",
            final["event"],
            {"completion_closed": True},
        )
        final["event_digest"] = canonical_digest(final["event"])
        final["result_digest"] = canonical_digest(final["result"])
        mutant["terminal_receipt"] = copy.deepcopy(closure)
        self.rehash_evidence(mutant)
        result = verify_m4d_evidence(mutant)
        self.assertEqual("M4DVerificationFailure", result["kind"])
        self.assertEqual(
            "/preterminal_control_receipt/history/0/transition_id",
            result["path"],
        )

    def test_04g_coherent_composition_identity_rename_is_rejected(self) -> None:
        mutant = copy.deepcopy(self.happy)
        composition = mutant["composition"]
        composition["production_component_ids"] = {
            name: f"{component_id}:renamed"
            for name, component_id in composition["production_component_ids"].items()
        }
        composition["runtime_component_ids"] = {
            name: f"{component_id}:renamed"
            for name, component_id in composition["runtime_component_ids"].items()
        }
        composition["substitutions"] = {
            "effect": [
                composition["production_component_ids"]["effect"],
                composition["runtime_component_ids"]["effect"],
            ]
        }
        self.rebuild_composition_receipt(composition)

        closure = mutant["independent_closure_receipt"]
        closure["effect_producer_component_id"] = composition[
            "runtime_component_ids"
        ]["effect"]
        closure["completion_verifier_component_id"] = composition[
            "runtime_component_ids"
        ]["completion_verifier"]
        closure["composition_receipt_digest"] = canonical_digest(
            composition["receipt"]
        )
        self.rehash_closure(mutant)

        final = mutant["control_journal"][-1]
        final["event"]["payload"]["independent_closure_receipt"] = copy.deepcopy(
            closure
        )
        final["result"] = step_control(
            load_control_profile(),
            "VERIFY_COMPLETION",
            final["event"],
            {"completion_closed": True},
        )
        final["event_digest"] = canonical_digest(final["event"])
        final["result_digest"] = canonical_digest(final["result"])
        mutant["terminal_receipt"] = copy.deepcopy(closure)
        self.rehash_evidence(mutant)

        result = verify_m4d_evidence(mutant)
        self.assertEqual("M4DVerificationFailure", result["kind"])
        self.assertEqual(
            "/composition/production_component_ids/authority",
            result["path"],
        )

    def test_04h_control_journal_verification_binds_profile_and_versions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="flrh-m4d-profile-binding-") as raw:
            journal = ControlJournal(Path(raw) / "control.sqlite3", now=lambda: 200)
            run_id = self.happy["control_run_id"]
            journal.create_run(
                run_id,
                profile_id="evil-profile/9",
                workflow_version="evil-workflow/9",
                state_schema_version="evil-state/9",
            )
            token = journal.acquire_lease(run_id, "runner:test", ttl_seconds=10)
            for row in self.happy["control_journal"]:
                receipt = (
                    self.happy["terminal_receipt"]
                    if row["target_state"] == "SUCCEEDED"
                    else None
                )
                journal.append(
                    token,
                    row["event"],
                    row["result"],
                    terminal_receipt=receipt,
                )
            evil_report = journal.verify(run_id)
            journal.close()

        self.assertNotEqual(
            self.happy["control_journal_verification"],
            evil_report,
        )
        self.assertEqual("evil-profile/9", evil_report["profile_id"])
        self.assertEqual("evil-workflow/9", evil_report["workflow_version"])
        self.assertEqual("evil-state/9", evil_report["state_schema_version"])

    def test_05_pending_effect_cannot_complete(self) -> None:
        mutant = copy.deepcopy(self.happy)
        mutant["m4c_evidence"]["m4b_verification"]["pending_count"] = 1
        self.assert_completion_rejected(mutant)

    def test_06_unknown_effect_cannot_complete(self) -> None:
        mutant = copy.deepcopy(self.happy)
        mutant["m4c_evidence"]["action_receipt"]["outcome"] = "outcome_unknown"
        self.assert_completion_rejected(mutant)

    def test_07_forged_action_receipt_cannot_complete(self) -> None:
        mutant = copy.deepcopy(self.happy)
        receipt = mutant["receipt_reingestion"]["accepted_event"]["payload"]["observation"]["receipt"]
        receipt["trace_ref"] = "trace:forged"
        self.assert_completion_rejected(mutant)

    def test_08_inconclusive_composition_cannot_complete(self) -> None:
        mutant = copy.deepcopy(self.happy)
        mutant["composition"]["receipt"]["equivalence_status"] = "inconclusive"
        self.assert_completion_rejected(mutant)

    def test_09_effect_producer_cannot_be_completion_verifier(self) -> None:
        mutant = copy.deepcopy(self.happy)
        runtime = mutant["composition"]["runtime_component_ids"]
        runtime["effect"] = runtime["completion_verifier"]
        mutant["composition"]["substitutions"]["effect"][1] = runtime["effect"]
        self.assert_completion_rejected(mutant)

    def test_10_duplicate_event_identity_with_different_content_conflicts(self) -> None:
        first = self.happy["control_journal"][0]
        with tempfile.TemporaryDirectory(prefix="flrh-m4d-conflict-") as raw:
            journal = ControlJournal(Path(raw) / "control.sqlite3", now=lambda: 200)
            journal.create_run(
                "run:m4d:conflict",
                profile_id=self.fixture["profile_id"],
                workflow_version="flrh-workflow/0.1",
                state_schema_version="flrh-f-state/1",
            )
            token = journal.acquire_lease("run:m4d:conflict", "runner:test", ttl_seconds=10)
            self.assertTrue(journal.append(token, first["event"], first["result"]))
            self.assertFalse(journal.append(token, first["event"], first["result"]))
            mutant = copy.deepcopy(first["event"])
            mutant["payload"]["workflow_digest"] = "sha256:" + "0" * 64
            with self.assertRaises(ControlConflictError):
                journal.append(token, mutant, first["result"])
            journal.close()

    def test_10b_duplicate_terminal_identity_with_different_receipt_conflicts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="flrh-m4d-terminal-conflict-") as raw:
            journal = ControlJournal(Path(raw) / "control.sqlite3", now=lambda: 200)
            run_id = self.happy["control_run_id"]
            journal.create_run(
                run_id,
                profile_id=self.fixture["profile_id"],
                workflow_version="flrh-workflow/0.1",
                state_schema_version="flrh-f-state/1",
            )
            token = journal.acquire_lease(run_id, "runner:test", ttl_seconds=10)
            for row in self.happy["control_journal"]:
                receipt = self.happy["terminal_receipt"] if row["target_state"] == "SUCCEEDED" else None
                journal.append(token, row["event"], row["result"], terminal_receipt=receipt)
            forged = copy.deepcopy(self.happy["terminal_receipt"])
            forged["decision"] = "FORGED_COMPLETE"
            final = self.happy["control_journal"][-1]
            with self.assertRaises(ControlConflictError):
                journal.append(
                    token,
                    final["event"],
                    final["result"],
                    terminal_receipt=forged,
                )
            journal.close()

    def test_11_terminal_state_rejects_new_event(self) -> None:
        profile = load_control_profile()
        first_event = copy.deepcopy(self.happy["control_journal"][0]["event"])
        reduced = step_control(profile, "SUCCEEDED", first_event, {})
        self.assertFalse(reduced["accepted"])
        self.assertEqual("terminal_state", reduced["audit"]["reason"])

        with tempfile.TemporaryDirectory(prefix="flrh-m4d-terminal-") as raw:
            journal = ControlJournal(Path(raw) / "control.sqlite3", now=lambda: 200)
            run_id = self.happy["control_run_id"]
            journal.create_run(
                run_id,
                profile_id=self.fixture["profile_id"],
                workflow_version="flrh-workflow/0.1",
                state_schema_version="flrh-f-state/1",
            )
            token = journal.acquire_lease(run_id, "runner:test", ttl_seconds=10)
            for row in self.happy["control_journal"]:
                receipt = self.happy["terminal_receipt"] if row["target_state"] == "SUCCEEDED" else None
                journal.append(token, row["event"], row["result"], terminal_receipt=receipt)
            forged_result = {
                **copy.deepcopy(self.happy["control_journal"][0]["result"]),
                "source_state": "SUCCEEDED",
                "target_state": "INGEST",
                "accepted": True,
            }
            first_event["event_id"] = "m4d:event:terminal-forgery"
            with self.assertRaises(ControlJournalError):
                journal.append(token, first_event, forged_result)
            journal.close()


if __name__ == "__main__":
    unittest.main()
