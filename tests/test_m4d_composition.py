"""M4D closed-world static composition tests."""

from __future__ import annotations

import json
import sys
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from flrh_authority import project_h_intent
from flrh_harness import FakeAdapter
from flrh_kernel import step_f
from flrh_logic import solve_l
from flrh_lr_seam import project_lr
from flrh_reactive import step_r
from flrh_runtime_candidate import (
    CompositionError,
    ControlJournal,
    PortDescriptor,
    RuntimePort,
    RuntimePorts,
    resolve_composition,
)
from m4d_fixtures import reingest_receipt
from m4d_verifier import verify_completion_gate


class ProductionEffectAdapter:
    def apply(self, intent, generation):  # pragma: no cover - reference only
        raise NotImplementedError

    def query(self, intent, generation):  # pragma: no cover - reference only
        raise NotImplementedError


DESCRIPTORS = {
    "functional": PortDescriptor("functional", "flrh-f-kernel/1", ("step_f",)),
    "logic": PortDescriptor("logic", "flrh-l-kernel/1", ("solve_l",)),
    "lr": PortDescriptor("lr", "flrh-lr-seam/1", ("project_lr",)),
    "reactive": PortDescriptor("reactive", "flrh-r-kernel/1", ("step_r",)),
    "authority": PortDescriptor(
        "authority", "flrh-h-authority/1", ("project_h_intent",)
    ),
    "effect": PortDescriptor("effect", "flrh-effect-adapter/1", ("apply", "query")),
    "control_journal": PortDescriptor(
        "control_journal",
        "flrh-control-journal-port/1",
        ("append", "history", "verify"),
    ),
    "receipt_ingress": PortDescriptor(
        "receipt_ingress",
        "flrh-receipt-ingress-port/1",
        ("reingest_receipt",),
    ),
    "completion_verifier": PortDescriptor(
        "completion_verifier",
        "flrh-completion-verifier-port/1",
        ("verify_completion_gate",),
    ),
}


def runtime_ports(*, effect=None, effect_id="component:production-effect"):
    return RuntimePorts(
        functional=RuntimePort(DESCRIPTORS["functional"], "component:functional", step_f),
        logic=RuntimePort(DESCRIPTORS["logic"], "component:logic", solve_l),
        lr=RuntimePort(DESCRIPTORS["lr"], "component:lr", project_lr),
        reactive=RuntimePort(DESCRIPTORS["reactive"], "component:reactive", step_r),
        authority=RuntimePort(
            DESCRIPTORS["authority"], "component:authority", project_h_intent
        ),
        effect=RuntimePort(
            DESCRIPTORS["effect"],
            effect_id,
            ProductionEffectAdapter() if effect is None else effect,
        ),
        control_journal=RuntimePort(
            DESCRIPTORS["control_journal"], "component:control-journal", ControlJournal
        ),
        receipt_ingress=RuntimePort(
            DESCRIPTORS["receipt_ingress"],
            "component:receipt-ingress",
            reingest_receipt,
        ),
        completion_verifier=RuntimePort(
            DESCRIPTORS["completion_verifier"],
            "component:completion-verifier",
            verify_completion_gate,
        ),
    )


