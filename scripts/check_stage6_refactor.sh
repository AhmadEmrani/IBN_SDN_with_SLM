#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
mode="${1:---all}"
case "$mode" in --static|--unit|--smoke|--all) ;; *) echo "usage: $0 [--static|--unit|--smoke|--all]" >&2; exit 2;; esac
static_checks() {
  echo '== Static module and infrastructure checks =='
  python3 scripts/validate_stage6_layout.py
  git diff --check
  git diff --cached --check
  docker compose config --quiet
  python3 scripts/infra_check.py
}
unit_checks() {
  echo '== Build application images =='
  docker compose build policy-api intent-orchestrator intent-retriever
  echo '== Policy backend regression (all existing backend test modules) =='
  docker compose run --rm --no-deps policy-api python -m unittest discover -s tests/policy -t . -p 'test_*.py' -v
  echo '== Intent, capability and architecture regression =='
  for group in intents capabilities architecture; do
    docker compose run --rm --no-deps intent-orchestrator python -m unittest discover -s "backend/tests/$group" -t backend -p 'test_*.py' -v
  done
  echo '== BGE retrieval and routing regression =='
  docker compose run --rm --no-deps intent-retriever python -m unittest discover -s backend/tests/retrieval -t backend -p 'test_*.py' -v
  echo '== Existing fixture contract =='
  docker compose run --rm --no-deps intent-orchestrator python -c 'from app.capabilities.firewall.adapter import PROJECT_ROOT; assert (PROJECT_ROOT / "data/intents/stage5a/firewall-contract-seed.jsonl").is_file(); print("Fixture path PASS", PROJECT_ROOT)'
  echo 'PASS: regression suites'
}
smoke_checks() {
  echo '== Running service health =='
  curl -fsS --max-time 15 http://127.0.0.1:8000/health | python3 -m json.tool
  curl -fsS --max-time 15 http://127.0.0.1:8092/health | python3 -m json.tool
  curl -fsS --max-time 15 http://127.0.0.1:8093/health | python3 -m json.tool
  curl -fsS --max-time 15 http://127.0.0.1:8094/health | python3 -m json.tool
  echo '== Existing smoke 1: explicit Firewall dry-run =='
  bash scripts/smoke_intent_dry_run.sh
  echo '== Existing smoke 2: routing, abstention and auto-routed Firewall =='
  bash scripts/smoke_intent_routing.sh
  echo '== Existing schema, read-only =='
  docker compose exec -T policy-api alembic current
  echo 'PASS: both intent smoke tests. Check real lab separately.'
  echo 'Optional experiment: python3 scripts/evaluate_intent_routing.py --split test (updates tracked historical report; save the baseline first)' 
}
case "$mode" in
 --static) static_checks;;
 --unit) static_checks; unit_checks;;
 --smoke) smoke_checks;;
 --all) static_checks; unit_checks; smoke_checks;;
esac
