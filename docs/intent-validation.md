# Intent validation in the Digital Twin

The validator checks the behavior of a normalized policy and every active constraint. A result is scoped to the supported OpenFlow subset, observed snapshot and recorded workloads. The SLM, compiler, reservation flow, deployment order and rollback protocol keep their existing roles. No schema migration or additional container is needed.

## How a request is decided

1. Read the primary again and verify the snapshot, network epoch, definition and change hashes. Normalize the baseline and apply the exact changes to a copy. Slot collisions and strict delete mismatches are reported as resource conflicts.
2. Check explicit contradictions on matching traffic. A deny can contradict required delivery or a positive minimum on a covered workload. A rate minimum above the cap with tolerance is contradictory for the same workload. Partial overlap alone does not establish a conflict.
3. Compute packet classes from the union of before and after rule boundaries. Check paths, resource references, the candidate behavior and controls. A possible prohibited SELECT branch can fail a path invariant. Unknown forwarding semantics cannot establish safety.
4. Schedule only the remaining workload keys. Mandatory checks have budget priority. Evidence for the same workload is shared. Timed measurements require an observed window of at least 80% of the requested duration. Missing data, stale context, unsupported reconstruction and exceeded mandatory budgets block execution.
5. Refresh the snapshot and constraint profile and persist the result. A trusted preview with successful structural checks may be READY_FOR_REVIEW. Its pending checks identify measurements still owed. Only an authenticated execution validation of the reserved plan with all mandatory checks passing can obtain a single-use fence. The first write, every subsequent step and the final configuration retain the existing checks. A warning is visible and advisory.

The validator verifies final behavior and the existing per-step resource checks. It does not search for alternative deployment orders or prove the absence of transient policy violations.

## Graph and observations

The graph is inspired by VeriFlow. Two IPv4 prefix tries intersect with wildcard and exact-match fields. Per-class traces contain switch, ingress port, table, Meter, Group and delivery information. New rule winners and shadowed candidates enter the key before lookup. Resource fingerprints include referenced meters and groups. Exact rule indexes are rebuilt on demand when their input changes. The bounded in-memory graph can keep compatible classes across snapshots. A restart starts cold.

The primary read-only inventory supports a bounded Linux link-event subscription. The Twin also reacts to managed writes and constraint edits. Periodic scans catch external flow and resource changes. The existing on-demand double read remains mandatory. Missed events cannot authorize a write. The system cannot exclude concurrent external writes between a read and an OpenFlow operation.

## Measurement provenance

Reuse requires complete unchanged packet and byte counters on all inventory ports, the same observation generations, service session, epoch, snapshot, normalized and original plan, policy, trust domain and workload. A gap or a change followed by a return to the original state invalidates the prior generation. Fresh measurements use isolated replica traffic. Primary counters are a conservative invalidation signal, not a reconstruction of ambient load.

Measurements are linked to original immutable reports, with a deadline measured from the original experiment start. Reused samples never renew that deadline. A target and its controls stay in the same experiment. A changed threshold is evaluated against raw values again. Identifier changes trigger fresh measurements even when a user considers two plans equivalent. Stale or missing origins require new measurements. A context change during reuse invalidates the result. The fence checks freshness again and caps its lifetime. A restart clears the in-memory origin index.

## Configuration

Existing .env files need no edits. Set optional values in .env before starting the stack. The builder must support Compose additional_contexts and service-based image dependencies. The isolated runtime uses the existing primary Mininet build as its base image.

| Variable | Default | Effect when disabled |
|---|---|---|
| TWIN_SELECTIVE_VALIDATION | true | Request full replica evaluation for supported plans. Disables explicit shortcut, deferred preview and measurement reuse. |
| TWIN_CONFLICT_SCREEN | true | Use the graph and remaining checks without the semantic shortcut. |
| TWIN_INCREMENTAL_GRAPH | true | Compute packet classes without cross-report graph reuse. |
| TWIN_DEFER_PREVIEW | true | Require a completed preview before approval. |
| TWIN_REUSE_EVIDENCE | true | Measure pending workloads afresh. |
| TWIN_EVENT_SYNC | true | Rely on periodic and decision-time reads. |
| TWIN_EVIDENCE_SECONDS | 600 | Integer lifetime in seconds, 1–3600. A short lifetime can expire during measurement or deployment. |

No setting disables mandatory validation. For a cold full comparison set TWIN_SELECTIVE_VALIDATION and TWIN_INCREMENTAL_GRAPH to false. Keep workload, topology, thresholds and other flags constant. Compare per-check outcomes and refusal causes before timing and replica counts.

## Diagnostics

- GET /api/v1/validation-settings exposes effective settings and graph and event counters.
- GET /api/v1/validations/{id} returns selection, timings, class examples, evidence and workload bindings. Timings are local elapsed milliseconds through decision assembly.
- GET /api/v1/validations/{id}/dependencies returns both directions of the recorded dependency index. Include whole_snapshot entries in every impact query. These cover bounded or incomplete dependency lists and measurement checks.
- In the Twin console, option 13 opens reports and 14 displays effective settings. Optional JSON includes original report links and expiries.

## Test workflow

Run from the repository root with the existing secrets, model files and lab prerequisites. Start with default flags. To build and start all services use one command.

```bash
docker compose up -d --build
```

Start the existing interactive Diamond if it is not already active. Leave its prompt open while testing.

```bash
docker compose exec mininet-net python3 topology.py --topology diamond
```

In another terminal, with an isolated clean Diamond and no concurrent operations, run the replica acceptance suite.

```bash
python3 scripts/check_hybrid_validation.py all --confirm-isolated-lab
```

The suite creates and disables its own temporary constraints. It checks the primary snapshot and policy list after each validation. It writes JSON under reports/ or a fresh --output path. The ten cases cover a permitted firewall, mandatory refusal, warning, prohibited SELECT branch, repeat reads, a new service constraint, flow and switch meters and weighted distribution. A rejection is expected in the two negative cases. A cache miss with moving counters is valid. Review failed checks and any remaining temporary constraints before retrying.

The following separate acceptance test **deploys temporary primary lab policies** and uses the deployed worker. Ensure Phi, the dispatcher and Airflow are ready. Failed operations may require operator inspection.

```bash
python3 scripts/test_safety_gate.py all --confirm-isolated-lab
```

Exit the Mininet prompt before shutting down with `docker compose down`. Preserve volumes.

For offline checks in a Python environment with backend, Twin and TUI dependencies installed, use default settings and run the following from the root.

```bash
export DATABASE_URL=sqlite:// PYTHONPATH=backend:.
python3 -m unittest discover -s digital_twin/tests
python3 -m unittest scripts.test_gate_integration
python3 -m unittest discover -s clients/cli/tests
```
