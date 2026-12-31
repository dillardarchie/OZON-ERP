# Item 198 migration 0050 follow-up verification

The follow-up was based on `837929531e0c31dd71867290432d94a573962c12`. The implementation and tests are committed at the source HEAD recorded in the evidence commit's parent. Verification ran from the isolated worktree `dillardarchie/item198-offline-sql-fix` with the local `.venv/with_pg198.py` wrapper, which starts a disposable PostgreSQL 18.6 cluster. No production database or running service was used.

## Changes verified

- Variant arrays retain raw cardinality and fail closed for missing, empty, duplicate, invalid, or inconsistent elements. Online parsing now also rejects conflicting `offerId`/`skuCode` values and a populated `singleOfferId` alongside variants, matching the offline SQL.
- Snapshot evidence takes precedence as a complete source. Progress is used only when the snapshot is SQL `NULL` or JSON `null`. Tests cover progress-only evidence, JSON-null fallback, snapshot precedence, and incomplete snapshot rejection despite valid progress.
- Generic offline ambiguity errors include the task row identifier and no payload values. Tests check the exact diagnostic and verify sensitive fixture strings do not appear.
- Existing reservation owners are seeded. Sibling claims, owner insert/update trigger behavior, ambiguous rollback, and downgrade data-loss refusal remain covered.

## Commands and results

From the worktree root in PowerShell, all commands exited 0. The isolated wrapper used the test dependencies and disposable PostgreSQL 18.6.

```powershell
$env:PYTHONPATH = (Resolve-Path '.venv/test-deps').Path
python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py -k offline_upgrade -q --tb=short -x
# 3 passed, 9 deselected, 1 warning in 8.76s

python .venv/with_pg198.py -m pytest backend/tests/test_publish_postgres_concurrency.py backend/tests/test_offer_ownership.py backend/tests/test_listing_snapshot.py -q
# 66 passed, 23 warnings in 105.28s

python .venv/with_pg198.py -m pytest backend/tests -q
# 1339 passed, 23 warnings in 459.95s

python -m compileall -q backend/alembic/versions/0050_offer_reservation_claims.py backend/tests/test_publish_postgres_concurrency.py
# exit 0
git diff --check
# exit 0
```

The offline fixture generates SQL through the unedited Alembic CLI from the local migration revision, migrates a fresh disposable database through 0049, and executes the entire generated script. It verifies claims and triggers as well as failure rollback to 0049 with no claims table for ambiguous history and malformed variant evidence.

## Lock behavior and remaining risk

The existing `ACCESS EXCLUSIVE` lock remains in place through the migration transaction. The concurrency suite verifies blocked writers resume after commit and are captured by the owner-claim trigger. This makes correctness at the handoff boundary verified. Total blocking duration under production-sized reservation and task history has not been measured, so operational duration remains data-volume dependent. No advisory lock was added.

Warnings were the existing AnyIO/Pytest and FastAPI lifespan deprecations.
