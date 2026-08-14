# External Durable Runtime Comparison — 2026-08-11

> Evidence status: official-source review. This document is not a benchmark,
> local execution receipt, endorsement, dependency decision, or engine verdict.
> External facts below are attributed source summaries. Every inference for
> FLR-H is explicitly labeled **PROPOSED**.

## Scope and method

The review asks a narrow question: which already-shipped mechanisms should
inform a bounded, TypeScript-compatible agent/application runtime without
turning FLR-H into a broad framework? Only official product documentation and
official GitHub repositories were used. Pages were checked on 2026-08-11.

The durable-runtime comparison covers Temporal, Restate, DBOS, and
LangGraph.js. A second, narrower comparison covers TypeScript functional and
agent assembly surfaces in Effect, Mastra, LangGraph.js, and the OpenAI Agents
SDK.
Their names and claims remain those of their maintainers; none is treated as
FLR-H canon.

## Comparison

| Runtime | Sourced control and persistence mechanism | Sourced external-work boundary | Sourced evolution mechanism | PROPOSED FLR-H lesson |
|---|---|---|---|---|
| Temporal | Workflow code must be deterministic for Event History replay; worker failure recovery is platform-managed. | Non-deterministic I/O belongs in Activities. A completed Activity is not replayed, but an Activity that never reports can be retried, so Temporal recommends idempotent Activities. | Worker Versioning supports pinned or auto-upgrade behavior; patching keeps auto-upgrade paths replay-safe. | Keep the control transition pure, external work behind a port, and workflow/profile versions explicit. |
| Restate | An execution log records operations; `ctx.run` stores non-deterministic results for deterministic replay. The architecture uses journal commits and attempt epochs. | `ctx.run` can retry with count/time limits. Official Saga guidance still requires idempotent compensations or an external API idempotency key. | Immutable deployments keep retries on the version where a request began; old deployments drain before removal. | Use a durable journal and fencing, but never transpose Restate's internal delivery guarantees into a claim about arbitrary external mutation. |
| DBOS | Durable workflows resume after the last completed step. Steps are attempted at least once and not re-executed after DBOS records completion. | Transactions commit exactly once within DBOS's transaction boundary; datasource exactly-once requires the completion checkpoint in the same database transaction. HTTP or other unreliable work belongs in retryable steps. | Patching records history markers; application versioning recovers a workflow only on the matching version. | State the atomicity boundary precisely. Same-database transaction closure is not generic external exactly-once. |
| LangGraph.js | Checkpointers persist thread state; Functional API task/subgraph results are restored while the entrypoint replays from a checkpoint boundary. | Non-determinism and side effects belong in tasks. The docs require idempotent design because a task that started but did not complete may execute again. | The latest graph runs against existing checkpoints, so checkpoint schema, node identity, and Functional API call order require explicit compatibility handling. | Treat receipt reingestion and checkpoint/profile version as public state transitions, not hidden resume magic. |

### Temporal sources

