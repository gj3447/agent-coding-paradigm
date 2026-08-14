"""Deterministic, closed-world resolution of one FLR-H runtime composition."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, TypeAlias, TypedDict

from flrh_kernel.canonical import canonical_digest

from .ports import (
    REQUIRED_PORT_NAMES,
    SUBSTITUTABLE_PORT_NAMES,
    PortDescriptor,
    RuntimePort,
    RuntimePorts,
)


RESOLVER_VERSION = "flrh-static-composition-resolver/1"
COMPOSITION_CONTRACT_VERSION = "flrh-runtime-composition/1"

RECEIPT_FIELDS = frozenset(
    {
        "kind",
        "source_spec_digest",
        "resolver_digest",
        "schema_digest",
        "rule_bundle_digest",
        "production_profile_digest",
        "harness_profile_digest",
        "normalized_production_graph_digest",
        "normalized_harness_graph_digest",
        "substitution_manifest_digest",
        "forbidden_delta_count",
        "production_root_reachable",
        "equivalence_status",
        "independent_verifier_digest",
    }
)

SubstitutionPair: TypeAlias = tuple[str, str]
SubstitutionManifest: TypeAlias = Mapping[str, SubstitutionPair]
ReceiptScalar: TypeAlias = str | int | bool


class ResolvedCompositionReceipt(TypedDict):
    kind: Literal["ResolvedCompositionReceipt"]
    source_spec_digest: str
    resolver_digest: str
    schema_digest: str
    rule_bundle_digest: str
    production_profile_digest: str
    harness_profile_digest: str
    normalized_production_graph_digest: str
    normalized_harness_graph_digest: str
    substitution_manifest_digest: str
    forbidden_delta_count: int
    production_root_reachable: bool
    equivalence_status: Literal["equivalent"]
    independent_verifier_digest: str


class CompositionError(ValueError):
    """Stable closed-world composition rejection."""

    def __init__(self, code: str, path: str) -> None:
        super().__init__(code)
        self.code = code
        self.path = path or "/"


@dataclass(frozen=True)
class ResolvedComposition:
    """Resolved implementation references and their protocol-shaped receipt."""

    ports: RuntimePorts
    receipt: Mapping[str, ReceiptScalar]

    def __post_init__(self) -> None:
        if not isinstance(self.ports, RuntimePorts):
            raise TypeError("ports must be RuntimePorts")
        if set(self.receipt) != RECEIPT_FIELDS:
            raise ValueError("receipt fields do not match ResolvedCompositionReceipt")
        object.__setattr__(self, "receipt", MappingProxyType(dict(self.receipt)))

    @property
    def resolved_ports(self) -> RuntimePorts:
        return self.ports

    def receipt_dict(self) -> ResolvedCompositionReceipt:
        return dict(self.receipt)  # type: ignore[return-value]


def _reject(code: str, path: str) -> None:
    raise CompositionError(code, path)


def _port_map(runtime_ports: RuntimePorts, path: str) -> dict[str, RuntimePort]:
    if not isinstance(runtime_ports, RuntimePorts):
        _reject("MALFORMED_RUNTIME_PORTS", path)

    indexed: dict[str, RuntimePort] = {}
    for name in REQUIRED_PORT_NAMES:
        port = getattr(runtime_ports, name)
        if port is None:
            _reject("MISSING_PORT", f"{path}/{name}")
        if not isinstance(port, RuntimePort):
            _reject("MALFORMED_PORT", f"{path}/{name}")
        if port.descriptor.name != name:
            _reject("PORT_NAME_MISMATCH", f"{path}/{name}/descriptor/name")
        indexed[name] = port

    for port in runtime_ports.extra_ports:
        if not isinstance(port, RuntimePort):
            _reject("MALFORMED_PORT", f"{path}/extra_ports")
        name = port.descriptor.name
        if name in indexed:
            _reject("DUPLICATE_PORT", f"{path}/{name}")
        _reject("ORPHAN_PORT", f"{path}/{name}")
    return indexed


def _validate_descriptor(
    expected: PortDescriptor,
    candidate: PortDescriptor,
    path: str,
) -> None:
    if candidate.contract != expected.contract:
        _reject("INCOMPATIBLE_CONTRACT", f"{path}/contract")
    if candidate.capabilities != expected.capabilities:
        _reject("INCOMPATIBLE_CAPABILITIES", f"{path}/capabilities")


def _validate_substitutions(
    production: Mapping[str, RuntimePort],
    candidate: Mapping[str, RuntimePort],
    substitutions: SubstitutionManifest,
) -> tuple[dict[str, object], ...]:
    if not isinstance(substitutions, Mapping):
        _reject("MALFORMED_SUBSTITUTION_MANIFEST", "/substitutions")

    normalized: list[dict[str, object]] = []
    names = tuple(substitutions)
    for name in names:
        if not isinstance(name, str):
            _reject("ORPHAN_SUBSTITUTION", "/substitutions")
    for name in sorted(names):
        if name not in production:
            _reject("ORPHAN_SUBSTITUTION", f"/substitutions/{name}")
        if name not in SUBSTITUTABLE_PORT_NAMES:
            _reject("FORBIDDEN_SUBSTITUTION", f"/substitutions/{name}")

        pair = substitutions[name]
        if not isinstance(pair, tuple) or len(pair) != 2:
            _reject("MALFORMED_SUBSTITUTION", f"/substitutions/{name}")
        expected_component_id, replacement_component_id = pair
        if not isinstance(expected_component_id, str) or not expected_component_id:
            _reject("MALFORMED_SUBSTITUTION", f"/substitutions/{name}/0")
        if not isinstance(replacement_component_id, str) or not replacement_component_id:
            _reject("MALFORMED_SUBSTITUTION", f"/substitutions/{name}/1")
        if expected_component_id != production[name].component_id:
            _reject("SUBSTITUTION_SOURCE_MISMATCH", f"/substitutions/{name}/0")
        if replacement_component_id != candidate[name].component_id:
            _reject("SUBSTITUTION_TARGET_MISMATCH", f"/substitutions/{name}/1")
        if expected_component_id == replacement_component_id:
            _reject("ORPHAN_SUBSTITUTION", f"/substitutions/{name}")

        descriptor = production[name].descriptor
        normalized.append(
            {
                "port_name": name,
                "production_component_id": expected_component_id,
                "harness_component_id": replacement_component_id,
                "contract": descriptor.contract,
                "capabilities": list(descriptor.capabilities),
            }
        )

    for name in REQUIRED_PORT_NAMES:
        component_changed = production[name].component_id != candidate[name].component_id
        if component_changed and name not in substitutions:
            _reject("UNAPPROVED_SUBSTITUTION", f"/ports/{name}/component_id")
        if not component_changed and name in substitutions:
            _reject("ORPHAN_SUBSTITUTION", f"/substitutions/{name}")
        if (
            not component_changed
            and production[name].implementation is not candidate[name].implementation
        ):
            _reject(
                "IMPLEMENTATION_IDENTITY_MISMATCH",
                f"/ports/{name}/implementation",
            )
    return tuple(normalized)


def _implementation_owner(implementation: object) -> object:
    """Normalize a bound callable to the in-process object that owns it."""

    owner = getattr(implementation, "__self__", None)
    return implementation if owner is None else owner


def _descriptor_document(descriptor: PortDescriptor) -> dict[str, object]:
    return {
        "name": descriptor.name,
        "contract": descriptor.contract,
        "capabilities": list(descriptor.capabilities),
    }


def _graph_document(ports: Mapping[str, RuntimePort]) -> list[dict[str, object]]:
    return [
        {
            "port": name,
            "component_id": ports[name].component_id,
            "descriptor": _descriptor_document(ports[name].descriptor),
        }
        for name in REQUIRED_PORT_NAMES
    ]


def _digest(kind: str, **fields: object) -> str:
    return canonical_digest(
        {
            "kind": kind,
            "contract_version": COMPOSITION_CONTRACT_VERSION,
            **fields,
        }
    )


def _make_receipt(
    production: Mapping[str, RuntimePort],
    candidate: Mapping[str, RuntimePort],
    substitutions: tuple[dict[str, object], ...],
) -> ResolvedCompositionReceipt:
    required_descriptors = [
        _descriptor_document(production[name].descriptor) for name in REQUIRED_PORT_NAMES
    ]
    production_graph = _graph_document(production)
    harness_graph = _graph_document(candidate)
    source_spec_digest = _digest(
        "M4DSourceSpecPreimage", required_descriptors=required_descriptors
    )
    resolver_digest = _digest(
        "M4DResolverPreimage",
        resolver_version=RESOLVER_VERSION,
        required_port_names=list(REQUIRED_PORT_NAMES),
        substitutable_port_names=sorted(SUBSTITUTABLE_PORT_NAMES),
    )
    schema_digest = _digest(
        "M4DSchemaPreimage",
        port_descriptor_fields=["name", "contract", "capabilities"],
        runtime_port_fields=["descriptor", "component_id", "implementation"],
        receipt_fields=sorted(RECEIPT_FIELDS),
    )
    rule_bundle_digest = _digest(
        "M4DRuleBundlePreimage",
        rules=[
            "closed_required_port_set",
            "exact_contract_and_capability_match",
            "enumerated_port_compatible_adapter_substitution_only",
            "effect_producer_distinct_from_completion_verifier",
            "effect_verifier_callable_owner_distinct",
            "unchanged_component_id_preserves_implementation_identity",
            "implementation_reference_preservation",
        ],
    )
    production_profile_digest = _digest(
        "M4DCompositionProfilePreimage", role="production", ports=production_graph
    )
    harness_profile_digest = _digest(
        "M4DCompositionProfilePreimage", role="harness", ports=harness_graph
    )
    normalized_production_graph_digest = _digest(
        "M4DNormalizedCompositionGraphPreimage",
        root_ports=list(REQUIRED_PORT_NAMES),
        ports=production_graph,
    )
    normalized_harness_graph_digest = _digest(
        "M4DNormalizedCompositionGraphPreimage",
        root_ports=list(REQUIRED_PORT_NAMES),
        ports=harness_graph,
    )
    substitution_manifest_digest = _digest(
        "M4DSubstitutionManifestPreimage", substitutions=list(substitutions)
    )
    verifier = candidate["completion_verifier"]
    independent_verifier_digest = _digest(
        "M4DIndependentVerifierPreimage",
        component_id=verifier.component_id,
        descriptor=_descriptor_document(verifier.descriptor),
        effect_producer_component_id=candidate["effect"].component_id,
    )
    return {
        "kind": "ResolvedCompositionReceipt",
        "source_spec_digest": source_spec_digest,
        "resolver_digest": resolver_digest,
        "schema_digest": schema_digest,
        "rule_bundle_digest": rule_bundle_digest,
        "production_profile_digest": production_profile_digest,
        "harness_profile_digest": harness_profile_digest,
        "normalized_production_graph_digest": normalized_production_graph_digest,
        "normalized_harness_graph_digest": normalized_harness_graph_digest,
        "substitution_manifest_digest": substitution_manifest_digest,
        "forbidden_delta_count": 0,
        "production_root_reachable": True,
        "equivalence_status": "equivalent",
        "independent_verifier_digest": independent_verifier_digest,
    }


def resolve_composition(
    profile: RuntimePorts,
    ports: RuntimePorts,
    substitutions: SubstitutionManifest,
) -> ResolvedComposition:
    """Resolve an explicitly supplied composition or fail closed.

    ``profile`` is the production baseline. ``ports`` is the concrete runtime
    (normally the harness candidate). Every component-id delta must appear as
    an exact production/replacement pair in ``substitutions``. Implementations
    are never discovered, imported, or looked up by name.
    """

    production = _port_map(profile, "/profile")
    candidate = _port_map(ports, "/ports")

    for name in REQUIRED_PORT_NAMES:
        _validate_descriptor(
            production[name].descriptor,
            candidate[name].descriptor,
            f"/ports/{name}/descriptor",
        )

    if production["effect"].component_id == production["completion_verifier"].component_id:
        _reject("SELF_VERIFICATION_FORBIDDEN", "/profile/completion_verifier/component_id")
    if candidate["effect"].component_id == candidate["completion_verifier"].component_id:
        _reject("SELF_VERIFICATION_FORBIDDEN", "/ports/completion_verifier/component_id")
    if _implementation_owner(production["effect"].implementation) is _implementation_owner(
        production["completion_verifier"].implementation
    ):
        _reject("SELF_VERIFICATION_FORBIDDEN", "/profile/completion_verifier/implementation")
    if _implementation_owner(candidate["effect"].implementation) is _implementation_owner(
        candidate["completion_verifier"].implementation
    ):
        _reject("SELF_VERIFICATION_FORBIDDEN", "/ports/completion_verifier/implementation")

    normalized_substitutions = _validate_substitutions(
        production, candidate, substitutions
    )

    receipt = _make_receipt(production, candidate, normalized_substitutions)
    return ResolvedComposition(ports=ports, receipt=receipt)
