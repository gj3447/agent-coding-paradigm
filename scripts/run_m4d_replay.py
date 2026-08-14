#!/usr/bin/env python3
"""Execute the bounded reusable M4D outer-closure runtime candidate."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]

from flrh_authority import project_h_intent
from flrh_control import step_control
from flrh_harness import CrashInjected, DurableHarness, FakeAdapter, verify_run
from flrh_kernel import step_f
from flrh_kernel.canonical import canonical_bytes, canonical_digest
from flrh_logic import solve_l
from flrh_lr_seam import project_lr
from flrh_reactive import step_r
from flrh_runtime_candidate import (
    ControlJournal,
    PortDescriptor,
    ResolvedComposition,
    RuntimePort,
    RuntimePorts,
    resolve_composition,
)
from m4c_fixtures import (
    M4C_CONTRACT,
    build_l_inputs,
    build_low_risk_h_command,
    build_lr_inputs,
    build_receipt_binding,
    build_receipt_evidence,
    load_m1_expected_transition,
    load_m1_input,
)
from m4d_fixtures import (
    M4D_CONTRACT,
    M4D_EFFECT_SUBSTITUTIONS,
    M4D_PROFILE,
    M4D_PRODUCTION_COMPONENT_IDS,
    M4D_RUNTIME_COMPONENT_IDS,
    control_event,
    fresh,
    frozen_composition_identity,
    load_cases,
    load_control_profile,
    reingest_receipt,
)
from m4d_verifier import verify_completion_gate
from run_m4c_replay import _build_trace


FSM_PATH = ROOT / "spec/run-fsm.v1.json"
FSM_SHA256 = "sha256:" + hashlib.sha256(FSM_PATH.read_bytes()).hexdigest()


class ProductionEffectPort:
    """Production-shaped reference port; no real destination is bundled."""

    def apply(self, intent: Mapping[str, Any], generation: int) -> Dict[str, Any]:
        raise NotImplementedError("a production effect adapter must be supplied")

    def query(self, intent: Mapping[str, Any], generation: int) -> str:
        raise NotImplementedError("a production effect adapter must be supplied")


DESCRIPTORS = {
    "functional": PortDescriptor("functional", "flrh-f-kernel/1", ("step_f",)),
    "logic": PortDescriptor("logic", "flrh-l-kernel/1", ("solve_l",)),
    "lr": PortDescriptor("lr", "flrh-lr-seam/1", ("project_lr",)),
    "reactive": PortDescriptor("reactive", "flrh-r-kernel/1", ("step_r",)),
    "authority": PortDescriptor("authority", "flrh-h-authority/1", ("project_h_intent",)),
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


def _runtime_ports(
    effect: Any, component_ids: Mapping[str, str]
) -> RuntimePorts:
    implementations = {
        "functional": step_f,
        "logic": solve_l,
        "lr": project_lr,
        "reactive": step_r,
        "authority": project_h_intent,
        "effect": effect,
        "control_journal": ControlJournal,
        "receipt_ingress": reingest_receipt,
        "completion_verifier": verify_completion_gate,
    }
    return RuntimePorts(
        **{
            name: RuntimePort(
                DESCRIPTORS[name], component_ids[name], implementations[name]
            )
            for name in DESCRIPTORS
        }
    )


def _resolve_runtime() -> tuple[ResolvedComposition, Dict[str, Any]]:
    production = _runtime_ports(
        ProductionEffectPort, M4D_PRODUCTION_COMPONENT_IDS
    )
    runtime = _runtime_ports(FakeAdapter, M4D_RUNTIME_COMPONENT_IDS)
    substitutions = dict(M4D_EFFECT_SUBSTITUTIONS)
    resolved = resolve_composition(production, runtime, substitutions)
    evidence = {
        "kind": "M4DCompositionEvidence",
        **frozen_composition_identity(),
        "receipt": resolved.receipt_dict(),
    }
    return resolved, evidence


def build_composition_evidence() -> Dict[str, Any]:
    """Return the detached receipt for the exact runtime profile used below."""

    _resolved, evidence = _resolve_runtime()
    return evidence


class _ControlDriver:
    """Apply one pure control event at a time and durably fence its result."""

    def __init__(
        self,
        journal_type: type[ControlJournal],
        path: Path,
        profile: Mapping[str, Any],
        accepted_event: Mapping[str, Any],
        reopen_after_sequences: set[int],
    ) -> None:
        self.journal_type = journal_type
        self.path = path
        self.profile = profile
        self.run_id = accepted_event["correlation_id"]
        self.reopen_after_sequences = reopen_after_sequences
        self.sequence = 0
        self.now: Callable[[], int] = lambda: 200
        self.journal = journal_type(path, now=self.now)
        self.journal.create_run(
            self.run_id,
            profile_id=M4D_PROFILE,
            workflow_version=accepted_event["versions"]["workflow"],
            state_schema_version=accepted_event["versions"]["state_schema"],
        )
        self.token = self.journal.acquire_lease(
            self.run_id, "runner:m4d", ttl_seconds=100
        )

    def emit(
        self,
        event_type: str,
        payload: Mapping[str, Any],
        guards: Mapping[str, bool],
        *,
        terminal_receipt: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.sequence += 1
        event = control_event(self.profile, event_type, self.sequence, payload)
        result = step_control(
            self.profile,
            self.journal.state(self.run_id),
            event,
            guards,
        )
        if result.get("accepted") is not True:
            raise RuntimeError(
                "M4D outer reducer rejected a reference event: "
                + json.dumps(result, sort_keys=True)
            )
        receipt = fresh(terminal_receipt) if terminal_receipt is not None else None
        if not self.journal.append(
            self.token, event, result, terminal_receipt=receipt
        ):
            raise RuntimeError("fresh M4D control event was treated as a replay")
        if self.sequence in self.reopen_after_sequences and self.sequence < 12:
            self.journal.close()
            self.journal = self.journal_type(self.path, now=self.now)
            self.token = self.journal.acquire_lease(
                self.run_id, "runner:m4d", ttl_seconds=100
            )

    def finish(self) -> tuple[list[Dict[str, Any]], Dict[str, Any], Dict[str, Any], str, str]:
        history = self.journal.history(self.run_id)
        verification = self.journal.verify(self.run_id)
        terminal_receipt = self.journal.terminal_receipt(self.run_id)
        status = self.journal.status(self.run_id)
        state = self.journal.state(self.run_id)
        self.journal.close()
        if terminal_receipt is None:
            raise RuntimeError("M4D terminal receipt is missing")
        return history, verification, terminal_receipt, status, state

    def preterminal_receipt(self) -> Dict[str, Any]:
        history = self.journal.history(self.run_id)
        verification = self.journal.verify(self.run_id)
        if (
            self.sequence != 11
            or verification.get("valid") is not True
            or verification.get("state") != "VERIFY_COMPLETION"
            or verification.get("status") != "active"
        ):
            raise RuntimeError("M4D preterminal control prefix is not closed")
        without_digest = {
            "kind": "M4DPreterminalControlReceipt",
            "history": history,
            "journal_verification": verification,
        }
        return {
            **without_digest,
            "prefix_digest": canonical_digest(
                {
                    "kind": "M4DPreterminalControlPreimage",
                    "contract_version": M4D_CONTRACT,
                    "receipt": without_digest,
                }
            ),
        }

    def close(self) -> None:
        self.journal.close()


def _require_kind(value: Dict[str, Any], kind: str, stage: str) -> Dict[str, Any]:
    if value.get("kind") != kind:
        raise RuntimeError(f"M4D {stage} rejected: " + json.dumps(value, sort_keys=True))
    return value


def _adapter_counts(adapter_path: Path) -> Dict[str, int]:
    return FakeAdapter.inspect(adapter_path)


def _advance_frontiers(
    reactive: Callable[[Any, Dict[str, Any], Dict[str, Any]], Dict[str, Any]],
    state: Dict[str, Any],
    profile: Dict[str, Any],
    low_watermark: int,
) -> tuple[Dict[str, Any], list[Dict[str, Any]]]:
    transitions = []
    for source_id in profile["source_ids"]:
        command = {
            "kind": "RAdvanceFrontier",
            "schema_version": "flrh-r-command/1",
            "profile_digest": profile["profile_digest"],
            "dataflow_version": profile["dataflow_version"],
            "source_id": source_id,
            "low_watermark": low_watermark,
        }
        transition = _require_kind(
            reactive(state, profile, command), "RTransition", "reactive frontier"
        )
        transitions.append(transition)
        state = transition["next_state"]
    return state, transitions


def _run_existing_crash_worker(
    database: Path,
    adapter_path: Path,
    authority_component_id: str,
    effect_component_id: str,
    payload: Dict[str, Any],
) -> int:
    expected = {"kind", "schema_version", "h_command", "receipt_binding", "checkpoint"}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ValueError("invalid M4D crash worker envelope")
    if payload["kind"] != "M4CCrashWorkerEnvelope" or payload["schema_version"] != "flrh-m4c-crash-worker/1":
        raise ValueError("unsupported M4D crash worker envelope")
    if (
        authority_component_id != M4D_RUNTIME_COMPONENT_IDS["authority"]
        or effect_component_id != M4D_RUNTIME_COMPONENT_IDS["effect"]
    ):
        raise ValueError("M4D crash worker component binding drift")
    projection = _require_kind(project_h_intent(payload["h_command"]), "HProjection", "crash authority")
    intent = projection["intent"]
    harness = DurableHarness(
        database,
        FakeAdapter(durable_path=adapter_path),
        now=lambda: 100,
        receipt_evidence=build_receipt_evidence(projection),
    )
    token = harness.acquire_lease(
        intent["correlation_id"], "runner:m4d", ttl_seconds=10
    )
    if harness.pending_intents(intent["correlation_id"]) != [intent["intent_id"]]:
        raise RuntimeError("M4D crash worker did not find the committed intent")
    try:
        harness.dispatch_next(token, crash_point="after_external_success")
    except CrashInjected:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(86)
    return 2


def _execute_parent_chain(
    workdir: Path,
    *,
    crash_after_external_success: bool,
    ports: RuntimePorts,
    driver: _ControlDriver,
    snapshot: Dict[str, Any],
    accepted_event: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute F/L/LR/R/H/effect through the resolved static port references."""

    driver.emit(
        "START",
        {
            "workflow_digest": canonical_digest(
                {
                    "kind": "M4CWorkflowEvidencePreimage",
                    "contract_version": M4C_CONTRACT,
                    "workflow": accepted_event["versions"]["workflow"],
                }
            ),
            "version_envelope_digest": canonical_digest(
                {
                    "kind": "M4CVersionEnvelopeEvidencePreimage",
                    "contract_version": M4C_CONTRACT,
                    "versions": fresh(accepted_event["versions"]),
                }
            ),
        },
        {},
    )
    f_transition = _require_kind(
        ports.functional.implementation(snapshot, accepted_event),
        "FTransition",
        "functional",
    )
    if canonical_bytes(f_transition) != canonical_bytes(load_m1_expected_transition()):
        raise RuntimeError("live M1 output drifted from the frozen golden")
    driver.emit(
        "EVENT_ACCEPTED",
        {
            "accepted_event_digest": canonical_digest(accepted_event),
            "cursor": {
                "kind": "M4CBoundedFixtureCursor",
                "event_id": accepted_event["event_id"],
                "idempotency_key": accepted_event["idempotency_key"],
                "logical_time": accepted_event["logical_time"],
            },
        },
        {},
    )

    rule_bundle, l_input_deltas, _proposal, _requirements, _frontiers = build_l_inputs(
        f_transition
    )
    l_result = _require_kind(
        ports.logic.implementation(
            None, rule_bundle, l_input_deltas, accepted_event["logical_time"]
        ),
        "LFixpointResult",
        "logic",
    )
    rule_bundle_again, r_profile, binding_profile, query_batch = build_lr_inputs(
        f_transition, l_result
    )
    if canonical_bytes(rule_bundle_again) != canonical_bytes(rule_bundle):
        raise RuntimeError("M4D L/LR rule bundle builder drift")
    lr_projection = _require_kind(
        ports.lr.implementation(
            l_result, rule_bundle, r_profile, binding_profile, query_batch
        ),
        "LRProjectionResult",
        "L/R projection",
    )
    r_apply = _require_kind(
        ports.reactive.implementation(None, r_profile, lr_projection["command"]),
        "RTransition",
        "reactive apply",
    )
    r_state = r_apply["next_state"]
    reactive = ports.reactive.implementation
    r_state, frontier_equal = _advance_frontiers(reactive, r_state, r_profile, 1)
    if r_state["ready_batches"]:
        raise RuntimeError("R published stability at equality")
    r_state, frontier_passed = _advance_frontiers(reactive, r_state, r_profile, 2)
    if len(r_state["ready_batches"]) != 1:
        raise RuntimeError("R did not produce exactly one stable batch")
    demand = {
        "kind": "RGrantDemand",
        "schema_version": "flrh-r-command/1",
        "profile_digest": r_profile["profile_digest"],
        "dataflow_version": r_profile["dataflow_version"],
        "batches": 1,
    }
    r_publish = _require_kind(
        ports.reactive.implementation(r_state, r_profile, demand),
        "RTransition",
        "reactive publish",
    )
    if len(r_publish["published_batches"]) != 1:
        raise RuntimeError("R did not publish exactly one batch")
    published = r_publish["published_batches"][0]
    frontier_state = frontier_passed[-1]["next_state"]
    driver.emit(
        "EPOCH_STABLE",
        {
            "state_digest": frontier_state["state_digest"],
            "support_digest": canonical_digest(
                {
                    "kind": "M4CSupportEvidencePreimage",
                    "contract_version": M4C_CONTRACT,
                    "base_supports": fresh(
                        l_result["next_materialization"]["base_supports"]
                    ),
                    "derived_supports": fresh(
                        l_result["next_materialization"]["derived_supports"]
                    ),
                }
            ),
            "frontier_receipt": {
                "kind": "M4CFrontierReceipt",
                "logical_time": accepted_event["logical_time"],
                "global_low_watermark": frontier_state["global_low_watermark"],
                "source_frontiers": fresh(frontier_state["source_frontiers"]),
                "transition_digest": frontier_passed[-1]["transition_digest"],
                "ready_batch_digest": frontier_state["ready_batches"][0][
                    "published_batch_digest"
                ],
            },
        },
        {"frontier_passed": True},
    )

    h_command = build_low_risk_h_command(published, r_profile["profile_digest"])
    h_projection = _require_kind(
        ports.authority.implementation(h_command), "HProjection", "authority"
    )
    if h_projection["event"] != "EFFECT_AUTHORIZED":
        raise RuntimeError("M4D low-risk authority route drift")
    driver.emit(
        "EFFECT_AUTHORIZED",
        {
            "policy_verdict": h_projection["control_event"]["payload"][
                "policy_verdict"
            ],
            "capability_digest": h_projection["control_event"]["payload"][
                "capability_digest"
            ],
        },
        {},
    )
    intent = h_projection["intent"]
    receipt_binding = build_receipt_binding(accepted_event, h_command)
    database = workdir / "m4b-harness.sqlite3"
    adapter_path = workdir / "fake-adapter.sqlite3"
    adapter_type = ports.effect.implementation
    if adapter_type is not FakeAdapter:
        raise RuntimeError("M4D frozen profile requires the resolved FakeAdapter class")
    adapter = adapter_type(durable_path=adapter_path)
    harness = DurableHarness(
        database,
        adapter,
        now=lambda: 100,
        receipt_evidence=build_receipt_evidence(h_projection),
    )
    run_id = intent["correlation_id"]
    checkpoint = {
        "kind": "M4CCheckpoint",
        "stage": "authority_projected",
        "projection_digest": h_projection["projection_digest"],
    }
    harness.create_run(run_id, checkpoint, max_pending=1, max_attempts=3)
    token = harness.acquire_lease(run_id, "runner:m4d", ttl_seconds=10)
    if not harness.commit_intent(token, intent, receipt_binding=receipt_binding):
        raise RuntimeError("fresh M4D intent was not committed")
    post_commit_verification = verify_run(database, run_id)
    driver.emit(
        "INTENT_COMMITTED",
        {
            "atomic_intent_checkpoint_outbox_receipt": {
                "kind": "M4CAtomicIntentCommitWitness",
                "intent_digest": canonical_digest(intent),
                "receipt_binding_digest": canonical_digest(receipt_binding),
                "post_commit_verification": fresh(post_commit_verification),
            }
        },
        {"intent_durable": True},
    )

    replay_mode = (
        "crash_after_external_success" if crash_after_external_success else "happy"
    )
    recovery = None
    if crash_after_external_success:
        harness.close()
        worker_envelope = {
            "kind": "M4CCrashWorkerEnvelope",
            "schema_version": "flrh-m4c-crash-worker/1",
            "h_command": fresh(h_command),
            "receipt_binding": fresh(receipt_binding),
            "checkpoint": fresh(checkpoint),
        }
        worker_payload_digest = canonical_digest(worker_envelope)
        completed = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--crash-worker",
                str(database),
                str(adapter_path),
                M4D_RUNTIME_COMPONENT_IDS["authority"],
                M4D_RUNTIME_COMPONENT_IDS["effect"],
            ],
            cwd=workdir,
            input=canonical_bytes(worker_envelope) + b"\n",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if completed.returncode != 86 or completed.stdout or completed.stderr:
            raise RuntimeError(
                "M4D crash worker boundary drift: "
                + json.dumps(
                    {
                        "returncode": completed.returncode,
                        "stdout": completed.stdout.decode("utf-8", "replace"),
                        "stderr": completed.stderr.decode("utf-8", "replace"),
                    },
                    sort_keys=True,
                )
            )
        counts_at_crash = _adapter_counts(adapter_path)
        if counts_at_crash["mutation_count"] != 1:
            raise RuntimeError("M4D crash worker did not mutate exactly once")
        pre_recovery = verify_run(database, run_id)
        if canonical_bytes(pre_recovery) != canonical_bytes(post_commit_verification):
            raise RuntimeError("M4D post-commit durable report drifted across crash")
        harness = DurableHarness(
            database,
            adapter_type(durable_path=adapter_path),
            now=lambda: 111,
            receipt_evidence=build_receipt_evidence(h_projection),
        )
        token = harness.acquire_lease(run_id, "runner:m4d", ttl_seconds=10)
        reconciliation = harness.reconcile_next(token)
        recovery = {
            "crash_point": "after_external_success",
            "process_model": "subprocess_os_exit_reopen",
            "worker_exit_code": 86,
            "worker_payload_digest": worker_payload_digest,
            "mutation_count_at_crash": counts_at_crash["mutation_count"],
            "pre_recovery_verification": pre_recovery,
            "reopen_epoch": 111,
            "reconciliation_result": reconciliation,
        }
        post_commit_verification = pre_recovery
    else:
        action = harness.dispatch_next(token)
        if action is None or action.get("outcome") != "confirmed_success":
            raise RuntimeError("M4D fake destination did not confirm success")

    receipts = harness.receipts(run_id)
    if len(receipts) != 1:
        raise RuntimeError("M4D durable effect store lacks exactly one receipt")
    action_receipt = receipts[0]
    durable_verification = verify_run(database, run_id)
    durable_status = harness.run_status(run_id)
    adapter_counts = _adapter_counts(adapter_path)
    harness.close()
    driver.emit(
        "ATTEMPT_RECORDED",
        {
            "attempt_id": action_receipt["attempt_id"],
            "idempotency_key": action_receipt["idempotency_key"],
            "response_hash": canonical_digest(
                {
                    "kind": "M4CObservedAdapterResponsePreimage",
                    "contract_version": M4C_CONTRACT,
                    "outcome": action_receipt["outcome"],
                    "output_digests": fresh(action_receipt["output_digests"]),
                    "trace_ref": action_receipt["trace_ref"],
                }
            ),
        },
        {},
    )
    driver.emit(
        "EFFECT_RESULT_CONFIRMED",
        {
            "independent_action_receipt": {
                "receipt": fresh(action_receipt),
                "receipt_digest": canonical_digest(action_receipt),
                "verification": fresh(durable_verification),
            }
        },
        {},
    )
    trace = _build_trace(
        accepted_event,
        l_result,
        r_profile,
        frontier_passed,
        h_projection,
        receipt_binding,
        action_receipt,
        post_commit_verification,
        durable_verification,
    )
    evidence = {
        "kind": "M4CReplayEvidence",
        "schema_version": "flrh-m4c-replay/1",
        "contract_version": M4C_CONTRACT,
        "replay_mode": replay_mode,
        "status": "SLICE_CONFORMED",
        "outer_fsm_stop_state": "HONOR_PENDING_INTERRUPT",
        "trace_claim": "FSM_CONFORMANCE_PROJECTION_ONLY",
        "outer_reducer_executed": False,
        "trace_source": {
            "path": "spec/run-fsm.v1.json",
            "sha256": FSM_SHA256,
            "schema_version": "flrh-run-fsm/v1",
            "authority": "sole-authoritative-outer-control-fsm",
            "machine_id": "control",
        },
        "prior_materialization": None,
        "adapter_profile": "FakeAdapter",
        "accepted_event": fresh(accepted_event),
        "f_transition": fresh(f_transition),
        "rule_bundle": fresh(rule_bundle),
        "l_input_deltas": fresh(l_input_deltas),
        "l_result": fresh(l_result),
        "binding_profile": fresh(binding_profile),
        "query_batch": fresh(query_batch),
        "lr_projection": fresh(lr_projection),
        "r_profile": fresh(r_profile),
        "r_apply_transition": fresh(r_apply),
        "r_equal_frontier_transitions": fresh(frontier_equal),
        "r_passed_frontier_transitions": fresh(frontier_passed),
        "r_publish_transition": fresh(r_publish),
        "r_published_batch": fresh(published),
        "h_command": fresh(h_command),
        "h_projection": fresh(h_projection),
        "receipt_binding": fresh(receipt_binding),
        "action_receipt": fresh(action_receipt),
        "m4b_verification": fresh(durable_verification),
        "durable_run_status": durable_status,
        "adapter_counts": adapter_counts,
        "recovery": recovery,
        "trace": trace,
    }
    evidence["evidence_digest"] = canonical_digest(
        {
            "kind": "M4CReplayEvidencePreimage",
            "contract_version": M4C_CONTRACT,
            "evidence": fresh(evidence),
        }
    )
    return evidence


