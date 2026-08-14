"""Immutable port declarations for the static FLR-H runtime composition slice."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator


REQUIRED_PORT_NAMES = (
    "functional",
    "logic",
    "lr",
    "reactive",
    "authority",
    "effect",
    "control_journal",
    "receipt_ingress",
    "completion_verifier",
)

SUBSTITUTABLE_PORT_NAMES = frozenset(
    {"effect", "control_journal", "receipt_ingress"}
)


def _non_empty_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    return value


@dataclass(frozen=True)
class PortDescriptor:
    """The exact contract and capability set required at one named port."""

    name: str
    contract: str
    capabilities: tuple[str, ...]

    def __post_init__(self) -> None:
        _non_empty_text(self.name, "name")
        _non_empty_text(self.contract, "contract")
        capabilities = tuple(self.capabilities)
        if not capabilities:
            raise ValueError("capabilities must not be empty")
        if any(not isinstance(capability, str) or not capability for capability in capabilities):
            raise ValueError("capabilities must contain non-empty strings")
        if len(capabilities) != len(set(capabilities)):
            raise ValueError("capabilities must not contain duplicates")
        object.__setattr__(self, "capabilities", tuple(sorted(capabilities)))


@dataclass(frozen=True)
class RuntimePort:
    """A concrete component reference bound to an exact port descriptor."""

    descriptor: PortDescriptor
    component_id: str
    implementation: Any

    def __post_init__(self) -> None:
        if not isinstance(self.descriptor, PortDescriptor):
            raise TypeError("descriptor must be a PortDescriptor")
        _non_empty_text(self.component_id, "component_id")
        if self.implementation is None:
            raise ValueError("implementation must not be None")
        for capability in self.descriptor.capabilities:
            operation = getattr(self.implementation, capability, None)
            direct_function = (
                callable(self.implementation)
                and getattr(self.implementation, "__name__", None) == capability
            )
            if not callable(operation) and not direct_function:
                raise ValueError(
                    f"implementation does not provide declared capability: {capability}"
                )


@dataclass(frozen=True)
class RuntimePorts:
    """Closed static composition surface; no discovery or service lookup occurs."""

    functional: RuntimePort
    logic: RuntimePort
    lr: RuntimePort
    reactive: RuntimePort
    authority: RuntimePort
    effect: RuntimePort
    control_journal: RuntimePort
    receipt_ingress: RuntimePort
    completion_verifier: RuntimePort
    extra_ports: tuple[RuntimePort, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "extra_ports", tuple(self.extra_ports))

    def required_items(self) -> Iterator[tuple[str, RuntimePort]]:
        for name in REQUIRED_PORT_NAMES:
            yield name, getattr(self, name)
