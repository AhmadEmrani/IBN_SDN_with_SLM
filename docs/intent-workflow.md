# Intent-to-network workflow (Stage 6G)

The existing policy-api hosts the durable workflow REST API. The intent-orchestrator stays read-only; it is called only to obtain validated preview artifacts. No preview flow, cookie, group ID or meter ID is submitted for installation. The converter rebuilds a normalized candidate with the existing compiler and validates equality to the inert preview. Firewall now supports the validated Diamond fixture as well as the original lab fixture, using all four Diamond switches for path-independent enforcement.

## Modes and boundaries

- `human_approval`: in explicit `LLNET_SAFETY_MODE=lab`, review the full normalized candidate and approve its SHA-256. The approval, create operation, resource reservations and outbox are committed atomically. The worker verifies the candidate, approval, revision, and compiled bundle before mutation. Replay of the exact approval returns the same operation.
- `full_automation`: candidate generation is supported, but real submission is **blocked** with `DIGITAL_TWIN_REQUIRED`. No synthetic Twin PASS or hidden fallback.
- `LLNET_SAFETY_MODE=required`: currently refuses **all** network mutation through the durable operation runner and disables legacy direct one-flow repair, including human-approved operations. Stage 8 must wire a real snapshot-bound Twin validator into the reserved execution path and handle compensation/delete/repair explicitly. This is a placeholder contract, not a working Twin. Direct access to Ryu/OVS by a privileged operator is outside this software boundary.

Compose defaults to `lab` to preserve the isolated Stage 6 experiment; outside Compose the safety mode defaults to `required`. `X-Client-Id` is a local namespace, not authentication. The API is not intended for production or untrusted users. For a future frontend, add authentication/authorization before exposure. Intent and candidate histories contain submitted text; do not enter secrets.

## Durable state and REST

Migration `0005_intent_workflow` adds `intent_workflows`, `intent_candidates`, `intent_approvals`, `intent_events`. It leaves existing tables and rows intact. The operation status is projected directly from the existing durable operation, not copied from a timer. `POST /api/v1/workflows/intents` registers with Idempotency-Key; `POST /intents/{id}/prepare` under the same prefix obtains a preview. `GET /intents`, `GET /intents/{id}`, `GET /intents/{id}/candidate` and `/events` allow resumption. `POST /intents/{id}/approve` or `/reject` takes the exact `candidate_hash`. Domain refusal after a recorded approval returns a persisted `blocked` result with an error code and events (HTTP 200); invalid hash/state/owner is HTTP 409/404. Network verification results come from the original operation runner; HTTP acceptance alone is not success.

Generation is synchronous at `/prepare`, with a durable lease so a dropped CLI can resume after lease expiry without deploying anything. The CLI polls real generation and operation events; routing/retrieval/translation details arrive when the existing dry-run call returns (not token streaming). Operation polling timeouts never cancel or replay an operation. Rejected or failed workflows are terminal; create a new intent for changed parameters. `needs_clarification` displays the question; conversational multi-turn intent resolution is deferred. The user can enter a new complete request.

## Interactive console

From repository root, `./llnet` runs Rich inside the existing policy-api container. `./llnet --debug` prints full evidence, `./llnet --mode full_automation` selects the blocked-until-Twin mode, `./llnet --network lab` retains single-switch support. The console supports workflow resume, list/inspect policy, explicit JSON update and manual enable/disable/delete, and operation tracking. These operator management commands use the existing direct API; automatic interpretation of natural-language update/delete is not part of this contract.

## Acceptance

Run `bash scripts/check_intent_workflow.sh --unit`, apply migration, recreate affected services, then run the live Diamond smoke with `bash scripts/check_intent_workflow.sh --smoke all --confirm-isolated-lab`. Individual cases: firewall, rate, switch, group, negative, coexist. The script compares exact generated semantics **before approval**; runs actual TCP or throughput probes; waits for a succeeded operation with Airflow run ID; verifies revision equality, network state, cleanup, counters, and rejects overlapping intents. It deliberately stops on uncertain state rather than performing a broad reset. Real injected execution failures and compensation are covered by offline fake-Diamond tests, not destructive live failure injection. Use the existing Stage 6F tests for durable lifecycle regression; run `--intent-smoke` for real BGE/Phi read-only regression. Distribution ratios remain smoke-level, not statistically certified. No generated per-test evidence files.