def _emit_preterminal_inputs(
    driver: _ControlDriver,
    reingestion: Mapping[str, Any],
) -> None:
    accepted = reingestion["accepted_event"]
    f_transition = reingestion["f_transition"]
    l_result = reingestion["l_result"]
    projection = reingestion["lr_projection"]
    driver.emit(
        "NO_PENDING_INTERRUPT",
        {
            "empty_pending_interrupt_ledger": {
                "kind": "M4DPendingInterruptLedger",
                "entries": [],
            },
            "accepted_receipt_event": fresh(accepted),
        },
        {},
    )
    driver.emit(
        "EVENT_ACCEPTED",
        {
            "accepted_event_digest": canonical_digest(accepted),
            "cursor": {
                "kind": "M4DBoundedReceiptCursor",
                "event_id": accepted["event_id"],
                "idempotency_key": accepted["idempotency_key"],
                "logical_time": accepted["logical_time"],
            },
        },
        {},
    )
    driver.emit(
        "EPOCH_STABLE",
        {
            "state_digest": canonical_digest(f_transition["next_snapshot"]),
            "support_digest": canonical_digest(
                {
                    "kind": "M4DSupportEvidencePreimage",
                    "contract_version": M4D_CONTRACT,
                    "base_supports": fresh(
                        l_result["next_materialization"]["base_supports"]
                    ),
                    "derived_supports": fresh(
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
        {"frontier_passed": True},
    )
    driver.emit(
        "NO_EFFECTS",
        {
            "empty_stable_proposal_batch": {
                "kind": "M4DEmptyStableProposalBatch",
                "logical_time": accepted["logical_time"],
                "effect_proposals": fresh(f_transition["effect_proposals"]),
                "lr_projection_digest": projection["projection_digest"],
                "command": projection["command"],
            }
        },
        {},
    )


def _emit_terminal(
    driver: _ControlDriver, closure_receipt: Mapping[str, Any]
) -> None:
    driver.emit(
        "VERIFIED_COMPLETE",
        {
            "independent_closure_receipt": fresh(closure_receipt),
            "empty_unknown_effect_ledger": {
                "kind": "M4DUnknownEffectLedger",
                "entries": [],
            },
        },
        {"completion_closed": True},
        terminal_receipt=closure_receipt,
    )


def run_outer_closure(
    workdir: Path,
    *,
    mode: str = "happy",
    reopen_after_sequences: Optional[set[int]] = None,
) -> Dict[str, Any]:
    """Run one fixed single-effect profile through one resolved composition."""

    cases = load_cases()
    if mode not in cases["replay_modes"]:
        raise ValueError("unsupported M4D replay mode")
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    resolved, composition = _resolve_runtime()
    ports = resolved.ports
    snapshot, accepted_event = load_m1_input()
    journal_type = ports.control_journal.implementation
    if journal_type is not ControlJournal:
        raise RuntimeError("M4D frozen profile requires the resolved ControlJournal")
    profile = load_control_profile()
    driver = _ControlDriver(
        journal_type,
        workdir / "m4d-control.sqlite3",
        profile,
        accepted_event,
        set(reopen_after_sequences or ()),
    )
    try:
        parent = _execute_parent_chain(
            workdir,
            crash_after_external_success=mode == "crash_after_external_success",
            ports=ports,
            driver=driver,
            snapshot=snapshot,
            accepted_event=accepted_event,
        )
        reingestion = ports.receipt_ingress.implementation(parent, ports)
        _emit_preterminal_inputs(driver, reingestion)
        preterminal_control = driver.preterminal_receipt()
        closure = ports.completion_verifier.implementation(
            parent, reingestion, composition, preterminal_control
        )
        if closure.get("kind") != "M4DIndependentClosureReceipt":
            raise RuntimeError(
                "M4D independent completion gate rejected: "
                + json.dumps(closure, sort_keys=True)
            )
        _emit_terminal(driver, closure)
        history, verification, terminal_receipt, status, state = driver.finish()
    except Exception:
        driver.close()
        raise
    if not verification["valid"] or state != "SUCCEEDED" or status != "succeeded":
        raise RuntimeError("M4D durable outer control did not close")
    summary = {
        "status": "OUTER_CLOSED",
        "outer_fsm_stop_state": state,
        "outer_reducer_executed": True,
        "control_transition_count": len(history),
        "receipt_reingested": True,
        "closed_f_phase": reingestion["f_transition"]["next_snapshot"]["phase"],
        "empty_lr_command": reingestion["lr_projection"]["command"] is None,
        "completion_verified_independently": closure[
            "effect_producer_component_id"
        ]
        != closure["completion_verifier_component_id"],
        "pending_effect_count": closure["pending_effect_count"],
        "unknown_effect_count": closure["unknown_effect_count"],
        "destination_mutation_count": parent["adapter_counts"]["mutation_count"],
        "exactly_once_external_claim": False,
    }
    if summary != cases["expected"]:
        raise RuntimeError("M4D summary drift")
    evidence = {
        "kind": "M4DReplayEvidence",
        "schema_version": "flrh-m4d-replay/1",
        "contract_version": M4D_CONTRACT,
        "profile_id": M4D_PROFILE,
        "replay_mode": mode,
        "status": "OUTER_CLOSED",
        "m4c_evidence": fresh(parent),
        "composition": fresh(composition),
        "receipt_reingestion": fresh(reingestion),
        "preterminal_control_receipt": fresh(preterminal_control),
        "independent_closure_receipt": fresh(closure),
        "control_run_id": accepted_event["correlation_id"],
        "control_journal": history,
        "control_journal_verification": verification,
        "terminal_receipt": terminal_receipt,
        "summary": summary,
    }
    evidence["evidence_digest"] = canonical_digest(
        {
            "kind": "M4DReplayEvidencePreimage",
            "contract_version": M4D_CONTRACT,
            "evidence": fresh(evidence),
        }
    )
    return evidence


def main() -> int:
    if len(sys.argv) == 6 and sys.argv[1] == "--crash-worker":
        payload = json.loads(sys.stdin.buffer.read())
        return _run_existing_crash_worker(
            Path(sys.argv[2]),
            Path(sys.argv[3]),
            sys.argv[4],
            sys.argv[5],
            payload,
        )
    if len(sys.argv) != 1:
        raise ValueError("unsupported M4D replay arguments")
    envelope: Dict[str, Any] = {}
    if not sys.stdin.isatty():
        raw = sys.stdin.buffer.read()
        if raw.strip():
            envelope = json.loads(raw)
    if not isinstance(envelope, dict) or set(envelope) - {"mode"}:
        raise ValueError("M4D replay envelope may contain only mode")
    mode = envelope.get("mode", "happy")
    with tempfile.TemporaryDirectory(prefix="flrh-m4d-") as raw:
        evidence = run_outer_closure(Path(raw), mode=mode)
    sys.stdout.buffer.write(canonical_bytes(evidence) + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
