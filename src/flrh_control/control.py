"""Pure reducer for the supplied FLR-H outer-control profile.

The reducer deliberately receives the complete profile as an argument.  It does
not load the repository FSM, consult ambient state, or persist emitted command
intents.  Callers own durable application of the returned effects.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator

from flrh_kernel.canonical import CanonicalizationError, canonical_bytes, canonical_digest


RESULT_KIND = "ControlStepResult"
RESULT_SCHEMA_VERSION = "flrh-control-result/1"


def _canonical_result(value: dict[str, Any]) -> dict[str, Any]:
    """Return a detached JSON object in canonical key order."""

    return json.loads(canonical_bytes(value))


def _fallback_event_digest(error: CanonicalizationError) -> str:
    diagnostic = {
        "kind": "InvalidControlEventCanonicalization",
        "code": error.code,
        "path": error.path,
    }
    return "sha256:" + hashlib.sha256(canonical_bytes(diagnostic)).hexdigest()


def _event_digest(event: Any) -> tuple[str, CanonicalizationError | None]:
    try:
        return canonical_digest(event), None
    except CanonicalizationError as error:
        return _fallback_event_digest(error), error


def _json_pointer(parts: Any) -> str:
    encoded = [str(part).replace("~", "~0").replace("/", "~1") for part in parts]
    return "/" + "/".join(encoded) if encoded else "/"


def _profile_parts(profile: Any, state: Any) -> tuple[Mapping[str, Any], set[str]]:
    if not isinstance(profile, Mapping):
        raise ValueError("control profile must be an object")
    machines = profile.get("machines")
    if not isinstance(machines, list) or len(machines) != 1 or not isinstance(machines[0], Mapping):
        raise ValueError("control profile must contain exactly one machine")
    machine = machines[0]
    raw_states = machine.get("states")
    if not isinstance(raw_states, list):
        raise ValueError("control machine states are malformed")
    states = {
        item.get("id")
        for item in raw_states
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    }
    if len(states) != len(raw_states):
        raise ValueError("control machine states are malformed or duplicated")
    if not isinstance(state, str) or state not in states:
        raise ValueError("unknown control state")
    return machine, states


def _audit(
    *,
    reason: str,
    state: str,
    event: Any,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    event_id = event.get("event_id") if isinstance(event, Mapping) and isinstance(event.get("event_id"), str) else None
    event_type = event.get("type") if isinstance(event, Mapping) and isinstance(event.get("type"), str) else None
    return {
        "kind": "ControlAudit",
        "reason": reason,
        "state": state,
        "event_id": event_id,
        "event_type": event_type,
        "details": dict(details or {}),
    }


def _result(
    *,
    accepted: bool,
    source_state: str,
    target_state: str,
    transition_id: str | None,
    effects: list[str],
    audit: dict[str, Any] | None,
    event_digest: str,
) -> dict[str, Any]:
    return _canonical_result(
        {
            "kind": RESULT_KIND,
            "schema_version": RESULT_SCHEMA_VERSION,
            "accepted": accepted,
            "source_state": source_state,
            "target_state": target_state,
            "transition_id": transition_id,
            "effects": list(effects),
            "audit": audit,
            "event_digest": event_digest,
        }
    )


def _rejected(
    profile: Mapping[str, Any],
    machine: Mapping[str, Any],
    state: str,
    event: Any,
    event_digest: str,
    reason: str,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    policy = machine.get("invalid_event_policy")
    if not isinstance(policy, Mapping) or not isinstance(policy.get("effect"), str):
        raise ValueError("control profile invalid-event policy is malformed")
    effect = policy["effect"]
    declared_effects = profile.get("effects")
    if not isinstance(declared_effects, Mapping) or effect not in declared_effects:
        raise ValueError("control profile audit effect is undeclared")
    return _result(
        accepted=False,
        source_state=state,
        target_state=state,
        transition_id=None,
        effects=[effect],
        audit=_audit(reason=reason, state=state, event=event, details=details),
        event_digest=event_digest,
    )


def _schema_error(profile: Mapping[str, Any], event: Any) -> tuple[str, str] | None:
    schema = profile.get("event_schema")
    if not isinstance(schema, Mapping):
        raise ValueError("control profile event schema is malformed")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(event),
        key=lambda error: (_json_pointer(error.absolute_path), str(error.validator)),
    )
    if not errors:
        return None
    first = errors[0]
    return _json_pointer(first.absolute_path), str(first.validator)


def _authority_allowed(profile: Mapping[str, Any], event: Mapping[str, Any]) -> tuple[bool, list[list[str]]]:
    matrix = profile.get("event_authority")
    if not isinstance(matrix, Mapping):
        raise ValueError("control profile authority matrix is malformed")
    raw_allowed = matrix.get(event["type"], [])
    if not isinstance(raw_allowed, list):
        raise ValueError("control profile authority entry is malformed")
    pairs = sorted(
        [
            [item.get("actor_role"), item.get("capability")]
            for item in raw_allowed
            if isinstance(item, Mapping)
            and isinstance(item.get("actor_role"), str)
            and isinstance(item.get("capability"), str)
        ]
    )
    supplied = [event["actor_role"], event["capability"]]
    return supplied in pairs, pairs


def _final_states(machine: Mapping[str, Any]) -> set[str]:
    return {
        item["id"]
        for item in machine["states"]
        if isinstance(item, Mapping) and item.get("kind") == "final"
    }


def _global_interrupt(profile: Mapping[str, Any], event_type: str) -> Mapping[str, Any] | None:
    interrupts = profile.get("global_interrupts")
    if not isinstance(interrupts, list):
        raise ValueError("control profile global interrupts are malformed")
    matches = [item for item in interrupts if isinstance(item, Mapping) and item.get("event") == event_type]
    if len(matches) > 1:
        raise ValueError("control profile contains duplicate global interrupts")
    return matches[0] if matches else None


def _interrupt_result(
    profile: Mapping[str, Any],
    interrupt: Mapping[str, Any],
    state: str,
    states: set[str],
    event_digest: str,
) -> dict[str, Any]:
    deferred_states = interrupt.get("deferred_in_states")
    if not isinstance(deferred_states, list) or any(not isinstance(item, str) for item in deferred_states):
        raise ValueError("control profile deferred interrupt states are malformed")
    event_type = interrupt.get("event")
    if not isinstance(event_type, str):
        raise ValueError("control profile interrupt event is malformed")
    if state in deferred_states:
        effect = interrupt.get("deferred_effect")
        if not isinstance(effect, str) or effect not in profile["effects"]:
            raise ValueError("control profile deferred interrupt effect is malformed")
        return _result(
            accepted=True,
            source_state=state,
            target_state=state,
            transition_id=f"global-interrupt:{event_type}:deferred",
            effects=[effect],
            audit=None,
            event_digest=event_digest,
        )
    target = interrupt.get("to")
    if not isinstance(target, str):
        raise ValueError("control profile interrupt target is malformed")
    if target not in states:
        raise ValueError("control profile has undeclared interrupt target")
    if "PersistControlTransition" not in profile["effects"]:
        raise ValueError("control profile is missing PersistControlTransition")
    return _result(
        accepted=True,
        source_state=state,
        target_state=target,
        transition_id=f"global-interrupt:{event_type}",
        effects=["PersistControlTransition"],
        audit=None,
        event_digest=event_digest,
    )


def _candidate_transitions(machine: Mapping[str, Any], state: str, event_type: str) -> list[Mapping[str, Any]]:
    transitions = machine.get("transitions")
    if not isinstance(transitions, list):
        raise ValueError("control profile transitions are malformed")
    candidates = [
        transition
        for transition in transitions
        if isinstance(transition, Mapping)
        and transition.get("from") == state
        and transition.get("event") == event_type
    ]
    return sorted(candidates, key=lambda transition: (transition.get("priority", 0), transition.get("id", "")))


def _enabled_transition(
    candidates: list[Mapping[str, Any]],
    guard_results: Mapping[str, Any],
) -> tuple[Mapping[str, Any] | None, str | None, dict[str, Any]]:
    for transition in candidates:
        guard = transition.get("guard")
        if guard is None:
            return transition, None, {}
        if not isinstance(guard, str):
            raise ValueError("control profile transition guard is malformed")
        if guard not in guard_results:
            return None, "guard_missing", {"guard": guard}
        result = guard_results[guard]
        if not isinstance(result, bool):
            return None, "guard_invalid", {"guard": guard}
        if result:
            return transition, None, {}
    guards = sorted(
        transition["guard"]
        for transition in candidates
        if isinstance(transition.get("guard"), str)
    )
    return None, "guard_false", {"guards": guards}


def _missing_evidence(transition: Mapping[str, Any], event: Mapping[str, Any]) -> list[str]:
    required = transition.get("evidence_required", [])
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise ValueError("control profile transition evidence declaration is malformed")
    payload = event["payload"]
    return sorted(name for name in required if name not in payload or payload[name] is None)


def step_control(
    profile: Mapping[str, Any],
    state: str,
    event: Mapping[str, Any],
    guard_results: Mapping[str, Any],
) -> dict[str, Any]:
    """Reduce one explicit outer-control event without I/O or input mutation.

    Expected event failures are returned as an unchanged-state audit result.
    Malformed trusted profile data or an unknown caller configuration raises
    ``ValueError`` because neither is an event-level rejection.
    """

    machine, states = _profile_parts(profile, state)
    event_digest, canonical_error = _event_digest(event)
    if canonical_error is not None:
        return _rejected(
            profile,
            machine,
            state,
            event,
            event_digest,
            "canonicalization_invalid",
            {"code": canonical_error.code, "path": canonical_error.path},
        )

    schema_error = _schema_error(profile, event)
    if schema_error is not None:
        path, validator = schema_error
        return _rejected(
            profile,
            machine,
            state,
            event,
            event_digest,
            "schema_invalid",
            {"path": path, "validator": validator},
        )
    if not isinstance(event, Mapping):
        raise AssertionError("schema-valid control event was not an object")
    if not isinstance(guard_results, Mapping):
        return _rejected(profile, machine, state, event, event_digest, "guard_results_invalid")

    authority_valid, allowed = _authority_allowed(profile, event)
    if not authority_valid:
        return _rejected(
            profile,
            machine,
            state,
            event,
            event_digest,
            "authority_invalid",
            {"allowed": allowed},
        )

    if state in _final_states(machine):
        return _rejected(profile, machine, state, event, event_digest, "terminal_state")

    interrupt = _global_interrupt(profile, event["type"])
    if interrupt is not None:
        return _interrupt_result(profile, interrupt, state, states, event_digest)

    candidates = _candidate_transitions(machine, state, event["type"])
    if not candidates:
        return _rejected(profile, machine, state, event, event_digest, "invalid_transition")

    transition, guard_reason, guard_details = _enabled_transition(candidates, guard_results)
    if transition is None:
        return _rejected(
            profile,
            machine,
            state,
            event,
            event_digest,
            guard_reason or "guard_false",
            guard_details,
        )

    missing = _missing_evidence(transition, event)
    if missing:
        return _rejected(
            profile,
            machine,
            state,
            event,
            event_digest,
            "evidence_missing",
            {"missing": missing},
        )

    transition_id = transition.get("id")
    target = transition.get("to")
    effects = transition.get("effects", [])
    if (
        not isinstance(transition_id, str)
        or not isinstance(target, str)
        or not isinstance(effects, list)
        or any(not isinstance(effect, str) or effect not in profile["effects"] for effect in effects)
    ):
        raise ValueError("control profile selected transition is malformed")
    if target not in states:
        raise ValueError("control profile has undeclared transition target")
    return _result(
        accepted=True,
        source_state=state,
        target_state=target,
        transition_id=transition_id,
        effects=list(effects),
        audit=None,
        event_digest=event_digest,
    )
