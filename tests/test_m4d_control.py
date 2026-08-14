"""Conformance tests for the pure M4D outer-control reducer slice."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from flrh_control import step_control
from flrh_kernel.canonical import canonical_digest


def load(path: str):
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


class M4DControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile = load("spec/run-fsm.v1.json")
        cls.traces = load("spec/run-fsm-traces.v1.json")
        cls.machine = cls.profile["machines"][0]

    def _runtime_event(self, state, event, guard_results):
        """Add only the runtime evidence omitted by the abstract M0 traces."""

        value = copy.deepcopy(event)
        if event.get("type") in {item["event"] for item in self.profile["global_interrupts"]}:
            return value
        candidates = [
            transition
            for transition in self.machine["transitions"]
            if transition["from"] == state and transition["event"] == event.get("type")
        ]
        candidates.sort(key=lambda transition: (transition.get("priority", 0), transition["id"]))
        enabled = [
            transition
            for transition in candidates
            if "guard" not in transition or guard_results.get(transition["guard"]) is True
        ]
        if enabled:
            for name in enabled[0].get("evidence_required", []):
                value["payload"][name] = {"kind": "M4DFixtureEvidence", "name": name}
        return value

    def _event(self, event_type="START", **overrides):
        authority = self.profile["event_authority"][event_type][0]
        value = {
            "type": event_type,
            "actor_role": authority["actor_role"],
            "capability": authority["capability"],
            "event_id": "m4d:event:1",
            "payload": {},
        }
        value.update(overrides)
        return value

    def _with_evidence(self, state, event, guards=None):
        return self._runtime_event(state, event, guards or {})

    def test_01_all_existing_m0_trace_steps_replay_through_public_reducer(self):
        for case in self.traces["cases"]:
            with self.subTest(case=case["id"]):
                state = self.machine["initial"]
                for index, step in enumerate(case["steps"]):
                    event = self._runtime_event(state, step["event"], step["guard_results"])
                    before = copy.deepcopy((self.profile, event, step["guard_results"]))
                    result = step_control(self.profile, state, event, step["guard_results"])
                    self.assertEqual(step["expected_state"], result["target_state"], (case["id"], index))
                    self.assertEqual(step["expected_effects"], result["effects"], (case["id"], index))
                    self.assertEqual(state, result["source_state"])
                    self.assertEqual(before, (self.profile, event, step["guard_results"]))
                    state = result["target_state"]

    def test_02_result_is_deterministic_canonical_and_detached(self):
        event = self._with_evidence("INIT", self._event())
        first = step_control(self.profile, "INIT", event, {})
        second = step_control(copy.deepcopy(self.profile), "INIT", copy.deepcopy(event), {})
        self.assertEqual(first, second)
        self.assertEqual(canonical_digest(event), first["event_digest"])
        self.assertTrue(first["accepted"])
        self.assertEqual("start", first["transition_id"])
        self.assertIsNone(first["audit"])
        first["effects"].append("forged")
        self.assertEqual(["PersistControlTransition"], second["effects"])

    def test_03_schema_failure_is_state_preserving_and_audited(self):
        event = self._event()
        del event["capability"]
        result = step_control(self.profile, "INIT", event, {})
        self.assertFalse(result["accepted"])
        self.assertEqual(("INIT", "INIT"), (result["source_state"], result["target_state"]))
        self.assertEqual(["AuditInvalidTransition"], result["effects"])
        self.assertEqual("schema_invalid", result["audit"]["reason"])
        self.assertEqual("/", result["audit"]["details"]["path"])

    def test_04_authority_failure_is_state_preserving_and_audited(self):
        event = self._with_evidence("INIT", self._event(actor_role="model"))
        result = step_control(self.profile, "INIT", event, {})
        self.assertFalse(result["accepted"])
        self.assertEqual("INIT", result["target_state"])
        self.assertEqual("authority_invalid", result["audit"]["reason"])

    def test_05_false_missing_and_nonboolean_guards_fail_closed(self):
        event = self._event(
            "EPOCH_STABLE",
            event_id="m4d:frontier",
            payload={
                "state_digest": "sha256:" + "1" * 64,
                "support_digest": "sha256:" + "2" * 64,
                "frontier_receipt": {"kind": "M4DFrontierReceipt"},
            },
        )
        cases = (
            ({"frontier_passed": False}, "guard_false"),
            ({}, "guard_missing"),
            ({"frontier_passed": "yes"}, "guard_invalid"),
        )
        for guards, reason in cases:
            with self.subTest(reason=reason):
                result = step_control(self.profile, "STABILIZE", event, guards)
                self.assertFalse(result["accepted"])
                self.assertEqual("STABILIZE", result["target_state"])
                self.assertEqual(reason, result["audit"]["reason"])

    def test_06_required_evidence_must_be_present_and_nonnull(self):
        event = self._event()
        result = step_control(self.profile, "INIT", event, {})
        self.assertFalse(result["accepted"])
        self.assertEqual("evidence_missing", result["audit"]["reason"])
        self.assertEqual(
            ["version_envelope_digest", "workflow_digest"],
            result["audit"]["details"]["missing"],
        )

        event["payload"] = {"workflow_digest": {}, "version_envelope_digest": None}
        result = step_control(self.profile, "INIT", event, {})
        self.assertEqual(["version_envelope_digest"], result["audit"]["details"]["missing"])

    def test_07_global_interrupts_are_immediate_or_deferred_as_declared(self):
        immediate = step_control(self.profile, "INGEST", self._event("CANCEL"), {})
        self.assertTrue(immediate["accepted"])
        self.assertEqual("CANCELED", immediate["target_state"])
        self.assertEqual("global-interrupt:CANCEL", immediate["transition_id"])

        deferred = step_control(self.profile, "EXECUTE", self._event("TIMEOUT"), {})
        self.assertTrue(deferred["accepted"])
        self.assertEqual("EXECUTE", deferred["target_state"])
        self.assertEqual(["PersistPendingInterrupt"], deferred["effects"])
        self.assertEqual("global-interrupt:TIMEOUT:deferred", deferred["transition_id"])

    def test_07b_undeclared_transition_target_fails_closed(self):
        profile = copy.deepcopy(self.profile)
        transition = next(
            item
            for item in profile["machines"][0]["transitions"]
            if item["id"] == "start"
        )
        transition["to"] = "UNDECLARED"
        event = self._with_evidence("INIT", self._event())

        with self.assertRaisesRegex(ValueError, "undeclared transition target"):
            step_control(profile, "INIT", event, {})

    def test_07c_undeclared_global_interrupt_target_fails_closed(self):
        profile = copy.deepcopy(self.profile)
        interrupt = next(
            item
            for item in profile["global_interrupts"]
            if item["event"] == "CANCEL"
        )
        interrupt["to"] = "UNDECLARED"

        with self.assertRaisesRegex(ValueError, "undeclared interrupt target"):
            step_control(profile, "INGEST", self._event("CANCEL"), {})

    def test_08_terminal_states_reject_every_event(self):
        event = self._with_evidence("SUCCEEDED", self._event())
        result = step_control(self.profile, "SUCCEEDED", event, {})
        self.assertFalse(result["accepted"])
        self.assertEqual("SUCCEEDED", result["target_state"])
        self.assertEqual("terminal_state", result["audit"]["reason"])

    def test_09_invalid_transition_is_audited(self):
        event = self._event("VERIFIED_FAILURE")
        result = step_control(self.profile, "INIT", event, {})
        self.assertFalse(result["accepted"])
        self.assertEqual("invalid_transition", result["audit"]["reason"])

    def test_10_public_surface_is_exact(self):
        import flrh_control

        self.assertEqual(["step_control"], flrh_control.__all__)


if __name__ == "__main__":
    unittest.main()