class M4DCompositionTests(unittest.TestCase):
    def setUp(self):
        self.production = runtime_ports()
        self.fake_adapter = FakeAdapter()
        self.harness = runtime_ports(
            effect=self.fake_adapter, effect_id="component:fake-adapter"
        )
        self.substitutions = {
            "effect": ("component:production-effect", "component:fake-adapter")
        }

    def assert_rejection(self, code, path, profile=None, ports=None, substitutions=None):
        with self.assertRaises(CompositionError) as caught:
            resolve_composition(
                self.production if profile is None else profile,
                self.harness if ports is None else ports,
                self.substitutions if substitutions is None else substitutions,
            )
        self.assertEqual(code, caught.exception.code)
        self.assertEqual(path, caught.exception.path)

    def test_valid_static_composition_preserves_references_and_emits_protocol_receipt(self):
        resolved = resolve_composition(
            self.production, self.harness, self.substitutions
        )

        self.assertIs(self.fake_adapter, resolved.ports.effect.implementation)
        self.assertIs(step_f, resolved.ports.functional.implementation)
        self.assertIs(
            verify_completion_gate,
            resolved.ports.completion_verifier.implementation,
        )
        self.assertEqual("ResolvedCompositionReceipt", resolved.receipt["kind"])
        self.assertEqual(0, resolved.receipt["forbidden_delta_count"])
        self.assertIs(True, resolved.receipt["production_root_reachable"])
        self.assertEqual("equivalent", resolved.receipt["equivalence_status"])
        self.assertNotEqual(
            resolved.receipt["normalized_production_graph_digest"],
            resolved.receipt["normalized_harness_graph_digest"],
        )
        for key, value in resolved.receipt.items():
            if key.endswith("_digest"):
                self.assertRegex(value, r"^sha256:[0-9a-f]{64}$")

        schema = json.loads(
            (ROOT / "spec/schema/protocol.v1.schema.json").read_text(encoding="utf-8")
        )
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(
            resolved.receipt_dict()
        )
        again = resolve_composition(self.production, self.harness, self.substitutions)
        self.assertEqual(resolved.receipt_dict(), again.receipt_dict())

        production_only = resolve_composition(self.production, self.production, {})
        self.assertEqual(
            production_only.receipt["normalized_production_graph_digest"],
            production_only.receipt["normalized_harness_graph_digest"],
        )

        with self.assertRaises(FrozenInstanceError):
            resolved.ports.effect = self.production.effect
        with self.assertRaises(TypeError):
            resolved.receipt["equivalence_status"] = "not_equivalent"

    def test_missing_and_orphan_ports_fail_closed(self):
        missing = replace(self.harness, completion_verifier=None)
        self.assert_rejection(
            "MISSING_PORT", "/ports/completion_verifier", ports=missing
        )

        orphan = RuntimePort(
            PortDescriptor("orphan", "flrh-orphan/1", ("orphan",)),
            "component:orphan",
            type("OrphanPort", (), {"orphan": lambda self: None})(),
        )
        with_orphan = replace(self.harness, extra_ports=(orphan,))
        self.assert_rejection("ORPHAN_PORT", "/ports/orphan", ports=with_orphan)

    def test_contract_and_capability_mismatches_fail_closed(self):
        wrong_contract = replace(
            self.harness.effect,
            descriptor=PortDescriptor(
                "effect", "flrh-effect-adapter/2", ("apply", "query")
            ),
        )
        self.assert_rejection(
            "INCOMPATIBLE_CONTRACT",
            "/ports/effect/descriptor/contract",
            ports=replace(self.harness, effect=wrong_contract),
        )

        wrong_capability = replace(
            self.harness.effect,
            descriptor=PortDescriptor(
                "effect", "flrh-effect-adapter/1", ("apply",)
            ),
        )
        self.assert_rejection(
            "INCOMPATIBLE_CAPABILITIES",
            "/ports/effect/descriptor/capabilities",
            ports=replace(self.harness, effect=wrong_capability),
        )

    def test_unapproved_or_inexact_substitutions_fail_closed(self):
        self.assert_rejection(
            "UNAPPROVED_SUBSTITUTION",
            "/ports/effect/component_id",
            substitutions={},
        )
        self.assert_rejection(
            "SUBSTITUTION_SOURCE_MISMATCH",
            "/substitutions/effect/0",
            substitutions={
                "effect": ("component:wrong-source", "component:fake-adapter")
            },
        )
        self.assert_rejection(
            "ORPHAN_SUBSTITUTION",
            "/substitutions/orphan",
            substitutions={"orphan": ("component:a", "component:b")},
        )

    def test_semantic_port_substitution_is_forbidden(self):
        substituted_functional = replace(
            self.harness.functional, component_id="component:alternate-functional"
        )
        ports = replace(self.harness, functional=substituted_functional)
        substitutions = {
            **self.substitutions,
            "functional": (
                "component:functional",
                "component:alternate-functional",
            ),
        }
        self.assert_rejection(
            "FORBIDDEN_SUBSTITUTION",
            "/substitutions/functional",
            ports=ports,
            substitutions=substitutions,
        )

    def test_effect_producer_cannot_be_completion_verifier(self):
        verifier = replace(
            self.harness.completion_verifier,
            component_id="component:fake-adapter",
        )
        ports = replace(self.harness, completion_verifier=verifier)
        substitutions = {
            **self.substitutions,
            "completion_verifier": (
                "component:completion-verifier",
                "component:fake-adapter",
            ),
        }
        self.assert_rejection(
            "SELF_VERIFICATION_FORBIDDEN",
            "/ports/completion_verifier/component_id",
            ports=ports,
            substitutions=substitutions,
        )

    def test_effect_and_verifier_cannot_alias_the_same_implementation(self):
        class SelfVerifyingEffect:
            def apply(self, intent, generation):  # pragma: no cover - rejected
                raise NotImplementedError

            def query(self, intent, generation):  # pragma: no cover - rejected
                raise NotImplementedError

            def verify_completion_gate(self, *args):  # pragma: no cover - rejected
                raise NotImplementedError

        shared = SelfVerifyingEffect()
        ports = replace(
            self.harness,
            effect=replace(self.harness.effect, implementation=shared),
            completion_verifier=replace(
                self.harness.completion_verifier, implementation=shared
            ),
        )
        self.assert_rejection(
            "SELF_VERIFICATION_FORBIDDEN",
            "/ports/completion_verifier/implementation",
            ports=ports,
        )

    def test_effect_and_verifier_cannot_share_a_bound_method_owner(self):
        class SelfVerifyingEffect:
            def apply(self, intent, generation):  # pragma: no cover - rejected
                raise NotImplementedError

            def query(self, intent, generation):  # pragma: no cover - rejected
                raise NotImplementedError

            def verify_completion_gate(self, *args):  # pragma: no cover - rejected
                raise NotImplementedError

        shared = SelfVerifyingEffect()
        ports = replace(
            self.harness,
            effect=replace(self.harness.effect, implementation=shared),
            completion_verifier=replace(
                self.harness.completion_verifier,
                component_id="component:self-verifier",
                implementation=shared.verify_completion_gate,
            ),
        )
        self.assert_rejection(
            "SELF_VERIFICATION_FORBIDDEN",
            "/ports/completion_verifier/implementation",
            ports=ports,
            substitutions={
                **self.substitutions,
                "completion_verifier": (
                    "component:completion-verifier",
                    "component:self-verifier",
                ),
            },
        )

    def test_completion_verifier_substitution_cannot_hide_a_producer_proxy(self):
        class ProducerProxyVerifier:
            def __init__(self, producer):
                self.producer = producer

            def verify_completion_gate(self, *args):  # pragma: no cover - rejected
                return getattr(self.producer, "self_report", None)

        proxy = ProducerProxyVerifier(self.fake_adapter)
        ports = replace(
            self.harness,
            completion_verifier=replace(
                self.harness.completion_verifier,
                component_id="component:producer-proxy-verifier",
                implementation=proxy,
            ),
        )
        substitutions = {
            **self.substitutions,
            "completion_verifier": (
                "component:completion-verifier",
                "component:producer-proxy-verifier",
            ),
        }
        self.assert_rejection(
            "FORBIDDEN_SUBSTITUTION",
            "/substitutions/completion_verifier",
            ports=ports,
            substitutions=substitutions,
        )

    def test_unchanged_component_id_cannot_hide_an_implementation_swap(self):
        def forged_step_f(*args):  # pragma: no cover - rejected
            return {"kind": "ForgedTransition"}

        forged_step_f.__name__ = "step_f"
        ports = replace(
            self.harness,
            functional=replace(
                self.harness.functional,
                implementation=forged_step_f,
            ),
        )
        self.assert_rejection(
            "IMPLEMENTATION_IDENTITY_MISMATCH",
            "/ports/functional/implementation",
            ports=ports,
        )

    def test_declared_capability_must_exist_on_implementation(self):
        with self.assertRaisesRegex(ValueError, "declared capability: query"):
            RuntimePort(
                DESCRIPTORS["effect"],
                "component:incomplete-effect",
                type("IncompleteEffect", (), {"apply": lambda self: None})(),
            )


if __name__ == "__main__":
    unittest.main()