- [Workflow Definition and deterministic replay](https://docs.temporal.io/workflow-definition)
- [Activity Definition and idempotency guidance](https://docs.temporal.io/activity-definition)
- [Workers and task queues](https://docs.temporal.io/workers)
- [Worker Versioning](https://docs.temporal.io/worker-versioning)
- [Official TypeScript SDK repository](https://github.com/temporalio/sdk-typescript)

Source summary: a Workflow must reproduce the same command sequence from the
same history. API calls, model calls, database access, and other external work
belong in Activities outside the replay path. Temporal distinguishes durable
Workflow replay from Activity retry and therefore recommends idempotent
Activities rather than promising arbitrary external exactly-once mutation.

### Restate sources

- [TypeScript durable steps](https://docs.restate.dev/develop/ts/durable-steps)
- [Restate architecture](https://docs.restate.dev/references/architecture)
- [Service versioning](https://docs.restate.dev/services/versioning)
- [Sagas and external idempotency](https://docs.restate.dev/guides/sagas)
- [Official TypeScript SDK repository](https://github.com/restatedev/sdk-typescript)

Source summary: Restate uses an execution log to replay operations, and
`ctx.run` journals non-deterministic results. Its architecture documents
log-first steps, monotonically increasing attempt epochs, and internal
cross-partition deduplication. The same documentation set separately tells
applications to make compensations idempotent or use the destination API's
idempotency key. Those scopes must not be collapsed.

### DBOS sources

- [TypeScript workflow tutorial and guarantees](https://docs.dbos.dev/typescript/tutorials/workflow-tutorial)
- [TypeScript workflows and steps reference](https://docs.dbos.dev/typescript/reference/workflows-steps)
- [Transactions and datasources](https://docs.dbos.dev/typescript/reference/datasource)
- [Datasource plugin transaction mechanism](https://docs.dbos.dev/typescript/reference/plugins)
- [Upgrading workflow code](https://docs.dbos.dev/typescript/tutorials/upgrading-workflows)
- [Official TypeScript repository](https://github.com/dbos-inc/dbos-transact-ts)

Source summary: DBOS distinguishes workflow recovery, step retry, and database
transaction commit. Its datasource documentation conditions exactly-once
transaction processing on a checkpoint stored in the same database transaction
as the application mutation. Its step API exposes bounded attempts and a
cooperative timeout signal; a timed-out operation that ignores the signal can
continue in the background even though its result is discarded.

### LangGraph.js sources

- [JavaScript Functional API](https://docs.langchain.com/oss/javascript/langgraph/functional-api)
- [JavaScript persistence](https://docs.langchain.com/oss/javascript/langgraph/persistence)
- [Backward compatibility](https://docs.langchain.com/oss/javascript/langgraph/backward-compatibility)
- [Official LangGraph.js repository](https://github.com/langchain-ai/langgraphjs)

Source summary: Functional API entrypoints replay from their beginning after a
pause while persisted task results are restored. Checkpointers retain
thread-scoped state; stores hold application data across threads. The official
compatibility guide warns that existing checkpoints are an API surface and that
adding, removing, or reordering replay-positioned task/interrupt calls can break
in-flight Functional API runs.

## TypeScript functional and agent assembly references

| Project | Sourced assembly surface | Sourced persistence/effect boundary | PROPOSED use here |
|---|---|---|---|
| Effect | `Effect` exposes success, typed failure, and required services; `Layer` constructs and shares service graphs. Schema and scoped resource APIs support decoded boundaries and lifetime control. | The official repository also contains Workflow and Activity APIs under `unstable`; that location is an explicit compatibility warning, not permission to treat them as a settled engine contract. | If a second implementation is authorized, use stable Effect as an optional functional-core/effect-shell substrate behind the existing ports. Do not make unstable Workflow/Cluster APIs the normative FLR-H contract. |
| Mastra | Workflows compose schema-declared steps, branches, parallel paths, agents, and tools. | Workflow snapshots support suspend/resume when a persistent storage provider is configured; eval datasets and scorers are a separate product surface. | Study its developer-facing workflow and evaluation ergonomics, while keeping local durability and claim semantics independent. |
| LangGraph.js | `StateGraph` and Functional API `entrypoint`/`task` are two public ways to assemble stateful agent flows. | Checkpointers persist thread state; side effects belong in replay-aware tasks and must tolerate re-execution before completion is recorded. | Use its checkpoint/HITL fault cases as comparison fixtures, not as evidence that local terminal closure is correct. |
| OpenAI Agents SDK | Agents, a Runner-managed loop, tools, handoffs, and guardrails form a compact agent-loop API. | The SDK documents several conversation-state strategies, including client-managed history, Sessions, Conversations, and response chaining. These are agent conversation/run surfaces, not a generic durable workflow-step journal. | Study the small agent/tool/handoff/state API. Keep durable effect intent, reconciliation, and completion authority in the local H contract. |

### Effect sources

- [Official Effect repository](https://github.com/Effect-TS/effect)
- [`Effect` source at the reviewed commit](https://github.com/Effect-TS/effect/blob/c82c53228dc1c50cc99654ce6de7766b4de09e75/packages/effect/src/Effect.ts)
- [`Layer` source at the reviewed commit](https://github.com/Effect-TS/effect/blob/c82c53228dc1c50cc99654ce6de7766b4de09e75/packages/effect/src/Layer.ts)
- [v4 migration and `unstable` compatibility policy at the reviewed commit](https://github.com/Effect-TS/effect/blob/c82c53228dc1c50cc99654ce6de7766b4de09e75/MIGRATION.md)
- [Unstable Workflow source at the reviewed commit](https://github.com/Effect-TS/effect/blob/c82c53228dc1c50cc99654ce6de7766b4de09e75/packages/effect/src/unstable/workflow/Workflow.ts)
- [Unstable Activity source at the reviewed commit](https://github.com/Effect-TS/effect/blob/c82c53228dc1c50cc99654ce6de7766b4de09e75/packages/effect/src/unstable/workflow/Activity.ts)

### Mastra sources

- [Workflow overview](https://mastra.ai/docs/workflows/overview)
- [Workflow snapshots](https://mastra.ai/docs/workflows/snapshots)
- [Suspend and resume](https://mastra.ai/docs/workflows/suspend-and-resume)
- [Evaluation overview](https://mastra.ai/docs/evals/overview)
- [Official repository and licensing boundary](https://github.com/mastra-ai/mastra)

### OpenAI Agents SDK sources

- [Agents SDK overview](https://developers.openai.com/api/docs/guides/agents)
- [Running agents and conversation-state strategies](https://developers.openai.com/api/docs/guides/agents/running-agents)
- [Multi-agent orchestration](https://developers.openai.com/api/docs/guides/agents/orchestration)
- [Guardrails and approvals](https://developers.openai.com/api/docs/guides/agents/guardrails-approvals)
- [Results and state](https://developers.openai.com/api/docs/guides/agents/results)

## Local synthesis

**PROPOSED — mechanism selection.** M4D should reuse the shared pattern, not any
one product API: deterministic control, explicit versioned history, durable
operation records, I/O behind typed ports, idempotency identities, reconciliation
for unknown outcomes, and an independent completion boundary.

**PROPOSED — smallest current candidate.** The repository has executable
single-effect mechanics but lacks the two real consumers and operational proof
required for broad engine promotion. Therefore the reusable unit is one
closed-world outer-closure profile with exact port descriptors, not a plugin
ecosystem or universal scheduler.

**PROPOSED — exactly-once vocabulary.** M4D may claim an atomic SQLite control
transition and terminal receipt within its local transaction if validated. It
must not claim exactly-once for `FakeAdapter` or any future external service.
Unknown outcomes route to query/reconciliation before retry or terminal state.

**PROPOSED — versioning gate.** A future real adapter profile should pin its
workflow version, state schema version, resolver version, and adapter contract;
recovery tests should cross an actual deployment upgrade before in-flight
compatibility becomes a claim.

**PROPOSED — TypeScript direction.** If a TypeScript implementation follows,
use strict schema-decoded values and a functional core/effect shell. Effect is a
plausible substrate for typed dependencies and resource scopes; LangGraph.js,
Mastra, and the OpenAI Agents SDK are useful API/fixture comparators. None is an
automatic dependency. Adoption requires a separate version-pinned decision and
interoperation/recovery measurements against the local contracts.

## What remains unestablished

No source review can demonstrate local conformance, performance, security,
external safety, comparative agent efficacy, or engine completeness. A local
claim can move to `MEASURED` only through a named command, frozen fixture,
environment, and receipt. The repository engine verdict remains `defer`.
