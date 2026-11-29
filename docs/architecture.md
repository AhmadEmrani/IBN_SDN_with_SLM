# Current LLNet lab architecture

## Scope

The project has a read-only AI intent path, a manually actionable Firewall policy-operation path, and a separate experimental Meter/SELECT Group lab CLI. Runtime intent-to-deployment submission, durable lifecycle for the two new capabilities, Network Digital Twin, what-if validation and a global safety gate are not implemented.

## Intent path (read-only)

1. `intent-orchestrator:8094` accepts `/v1/intents/route`, `/v1/intents/translate` and `/v1/intents/dry-run`.
2. `intent-retriever:8092` uses BGE to route capabilities and retrieve few-shot examples, loading versioned corpus and prompt files.
3. `phi-inference:8093` returns a model result, validated against JSON Schema; rejected or uncertain results produce no policy.
4. For the enabled Firewall capability, the server-owned lab context resolves known host IDs, adapts to existing `PolicyInput`, and runs the deterministic firewall compiler in preview mode. No database or network actuation is imported in the intent execution path.
5. Rate Limit and weighted Load Profile now use isolated per-capability retrieval and typed read-only previews for `network_id=diamond`; Firewall retains `network_id=lab`. Meter/Group durable lifecycle and live inventory are pending.

## Policy execution path (actionable)

1. Operator submits `PolicyInput` to `policy-api:8000` with an idempotency key.
2. `submission_service` stages the operation, revision, initial event, Outbox and scope reservations atomically in PostgreSQL.
3. `policy-dispatcher` triggers Airflow. Airflow calls the authenticated internal operation API; `execution_service` is the sole durable Firewall operation runner.
4. Backend Ryu adapter submits FlowMods and verifies observed flow state before committing the outcome. Reconciler observes drift; auto-heal is configurable and disabled by default.
5. Lab operators must test apply/verify/rollback explicitly; no multi-switch atomicity or exactly-once external side effects are claimed.

## Runtime services

Defined in unified `compose.yaml`, with separate runtime images for policy, intent, BGE, Ryu and Mininet. Phi uses the upstream llama.cpp server image. Policy API, dispatcher and reconciler share a policy image definition but run separate commands.

## Future security boundary

Future Digital Twin validation must protect all authorized actionable submission paths, not only the SLM front end. `ready` and `preview_validated` in dry-run indicate syntactic/semantic preview validation (`policy_validated` is the legacy Firewall flag), **not authorization** to deploy. Current direct Policy API is actionable without a Digital Twin gate.

See `docs/repository-layout.md` for source-of-truth paths and `docs/capability-and-deployment-boundaries.md` for detailed constraints.

## Stage 6B/C experimental lab

See [isolated capability lab](stage6bc-capabilities.md) for Meter policing, weighted SELECT steering, Diamond topology and tests. It is deliberately separate from both the Intent and durable Firewall paths and is lab-only; the future safety gate must cover or remove every actionable entrypoint.
