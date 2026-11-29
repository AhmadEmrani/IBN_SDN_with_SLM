# Capability and Deployment Boundaries

## Scope

All three capabilities now support read-only Intent previews; durable policy submission remains Firewall-only. The manual lab supports Meter and SELECT Group on an isolated Diamond. No network operation is authorized by enabling a catalog flag.

## Intent / preview path (no SDN writes)

1. `intent-orchestrator:8094` accepts natural-language requests.
2. `intent-retriever:8092` performs capability routing and BGE few-shot retrieval.
3. `phi-inference:8093` produces candidate model JSON for an enabled capability.
4. JSON Schema + capability registry validate the result; Rate Limit and Load Profile also use their real typed backend validators.
5. `build_preview()` dispatches the `ready` model result to an implemented preview builder.
6. The Firewall builder preserves its existing PolicyInput/Flow preview for `lab`; Rate Limit and Load Profile validate the exact `diamond` fixture and return inert typed Meter/Group artifacts with placeholder identifiers.

There are **no calls** from this path to PostgreSQL, Ryu, Airflow, or the Policy Submission API. Lab fixture context is opt-in and is not a production inventory provider. Dry-run cookie `1` is a preview placeholder, not deployment identity.

## Existing policy deployment path

External policy submissions still use the **separate** `policy-api:8000` entry point and validated `PolicyInput`:

`PolicyInput -> submission_service -> PostgreSQL (operation/revision/outbox) -> policy-dispatcher -> Airflow -> internal_operations -> execution_service -> deployment_service -> Ryu/OVS -> verification/reconciliation`

The policy API **currently allows direct policy submissions**. Thus there is no global Digital Twin safety gate in this stage. Do not equate a safe intent preview with enforced safety for all policy submission paths.

## Stage 6 extension design

- `firewall`: currently compiled into OpenFlow drop flows.
- `rate_limit`: distinct manual typed contract and Meter policing are implemented for the isolated Diamond; read-only Intent integration is implemented; durable execution integration remains pending.
- `load_profile`: weighted OpenFlow SELECT Group steering on parallel valid paths, not synthetic workload generation. iperf3 is separate experimental instrumentation. The active routing corpus is now `data/intents/routing`; the historical corpus and report are not reused as the new evaluation.
- Add a preview handler, contract, retrieval corpus, prompts, tests and a supported execution adapter **before** changing its registry `enabled` flag.
- Scope and audit the eventual operation execution boundary. In Stage 7 create a synchronized twin; in Stage 8 implement a non-bypassable policy/workload safety gate at the policy execution boundary, not merely in the intent API.

## Explicit non-goals

The Stage 6.0 refactor added no new runtime behavior. Stage 6B/C adds manual isolated OpenFlow operations but no database migration, policy submission route, automatic deployment, Digital Twin or Airflow DAG. The existing `PolicyInput` remains firewall-only. The preview facade now returns a discriminated `preview` artifact and `preview_validated`, preserving `policy` and `compiled_flows` for compatibility; the legacy `policy_validated` flag is true only for Firewall.

See [Stage 6B/C lab boundaries and review](stage6bc-capabilities.md). The new lab CLI is not a durable or globally gated execution interface.
