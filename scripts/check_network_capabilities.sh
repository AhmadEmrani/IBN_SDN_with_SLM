#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:---unit}" in
 --static) bash scripts/check_stage6_refactor.sh --static ;;
 --unit) bash scripts/check_stage6_refactor.sh --unit ;;
 --legacy-smoke) bash scripts/check_stage6_refactor.sh --smoke ;;
 --lab-smoke) shift; python3 scripts/test_network_capabilities.py "$@" ;;
 *) echo 'usage: [--static|--unit|--legacy-smoke|--lab-smoke [rate|switch|group|all] [--baseline-only]]' >&2; exit 2;;
esac
