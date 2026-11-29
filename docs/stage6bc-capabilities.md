# Stage 6B / 6C — Manual capability execution in an isolated lab

Base: `b40f9bd6d6dc571f2d081cc6f206266131b54324`. Status: implementation and offline tests; **live acceptance pending**. This increment does not enable either capability in the Intent API. The old routing corpus still describes load generation and must be revised before Stage 6D/E; old benchmark data stays historical. Stage 6A full model-result contract, prompts and reference corpus are not in the base; only the manual typed request needed for B/C is introduced here.

## Design

- `app/capabilities/traffic_match.py`, `lab_topology.py`, `lab_plan.py`: shared pure contracts and deterministic compilation; no HTTP/DB imports. `rate_limit/` and `load_profile/`: separate schemas and compilers. Manual JSON Schema is in `contracts/manual-v1/stage6-request.schema.json` (structural only; Pydantic checks cross-field and inventory constraints).
- `app/infrastructure/ryu/lab_adapter.py`: dedicated OpenFlow 1.3 REST operations and readback; never changes legacy Firewall adapter.
- `app/policy/lab/service.py`: exclusive isolated-lab orchestration (plan/apply/status/remove; compensated failure or unresolved). CLI is `app.policy.cli.stage6_lab`. This is NOT the PostgreSQL/Airflow operation engine, not an HTTP endpoint, not a permanent policy lifecycle, and must not become a deployment bypass when Stage 8 arrives.
- `labs/stage6/topology.py`: separate four-switch Diamond. Existing `controller.py`, `topology.py`, `compose.yaml`, DB migrations, model services, firewall and two previous smoke scripts are unchanged. No additional service or volume. Only policy and Mininet image definitions change (iperf3 added).

```
             s2 (102)
            /        \
h1,h2 -- s1 (101)    s4 (104) -- h4,h3
            \        /
             s3 (103)
```

Logical switches s1..s4 are bridges s61..s64 with fixed DPIDs 101..104. Host h1/h2 at s1 ports 1/4; h4/h3 at s4 ports 1/4. Both edges connect via ports 2/3, and transit ports are 1/2. IPv4 10.6.0.1..4/24, static ARP, links 50 Mbps. This is an operator-owned test topology, not production discovery. No flooding or MAC-learning is needed in this topology: baseline rules install a table-0 priority-10 goto-table-1 and table-1 priority-100 unicast rules. Table-1 implicit miss drops. The old controller's priority-0 rule is shadowed. Default route uses s2; both branches have explicit forwarding, and the alternate branch never loops. Only one Mininet topology may run at a time.

## 6B — Meter

`switch` mode shares one meter among all ingress IPv4 packets at one switch. `flow` mode matches known IPv4 host pairs, protocols, direction and optional TCP/UDP port lists (bidirectional port lists rejected); applies on source edge so either path is covered. Bidirectional matches share one aggregate cap, not one cap per direction. Rates: 1..50,000 kbps (lab link bound); no egress/scheduling/shape/IPv6. A DROP band with KBPS/STATS implements policing, not queue shaping or guaranteed minimum bandwidth. Classifier in table 0 priority 800 executes METER then GOTO_TABLE 1, leaving normal forwarding intact. Firewall priority 1010..1999 would be higher; combined operation is NOT yet supported or tested. Meter/Group cannot coexist in this increment, even on different switches.

## 6C — Weighted SELECT

Source-edge unidirectional match between opposite edge hosts, on exactly the two valid parallel egress ports 2 and 3. Positive integer weights 1..65535 are ratios. Group classifier in table 1 priority 800 includes source ingress port and host/protocol match. SELECT buckets output to each branch; default return path is unchanged. Weights are not a guarantee of byte or packet share. OVS hashes flows; multiple independent flows and group bucket stats are necessary. No adaptive weights, arbitrary topology, fast failover, or production route discovery.

## Safety and review

