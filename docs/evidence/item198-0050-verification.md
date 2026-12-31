# Item 198 migration 0050 verification

On 2026-12-31 the full suite ran at HEAD `06ffa26fd13f69c119cba8771b74f8dde6dbc1f0` on `dillardarchie/item198-offline-sql-fix`. The following commit records evidence only. Run `git log -1 --format=%H -- docs/evidence/item198-0050-verification.md` to identify that commit.

## Candidate reproduction

On disposable PostgreSQL 18.6, the 0049 schema from `0d1e6db1d965b8807f54e2a909f76686542c4d4a` returned `json` for both `listing_snapshot->'variants'` and `progress #> '{diagnostics,summary,offerIds}'`. PostgreSQL resolved `jsonb_typeof(jsonb)` only. The generated candidate script failed with `42883 function jsonb_typeof(json) does not exist`.

The script also targeted `alembic_version`. After fixing the types alone, replay on the online 0049 schema failed at that final UPDATE. A diagnostic replay correcting the types and version target returned only `[('X', 'sibling')]` for a reservation owned by `missing`. The candidate excluded the owner from the sibling query and omitted the separate owner seed.

## Verified behavior

Both new tests create a fresh database, run the real migration chain through 0049 and execute the entire unedited CLI output with `search_path` set to `geekozon`. They require a disposable test role with CREATEDB. The fixture runs these commands from `backend` using the wrapper's Python interpreter and a dedicated database URL.

```powershell
python -m alembic -c alembic.ini upgrade 0049_offer_reservations
python -m alembic -c alembic.ini upgrade 0049_offer_reservations:0050_offer_reservation_claims --sql
```

- Explicit JSONB casts allow validation and sibling backfill to run. Alembic advances `geekozon.alembic_version_geekozon` to 0050.
- The shared seed preserves both reservation owners, including a deleted task. Snapshot and progress evidence add only the matching sibling for X and Y respectively. A failed, never-submitted task adds zero claims. The trigger records both a later insert and an owner update.
- A summary with one offer and `erpSkuCount` of two aborts the transaction. Rollback leaves the original reservation and version 0049 intact and removes the claims table. Resolve incomplete history before retrying.
- The online tests exercise writer blocking under `ACCESS EXCLUSIVE`, claims after commit and downgrade refusal with additional owners. The candidate's 0050 uses a table lock and has no explicit advisory-lock call. A long backfill can block reservation access until commit.

## PowerShell commands from the worktree root

The ignored local wrapper creates a temporary loopback PostgreSQL 18.6 cluster, verifies its data directory, sets both database URLs to `item198_test` and stops and removes the cluster after each invocation. The local reproduction helper uses the candidate Alembic files under `.venv/baseline`. The first two pytest runs preceded extraction of the shared seed helper. The offline rerun and full suite covered the final implementation. All commands below exited 0.

```powershell
$env:PYTHONPATH = (Resolve-Path '.venv/test-deps').Path
python .venv/with_pg198.py .venv/repro198.py
# Expected 42883 caught, seed absent, diagnostic claims [('X', 'sibling')]

python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py -q
# 11 passed, 1 warning in 14.03s

python .venv/with_pg198.py -m pytest backend/tests/test_offer_ownership.py backend/tests/test_listing_snapshot.py backend/tests/test_publish_postgres_concurrency.py -q
# 65 passed, 23 warnings in 62.36s

python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py -k offline_upgrade -q
# 2 passed, 9 deselected, 1 warning in 6.31s

python .venv/with_pg198.py -m pytest backend/tests -q
# 1338 passed, 23 warnings in 476.17s

python -m compileall -q backend/alembic/env.py backend/alembic/versions/0050_offer_reservation_claims.py backend/tests/test_publish_postgres_concurrency.py
git diff --check 0d1e6db1d965b8807f54e2a909f76686542c4d4a HEAD
```

Warnings concerned AnyIO/Pytest and FastAPI lifespan deprecations.
