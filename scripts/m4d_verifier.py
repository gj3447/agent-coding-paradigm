#!/usr/bin/env python3
"""Independent verifier for the bounded M4D outer-closure candidate."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Mapping

from flrh_control import step_control
from flrh_kernel import step_f
from flrh_kernel.canonical import CanonicalizationError, canonical_digest
from flrh_logic import solve_l
from flrh_lr_seam import project_lr
from lr_seam_fixtures import materialize_query_batch
from m4c_verifier import verify_m4c_evidence
from m4d_fixtures import M4D_CONTRACT, M4D_PROFILE, frozen_composition_identity
from flrh_runtime_candidate import PortDescriptor, RuntimePort, RuntimePorts, resolve_composition


_PORT_DESCRIPTORS = {
    "functional": ("flrh-f-kernel/1", ("step_f",)),
    "logic": ("flrh-l-kernel/1", ("solve_l",)),
    "lr": ("flrh-lr-seam/1", ("project_lr",)),
    "reactive": ("flrh-r-kernel/1", ("step_r",)),
    "authority": ("flrh-h-authority/1", ("project_h_intent",)),
    "effect": ("flrh-effect-adapter/1", ("apply", "query")),
    "control_journal": (
        "flrh-control-journal-port/1",
        ("append", "history", "verify"),
    ),
    "receipt_ingress": ("flrh-receipt-ingress-port/1", ("reingest_receipt",)),
    "completion_verifier": (
        "flrh-completion-verifier-port/1",
        ("verify_completion_gate",),
    ),
}


class _Mismatch(Exception):
    def __init__(self, path: str, expected: Any = None, actual: Any = None) -> None:
        super().__init__(path)
        self.path = path or "/"
        self.expected = expected
        self.actual = actual


def _child(path: str, token: Any) -> str:
    encoded = str(token).replace("~", "~0").replace("/", "~1")
    return f"{path}/{encoded}" if path else f"/{encoded}"


def _same(expected: Any, actual: Any, path: str) -> None:
    if type(expected) is not type(actual):
        raise _Mismatch(path)
    if isinstance(expected, dict):
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        if missing:
            raise _Mismatch(_child(path, missing[0]))
        if extra:
            raise _Mismatch(_child(path, extra[0]))
        for key in sorted(expected):
            _same(expected[key], actual[key], _child(path, key))
        return
    if isinstance(expected, list):
        if len(expected) != len(actual):
            raise _Mismatch(path)
        for index, item in enumerate(expected):
            _same(item, actual[index], _child(path, index))
        return
    if expected != actual:
        raise _Mismatch(path, expected, actual)


def _failure(path: str, expected: Any = None, actual: Any = None) -> Dict[str, Any]:
    context: Dict[str, Any] = {}
    if isinstance(expected, (str, int, bool)):
        context["expected"] = expected
    if isinstance(actual, (str, int, bool)):
        context["actual"] = actual
    return {
        "kind": "M4DVerificationFailure",
        "schema_version": "flrh-m4d-verification/1",
        "contract_version": M4D_CONTRACT,
        "code": "OUTER_CLOSURE_MISMATCH",
        "path": path or "/",
        "context": context,
    }


def _exact_receipt_event(
    event: Any,
    parent: Mapping[str, Any],
) -> Dict[str, Any]:
    if not isinstance(event, dict):
        raise _Mismatch("/receipt_reingestion/accepted_event")
    receipt = parent["action_receipt"]
    receipt_digest = canonical_digest(receipt)
    suffix = receipt_digest.removeprefix("sha256:")
    prior = parent["f_transition"]["next_snapshot"]
    original = parent["accepted_event"]
    expected = {
        "kind": "AcceptedEvent",
        "event_id": f"evt:m4d:receipt:{suffix}",
        "payload": {
            "event_type": "flrh.m1.observation-recorded/1",
            "aggregate_id": prior["aggregate_id"],
            "expected_revision": prior["revision"],
            "observation": {
                "kind": "ActionReceiptObservation",
                "receipt_digest": receipt_digest,
                "receipt": copy.deepcopy(receipt),
            },
            "mark_complete": True,
            "effect_request": None,
        },
        "occurred_at": "2026-08-11T00:00:00Z",
        "received_at": "2026-08-11T00:00:01Z",
        "logical_time": 2,
        "correlation_id": original["correlation_id"],
        "causation_id": receipt["attempt_id"],
        "idempotency_key": f"ingress:m4d:receipt:{suffix}",
        "versions": copy.deepcopy(original["versions"]),
    }
    _same(expected, event, "/receipt_reingestion/accepted_event")
    return event


def _check_composition(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise _Mismatch("/composition")
    expected_keys = {
        "kind",
        "production_component_ids",
        "runtime_component_ids",
        "substitutions",
        "receipt",
    }
    if set(value) != expected_keys:
        raise _Mismatch("/composition")
    _same("M4DCompositionEvidence", value["kind"], "/composition/kind")
    production = value["production_component_ids"]
    runtime = value["runtime_component_ids"]
    if not isinstance(production, dict) or not isinstance(runtime, dict):
        raise _Mismatch("/composition/runtime_component_ids")
    required = {
        "functional", "logic", "lr", "reactive", "authority", "effect",
        "control_journal", "receipt_ingress", "completion_verifier",
    }
    if set(production) != required or set(runtime) != required:
        raise _Mismatch("/composition/runtime_component_ids")
    frozen_identity = frozen_composition_identity()
    _same(
        frozen_identity["production_component_ids"],
        production,
        "/composition/production_component_ids",
    )
    _same(
        frozen_identity["runtime_component_ids"],
        runtime,
        "/composition/runtime_component_ids",
    )
    substitutions = value["substitutions"]
    _same(
        frozen_identity["substitutions"],
        substitutions,
        "/composition/substitutions",
    )
    if runtime["effect"] == runtime["completion_verifier"]:
        raise _Mismatch("/composition/runtime_component_ids/completion_verifier")
    expected_substitution = {
        "effect": [production["effect"], runtime["effect"]]
    }
    _same(expected_substitution, substitutions, "/composition/substitutions")
    for name in sorted(required - {"effect"}):
        _same(production[name], runtime[name], f"/composition/runtime_component_ids/{name}")

    implementations: dict[tuple[str, str], Any] = {}

    def ports(ids: Mapping[str, str]) -> RuntimePorts:
        def capability_stub(
            name: str,
            component_id: str,
            capabilities: tuple[str, ...],
        ) -> Any:
            key = (name, component_id)
            if key in implementations:
                return implementations[key]

            def unavailable(*args: Any, **kwargs: Any) -> None:
                raise RuntimeError(f"detached verifier stub cannot execute {name}")

            implementation = SimpleNamespace(
                **{capability: unavailable for capability in capabilities}
            )
            implementations[key] = implementation
            return implementation

        return RuntimePorts(
            **{
                name: RuntimePort(
                    PortDescriptor(name, contract, capabilities),
                    ids[name],
                    capability_stub(name, ids[name], capabilities),
                )
                for name, (contract, capabilities) in _PORT_DESCRIPTORS.items()
            }
        )

    resolved = resolve_composition(
        ports(production),
        ports(runtime),
        {name: tuple(pair) for name, pair in substitutions.items()},
    )

    receipt = value["receipt"]
    if not isinstance(receipt, dict):
        raise _Mismatch("/composition/receipt")
    receipt_keys = {
        "kind", "source_spec_digest", "resolver_digest", "schema_digest",
        "rule_bundle_digest", "production_profile_digest",
        "harness_profile_digest", "normalized_production_graph_digest",
        "normalized_harness_graph_digest", "substitution_manifest_digest",
        "forbidden_delta_count", "production_root_reachable",
        "equivalence_status", "independent_verifier_digest",
    }
    if set(receipt) != receipt_keys:
        raise _Mismatch("/composition/receipt")
    fixed = {
        "kind": "ResolvedCompositionReceipt",
        "forbidden_delta_count": 0,
        "production_root_reachable": True,
        "equivalence_status": "equivalent",
    }
    for name, expected in fixed.items():
        _same(expected, receipt[name], f"/composition/receipt/{name}")
    for name, digest in receipt.items():
        if name.endswith("_digest") and (
            not isinstance(digest, str)
            or len(digest) != 71
            or not digest.startswith("sha256:")
        ):
            raise _Mismatch(f"/composition/receipt/{name}")
    _same(resolved.receipt_dict(), receipt, "/composition/receipt")
    return value


def _expected_control_payloads(
    parent: Mapping[str, Any],
    reingestion: Mapping[str, Any],
    closure: Mapping[str, Any] | None,
) -> list[Dict[str, Any]]:
    accepted = reingestion["accepted_event"]
    f_transition = reingestion["f_transition"]
    l_result = reingestion["l_result"]
    projection = reingestion["lr_projection"]
    payloads = [copy.deepcopy(row["evidence"]) for row in parent["trace"]]
    payloads.extend(
        [
            {
                "empty_pending_interrupt_ledger": {
                    "kind": "M4DPendingInterruptLedger",
                    "entries": [],
                },
                "accepted_receipt_event": copy.deepcopy(accepted),
            },
            {
                "accepted_event_digest": canonical_digest(accepted),
                "cursor": {
                    "kind": "M4DBoundedReceiptCursor",
                    "event_id": accepted["event_id"],
                    "idempotency_key": accepted["idempotency_key"],
                    "logical_time": accepted["logical_time"],
                },
            },
            {
                "state_digest": canonical_digest(f_transition["next_snapshot"]),
                "support_digest": canonical_digest(
                    {
                        "kind": "M4DSupportEvidencePreimage",
                        "contract_version": M4D_CONTRACT,
                        "base_supports": copy.deepcopy(
                            l_result["next_materialization"]["base_supports"]
                        ),
                        "derived_supports": copy.deepcopy(
                            l_result["next_materialization"]["derived_supports"]
                        ),
                    }
                ),
                "frontier_receipt": {
                    "kind": "M4DClosedEpochReceipt",
                    "logical_time": accepted["logical_time"],
                    "l_fixpoint_digest": l_result["fixpoint_digest"],
                    "closed_f_phase": f_transition["next_snapshot"]["phase"],
                },
            },
            {
                "empty_stable_proposal_batch": {
                    "kind": "M4DEmptyStableProposalBatch",
                    "logical_time": accepted["logical_time"],
                    "effect_proposals": copy.deepcopy(f_transition["effect_proposals"]),
                    "lr_projection_digest": projection["projection_digest"],
                    "command": projection["command"],
                }
            },
        ]
    )
    if closure is not None:
        payloads.append(
            {
                "independent_closure_receipt": copy.deepcopy(closure),
                "empty_unknown_effect_ledger": {
                    "kind": "M4DUnknownEffectLedger",
                    "entries": [],
                },
            }
        )
    return payloads


_EXPECTED_TRACE = [
    ("INIT", "START", "INGEST"),
    ("INGEST", "EVENT_ACCEPTED", "STABILIZE"),
    ("STABILIZE", "EPOCH_STABLE", "PLAN_EFFECTS"),
    ("PLAN_EFFECTS", "EFFECT_AUTHORIZED", "COMMIT_INTENT"),
    ("COMMIT_INTENT", "INTENT_COMMITTED", "EXECUTE"),
    ("EXECUTE", "ATTEMPT_RECORDED", "RECONCILE"),
    ("RECONCILE", "EFFECT_RESULT_CONFIRMED", "HONOR_PENDING_INTERRUPT"),
    ("HONOR_PENDING_INTERRUPT", "NO_PENDING_INTERRUPT", "INGEST"),
    ("INGEST", "EVENT_ACCEPTED", "STABILIZE"),
    ("STABILIZE", "EPOCH_STABLE", "PLAN_EFFECTS"),
    ("PLAN_EFFECTS", "NO_EFFECTS", "VERIFY_COMPLETION"),
    ("VERIFY_COMPLETION", "VERIFIED_COMPLETE", "SUCCEEDED"),
]

_CONTROL_ROW_KEYS = {
    "sequence",
    "event",
    "event_digest",
    "result",
    "result_digest",
    "source_state",
    "target_state",
    "transition_id",
}


def _verify_control_history(
    journal: Any,
    parent: Mapping[str, Any],
    reingestion: Mapping[str, Any],
    closure: Mapping[str, Any] | None,
    expected_count: int,
    path: str,
) -> None:
    if not isinstance(journal, list) or len(journal) != expected_count:
        raise _Mismatch(path)
    profile = json.loads(
        (Path(__file__).resolve().parents[1] / "spec/run-fsm.v1.json").read_text(
            encoding="utf-8"
        )
    )
    payloads = _expected_control_payloads(parent, reingestion, closure)
    if len(payloads) != expected_count:
        raise _Mismatch(path)
    expected_state = "INIT"
    for index, row in enumerate(journal):
        row_path = f"{path}/{index}"
        if not isinstance(row, dict):
            raise _Mismatch(row_path)
        if set(row) != _CONTROL_ROW_KEYS:
            raise _Mismatch(row_path)
        event_type = _EXPECTED_TRACE[index][1]
        _same(index + 1, row["sequence"], f"{row_path}/sequence")
        _same(expected_state, row["source_state"], f"{row_path}/source_state")
        _same(
            list(_EXPECTED_TRACE[index]),
            [row["source_state"], row["event"]["type"], row["target_state"]],
            row_path,
        )
        _same(
            f"m4d:event:{index + 1:02d}:{event_type.lower()}",
            row["event"]["event_id"],
            f"{row_path}/event/event_id",
        )
        _same(payloads[index], row["event"]["payload"], f"{row_path}/event/payload")
        _same(
            canonical_digest(row["event"]),
            row["event_digest"],
            f"{row_path}/event_digest",
        )
        _same(
            canonical_digest(row["result"]),
            row["result_digest"],
            f"{row_path}/result_digest",
        )
        guards = {
            2: {"frontier_passed": True},
            4: {"intent_durable": True},
            9: {"frontier_passed": True},
            11: {"completion_closed": True},
        }.get(index, {})
        replayed = step_control(profile, expected_state, row["event"], guards)
        _same(
            replayed["transition_id"],
            row["transition_id"],
            f"{row_path}/transition_id",
        )
        _same(
            row["transition_id"],
            row["result"]["transition_id"],
            f"{row_path}/result/transition_id",
        )
        _same(replayed, row["result"], f"{row_path}/result")
        _same(row["source_state"], row["result"]["source_state"], f"{row_path}/result/source_state")
        _same(row["target_state"], row["result"]["target_state"], f"{row_path}/result/target_state")
        expected_state = row["target_state"]
    expected_final = "VERIFY_COMPLETION" if expected_count == 11 else "SUCCEEDED"
    _same(expected_final, expected_state, f"{path}/{expected_count - 1}/target_state")


def _verify_preterminal_control(
    value: Any,
    parent: Mapping[str, Any],
    reingestion: Mapping[str, Any],
) -> Dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "kind", "history", "journal_verification", "prefix_digest"
    }:
        raise _Mismatch("/preterminal_control_receipt")
    _same(
        "M4DPreterminalControlReceipt",
        value["kind"],
        "/preterminal_control_receipt/kind",
    )
    _verify_control_history(
        value["history"],
        parent,
        reingestion,
        None,
        11,
        "/preterminal_control_receipt/history",
    )
    expected_report = {
        "kind": "M4DControlJournalVerification",
        "run_id": parent["accepted_event"]["correlation_id"],
        "profile_id": M4D_PROFILE,
        "workflow_version": parent["accepted_event"]["versions"]["workflow"],
        "state_schema_version": parent["accepted_event"]["versions"][
            "state_schema"
        ],
        "valid": True,
        "errors": [],
        "state": "VERIFY_COMPLETION",
        "status": "active",
        "transition_count": 11,
    }
    _same(
        expected_report,
        value["journal_verification"],
        "/preterminal_control_receipt/journal_verification",
    )
    without_digest = copy.deepcopy(value)
    supplied = without_digest.pop("prefix_digest")
    expected = canonical_digest(
        {
            "kind": "M4DPreterminalControlPreimage",
            "contract_version": M4D_CONTRACT,
            "receipt": without_digest,
        }
    )
    _same(expected, supplied, "/preterminal_control_receipt/prefix_digest")
    return value


def _verify_completion(
    parent: Any,
    reingestion: Any,
    composition: Any,
    preterminal_control: Any,
) -> Dict[str, Any]:
    parent_receipt = verify_m4c_evidence(parent)
    if parent_receipt.get("kind") != "M4CVerificationReceipt":
        raise _Mismatch("/m4c_evidence")
    if not isinstance(reingestion, dict) or set(reingestion) != {
        "kind", "schema_version", "accepted_event", "f_transition",
        "l_fact_delta_inputs", "l_result", "query_batch", "lr_projection",
    }:
        raise _Mismatch("/receipt_reingestion")
    _same("M4DReceiptReingestion", reingestion["kind"], "/receipt_reingestion/kind")
    _same("flrh-m4d-reingestion/1", reingestion["schema_version"], "/receipt_reingestion/schema_version")

    event = _exact_receipt_event(reingestion["accepted_event"], parent)
    f_transition = step_f(copy.deepcopy(parent["f_transition"]["next_snapshot"]), copy.deepcopy(event))
    if f_transition.get("kind") != "FTransition":
        raise _Mismatch("/receipt_reingestion/f_transition")
    _same(f_transition, reingestion["f_transition"], "/receipt_reingestion/f_transition")
    _same("closed", f_transition["next_snapshot"]["phase"], "/receipt_reingestion/f_transition/next_snapshot/phase")
    _same([], f_transition["effect_proposals"], "/receipt_reingestion/f_transition/effect_proposals")

    expected_inputs = [
        {
            "kind": "LFactDeltaInput",
            "schema_version": "flrh-l-input/1",
            "polarity": "positive",
            "delta": copy.deepcopy(delta),
        }
        for delta in f_transition["fact_deltas"]
    ]
    _same(expected_inputs, reingestion["l_fact_delta_inputs"], "/receipt_reingestion/l_fact_delta_inputs")
    l_result = solve_l(
        copy.deepcopy(parent["l_result"]["next_materialization"]),
        copy.deepcopy(parent["rule_bundle"]),
        expected_inputs,
        event["logical_time"],
    )
    if l_result.get("kind") != "LFixpointResult":
        raise _Mismatch("/receipt_reingestion/l_result")
    _same(l_result, reingestion["l_result"], "/receipt_reingestion/l_result")

    query_batch = materialize_query_batch(
        binding_profile=parent["binding_profile"],
        l_result=l_result,
        rule_bundle=parent["rule_bundle"],
        r_profile=parent["r_profile"],
        queries=[],
    )
    _same(query_batch, reingestion["query_batch"], "/receipt_reingestion/query_batch")
    projection = project_lr(
        copy.deepcopy(l_result),
        copy.deepcopy(parent["rule_bundle"]),
        copy.deepcopy(parent["r_profile"]),
        copy.deepcopy(parent["binding_profile"]),
        copy.deepcopy(query_batch),
    )
    if projection.get("kind") != "LRProjectionResult":
        raise _Mismatch("/receipt_reingestion/lr_projection")
    _same(projection, reingestion["lr_projection"], "/receipt_reingestion/lr_projection")
    _same([], projection["verdicts"], "/receipt_reingestion/lr_projection/verdicts")
    _same(None, projection["command"], "/receipt_reingestion/lr_projection/command")

    report = parent["m4b_verification"]
    if report != {
        "kind": "M4BVerificationReport",
        "run_id": parent["accepted_event"]["correlation_id"],
        "valid": True,
        "errors": [],
        "intent_count": 1,
        "receipt_count": 1,
        "pending_count": 0,
    }:
        raise _Mismatch("/m4c_evidence/m4b_verification")
    checked_composition = _check_composition(composition)
    checked_prefix = _verify_preterminal_control(
        preterminal_control, parent, reingestion
    )
    producer = checked_composition["runtime_component_ids"]["effect"]
    verifier = checked_composition["runtime_component_ids"]["completion_verifier"]
    without_digest = {
        "kind": "M4DIndependentClosureReceipt",
        "schema_version": "flrh-m4d-closure-receipt/1",
        "contract_version": M4D_CONTRACT,
        "profile_id": M4D_PROFILE,
        "decision": "VERIFIED_COMPLETE",
        "run_id": parent["accepted_event"]["correlation_id"],
        "effect_producer_component_id": producer,
        "completion_verifier_component_id": verifier,
        "parent_verification_digest": parent_receipt["verification_digest"],
        "action_receipt_digest": canonical_digest(parent["action_receipt"]),
        "receipt_event_digest": canonical_digest(event),
        "f_transition_digest": f_transition["transition_digest"],
        "l_fixpoint_digest": l_result["fixpoint_digest"],
        "lr_projection_digest": projection["projection_digest"],
        "composition_receipt_digest": canonical_digest(checked_composition["receipt"]),
        "preterminal_control_digest": checked_prefix["prefix_digest"],
        "pending_effect_count": 0,
        "unknown_effect_count": 0,
        "checks": [
            "parent_chain_independently_reverified",
            "action_receipt_bound_to_accepted_event",
            "receipt_event_reexecuted_through_f",
            "prior_materialization_reexecuted_through_l",
            "empty_lr_projection_reexecuted",
            "durable_effect_ledger_closed",
            "effect_producer_distinct_from_completion_verifier",
            "static_composition_receipt_closed",
            "preterminal_control_prefix_reverified",
        ],
    }
    result = copy.deepcopy(without_digest)
    result["closure_receipt_digest"] = canonical_digest(
        {
            "kind": "M4DClosureReceiptPreimage",
            "contract_version": M4D_CONTRACT,
            "receipt": without_digest,
        }
    )
    return result


def verify_completion_gate(
    m4c_evidence: Any,
    receipt_reingestion: Any,
    composition: Any,
    preterminal_control_receipt: Any,
) -> Dict[str, Any]:
    """Reexecute the full bounded completion predicate from detached values."""

    try:
        return _verify_completion(
            m4c_evidence,
            receipt_reingestion,
            composition,
            preterminal_control_receipt,
        )
    except _Mismatch as error:
        return _failure(error.path, error.expected, error.actual)
    except CanonicalizationError as error:
        return _failure(error.path)
    except (KeyError, IndexError, TypeError, ValueError):
        return _failure("/")


def verify_m4d_evidence(evidence: Any) -> Dict[str, Any]:
    """Verify the immutable outer-closure envelope and its control journal."""

    try:
        if not isinstance(evidence, dict):
            raise _Mismatch("/")
        expected_keys = {
            "kind", "schema_version", "contract_version", "profile_id",
            "replay_mode", "status", "m4c_evidence", "composition",
            "receipt_reingestion", "preterminal_control_receipt",
            "independent_closure_receipt",
            "control_run_id", "control_journal", "control_journal_verification",
            "terminal_receipt", "summary", "evidence_digest",
        }
        if set(evidence) != expected_keys:
            raise _Mismatch("/")
        fixed = {
            "kind": "M4DReplayEvidence",
            "schema_version": "flrh-m4d-replay/1",
            "contract_version": M4D_CONTRACT,
            "profile_id": M4D_PROFILE,
            "status": "OUTER_CLOSED",
        }
        for name, expected in fixed.items():
            _same(expected, evidence[name], f"/{name}")
        if evidence["replay_mode"] not in {"happy", "crash_after_external_success"}:
            raise _Mismatch("/replay_mode")
        parent = evidence["m4c_evidence"]
        expected_run_id = parent["accepted_event"]["correlation_id"]
        _same(expected_run_id, evidence["control_run_id"], "/control_run_id")
        _same(parent["replay_mode"], evidence["replay_mode"], "/replay_mode")
        closure = _verify_completion(
            parent,
            evidence["receipt_reingestion"],
            evidence["composition"],
            evidence["preterminal_control_receipt"],
        )
        _same(closure, evidence["independent_closure_receipt"], "/independent_closure_receipt")
        journal = evidence["control_journal"]
        _verify_control_history(
            journal,
            evidence["m4c_evidence"],
            evidence["receipt_reingestion"],
            closure,
            12,
            "/control_journal",
        )
        _same(
            evidence["preterminal_control_receipt"]["history"],
            journal[:11],
            "/preterminal_control_receipt/history",
        )
        report = evidence["control_journal_verification"]
        expected_report = {
            "kind": "M4DControlJournalVerification",
            "run_id": expected_run_id,
            "profile_id": M4D_PROFILE,
            "workflow_version": parent["accepted_event"]["versions"]["workflow"],
            "state_schema_version": parent["accepted_event"]["versions"][
                "state_schema"
            ],
            "valid": True,
            "errors": [],
            "state": "SUCCEEDED",
            "status": "succeeded",
            "transition_count": 12,
        }
        _same(expected_report, report, "/control_journal_verification")
        _same(closure, evidence["terminal_receipt"], "/terminal_receipt")
        expected_summary = {
            "status": "OUTER_CLOSED",
            "outer_fsm_stop_state": "SUCCEEDED",
            "outer_reducer_executed": True,
            "control_transition_count": len(journal),
            "receipt_reingested": True,
            "closed_f_phase": evidence["receipt_reingestion"]["f_transition"][
                "next_snapshot"
            ]["phase"],
            "empty_lr_command": evidence["receipt_reingestion"]["lr_projection"][
                "command"
            ]
            is None,
            "completion_verified_independently": closure[
                "effect_producer_component_id"
            ]
            != closure["completion_verifier_component_id"],
            "pending_effect_count": closure["pending_effect_count"],
            "unknown_effect_count": closure["unknown_effect_count"],
            "destination_mutation_count": parent["adapter_counts"][
                "mutation_count"
            ],
            "exactly_once_external_claim": False,
        }
        _same(expected_summary, evidence["summary"], "/summary")
        body = copy.deepcopy(evidence)
        supplied_digest = body.pop("evidence_digest")
        expected_digest = canonical_digest(
            {
                "kind": "M4DReplayEvidencePreimage",
                "contract_version": M4D_CONTRACT,
                "evidence": body,
            }
        )
        _same(expected_digest, supplied_digest, "/evidence_digest")
        return {
            "kind": "M4DVerificationReceipt",
            "schema_version": "flrh-m4d-verification/1",
            "contract_version": M4D_CONTRACT,
            "status": "OUTER_CLOSED",
            "run_id": evidence["control_run_id"],
            "control_transition_count": 12,
            "closure_receipt_digest": closure["closure_receipt_digest"],
            "evidence_digest": expected_digest,
        }
    except _Mismatch as error:
        return _failure(error.path, error.expected, error.actual)
    except CanonicalizationError as error:
        return _failure(error.path)
    except (KeyError, IndexError, TypeError, ValueError):
        return _failure("/")


__all__ = ["verify_completion_gate", "verify_m4d_evidence"]
