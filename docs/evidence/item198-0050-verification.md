# Item 198 migration 0050 follow-up verification

This follow-up is based on exact HEAD `c23779523834f140e334a8d2f115fbeb17f31406`. Verification ran in the isolated worktree `dillardarchie/item198-offline-sql-fix` using `.venv/with_pg198.py`, which starts a disposable PostgreSQL 18.6 cluster. No production database or running service was used.

## Changes verified

- Variant arrays keep their raw cardinality and fail closed on missing, empty, duplicate, invalid, or count-inconsistent elements. Online parsing rejects conflicting `offerId` and `skuCode` values, and populated `singleOfferId` alongside variants, matching offline behavior.
- Snapshot evidence takes precedence as a complete source. Progress is selected only if snapshot is SQL `NULL` or JSON `null`. Tests cover complete and incomplete snapshot boundaries and JSON-null fallback.
- `erpSkuCount` text is validated for decimal format and the PostgreSQL integer range before conversion. Maximum signed integer, overflow, huge numeric text, and malformed values all yield the generic task-identified diagnostic. Tests assert the task ID is present, sensitive fixture values are absent, and PostgreSQL's raw integer-cast error text is absent.
- Existing-owner seeding, exact sibling claims, trigger insert/update behavior, ambiguous rollback, and downgrade data-loss refusal remain covered.

## Commands and results

Run from the worktree root in PowerShell. All commands exited 0. The wrapper used isolated test dependencies and disposable PostgreSQL 18.6.

```powershell
$env:PYTHONPATH = (Resolve-Path '.venv/test-deps').Path
python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py -k offline_upgrade -q --tb=short -x
# 3 passed, 9 deselected, 1 warning in 9.09s

python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py backend/tests/test_offer_ownership.py backend/tests/test_listing_snapshot.py -q
# 66 passed, 23 warnings in 73.73s

python .venv/with_pg198.py -m pytest backend/tests -q
# 1339 passed, 23 warnings in 441.14s

python -m compileall -q backend/alembic/versions/0050_offer_reservation_claims.py backend/tests/test_publish_postgres_concurrency.py
# exit 0
git diff --check
# exit 0
```

The offline fixture uses the unedited Alembic CLI output from this migration source. It migrates a fresh disposable database through 0049 and executes the complete generated upgrade SQL. Invalid and overflow counts fail within the transaction with `ambiguous legacy offer mapping; task=variant-check`; rollback preserves 0049 and removes the newly created claims table.

## Lock boundary and risk

The migration retains the existing `ACCESS EXCLUSIVE` lock until transaction completion. Concurrency tests verify writers wait during the migration and resume after commit with claims captured by the owner-claim trigger. The handoff boundary is covered. Production-scale duration has not been measured and remains dependent on row counts and backfill work, so long-running migrations can hold writes blocked. No advisory lock was added.

Warnings were existing AnyIO/Pytest and FastAPI lifespan deprecations.
