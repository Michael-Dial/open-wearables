---
name: upstream-sync
description: Merge the-momentum/open-wearables into this fork - compare, resolve, sweep for fork breakage, verify, commit. Use for any "sync upstream", "merge upstream", "pull in the new release" task.
allowed-tools:
  - Read
  - Grep
  - Glob
  - Edit
  - Write
  - Bash
---

# Upstream sync

This repo is a fork of `the-momentum/open-wearables` that carries research-specific
work (device/brand resolution, Polar RR import, FIT-file storage, Oura ring splitting,
priority-collapsed summaries). Upstream moves fast and renames things. The merge itself
is usually easy; **the damage is always in fork-only code that references upstream
symbols that moved.** Budget your attention accordingly.

Default posture: **accept upstream.** Keep a fork divergence only when it carries a
feature upstream does not have, or when adopting upstream would break a consumer
(frontend, MCP, analysis scripts). Never resolve a conflict by reverting an upstream
change you merely find surprising - check what it was for first (`git log -1 <sha>`).

## 1. Compare

```bash
make fork-setup   # adds the upstream remote and fetches it, idempotently
git log --oneline --no-merges HEAD..upstream/main --date=short --format='%h %ad %s'
git diff --stat HEAD...upstream/main | tail -40
```

`make fork-diff` regenerates `docs/fork/DIVERGENCE.md`: the last common commit, how far
ahead and behind we are, and every diverged file marked fork-only or modified. Use it
alongside the inventory below - the inventory says *which feature areas* break and how,
the generated report says *which files* currently differ, so a file that has quietly
started diverging cannot go unlisted. Run it again after the merge and commit the result,
then `make fork-tag` to anchor the sync for `git diff upstream-sync/<date>..HEAD`.

Read every commit subject before merging. Flag for the human, in the summary and the
commit message:

- **Renames of series types, provider slugs, or event names** - these are API-visible
  and can silently change what an analysis pipeline receives.
- **Defaults that flip** (a field that used to be returned now behind an `include=`,
  a filter default changing) - silent data loss for consumers, no error.
- **Reverts of features this fork already merged** - decide explicitly whether to
  re-apply; do not let it disappear unnoticed.
- **Data-migration scripts** under `backend/scripts/data_migrations/`. Check whether
  each is wired into `backend/scripts/start/app.sh` (automatic) or manual. Manual ones
  are an operator task on the deployment and must be surfaced, not buried.
- **New alembic revisions** - if upstream added one, the fork needs a merge revision
  (see §5).

## 2. Merge

```bash
git merge --no-commit --no-ff upstream/main
git status --short | grep -E '^(UU|AA|DU|UD|AU|UA|DD)'
```

Most conflicts are additive: a fork feature sits on the line upstream rewrote. Keep
both sides. The resolved file should read as if the fork feature had been written on
top of upstream's version, not bolted beside it.

## 3. Sweep for fork breakage (the part that matters)

A clean merge proves nothing. Upstream renames symbols and moves modules; fork-only
files referencing them still compile as text and fail at import or at test time.

```bash
# Enum/symbol renames: read what upstream did to the enums, then grep fork code for the old names
git diff HEAD@{1}...upstream/main -- backend/app/schemas/enums/ | grep '^[-+]' | head -40

# Module moves break @patch("dotted.path") targets - strings, so ruff and ty never see them
cd backend && uv run python scripts/check_patch_targets.py
```

Then import the app - the fastest single check that nothing fork-only references a
deleted symbol:

```bash
cd backend && SECRET_KEY=$(printf 'k%.0s' {1..48}) MASTER_KEY=dGVzdC1tYXN0ZXIta2V5LWZvci10ZXN0aW5nLW9ubHk= \
  uv run python -c "import app.main; print('import ok')"
```

### Fork divergence inventory

Check each area that upstream's diff touches. These are the fork's own code - upstream
will never fix them for you.

