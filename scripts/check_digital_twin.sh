#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
case "${1:---unit}" in
  --unit)
    docker compose build digital-twin
    docker compose run --rm --no-deps digital-twin python -m unittest discover -s digital_twin/tests -v
    docker compose run --rm --no-deps digital-twin alembic -c digital_twin/alembic.ini upgrade head --sql >/dev/null
    echo 'PASS: Twin unit tests and PostgreSQL migration SQL generation';;
  --static)
    python3 scripts/validate_stage6_layout.py
    git diff --check
    docker compose config --quiet
    python3 scripts/infra_check.py
    python3 -m compileall -q digital_twin clients/cli/twin.py scripts/test_digital_twin.py;;
  --migration)
    docker compose exec -T digital-twin alembic -c digital_twin/alembic.ini current
    docker compose exec -T twin-postgres psql -U twin -d twin -c '\dt'
    docker compose exec -T twin-postgres psql -U twin -d twin -c 'SELECT version_num FROM alembic_version';;
  --smoke) shift; python3 scripts/test_digital_twin.py "$@";;
  --sync) curl -fsS --max-time 100 -X POST http://127.0.0.1:8070/api/v1/sync | python3 -m json.tool;;
  --storage) curl -fsS http://127.0.0.1:8070/api/v1/storage | python3 -m json.tool;;
  --regression) bash scripts/check_intent_workflow.sh --unit;;
  *) echo 'usage: --unit|--static|--migration|--sync|--storage|--smoke --confirm-isolated-lab [--fidelity-only]|--regression' >&2; exit 2;;
esac
