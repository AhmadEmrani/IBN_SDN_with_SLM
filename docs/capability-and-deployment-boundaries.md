# Capability and Deployment Boundaries

## Scope

This document describes the current Firewall-only Intent and durable policy implementation; a separate manual Stage 6B/C lab supports Meter and SELECT Group. `rate_limit` and `load_profile` are recognized by the semantic router but remain **disabled**. No network operation is authorized by enabling a catalog flag.

## Intent / preview path (no SDN writes)

1. `intent-orchestrator:8094` accepts natural-language requests.
2. `intent-retriever:8092` performs capability routing and BGE few-shot retrieval.
3. `phi-inference:8093` produces candidate model JSON for an enabled capability.
4. JSON Schema + capability registry validate the result.
5. `build_preview()` dispatches the `ready` model result to an implemented preview builder.
6. The firewall builder resolves context through the existing adapter, uses `PolicyInput` and the existing `compile_policy()` to return a candidate flow specification.

There are **no calls** from this path to PostgreSQL, Ryu, Airflow, or the Policy Submission API. Lab fixture context is opt-in and is not a production inventory provider. Dry-run cookie `1` is a preview placeholder, not deployment identity.

## Existing policy deployment path

External policy submissions still use the **separate** `policy-api:8000` entry point and validated `PolicyInput`:

`PolicyInput -> submission_service -> PostgreSQL (operation/revision/outbox) -> policy-dispatcher -> Airflow -> internal_operations -> execution_service -> deployment_service -> Ryu/OVS -> verification/reconciliation`

The policy API **currently allows direct policy submissions**. Thus there is no global Digital Twin safety gate in this stage. Do not equate a safe intent preview with enforced safety for all policy submission paths.

## Stage 6 extension design

- `firewall`: currently compiled into OpenFlow drop flows.
- `rate_limit`: distinct manual typed contract and Meter policing are implemented for the isolated Diamond; full integration remains pending.
- `load_profile`: weighted OpenFlow SELECT Group steering on parallel valid paths, not synthetic workload generation. iperf3 is separate experimental instrumentation. The old routing corpus must be revised before Intent activation.
- Add a preview handler, contract, retrieval corpus, prompts, tests and a supported execution adapter **before** changing its registry `enabled` flag.
- Scope and audit the eventual operation execution boundary. In Stage 7 create a synchronized twin; in Stage 8 implement a non-bypassable policy/workload safety gate at the policy execution boundary, not merely in the intent API.

## Explicit non-goals

The Stage 6.0 refactor added no new runtime behavior. Stage 6B/C adds manual isolated OpenFlow operations but no database migration, policy submission route, automatic deployment, Digital Twin or Airflow DAG. The existing `PolicyInput` remains firewall-only. The preview facade deliberately returns `policy` and `compiled_flows` for current API compatibility; Stage 6 may introduce a typed preview envelope for flow and non-flow resources.

See [Stage 6B/C lab boundaries and review](stage6bc-capabilities.md). The new lab CLI is not a durable or globally gated execution interface.
