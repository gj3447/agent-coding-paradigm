"""Public static-composition boundary for the provisional FLR-H runtime."""

from .composition import (
    COMPOSITION_CONTRACT_VERSION,
    RESOLVER_VERSION,
    CompositionError,
    ResolvedComposition,
    ResolvedCompositionReceipt,
    SubstitutionManifest,
    resolve_composition,
)
from .ports import (
    REQUIRED_PORT_NAMES,
    SUBSTITUTABLE_PORT_NAMES,
    PortDescriptor,
    RuntimePort,
    RuntimePorts,
)
from .control_store import (
    ControlConflictError,
    ControlFenceError,
    ControlJournal,
    ControlJournalError,
)

__all__ = [
    "COMPOSITION_CONTRACT_VERSION",
    "RESOLVER_VERSION",
    "REQUIRED_PORT_NAMES",
    "SUBSTITUTABLE_PORT_NAMES",
    "CompositionError",
    "ControlConflictError",
    "ControlFenceError",
    "ControlJournal",
    "ControlJournalError",
    "PortDescriptor",
    "ResolvedComposition",
    "ResolvedCompositionReceipt",
    "RuntimePort",
    "RuntimePorts",
    "SubstitutionManifest",
    "resolve_composition",
]
