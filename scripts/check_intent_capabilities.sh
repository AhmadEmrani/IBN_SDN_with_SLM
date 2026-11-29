#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:---unit}" in
 --static) bash scripts/check_stage6_refactor.sh --static ;;
 --unit) bash scripts/check_stage6_refactor.sh --unit; python3 -m unittest discover -s labs/tests -v ;;
 --smoke) bash scripts/smoke_intent_dry_run.sh; python3 scripts/smoke_intent_capabilities.py ;;
 --all) bash "$0" --unit; bash "$0" --smoke ;;
 *) echo 'usage: [--static|--unit|--smoke|--all]' >&2; exit 2;;
esac
