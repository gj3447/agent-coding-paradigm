# M4D Bounded Outer-Closure Runtime Candidate

> Status: **PROPOSED_PENDING_MEASUREMENT**. Engine verdict: **DEFER**.

Unless a paragraph explicitly describes inherited measured evidence, every M4D
design statement and expected outcome in this document is **PROPOSED**.

M4D is the smallest reusable runtime-shaped candidate justified by the current
repository. It does not introduce a general workflow framework. It wraps the
existing M4C singleton reference path with four explicit boundaries:

1. a pure reducer for the authoritative outer-control FSM;
2. a fenced, append-only SQLite control journal;
3. a closed-world static composition root with nine typed port roles; and
4. receipt reingestion followed by a verifier distinct from the effect producer.

The proposed profile is `flrh-m4d-single-effect-outer-closure/1`. Its machine
contract is `spec/m4d-outer-closure-contract.v1.json`; its executable case
envelope is `fixtures/m4d/cases.json`.

## Proposed boundary

The inherited M4C path executes one public chain through F, L, LR, R, H, and a
`FakeAdapter`, then stops at `HONOR_PENDING_INTERRUPT`. M4D proposes to run the
actual `spec/run-fsm.v1.json` reducer for that prefix and the five remaining
transitions:

```text
HONOR_PENDING_INTERRUPT --NO_PENDING_INTERRUPT--> INGEST
INGEST                  --EVENT_ACCEPTED-------> STABILIZE
STABILIZE               --EPOCH_STABLE---------> PLAN_EFFECTS
PLAN_EFFECTS             --NO_EFFECTS-----------> VERIFY_COMPLETION
VERIFY_COMPLETION        --VERIFIED_COMPLETE----> SUCCEEDED
```

The second `EVENT_ACCEPTED` is not a trace annotation. It is an accepted event
derived from the confirmed `ActionReceipt`. Public F consumes it at logical
time 2, closes the snapshot, and emits no new effect proposal. Public L then
stabilizes the receipt fact, and an empty LR query must emit neither verdicts
nor a command. These are proposed executable expectations until a named M4D
validation receipt freezes a subject and environment.

## Pure control and durable shell

`flrh_control.step_control(profile, state, event, guard_results)` receives all
of its authority, guard, event, and transition data explicitly. It performs no
I/O and returns either a detached transition result or a state-preserving audit
result. The runner, not the reducer, persists accepted results and dispatches
commands.

`ControlJournal` is the proposed effect shell for outer control. It records a
monotonic transition sequence under a lease-generation fence. Repeating the
same event identity with the same canonical event and result is idempotent;
reusing an identity for different content is a conflict. A transition to
`SUCCEEDED` and its independent closure receipt must commit atomically.

The journal's `verify()` report establishes storage integrity, exact
profile/workflow/state-schema binding, and terminal-receipt binding. Lease
generation fencing is enforced online by `acquire_lease()` and `append()`; the
post-hoc report is not a lease-history attestation. Neither boundary is by
itself a semantic proof that a caller-authored transition was authorized. The
detached M4D verifier separately replays the pure reducer and exact stage
evidence before accepting the envelope.

This journal is one local SQLite profile. It is not evidence of distributed
consensus, multi-worker high availability, or a production durability SLO.

## Static composition

The proposed public composition surface is deliberately closed:

| Port | Role |
|---|---|
| `functional` | Pure F transition |
| `logic` | Stable L fixpoint |
| `lr` | L-to-R projection |
| `reactive` | Frontier-stable R publication |
| `authority` | H authorization projection |
| `effect` | External apply/query adapter |
| `control_journal` | Durable outer-control history |
| `receipt_ingress` | Confirmed receipt to accepted-event boundary |
| `completion_verifier` | Read-only terminal evidence check |

Resolution admits no ambient discovery, registry, or service locator. Every
required port must exist and match the production descriptor's exact contract
and capability set, and every declared capability must resolve to a callable
operation. Only `effect`, `control_journal`, and `receipt_ingress` may be
replaced, and every replacement must appear in an exact substitution manifest.
The completion verifier must retain the trusted production profile's exact
component identity and implementation reference. The effect producer and
completion verifier must have different component identities and may not alias
the same in-process implementation object or bound-method owner. Reusing any
other component identity also requires preserving the exact implementation
reference; changing an implementation requires an allowed, enumerated
substitution.

