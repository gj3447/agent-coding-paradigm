"""Ordinary discovery entry point for the explicit proposed M4D gate."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class M4DCandidateGateTests(unittest.TestCase):
    def test_proposed_aggregate_gate_is_manifested_and_nonrecursive(self) -> None:
        manifest = json.loads(
            (ROOT / "spec/m4d-manifest.v1.json").read_text(encoding="utf-8")
        )
        self.assertIn("tests/test_m4d_candidate_gate.py", manifest["owned_closure"])
        self.assertEqual("scripts/validate_m4d.py", manifest["validation_entrypoint"])
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts/validate_m4d.py"), "--allow-proposed"],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertEqual(0, completed.returncode, completed.stderr or completed.stdout)
        report = json.loads(completed.stdout)
        self.assertEqual("PROPOSED_PENDING_MEASUREMENT", report["status"])
        self.assertEqual("DEFER", report["engine_verdict"])
        self.assertEqual(2, report["success_paths"])
        self.assertEqual(12, report["control_transitions_per_path"])
        self.assertEqual(8, report["negative_cases"])
        self.assertEqual(11, report["adversarial_subcases"])
        self.assertEqual(4, report["clean_processes"])
        self.assertFalse(report["prompt_token_ceiling"])
        self.assertFalse(report["external_exactly_once_claim"])


if __name__ == "__main__":
    unittest.main()
