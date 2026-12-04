# Network Digital Twin — Stage 7

## Architecture

The independent Twin API owns its PostgreSQL database and Alembic history. The
primary Mininet process exposes a read-only inventory and allowlisted Ryu GET
statistics adapter. The Twin service has no Policy DB credentials and no access
to the primary SDN Docker network. The experimental Mininet and Ryu containers
share only their own private network. A replica is created on demand, verified,
changed using a typed Flow/Meter/Group plan, measured, and stopped. No safety
approval is issued in Stage 7; the Stage 6 gate remains unchanged.

Live topology is read from the active Mininet objects and validated against
controller DPID/port observations. This is topology-agnostic within the
instrumented Mininet/OpenFlow 1.3 domain, not automatic discovery of any external
vendor or network. Tree and mesh fixtures are tests, not Twin engine inputs.
The controller's transient MAC state is not captured; the replica controller
resets learning state on reconnect. If probes change the observed forwarding
configuration, the experiment is inconclusive. Existing SLM/Policy compilers
still support their existing lab scopes only.

## Persistence and storage

`networks`, `entities`, `switches`, `hosts`, `ports`, `host_attachments`, `links`
form a SQL-queryable inventory. Identity is scoped to network/session epoch;
changing epoch never silently rebinds a constraint. `snapshots` references
content-addressed `state_components` using `snapshot_parts`. Configuration
hashes omit runtime counters. Repeated successful observations refresh the head
without duplicate snapshots. Collection compares two complete config reads and
three inventory reads; this is a consistency check, not an atomic global read.
Polling defaults to 15 seconds, with on-demand sync. Stale or failed readings
never refresh the last successful observation. Change events compare observed
state, not desired policy drift; event-driven Policy integration is Stage 8.

Telemetry is separate, sampled by default every 60 seconds. Hourly aggregates
include monotonic port-counter deltas within a single epoch/hour; resets and
long gaps are skipped. Defaults: raw telemetry 24h, aggregates 30d, snapshots
7d, 500 ordinary snapshots, 1440 raw samples/network, 128 MiB logical component
budget. Heads, pinned snapshots and experiment references are protected; if
protected data alone exceeds budget the retention result reports pressure.
The byte budget is not a PostgreSQL/WAL/disk quota. Constraint revision history
is preserved. One API process serializes writes; horizontal multi-writer and
production authentication are not part of this lab version.

## Constraints

`constraints`, `constraint_revisions`, `constraint_targets` store typed,
versioned definitions and entity foreign keys. API exposes JSON Schema and
current inventory for an interactive CLI/future frontend. Supported definitions:
reachability, min/max throughput, resource integrity, link utilization,
required/forbidden path, group distribution. ERROR/WARNING are stored. In
Stage 7 the constraint evaluation status is explicitly `not_evaluated_stage7`.
Stage 8 will add validators, workload selection, reports, mandatory gate, and
full automation. Do not treat a saved constraint as enforced yet.

## Isolated replay scope

Supported: secure OVS/OpenFlow 1.3, one IPv4 interface per host, connected
routes, symmetric simple HTB bandwidth or unshaped links, permanent neighbors,
physical port identity and state, static flows with supported IPv4/Ethernet
matches and OUTPUT/METER/GROUP/GOTO_TABLE/drop, DROP meter bands, SELECT/ALL/
INDIRECT groups with output buckets. A known table-miss controller action is
supported for the lab app. Unrecognized actions, timeouts/flags, asymmetric or
unsupported TC settings, routed/multi-NIC hosts, and mismatch fail explicitly.
No arbitrary command execution from request data. Strict deletes verify exact
resource/flow identity; additions reject occupied slots. All operations are
performed on freshly constructed isolated bridges, and read back. Privileged
Mininet containers share the host kernel; this is lab isolation, not an
adversarial multi-tenant sandbox. Never expose these endpoints publicly.

## API

- `GET /health`, `POST /api/v1/sync`
- `GET /api/v1/networks`, `GET /api/v1/networks/{net}/topology`, `/graph`,
  `/snapshots`, `/events`, `/telemetry`, `/telemetry/aggregates`, `/constraints`,
  `/constraint-profile`, `/experiments`
- `GET /api/v1/snapshots/{id}`, `PUT /api/v1/snapshots/{id}/pin?pinned=true`
- `GET /api/v1/storage`, `POST /api/v1/storage/prune`
- `GET /api/v1/constraint-types`, `POST /api/v1/constraints`,
  `GET /api/v1/constraints/{id}`, `/revisions`,
  `PUT /api/v1/constraints/{id}` with `If-Match` current revision.
- `POST /api/v1/experiments` (explicit `confirm_isolated_lab: true`),
  `GET /api/v1/experiments/{id}`. Experiment results are measurements,
  not a deployment authorization.

## Acceptance

Run `bash scripts/check_digital_twin.sh --unit`, `--static`, `--migration`,
then `--smoke --confirm-isolated-lab` on a clean active Diamond. It tests
live discovery, unchanged snapshot deduplication, typed constraint creation
and revision, structural replica fidelity, TCP before/after, UDP receiver
throughput, meter and firewall effects, isolated Group add/delete read-back,
primary configuration and traffic preservation. It creates a disabled audit
constraint revision and experiment record; no new primary policy is created.
Run separately on `single-switch`, `tree`, `mesh` using `topology.py`; stop
one topology CLI before starting another. `--fidelity-only` omits hypothetical
changes (for an already configured supported network). Group traffic split
accuracy and complete invariant evaluation are not Stage 7 acceptance claims.

## Terminal UI and inventory session recovery

Use `./llnet --tui` for the fullscreen console or `./llnet --tui --twin`
for the Twin menu directly. The original CLI remains available with `./llnet`
and `./llnet --twin`. The fullscreen view uses Textual 1.0.0 and Rich, installed only in the Policy
API image. Use an interactive terminal. The fixed navigation and input panels
are independent of the scrollable output. Mouse wheel and Page Up/Page Down
scroll the output; F2 follows the latest output, F3 focuses results, F4 focuses
input, Enter submits, Esc backs out at an input prompt and Ctrl+Q exits at a
prompt. The original CLI remains available for scripts. While a request is
running the input is disabled; scrolling does not cancel server operations.
Experiment lists show a summary, with an explicit choice to view the full
record. Non-live topology views are marked historical.

The inventory session file is protected by a stable advisory lock and published
with atomic replacement. A valid older session is recovered only when the
recorded process identity (PID and process start ticks) no longer matches a live
process. Unknown or malformed legacy records fail closed. The lock inode is not
removed. This prevents competing inventory publishers; it is not a replacement
for Mininet/OVS cleanup or the existing bridge guard. Exit the active topology
normally before switching. After an abrupt stop, if orphan OVS bridges remain,
run `mn -c` inside the primary Mininet container only after confirming that no
active lab CLI is using them. The next valid session gets a new epoch.

Run the Twin unit suite and the CLI suite (`python -m unittest discover -s
clients/cli/tests -v` from the policy image). Final live acceptance also requires
an inventory recovery test, a TUI run against the actual API, and the previous
intent workflow regression. No experiment becomes a safety authorization.


Stage 8A-D adds a separate on-demand validation-report API. Existing standalone
experiments remain measurement-only and still return the legacy
`not_evaluated_stage7` safety marker. See [policy validation](policy-validation.md).
