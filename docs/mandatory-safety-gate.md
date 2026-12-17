# LLNet — Mandatory Digital Twin Safety Gate (Stage 8E–8I)

## Boundary and design

The existing compiler, policy lifecycle, PostgreSQL outbox and Airflow runner
remain authoritative. A preview is an isolated experiment using placeholder
identifiers. The intent workflow first obtains a server-derived preview report;
only a mandatory PASS can reach human review or automatic approval. Human
approval is bound to the candidate hash; automation records a durable
`system:automation` approval. Neither approval nor a public validation report is
an execution permit. Direct Policy API commands are durable requests, not writes.

The claimed worker recomputes the exact persisted revision, Flow and resource
specifications, their hashes and reservation. It validates the exact transition
on a fresh snapshot through the authenticated Twin API, then rechecks the local
binding. The Twin issues a single-use, short-lived, in-memory execution fence
only for a trusted execution report. Every managed Flow/Meter/Group write must
match its next exact step and a fresh observation of the expected intermediate
configuration. The network epoch, inventory, port configuration and constraint
profile remain bound. Constraint edits are refused while a fence is active.
A PostgreSQL advisory lock serializes managed writers globally, in addition to
existing durable DPID reservations. Airflow runs one operation at a time; it
must not automatically retry ambiguous writes. The final state is read back
before the backend records success. A pre-restart report is not reusable.

The normal Compose deployment always uses `required` mode. Setting the old
`LLNET_SAFETY_MODE=lab` variable cannot restore an exemption. The internal Twin
endpoints require a distinct `TWIN_GATE_TOKEN` secret. The public experiment API
remains non-authorizing. Existing validation/operation/event tables provide
persistent evidence; no new DB schema or service is required. The ephemeral
fence is intentionally lost on restart. The worker's persisted reservation and
unresolved outcome remain the recovery boundary.

## Behaviors and evidence

* Mandatory FAIL or UNKNOWN blocks writes; warning constraints remain visible.
* The engine evaluates all active constraints, not only those matching the intent.
* Automatic rate workloads use a 15-second window and unchanged 15% upper meter
  tolerance. Group evaluation uses 32 independent UDP streams; controls are
  selected from live inventory and reachable, structurally independent paths.
* Create, enable and active update validate the installed behavior. Delete and
  disable validate the exact removal and its effect on target/control traffic
  and all active constraints. Disabled-to-disabled metadata-only changes may
  commit without a network permit; they issue no OpenFlow writes.
* Repair is additive and exact-slot only. The full intended bundle is bound to
  its revision; the Twin selects only missing entries. A missing resource with
  a dangling referencing classifier is currently not reconstructible by the
  strict normalizer, and therefore fails closed. No overwrite of modified or
  foreign slots is allowed. The old one-flow repair path also uses the fence.
* Compensation is permitted only for an exact inverse prefix of a validated
  transition, with a positively verified original state and all mandatory
  baseline user constraints satisfied. An uncertain OpenFlow response disables
  automatic rollback and leaves an unresolved operation. Recovery is observational,
  not authorization to perform new writes. Multi-switch updates are not atomic;
  the existing old-first resource transition can have a temporary gap.

## Scope and limitations

This remains the instrumented, isolated LLNet lab, not a production security
perimeter. It does not prevent an administrator with raw Ryu/OVS/host privileges
from changing the primary outside managed APIs. The PostgreSQL lock and Twin
fence require the documented single Twin API process and trusted services;
there is no distributed controller fencing protocol. Observations are bounded
and not atomic with the Ryu write. External writes can be detected by the next
observation, not prevented by the application. Unknown or unsupported workload,
CIDR, topology, forwarding action, dangling references or learning-state
behavior must be refused rather than extrapolated. No broad-CIDR auto proof,
atomic hardware transaction, or universal proof of connectivity is claimed.
The current compilers retain their Stage 6 supported scopes. A failed gate can
leave a durable failed request record, but must not write primary OpenFlow.

Candidate preview and exact execution can take different amounts of time; the
UI displays persisted validation summaries (baseline, hypothetical, severity,
decision, reason), workflow events and validation history. Approval is not
presented as available for a non-PASS candidate. Full JSON evidence remains
inspectable. This patch extends the existing Textual/CLI bridge rather than
replacing the UI framework or adding a separate frontend.

## Local verification and live acceptance

The offline cross-service tests use SQLite databases, the real compiler,
submission, workflow, Twin ASGI API, validator and runner; Phi and primary/
replica network IO are test doubles. They cover human/automatic approval,
mandatory refusal, warning handling, direct requests, lifecycle transitions,
missing classifier repair, stale constraints, tampering, writer contention
and ambiguous-write quarantine. The fence tests independently verify expiry,
replay, restart, exact steps and fresh observation. No real PostgreSQL advisory
lock, Airflow, Mininet, Ryu, native Textual runtime or Docker build is claimed
by those tests. Run the new live acceptance script on a clean Diamond with
explicit `--confirm-isolated-lab` (it installs and removes temporary policies).
Do not use the historical Stage 6 live smoke as a Stage 8 acceptance test: it
assumes the removed lab exemption and old autonomous-blocked semantics. Some
historical backend tests also assert these old semantics and require migration;
the complete historical backend suite has not been rerun for this patch.
Inspect and resolve failures; never enable a bypass just to pass an old test.

Live acceptance must include health, direct and intent lifecycle tests, safe
and unsafe reports, a real Twin outage, repair/autoheal, concurrent writes and
restart/recovery, and the actual Textual UI. Stop on unresolved outcomes;
inspect persisted operation and validation IDs before any cleanup. No Stage 8
merge should be made solely on the offline results.
