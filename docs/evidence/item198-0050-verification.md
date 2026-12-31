# Item 198 migration 0050 verification

Code under test was commit `c8f01a6c2a6814b9ba1850749b32b527f06cfafd` on 2026-12-31. The migration and PostgreSQL tests changed backend files only.

## Changes verified

- Migration 0050 checks historical offer cardinality against `erpSkuCount` and refuses ambiguous legacy ownership before completing the upgrade. Exact task offer evidence remains offer-specific.
- The migration takes an `ACCESS EXCLUSIVE` lock on `offer_reservations` for the backfill transaction, then installs an insert/update trigger that creates each reservation owner claim. Writers that wait through migration commit therefore enter through the trigger.
- Offline Alembic mode emits the lock, ambiguity check, offer-specific backfill, and owner-claim trigger SQL without attempting result mappings.

## Commands and results

The pytest, diff, and compile commands ran from the repository root in PowerShell. The Alembic command ran from `backend`. PostgreSQL tests used the disposable PostgreSQL 18.6 instance created and removed by `.venv/with_pg198.py`. `PYTHONPATH` selected ignored local dependencies in `.venv/test-deps`.

```powershell
$env:PYTHONPATH = (Resolve-Path '.venv/test-deps').Path; python -m pytest backend/tests/test_offer_ownership.py backend/tests/test_listing_snapshot.py -q
# 54 passed, 23 warnings in 60.75s

$env:PYTHONPATH = (Resolve-Path '.venv/test-deps').Path; python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py -q
# 9 passed, 1 warning in 5.86s

$env:PYTHONPATH = (Resolve-Path '.venv/test-deps').Path; python .venv/with_pg198.py -m pytest backend/tests -q
# 1336 passed, 23 warnings in 440.32s

$env:PYTHONPATH = (Resolve-Path '..\.venv\test-deps').Path; $env:GEEKOZON_DATABASE_URL = 'postgresql+psycopg://test:test@127.0.0.1/testdb'; python -m alembic -c alembic.ini upgrade 0049_offer_reservations:0050_offer_reservation_claims --sql
# exit status 0; PostgreSQL static SQL included the lock, ambiguity guard, backfill, and trigger

git diff --check
# exit status 0

python -m compileall -q backend/alembic/versions/0050_offer_reservation_claims.py backend/tests/test_publish_postgres_concurrency.py
# exit status 0
```

Warnings are existing AnyIO/Pytest and FastAPI lifespan deprecations. Frontend files did not change, so frontend tests and build were not rerun. Ambiguous historical tasks intentionally stop migration 0050 and require resolving the legacy task data before retrying the upgrade. No production database or external service was used.
