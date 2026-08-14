#!/usr/bin/env python3
"""Deterministic builders for the bounded M4D outer-closure candidate."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Dict, Iterable, Mapping

from flrh_kernel import step_f
from flrh_kernel.canonical import canonical_digest
from flrh_logic import solve_l
from flrh_lr_seam import project_lr
from lr_seam_fixtures import materialize_query_batch


ROOT = Path(__file__).resolve().parents[1]
M4D_CONTRACT = "flrh-m4d-outer-closure/1"
M4D_PROFILE = "flrh-m4d-single-effect-outer-closure/1"

# PROPOSED: exact component identity for the bounded M4D profile.
M4D_PRODUCTION_COMPONENT_IDS: Mapping[str, str] = MappingProxyType(
    {
        "functional": "component:functional-python",
        "logic": "component:logic-python",
        "lr": "component:lr-python",
        "reactive": "component:reactive-python",
        "authority": "component:authority-python",
        "effect": "component:production-effect-port",
        "control_journal": "component:sqlite-control-journal",
        "receipt_ingress": "component:m4d-receipt-ingress",
        "completion_verifier": "component:m4d-independent-completion-verifier",
    }
)
M4D_RUNTIME_COMPONENT_IDS: Mapping[str, str] = MappingProxyType(
    {
        **M4D_PRODUCTION_COMPONENT_IDS,
        "effect": "component:fake-adapter",
    }
)
M4D_EFFECT_SUBSTITUTIONS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "effect": (
            M4D_PRODUCTION_COMPONENT_IDS["effect"],
            M4D_RUNTIME_COMPONENT_IDS["effect"],
        )
    }
)


def frozen_composition_identity() -> Dict[str, Any]:
    """Return fresh evidence-shaped values for the exact M4D composition."""

    return {
        "production_component_ids": dict(M4D_PRODUCTION_COMPONENT_IDS),
        "runtime_component_ids": dict(M4D_RUNTIME_COMPONENT_IDS),
        "substitutions": {
            name: list(pair) for name, pair in M4D_EFFECT_SUBSTITUTIONS.items()
        },
    }


def fresh(value: Any) -> Any:
    return copy.deepcopy(value)


def load_cases() -> Dict[str, Any]:
    return json.loads((ROOT / "fixtures/m4d/cases.json").read_text(encoding="utf-8"))


def load_control_profile() -> Dict[str, Any]:
    return json.loads((ROOT / "spec/run-fsm.v1.json").read_text(encoding="utf-8"))


def build_receipt_event(m4c_evidence: Mapping[str, Any]) -> Dict[str, Any]:
    """Turn the confirmed action receipt into the next accepted F event."""

    action_receipt = fresh(m4c_evidence["action_receipt"])
    prior_snapshot = m4c_evidence["f_transition"]["next_snapshot"]
    original_event = m4c_evidence["accepted_event"]
    receipt_digest = canonical_digest(action_receipt)
    identity_suffix = receipt_digest.removeprefix("sha256:")
    return {
        "kind": "AcceptedEvent",
        "event_id": f"evt:m4d:receipt:{identity_suffix}",
        "payload": {
            "event_type": "flrh.m1.observation-recorded/1",
            "aggregate_id": prior_snapshot["aggregate_id"],
            "expected_revision": prior_snapshot["revision"],
            "observation": {
                "kind": "ActionReceiptObservation",
                "receipt_digest": receipt_digest,
                "receipt": action_receipt,
            },
            "mark_complete": True,
            "effect_request": None,
        },
        "occurred_at": "2026-08-11T00:00:00Z",
        "received_at": "2026-08-11T00:00:01Z",
        "logical_time": 2,
        "correlation_id": original_event["correlation_id"],
        "causation_id": action_receipt["attempt_id"],
        "idempotency_key": f"ingress:m4d:receipt:{identity_suffix}",
        "versions": fresh(original_event["versions"]),
    }


def reingest_receipt(
    m4c_evidence: Mapping[str, Any], semantic_ports: Any = None
) -> Dict[str, Any]:
    """Run the receipt through live F, prior-aware L, and an empty LR query."""

    functional = step_f if semantic_ports is None else semantic_ports.functional.implementation
    logic = solve_l if semantic_ports is None else semantic_ports.logic.implementation
    lr = project_lr if semantic_ports is None else semantic_ports.lr.implementation
    receipt_event = build_receipt_event(m4c_evidence)
    f_transition = functional(
        fresh(m4c_evidence["f_transition"]["next_snapshot"]),
        fresh(receipt_event),
    )
    if f_transition.get("kind") != "FTransition":
        raise RuntimeError("M4D receipt event was rejected by public F")
    fact_inputs = [
        {
            "kind": "LFactDeltaInput",
            "schema_version": "flrh-l-input/1",
            "polarity": "positive",
            "delta": fresh(delta),
        }
        for delta in f_transition["fact_deltas"]
    ]
    l_result = logic(
        fresh(m4c_evidence["l_result"]["next_materialization"]),
        fresh(m4c_evidence["rule_bundle"]),
        fact_inputs,
        receipt_event["logical_time"],
    )
    if l_result.get("kind") != "LFixpointResult":
        raise RuntimeError("M4D receipt delta was rejected by public L")
    query_batch = materialize_query_batch(
        binding_profile=m4c_evidence["binding_profile"],
        l_result=l_result,
        rule_bundle=m4c_evidence["rule_bundle"],
        r_profile=m4c_evidence["r_profile"],
        queries=[],
    )
    lr_projection = lr(
        fresh(l_result),
        fresh(m4c_evidence["rule_bundle"]),
        fresh(m4c_evidence["r_profile"]),
        fresh(m4c_evidence["binding_profile"]),
        fresh(query_batch),
    )
    if lr_projection.get("kind") != "LRProjectionResult":
        raise RuntimeError("M4D empty completion query was rejected by public LR")
    return {
        "kind": "M4DReceiptReingestion",
        "schema_version": "flrh-m4d-reingestion/1",
        "accepted_event": receipt_event,
        "f_transition": fresh(f_transition),
        "l_fact_delta_inputs": fact_inputs,
        "l_result": fresh(l_result),
        "query_batch": fresh(query_batch),
        "lr_projection": fresh(lr_projection),
    }


def control_event(
    profile: Mapping[str, Any],
    event_type: str,
    sequence: int,
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    authorities = profile["event_authority"][event_type]
    if len(authorities) != 1:
        raise ValueError("M4D fixture requires one exact event authority")
    authority = authorities[0]
    return {
        "type": event_type,
        "actor_role": authority["actor_role"],
        "capability": authority["capability"],
        "event_id": f"m4d:event:{sequence:02d}:{event_type.lower()}",
        "payload": fresh(payload),
    }


def guard_results(trace_row: Mapping[str, Any]) -> Dict[str, bool]:
    guard = trace_row.get("guard")
    return {} if guard is None else {guard["name"]: bool(guard["result"])}


def m4c_control_inputs(
    profile: Mapping[str, Any], trace: Iterable[Mapping[str, Any]]
) -> list[tuple[Dict[str, Any], Dict[str, bool]]]:
    rows = []
    for sequence, row in enumerate(trace, start=1):
        rows.append(
            (
                control_event(profile, row["event"], sequence, row["evidence"]),
                guard_results(row),
            )
        )
    return rows


__all__ = [
    "M4D_CONTRACT",
    "M4D_EFFECT_SUBSTITUTIONS",
    "M4D_PROFILE",
    "M4D_PRODUCTION_COMPONENT_IDS",
    "M4D_RUNTIME_COMPONENT_IDS",
    "build_receipt_event",
    "control_event",
    "fresh",
    "frozen_composition_identity",
    "load_cases",
    "load_control_profile",
    "m4c_control_inputs",
    "reingest_receipt",
]