| Area | Fork files | Breaks when upstream... |
|---|---|---|
| Brand + ingestion route | `backend/app/utils/device_registry.py`, `tests/utils_tests/test_device_registry.py`, `test_ingestion_route.py`, migration `b7e3c1a9d2f4` | renames or splits a `ProviderName` member (this broke on the 0.9 `google` -> `google_health`/`health_connect` split) |
| Priority-collapsed summaries | `backend/app/api/routes/v1/summaries.py` (`filter_by_priority=True`), `summaries_service.py`, `tests/services/test_summaries_service.py`, `tests/api/test_summary_priority_defaults.py` | changes paging params or the summary signatures. Default stays `True` here and `False` on `/timeseries` - deliberate, see the pin test |
| Source selection (upstream #2020/#2022) | `api/routes/v1/events.py` (`_sleep_selection`: sleep's `filter_by_priority` is `per_period`, the fork's per-night winner, not upstream's `per_session`), `services/event_record_service.py` (`_winning_session_ids` dispatches per_period/per_session, both fed the relay plan), `repositories/event_record_repository.py` (`winning_sleep_record_ids` kept beside upstream's `winning_session_record_ids`, both take `relay_plan`), `timeseries_service.py`/`data_point_series_repository.py` (`relay_plan` threaded beside `ranking`/`sample_sources`), `summaries_service._filter_by_priority` (winner only, no `fill`), recovery summaries kept (upstream #2039 declined), `mcp/app/services/api_client.py` (workouts unfiltered) | reworks the ranking or session-winner functions, turns on metric `fill` in a fork summary, or changes recovery again |
| Logging and errors (upstream #1964/#1972/#1974/#1976) | fork code uses `get_logger` with keyword attributes and raises `AppError` subclasses; `DeviceTimelineConflictError` is a `ConflictError`; Polar v3/v4 catch `ProviderError.upstream_status`; `frontend-react/src/lib/api/client.ts` reads `application/problem+json` | renames the logger API, adds an error class a fork route relied on via `HTTPException`, or changes the problem body |
| FIT-file storage | `fit_files_dir` in `app/config.py`, `has_fit_file` in `schemas/responses/activity/events.py` + `event_record_service.py`, `raw_payload_storage.py`, migration `a1f4c7e9d3b2`, `tests/services/test_fit_file_storage.py` | adds fields to `Workout` or reworks raw storage |
| Polar RR intervals | `backend/app/services/polar_rr_import_service.py`, `tests/services/test_polar_rr_import.py` | reworks Polar ingestion |
| Oura ring split | `scripts/data_migrations/split_oura_sources_by_ring_setup.py`, `tests/providers/oura/test_ring_configuration.py`, `providers/oura/data_247.py` | changes Oura source naming |
| Device type / labels | `constants/devices_map/device_types.py` (one module; fork rules marked "fork"), `schemas/enums/device_type.py` (eeg, headband, fork priority numbers), `data_source_repository.py` (`_infer_device_type`, `next_device_type`), `services/sdk/device_resolution.py` (route-filtered reported type), `scripts/data_migrations/backfill_device_types.py`, `clear_relayed_host_models.py` (fork version: per account, clears the origin, skips labels), `_relayed_host_model`/`_learn_model` in `data_source_repository.py`, migrations `c4e8f1a2b9d7`, `e2b7a4c1f8d3`, `reclassify_data_source_device_type.py` | changes data-source creation or device inference, adds a device type (give it a new priority number, never a tie), or adds a script that re-resolves `device_type` without the declared sensor |
| Apple/SDK sleep | `app/services/sdk/sleep_service.py` (fork Redis key per scope + active-member set; scope = provider + writer app + account, see `session_scope`; HealthKit stage vocabulary), `integrations/celery/tasks/finalize_stale_sleep_task.py`, `constants/series_types/sdk/sleep_types.py`, `tests/services/test_sleep_service.py`, `tests/constants/test_sleep_stage_mapping.py` | moves the SDK namespace (0.9 moved it out of `apple/`), or changes how open sessions are stored (upstream's hash per user, #1876; the fork kept its layout so sessions open at deploy still finalise) |
| Day aggregates per account | `repositories/series_aggregate_repository.py` (`daily_activity` keyed on `user_connection_id`, `relay_plan`), `services/sources/relay_dedup.py` (`hides_day`), `services/summaries_service.py` (`_activity_days`), `repositories/event_record_repository.py` (sleep keyed by date + data source, `_NIGHT_FROM_SAMPLES` with no other-source fallback, wake-day day value), `repositories/data_point_series_repository.py` (`bulk_create` per-creator sources, `_mirror_aggregates(source_ids)`) | changes the day-row grouping, adds a day/session read that groups by provider/source/model, or re-adds the fallback to the user's other sources' samples |
| Token cache per account | `services/providers/api_client.py` (`_account_key`, per-connection refresh lock and dead-grant key), `tests/providers/test_api_client_token_cache.py` | changes the token cache key, the refresh lock or the dead-grant tracking |
| Frontend | `frontend-react/` is the fork's React dashboard (served); `frontend/` is upstream's SvelteKit portal, take theirs. Ported so far: `frontend/src/lib/providers/devices.ts` (eeg, headband). Plan: `docs/fork/SVELTE_PORT.md` | upstream adds a device type, series or endpoint the React screens read; or touches a portal file already ported. `frontend/src/lib/workouts/workouts.spec.ts` fails when the API's device types and the portal's disagree |
| MCP tools | `mcp/app/tools/*` (full-pagination walk, `get_menstrual_cycles`), `mcp/tests/test_tools.py` | changes summary pagination or response shape |
| Several accounts per provider | `app/models/user_connection.py` (partial unique indexes, `account_label`/`account_email`), `app/models/data_source.py` (identity includes `user_connection_id`), `app/utils/connection_context.py`, `user_connection_repository.py`, `data_source_repository.py`, `api/routes/v1/connections.py` (`/accounts/{id}`), `templates/base_oauth.py` (`_resolve_target_connection`), `event_record_repository._external_key` and `find_sleep_by_external_id` (external_id match per account, upstream #2078/#2118), `dedupe_sleep_by_external_id.py` (groups per account), migration `b5d41c7a9e02`, `tests/repositories/test_multi_account_connections.py`, `test_data_source_per_account.py`, `tests/providers/test_oauth_account_resolution.py`, `tests/api/v1/test_connection_accounts.py`, `tests/tasks/test_sync_vendor_data_accounts.py` | re-adds `UNIQUE (user_id, provider)` on `user_connection`, changes `uq_data_source_identity`, or adds a sync/webhook path that resolves a connection from `(user_id, provider)` - that path needs an `active_connection` scope or it will act on the oldest account |
| OAuth authorize auth + pairing tokens (upstream #2093/#2098) | `api/routes/v1/oauth.py` (upstream's auth, enabled and allowlist checks first, then the fork's account params and Polar v4 chaining; the declined-chained-grant continuation before upstream's error redirect), `frontend-react/src/hooks/use-oauth-connect.ts` (bearer or `X-Open-Wearables-Connect-Token`), `frontend-react/src/lib/pairing/links.ts` (`?t=` links, token kept per tab), React `pair.success.tsx` (`status=success` only) | changes the authorize auth dependency, the callback's return parameters, or the connect-token header |
| User creation attribution | `app/services/user_attribution.py` (`RequestCreatorDep`, `SEED_CREATOR`), `created_via`/`created_by_*` + `created_by_api_key_name` on `models/user.py`, `UserCreatedBy` and the `created_by` computed field + filter in `schemas/model_crud/user_management/user.py`, `UserRepository._created_by_condition`, `ApiKeyService.rotate_api_key` carry-over, migration `1bc6845b061f`, `tests/api/v1/test_user_attribution.py` | adds a user-creation path (it must pass a `RequestCreator` to `UserService.create`, which is required on purpose), changes `POST /users` auth back to `ApiKeyDep`, reworks API key rotation, or reshapes `UserRead` |
| Garmin webhook auth (upstream #2064) | `garmin/webhook_handler.py` reads `garmin_client_id` from `provider_credentials`, not `settings` | adds another read of a provider credential from `settings` |
| Test infrastructure (upstream xdist/randomly/strict) | `tests/conftest.py` (`provider_credentials_on_test_db` requests `db` lazily), `tests/factories.py` (fork helpers use `_seeded`) | removes or renames a shared fixture a fork test lists, or tightens a response assertion the fork's extra fields break (`created_by`) |
| Samples without id or is_daily_total (upstream #2155/#2166) | fork-only sample writers (`manual_import_service`, `polar_rr_import_service`, Polar v4, Garmin FIT/epochs, `workout_export_service`), the route-ranked upsert in `data_point_series_repository.py` | re-adds a sample column, or a fork writer passes `id=` to `TimeSeriesSampleCreate` (ty warns: discarded by Pydantic) |
| Aggregate backfill gate | `aggregate_backfill_task.py` waits on the manual `merge_duplicate_data_sources` and alerts while it does | upstream adds another startup-only prerequisite the fork runs by hand |
| Fork infra | `.github/workflows/build.yml` (nightly images), `.github/workflows/pr-review.yml` (local Ollama review on self-hosted runners), `docker-compose.prod.yml`, `docs/dev-guides/consuming-all-data.md` | - (fork-only, upstream never touches these) |

**Consumers that assume a default.** The MCP tools are written around one summary
record per day, and the frontend passes `filter_by_priority: false` only where it wants
per-source rows. Any upstream change to a default must be checked against both before
adopting it.

**Declined divergences** (revisit only if the human asks):

- Upstream's `fix_polar_workout_utc_offset.py` (#2019). The fork fixed the bug and retimed
  stored rows in 2026-09 (alembic `c6d2a8f4e1b3`); running it would move old exercises a
  second time. Do not carry it; `d8b3f1a6c2e4` marks it completed. See `docs/fork/DECISIONS.md`.

- OW native Sleep/Resilience scores, deprecated upstream in #1968 and removed from
  2026-11-06. Take upstream's removal; do not keep the code or adopt the extension. See
  `docs/fork/DECISIONS.md`.

- MCP HTTP transport + OAuth, reverted upstream in #1640. Restore with
  `git revert 126735d9`, keep the current `README.md` on the one conflict, re-add the
  local-or-remote bullet to its MCP section. ~626 lines, `mcp/app/oauth.py` has no
  test coverage, and it re-conflicts on every sync that touches `mcp/app/main.py`.

## 4. Verify

No Docker in the sync sandbox, so bring up Postgres and Redis directly:

```bash
PGBIN=$(ls -d /usr/lib/postgresql/*/bin | tail -1); PGDATA=/tmp/pgdata
rm -rf $PGDATA && mkdir -p $PGDATA && chown postgres:postgres $PGDATA
su postgres -c "$PGBIN/initdb -D $PGDATA -U open-wearables --auth=trust"
su postgres -c "$PGBIN/pg_ctl -D $PGDATA -l /tmp/pg.log -o '-p 5432 -k /tmp' start"
$PGBIN/createdb -h 127.0.0.1 -U open-wearables open_wearables_test
redis-server --port 6379 --daemonize yes --dir /tmp

export ENV=test SECRET_KEY=test-secret-key-for-ci-must-be-32-chars-long \
  MASTER_KEY=dGVzdC1tYXN0ZXIta2V5LWZvci10ZXN0aW5nLW9ubHk= \
  TEST_DATABASE_URL="postgresql+psycopg://open-wearables@127.0.0.1:5432/open_wearables_test" \
  TEST_REDIS_URL="redis://localhost:6379/0"
```

All of it has to pass before the merge is committed - this mirrors `.github/workflows/ci.yml`:

```bash
cd backend && uv run pytest -q && uv sync --group code-quality \
  && uv run ruff check && uv run ruff format --check && uv run ty check \
  && uv run python scripts/check_migrations.py --base origin/main
cd ../mcp && uv run pytest -q && uv run ruff check && uv run ruff format --check && uv run ty check
cd ../frontend && bun install --frozen-lockfile && bun run test:unit --run && bun run lint \
  && bun run format:check && bun run check && bun run build
```

If the browser-mode unit tests cannot launch Chromium, the sandbox's Playwright build
differs from the one vitest expects; alias `/opt/pw-browsers/chromium_headless_shell-*`
rather than downloading. ty needs `uv sync --group code-quality --extra otel`, as CI does.

Report real counts. A merge that was not verified is not a merge that is done.

## 5. Migrations

`AGENTS.md` has the rule; the fork-specific part is that each sync that brings an
upstream revision needs a **merge revision** whose `down_revision` is a tuple of both
heads (see `2026_09_14_1522-923694d3b177_merge_upstream_0_8_into_fork.py`). Never edit a
migration already on `main`. `uv run alembic heads` must print exactly one head, and
`check_migrations.py` must pass.

## 6. Commit

One merge commit, body written for the person who reads it in six months:

- what came in (commit count, the upstream tag, the notable PR numbers)
- alembic head after the merge, and any data-migration scripts - automatic vs manual
- each conflict, the file, and why it resolved the way it did
- each fork breakage found in §3 and how it was fixed
- API-visible behaviour changes a consumer would notice
- the verification numbers from §4

Push to the working branch. Do not open a PR unless asked.
