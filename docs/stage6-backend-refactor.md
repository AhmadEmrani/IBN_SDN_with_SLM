# Stage 6.0 — Backend modularization

Base: `012e10aae98959dc42f00fc1398aa22693067b71` (main, PR #10). This is a source-preserving refactor, not Stage 6 feature activation. Only Firewall remains enabled. Both intent APIs stay read-only, and the direct Policy API remains actionable without a Digital Twin gate.

## Source layout

```text
backend/
  app/
    intents/
      orchestrator/     # HTTP, translation, Phi, dry-run
      retrieval/        # BGE few-shot preparation, API
      routing/          # semantic router and API
      context.py        # explicit lab fixture
      preview.py        # dispatch of pure candidate previews
    capabilities/
      registry.py       # shared fail-closed catalog
      firewall/         # schema, adapter, compiler, preview
    policy/
      api/v1/           # policy and operation routes
      lifecycle/        # submission, execution, deployment, outbox
      persistence/      # ORM models and repositories
      reconciliation/   # observation, repair, auto-healing
      domain/           # lifecycle states, cookies, fingerprints
      cli/              # existing worker entrypoints
      main.py           # API assembly
    infrastructure/
      database/         # SQLAlchemy session
      ryu/              # Ryu API adapter
      airflow/          # Airflow API adapter
    static/             # existing local Swagger assets
    config.py
    paths.py            # stable repo/workspace asset location
  migrations/           # original revision files, IDs unchanged
  tests/
    policy/
    intents/
    retrieval/
    capabilities/
    architecture/
  scripts/
  requirements.txt
  alembic.ini
```

Capability registry is shared under `capabilities`, so the pure firewall adapter does not depend on the orchestrator. The existing retrieval implementation remains intact in `retrieval/service.py` rather than being split prematurely into encoder/corpus/cache modules. Existing historical test names and all test methods are preserved. No empty future capability/twin directories are introduced. Policy image retains `/service`; intent and retriever images use `/workspace/backend`. Docker images copy only the modules needed for their role. No ORM or actionable Ryu/Airflow adapter is copied into the two AI images. No new database migrations. The Compose change is limited to two CLI import paths.

## Checks

```bash
python3 scripts/validate_stage6_layout.py
bash scripts/check_stage6_refactor.sh --static
bash scripts/check_stage6_refactor.sh --unit
# One Compose command starts the same full stack; use the existing .env and model files.
docker compose up -d --build
# After the services are healthy:
docker compose ps
bash scripts/check_stage6_refactor.sh --smoke
# Separate, explicit live Mininet / firewall test instructions:
bash scripts/firewall_lab_check.sh
```

`--all` runs static checks, application image builds, all grouped unit suites and both existing smoke tests, plus read-only Alembic status. It assumes the stack is already running with the new images. It does not start or reset the database or submit a policy. The optional separate command `python3 scripts/evaluate_intent_routing.py --split test` writes the existing local experimental report path `reports/stage5d4`; save the old baseline and restore the tracked report if you do not intend to commit new measurements. `check_merge_readiness.sh` is a compatibility wrapper, no longer pinned to the old branch. For live testing use the isolated lab only. Do not run `docker compose down -v`, `alembic upgrade` or delete caches/models as part of this refactor.

## Acceptance gate

- Every existing test suite passes, including previously omitted retrieval/adapter tests; compare counts from unittest logs.
- Both unchanged intent smoke scripts pass. Disabled capabilities stay disabled, no SDN writes through the intent path.
- `docker compose config --quiet`, `infra_check.py`, image build, 15 services/6 named volumes preserved; original migration head and database remain intact.
- Real firewall policy create/apply/verify/delete/restore passes separately (Airflow, dispatcher, Ryu, observer and packet connectivity).
- Review `git diff --cached --check`, `git diff --cached --stat`; do not commit or merge on any failure.

## Limits

The installer creates a candidate from the exact Git base, checks AST syntax, module paths, image COPY/import closure, preserved tests and protected asset digests, and backs up replaced paths. Static checks are not a substitute for real runtime execution. Docker/Mininet/Phi/BGE and persistent database validation require the operator's machine.
