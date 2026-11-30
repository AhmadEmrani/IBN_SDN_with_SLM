#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:---unit}" in
 --static) bash scripts/check_policy_lifecycle.sh --static ;;
 --unit) bash scripts/check_policy_lifecycle.sh --unit ;;
 --migration) bash scripts/check_policy_lifecycle.sh --migration ;;
 --smoke) shift; python3 scripts/test_intent_workflow.py "$@" ;;
 --intent-smoke) bash scripts/check_policy_lifecycle.sh --intent-smoke ;;
 *) echo 'usage: [--static|--unit|--migration|--smoke [firewall|rate|switch|group|negative|coexist|all] --confirm-isolated-lab|--intent-smoke]' >&2; exit 2;;
esac