- Plan includes typed proposal, random cookie, current epoch (random baseline cookie); no raw FlowMod or caller-chosen DPID/group/meter IDs. Resource IDs derived from cookie, checked against observed inventory. Plan is an operator-local file, not a signed authorization token.
- Refuses any connected DPID outside 101..104, missing/mismatched baseline, unknown/modified flow/resource, wrong port inventory/down port, stale epoch. No broad deletion. Apply adds resource then flows; remove deletes exact cookie/table/priority/match flows then resource. Readback compares exact match/action and resource configuration, not only HTTP status. Two consecutive observations used after mutations. CLI uses nonblocking process lock within policy container. Exclusive operator/no other writers required; not a distributed lock or atomic transaction.
- Recovery refuses resource-only cleanup unless `--confirm-orphan` or in known apply-compensation path. On unknown state stop and inspect; no blind retry, no global clear. If topology disappears, plans become stale. Ryu REST can return empty lists on stats timeout; independent OVS dumps plus actual traffic checks are required for live acceptance. No barrier/transaction guarantee. Real OVS kernel/feature support is not verified offline.
- No edits to firewall lifecycle, reconciliation, existing intent/capability registry, datasets, old evaluation or migration history. New lab writes are not persisted in PostgreSQL or scheduled via Airflow; integrate durable resource lifecycle, reservations, audit, conflict rules, recovery and safety gate in subsequent stage. Current direct policy API remains ungated. Before production-like use, remove/manual-restrict this lab-only path or enforce the future global gate on it.

## Tests

`bash scripts/check_stage6bc.sh --static` uses existing layout/import/COPY checks and compose config. `--unit` runs all old regression groups plus new tests in policy image. `--legacy-smoke` runs both old BGE/Phi tests and read-only migration query. With old topology exited, run `docker compose exec mininet-net python3 /app/labs/stage6/topology.py`, leave CLI open, then `bash scripts/check_stage6bc.sh --lab-smoke rate` / `switch` / `group` or `all` from another terminal. Do not run in parallel.

Smoke saves raw iperf3 client/server JSON, plans, compiled specs, REST state/counters and OVS dump before/during/after under `backups/stage6bc-*` (ignored by Git). Rate flow: offered 20 Mbps, cap 5 Mbps, with a separate unaffected h2→h3 probe. Switch: two simultaneous 20 Mbps flows from h1→h4 and h2→h3, shared 10 Mbps aggregate cap. Both check receiver reduction, meter drops and restored delivery. Group: 32 UDP streams each 500 kbps, weights 70/30; both buckets must carry packets; broad 30..95% port-2 share smoke interval (not a benchmark). Independently checks OVS resource presence and absence. Failed smoke stops, preserves evidence, and does not silently erase state. A failure may reflect host load, OVS version or kernel meter capabilities; review logs before changing tolerances.

## Manual commands / recovery

From repo root, with isolated Diamond ready and policy-api running:

```bash
mkdir -p backups/stage6bc-manual
P=backups/stage6bc-manual/plan.json
cli() { docker compose exec -T policy-api python -m app.policy.cli.stage6_lab "$@"; }
cli plan < contracts/examples/stage6/rate-flow.json > "$P"
cli compile < "$P"
cli apply --confirm-isolated-lab < "$P"
cli status < "$P"
cli remove --confirm-isolated-lab < "$P"
```

For Group use `load-profile.json`, or `rate-switch.json` for shared meter. Only after inspecting a saved plan, matching epoch, and confirmed owned orphan, use `cli remove --confirm-isolated-lab --confirm-orphan < "$P"`. Do not use a stale plan. Inspect `ovs-ofctl -O OpenFlow13 dump-flows/dump-meters/dump-groups s61` in Mininet container and Ryu logs. Exit Diamond CLI after successful deletion; original topology can then be run separately. Do not reset volumes.

## References

- Ryu OF1.3 REST: https://ryu.readthedocs.io/en/latest/app/ofctl_rest.html
- Ryu 1.3 implementation (actions, meter/group stats and symbolic port values): https://github.com/faucetsdn/ryu/blob/master/ryu/lib/ofctl_v1_3.py
- Open vSwitch SELECT group behavior: https://docs.openvswitch.org/en/stable/faq/openflow/
