# Bounded Digital Twin policy validation (Stage 8A-D)

> This page describes the original validation API. For current approval, evidence reuse and execution behavior, see [Intent validation](intent-validation.md).

## Boundary

This increment adds **evaluation, not execution authority**. No Policy API,
Airflow, SLM, Ryu deployment path, or Safety Gate is changed. The previous lab
exemption remains for the old workflow until Stage 8E. Standalone experiments
remain compatible. The Twin receives exact typed changes and a normalized
Policy definition with declared behavioral workloads, not raw language. It
checks definition and plan hashes, derives the declared match from the
normalized definition, and validates expectation consistency. The caller's
operation/revision IDs and optional candidate hash are not independently
verified against Policy DB; that integration belongs to Stage 8E/F. No report
can authorize a write. `deployment_authorized` is always false and
`valid_until` is null, including PASS reports.

## API and persistence

- `POST /api/v1/validations`: one bounded lab validation (synchronous; explicit
  `confirm_isolated_lab: true`). See the OpenAPI schema and live acceptance
  script for examples. Existing `POST /api/v1/experiments` accepts optional
  bounded workloads in addition to legacy probes (not both in one request).
- `GET /api/v1/validations/{id}`: complete immutable report.
- `GET /api/v1/networks/{network}/validations`: bounded history summary.
- Twin migration `0002_validation_reports`: `validation_runs` holds the
  request, snapshot/profile/expectation/plan/workload bindings, and evidence.
  The actual experiment ID and result are embedded in the report. Interrupted
  runs recover as UNKNOWN. Reports are retained for seven days (same configured
  snapshot retention window), up to 100 finished reports per network;
  referenced snapshots are protected until the report is pruned. These are
  logical retention limits, not a physical disk quota. A report payload has
  an 8 MiB limit; exceeding it gives UNKNOWN. Component budget is still only
  for snapshot components. No new service, volume, or third-party dependency.

The shared replica lock excludes simultaneous validation/experiments. An
actual fresh double-read of the primary is required before planning and after
execution; both snapshot and active constraint version/hash must still match.
Exact baseline/final normalized state, namespace separation and each change's
read-back are checked. This is sampled consistency, not a globally atomic
network lock; final actuation freshness and concurrent-write coordination are
Stage 8F. The report hashes bind the evidence, not cryptographic authority.

## Checks and semantics

`validation/forwarding.py` explores packet-equivalence classes induced by
supported IPv4 equality matches and transport-port predicates. It follows
priority, table transitions and physical links, over-approximating possible
SELECT buckets. Dynamic controller output, ambiguous equal priority, loops,
unsupported actions and analysis limits give UNKNOWN or a conservative
rejection. This is a bounded forwarding model for the replayable OF1.3 subset,
not full protocol/service verification or arbitrary OpenFlow model checking.
Path requirements evaluate all represented classes and possible branches;
required paths need delivery; forbidden paths must not traverse the target,
even on a branch that later drops. Metered path analysis describes forwarded
packets, not loss guarantees. Reachability combines the directional model
with actual TCP/UDP echo or ICMP probes; for `any`, a structural block can be
verified with supported protocol samples, but universal service reachability
is UNKNOWN. Bidirectional constraints swap transport endpoints on reversal.

All enabled stored constraints are considered (up to 128; beyond that the
report is UNKNOWN rather than silently dropping mandatory checks). Registry:

| Check | Evidence | Bounded scope |
|---|---|---|
| reachability | Forwarding + TCP/UDP echo or ping | Port classes; unsupported service semantics UNKNOWN |
| minimum/maximum throughput | TCP/UDP iperf receiver | Explicit representative stream per direction; maximum additionally needs sufficient measured offered sender rate |
| resource_integrity | Exact normalized state and references | All replay-supported resources/ports |
| required/forbidden path | Possible packet paths | Conservative over-approximation of SELECT |
| link_utilization | Per-port byte deltas / actual counter sample interval | Average utilization under explicit caller-supplied workload, not peak or predicted future traffic |
| group_distribution | SELECT reference and bucket counters | UDP fanout, 16–32 independent source ports; no claim about TCP or arbitrary hash policy |

Throughput measurements support <=100 Mbps offered per workload and <=15 s
per stream; up to four concurrent streams. At most 12 deduplicated workload
windows with estimated per-phase cost <=110 s. Definitions that require
unsupported limits or multiple explicitly specified throughput ports remain
stored but report UNKNOWN. Group constraints currently require unidirectional
UDP and unrestricted source ports, and one destination port (or wildcard
with a representative port). No invented link workload. No stale-entity
rebinding. A mandatory FAIL/UNKNOWN blocks the **report** PASS; warning
FAIL/UNKNOWN is reported but non-blocking. Baseline violations are preserved
in evidence and a policy resolving a violation may pass after other checks.

## Policy-specific validation

- Firewall deny: check the whole modeled directional match, target echo probes
  and disjoint reachable control traffic. The current backend supports deny,
  not allow policies; exact host IPv4 /32 scope only for this adapter.
- Rate limit: require the actual proposed meter (exact configured KBPS band),
  model all declared flow-match classes through it, and measure receiver rate,
  meter drops, baseline load and disjoint controls. For switch aggregate, at
  least two concurrent ingress streams and a genuinely independent control
  path are required. A shared meter caps the sum; bidirectional flow tests
  need both directions. Default bounded smoke envelope is 65–115% of the
  configured cap (reflects prior OVS sampling behavior, not a strict SLA),
  disjoint control tolerance 20% and baseline must exercise the cap.
- Load profile: verify actual referenced SELECT group, configured weights,
  all represented declared-match routes, real bucket packet deltas and delivery
  of every fanout stream. Compare receiver/control throughput to baseline.
  Default tolerance 15 percentage points; a single bounded run is not a
  statistical guarantee or an exact weighted-load guarantee. TCP-only group
  distribution and restricted source-port fanout return UNKNOWN.

The pure compiler-bundle adapter orders old flow deletion, old resource
removal, new resources, then new flows. IDs from the compiler preview are used
only in the isolated acceptance script. The real reserved execution plan and
all transition-specific semantics (disable/delete/repair/rollback) are deferred
to the mandatory execution gate. Requests for these transitions report UNKNOWN.

## Acceptance

Run the existing Twin unit suite (includes `test_validation.py`). The new
live `scripts/test_policy_validation.py` uses the real existing compiler
preview API and current Diamond inventory. It creates only temporary typed
constraints and disables its own revisions in `finally`; it never deploys a
primary policy. Run on a clean isolated lab with Dispatcher/Reconciler stopped.
`firewall`, `rate`, `switch`, `group`, or `all` cases exercise every constraint
type and policy capability. Firewall tests safe, mandatory-conflict and warning
cases. Each run checks the persisted report and unchanged primary snapshot and
policy rows. If observed group shares exceed tolerance, report FAIL and inspect
actual evidence rather than weakening a threshold to force acceptance. A
positive result is an evaluated report, never permission to deploy.
