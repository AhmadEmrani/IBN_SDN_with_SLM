#!/usr/bin/env bash
# Only read status and display instructions by default. No accidental network mutation.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
cat <<'TXT'
REAL LAB CHECK (operator-controlled; do not run on a live/shared network)
1. Start Mininet in terminal A only if no topology is already running:
   docker compose exec mininet-net python /app/topology.py
   mininet> h2 ping -c 3 -W 1 h3
   mininet> h1 ping -c 3 -W 1 h3
   Both must succeed before submitting anything. Stop if they fail.
2. In terminal B create a unique policy using the existing known example:
   KEY="stage6-fw-$(date +%s)-$$"
   curl -fsS -X POST http://127.0.0.1:8000/api/v1/policies \
     -H "Content-Type: application/json" -H "Idempotency-Key: $KEY-create" \
     --data-binary @contracts/examples/firewall-deny-h2-h3-stage2.json
   Save policy_id and operation_id from the response.
3. Check operation until status=succeeded (stop on rejected/failed/unresolved):
   curl -fsS http://127.0.0.1:8000/api/v1/operations/OPERATION_ID | python3 -m json.tool
   curl -fsS http://127.0.0.1:8000/api/v1/operations/OPERATION_ID/events | python3 -m json.tool
   curl -fsS http://127.0.0.1:8000/api/v1/policies/POLICY_ID/status | python3 -m json.tool
   Expect in_sync=true, expected=observed=2 (bidirectional policy).
   Terminal A: h2 ping -c 3 -W 1 h3 should fail; h1 ping -c 3 -W 1 h3 should succeed.
   Terminal A: sh ovs-ofctl -O OpenFlow13 dump-flows s1
4. Delete only the policy you just created, using its ID:
   curl -fsS -X DELETE http://127.0.0.1:8000/api/v1/policies/POLICY_ID \
     -H "Idempotency-Key: $KEY-delete"
   Poll the NEW operation_id until succeeded; status should show observed=0 and in_sync=true.
   Terminal A: h2 ping -c 3 -W 1 h3 must succeed again; check dump-flows.
5. Inspect Airflow UI http://127.0.0.1:8081 and logs:
   docker compose logs --tail=80 policy-dispatcher policy-reconciler policy-api
   Never delete unrelated policies or flush all flows to fix a failed test.
   If the delete fails/unresolved, retain IDs, inspect operation events and stop.
TXT
