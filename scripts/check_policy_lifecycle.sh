#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:---unit}" in
  --static) bash scripts/check_intent_capabilities.sh --static ;;
  --unit) bash scripts/check_intent_capabilities.sh --unit ;;
  --migration) docker compose exec -T policy-api alembic current; docker compose exec -T policy-api python scripts/verify_migration.py ;;
  --smoke) shift; python3 scripts/test_network_capabilities.py "$@" ;;
  --intent-smoke) bash scripts/check_intent_capabilities.sh --smoke ;;
  *) echo 'usage: [--static|--unit|--migration|--smoke [rate|switch|group|all|coexist|repair] [--baseline-only]|--intent-smoke]' >&2; exit 2;;
esac