The resolver emits the existing protocol-shaped `ResolvedCompositionReceipt`.
That receipt records the production and harness graphs and their declared
substitutions. The caller-supplied production profile is a trust root. The
resolver proves structural identity and enumerated differences relative to
that root; it cannot prove arbitrary Python code provenance, behavioral
independence, or real deployment equivalence by itself. The frozen M4D runner
therefore pins its local verifier, and the detached verifier recomputes closure
instead of trusting the composition receipt alone.

## Adapting the bounded candidate

A consumer should construct one production `RuntimePorts` baseline and one
concrete runtime value, enumerate every permitted adapter replacement, and call
`resolve_composition(production, runtime, substitutions)` before executing any
work. Execution must use `resolved.ports`; treating the receipt as a sidecar
while calling unrelated implementations does not satisfy this profile.

Keep the semantic ports (`functional`, `logic`, `lr`, `reactive`, and
`authority`) identical. Replace only an allowed shell port, give the
replacement a new component identity, retain the exact descriptor, and add the
exact old/new identity pair to the substitution manifest. A new consumer also
needs a version-pinned fixture that injects the external-success-before-receipt
crash window and verifies the destination through an independent query path.
The bundled `FakeAdapter` profile is an example of these mechanics, not a
template for a production safety claim.

## Completion gate

`VERIFIED_COMPLETE` is proposed only when an independent verifier closes all of
these checks:

- the receipt digest matches the observation reingested into F;
- public F closes with no effect proposal;
- public L is stable and the empty LR projection has no command;
- the durable effect report has zero pending and zero unknown outcomes;
- the composition receipt is `equivalent`, has zero forbidden deltas, and
  retains the production root;
- the effect producer is not the completion verifier; and
- the first eleven control transitions form an independently replayed,
  internally consistent preterminal prefix ending at `VERIFY_COMPLETION`.

Only after those checks close does the runner emit `VERIFIED_COMPLETE`. The
twelfth transition to `SUCCEEDED` and its closure receipt commit atomically.
The detached post-run verifier then replays the full twelve-row journal and
checks the terminal receipt binding. Full terminal consistency is therefore a
post-commit verification result, not a circular precondition of the terminal
transition.

A producer self-report, trace span, import success, or model verdict cannot
close this gate. An unknown external result must remain in reconciliation and
cannot reach `SUCCEEDED`.

## Context policy and runtime bounds

The candidate has no hard prompt-token limit. Required rules are not truncated,
and work does not fail solely because a prompt-context count is large. Context
size may be observed for diagnostics.

That policy does not remove runtime safety bounds. This profile still permits
one pending intent, at most three attempts per intent, one control event per
pure reduction, explicit lease expiry, and the existing timeout/cancellation
semantics. Prompt context and runtime resource authority are separate concerns.

## Proposed validation

The aggregate candidate command is:

```text
uv run --with-requirements requirements-m0.txt python scripts/validate_m4d.py --allow-proposed
```

The validator is expected to check JSON Schema bindings, inherited SHA-256
pins, the pure reducer against existing M0 trace fixtures, static-composition
rejections, happy and real-process-crash replay, journal reopen boundaries, the
eight negative closure cases, eleven coherent adversarial subcases, and
non-regression gates. Passing it can support only a named, environment-bound
`MEASURED` receipt for this frozen profile; it does not promote the repository
to an engine.

## Explicit nonclaims

M4D does not establish a general F/L/R/H runtime, multi-event or multi-effect
scheduling, dynamic plugins, behavioral independence or code provenance for an
arbitrary caller-supplied production profile, a real adapter or policy
authority, external exactly-once effects, distributed journal safety,
in-flight upgrade compatibility, production readiness, security or SLO
guarantees, two real consumers, package or release authority, comparative
efficacy, performance superiority, originality, or engine promotion.

The reusable-engine decision remains deferred under
`docs/adr/0001-defer-engine-verdict.md` and `spec/engine-decision.v1.json`.
