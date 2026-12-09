# Fork decisions

Why this fork diverges from [`the-momentum/open-wearables`](https://github.com/the-momentum/open-wearables),
one entry per intentional divergence. Append-only: supersede an entry with a
later one rather than rewriting it, so the reasoning at the time stays readable.

[DIVERGENCE.md](./DIVERGENCE.md) is the generated file-by-file view; this file
is the *why*. When a sync conflicts with one of these, the entry says whether
to keep ours, take theirs, or reconcile.

**Add an entry whenever you change a file that also exists upstream.** A
fork-only file needs an entry only if it changes how shared code behaves.

Template:

```
## <short title>
- **Area**: backend / frontend / mcp / docs / tooling
- **Status**: active | superseded by <entry> | upstreamable | merged upstream
- **On conflict**: keep ours | take theirs | reconcile (how)
- **Why**:
```

---

> The entries below were reconstructed from commit history when this file was
> created, so they record *what* diverges and why, but not always the full
> discussion. Entries added from here on should be written at the time of the change.

## Fork tracking: generated report vs the upstream-sync skill

- **Area**: tooling, docs
- **Status**: active
- **On conflict**: keep both; they are different halves
- **Why**: `.ai/skills/upstream-sync/SKILL.md` (added on main) is the *procedure* plus a
  hand-written inventory of fork-local feature areas and the kind of upstream change that
  breaks each. `make fork-diff` generates `docs/fork/DIVERGENCE.md`, the mechanical
  per-file view. Neither replaces the other: the inventory explains *how* an area breaks
  and cannot be derived; the generated report catches a file that has quietly started
  diverging and was never added to the inventory. The skill's Compare step now points at
  `make fork-setup` / `fork-diff` so there is one remote setup rather than two, and the
  `upstream-sync/<date>` tags give the skill's verification step a base to diff against.
  Both were written against the same 0.9 sync, independently.

## Device registry: device / device_identity / device_history / device_link_proposal

- **Area**: backend, frontend
- **Status**: active
- **On conflict**: keep ours; re-apply upstream's change to `data_source` on top
- **Why**: Upstream models a data source as roughly one-per-provider, which cannot
  express one physical unit. Garmin reports `deviceName` only on activities; Apple and
  Google Health are aggregators; and the same unit arriving by several routes shares
  no identifier between them. The fork adds a registry above `data_source`
  (`app/models/device*.py`, `app/repositories/device_repository.py`,
  `app/services/devices/`, `app/api/routes/v1/devices.py`, migration `d3f1a8c2e5b4`)
  with hand editing, merge/split and an append-only audit trail. Documented in
  `docs/dev-guides/device-registry.mdx`.
  `data_source` itself changes only by gaining a nullable `device_id` FK, so an
  upstream change to that table should merge cleanly.
  Reads take an API key or a dashboard login (`ApiKeyDep`), as every per-user read
  does; writes take a dashboard login only (`DeveloperDep`), because each records a
  developer in `device_history`. The reads were dashboard-only at first, which made
  every API-key client (the HPC Validation Hub's Devices page) see a 401 from a key
  that read every other route.
- **Upstreamable?** Probably not as a whole — it is opinionated toward research use,
  where knowing *which unit* produced a sample is the point. The per-route identity
  model could be.

## Relayed streams are keyed on the writing app, not the phone that relayed them

- **Area**: backend, frontend
- **Status**: active
- **On conflict**: keep ours; it only adds columns and narrows a grouping rule
- **Why**: A third-party app writing into HealthKit or Health Connect generally passes
  no device record, so the platform reports the phone that ran the app. Every app on one
  handset then reports the same model string, and the registry's within-route model
  grouping pooled all of them into a single device named after the phone — the
  over-merge the whole package exists to prevent, reached through the rule meant to
  prevent it. Renaming that device renamed every brand behind it, which made the
  registry unusable for relayed data.
  `relaying_host_model` (`app/services/devices/identity.py`) recognises that case
  narrowly — aggregator route, third-party writer, model inferring to `phone` — and
  detection then groups those sources on the writer's claim, keeps the handset in the
  new `device.host_model_raw` column as provenance, and leaves `model_raw` NULL because
  the provider never reported this unit's hardware. Over-splitting is the safe direction,
  so the doubt resolves toward firing.
  Everything a person then needs to identify the unit is editable beside the provider's
  claim rather than on top of it: `brand_display` joins `model_display`, plus `serial`
  and `firmware_version` (migration `c9d4e1f7a3b8`). `serial` is deliberately not an
  identity claim and groups nothing. `SourceMetadata` gained `device_display_name` and
  now takes the registry's `device_type` where it knows one, so the compare view names
  the unit rather than the handset. Existing rows are corrected by
  `scripts/data_migrations/split_host_relayed_devices.py`.
  `DeviceType` gained `eeg` and `headband` (migration `b7c2d9e4f1a6`); handset model
  codes (Pixel, Galaxy S, SM-S/G, LM-) now infer as `phone`, which is what makes the
  Android relay case detectable at all.
- **Upstreamable?** The host-relay rule and the handset model patterns are a plain bug
  fix and would be. The editable display fields ride on the registry, which is not.

## Device attribution helpers (pre-registry)

- **Area**: backend, frontend
- **Status**: active
- **On conflict**: keep ours, then re-apply upstream's change on top
- **Why**: The fork needs per-device attribution accurate enough for device
  validation work — knowing *which unit* produced a sample, not just which
  provider. Upstream treats a data source as roughly one-per-provider. Ours adds
  `app/utils/device_registry.py` (canonical brand, `ingestion_route`, display-name
  humanization), a `chest_strap` device type, `user_connection.device_label`, the
  brand backfill migration, and the `device` / `device_identity` /
  `device_attribution_history` tables with their management API and UI.
  Touches `data_source_repository.py`, `schemas/enums/device_type.py`,
  `schemas/utils/metadata.py` and the provider ingest paths.
- **Upstreamable?** Partly. `device_registry` and the device-type inference are
  generally useful and could go upstream; the full registry is opinionated toward
  research use and probably should not.

## `filter_by_priority` default differs between endpoints

- **Area**: backend
- **Status**: active — unresolved, deliberately
- **On conflict**: reconcile, do not silently pick one
- **Why**: The fork's summary endpoints (`api/routes/v1/summaries.py`) default
  `filter_by_priority=True`; upstream adopted the same parameter for
  `/timeseries` but defaults it to `False` (`api/routes/v1/timeseries.py:32`).
  The 2026-09-15 sync kept both defaults as-is to stay behaviour-preserving.
  Which way to reconcile is a product decision: `True` returns OW's prioritized
  winner, `False` returns every source. See `docs/dev-guides/consuming-all-data.md`.

## OW is a complete store, not the reconciler

- **Area**: docs
- **Status**: active
- **On conflict**: keep ours
- **Why**: `docs/dev-guides/consuming-all-data.md` is fork-only. Downstream apps
  must be able to pull *every* source's version of a metric, not just the winner,
  because method comparison needs both arms. It documents the attribution
  contract that downstream consumers and the MCP server depend on.

## Polar RR interval import

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: `app/services/polar_rr_import_service.py` is fork-only. Beat-to-beat
  RR intervals are needed for HRV analysis and are not part of upstream's Polar
  integration.

## FIT file retention

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: `workout_details.fit_file_key` keeps the original FIT file alongside the
  parsed workout, so a parsing change can be re-run against the raw recording
  rather than losing fidelity permanently.

## Apple XML source identity

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: Apple Health XML exports attribute sleep to the exporting device rather
  than the recording one. The fork resolves source identity per record so a watch's
  sleep is not credited to the phone that synced it.

## CI: local AI review and fork-specific build

- **Area**: tooling
- **Status**: active
- **On conflict**: keep ours
- **Why**: `.github/workflows/pr-review.yml` and `build.yml` plus
  `docker-compose.prod.yml` are fork-only infrastructure. The AI review step is
  deliberately non-blocking — it must never red a PR on timeout.

## A relayed stream groups on the writer *and* the host, not the writer alone

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: `relaying_host_model()` already recognises that an aggregator's
  `device_model` names the phone that ran the writing app, not the recorder. Keying
  those sources on the writer alone fixes the pooling but introduces the opposite
  error: one app's streams then group across every handset it ever synced through, so
  an Oura app relaying from a 2017 phone and a 2024 phone reads as one ring — two
  units merged, with no symptom, for anyone who replaced the ring in between. The key
  is therefore the pair (`DeviceIdentityKind.AGGREGATOR_WRITER_MODEL`), which
  over-splits instead; a person merges what is really one unit, and nothing was
  pooled while they decided. A claim on the bare host string is never stored — every
  app on that phone would make the same one.

## An unrecognised HealthKit writer keeps its own name

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: `resolve_brand()` falls back to the platform when no brand table matches,
  and that fallback used to overwrite the caller's `original_source_name`
  unconditionally in `ensure_data_source`. Every third-party HealthKit writer the
  tables had never heard of — Muse, AutoSleep, Eight Sleep, Hume — was therefore
  filed as "Apple", losing the only field that named the recorder and making the
  relay read as first-party Apple data. A recognised brand still wins over the
  caller's value; a readable name now survives when nothing matched.

## Deliberate detachment is a state, not an absence

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: `data_source.attribution_locked_at` distinguishes "a person unlinked this"
  from "never attributed". Without it, detection re-attached an unlinked source on the
  next sync and the unlink button looked broken. Fork-only column; an upstream merge
  that rewrites `data_source` must carry it.
## Fork version in the sidebar footer

- **Area**: frontend, tooling
- **Status**: active
- **On conflict**: reconcile — keep upstream's `__APP_VERSION__` wiring, re-apply the
  `__FORK_*` defines and `VersionFooter` on top
- **Why**: the footer used to show one version, which on a fork is ambiguous: `v0.9.0`
  is upstream's release, and says nothing about which fork build is running. It now
  shows both, each with the date its code last moved, so a bug report from a running
  instance identifies the exact tree. Upstream's date is the merge base with
  `upstream/main` rather than a release date: two syncs a month apart are both
  "v0.9.0", and the question being asked is how old the upstream code in this build
  is. Upstream's version still comes from
  `frontend/package.json` (synced, so never edited here); the fork's own version lives
  in fork-only `frontend/fork-version.json` to keep it out of every upstream merge.
  The frontend image is built from a `./frontend` context with `.git` excluded, so the
  build cannot read git — hence the committed stamp, refreshed by `make fork-stamp`
  (which `make build` runs). A host build or `pnpm dev` still prefers live git over the
  stamp, so a stale stamp only ever affects a Docker image; `FORK_VERSION`,
  `FORK_COMMIT` and `FORK_UPDATED_AT` override both for CI.

## Several provider accounts per user

- **Area**: backend, frontend, docs
- **Status**: active
- **On conflict**: keep ours; re-apply upstream's change to `user_connection` or
  `data_source` on top, and check whether the upstream path resolves a connection
  from `(user_id, provider)` — if it does, it needs an account scope
- **Why**: Upstream enforces one account per provider per user with a `UNIQUE`
  index on `user_connection(user_id, provider)`. That is right for a consumer app
  and wrong for device-comparison work, where one participant wears two units of
  the same brand at once, each on its own account, and keeping the two streams
  apart is the entire point. The fork replaces that index with two partial unique
  indexes on the *external* account — `(user_id, provider, provider_user_id)` and
  `(user_id, provider, lower(account_email))`, active rows only — so the same
  login still cannot be linked twice, and adds `account_label` / `account_email`
  so every data set is traceable to the login it came from.

  `data_source`'s identity index gains `user_connection_id`. This is the
  load-bearing half: two accounts with one provider report identical
  `device_model` and `source`, so without it both units' samples pool into one
  `data_source` and can never be separated again. Connection-less rows are
  adopted only when the user holds a single account — a wrong split is visible
  and reversible, a wrong merge is not.

  `app/utils/connection_context.py` is fork-only and is what keeps this from
  being a rewrite of every provider: the provider layer resolves credentials from
  `(user_id, provider)` throughout, so instead of threading a connection id
  through every signature, callers that know which account they are acting for
  bind a `ContextVar` and `UserConnectionRepository` honours it. Any upstream
  change that adds a new `(user_id, provider)` lookup on a sync or webhook path
  needs the same treatment.

  Known limit, deliberate: Garmin's 30-day backfill chain keeps progress in Redis
  keyed by user, so backfills for a user's several Garmin accounts run
  sequentially rather than concurrently — a second request is re-queued, not
  dropped. Making it concurrent means re-keying the whole backfill state module
  and was judged not worth the risk against the value.

## Fork version: CI supplies the commit, the stamp supplies the rest

- **Area**: frontend, tooling
- **Status**: active; refines "Fork version in the sidebar footer"
- **On conflict**: keep ours
- **Why**: the first version of this leaned on committed `frontend/fork-version.json`
  for every Docker build, and deployed images went stale immediately — `build.yml`
  pushes an image on every merge to main, but the stamp only moves when someone runs
  `make fork-stamp`, so the footer sat at one commit while 36 more landed. The deploy
  path never runs `make build`, so the Makefile's stamp step never fired. CI now passes
  `FORK_COMMIT` and `FORK_UPDATED_AT` from the pushed commit, which is exact by
  construction and cannot drift. The stamp keeps only what a human changes — the fork
  version and the upstream sync point — so staleness there is a real signal rather
  than an artefact. The args sit below `pnpm install` in the Dockerfile: they change on
  every commit, and above it they would bust the dependency layer cache on each build.

## Orphan adoption is judged at the row's age, not the account count today

- **Area**: backend
- **Status**: active; refines "Several provider accounts per user"
- **On conflict**: keep ours
- **Why**: putting `user_connection_id` into the data-source identity made a
  connection-less row and an otherwise identical connected row two different
  sources. `_can_adopt_orphans` was meant to heal that by letting a connection
  claim rows written before connections were recorded, but it asked how many
  accounts the user holds *now* and refused at two or more. So linking a second
  account retroactively unclaimed every older row of the *first* one: the next
  sync created a fresh source beside each orphan and both kept being written.
  Nothing re-files the old row afterwards, so the split is permanent and the
  device reads as a doubled series to anything that pools by provider or device
  — which is exactly what a validation study does. Seen in the wild on a Venu X1:
  two sources, 5,037 and 5,033 samples, both clean 1 Hz, both the same run.

  The question is now asked of the row: how many accounts existed when it was
  written. One means that account is the only thing that could have produced it,
  however many have been linked since. Two or more still refuses, because a wrong
  merge pools two units' histories irreversibly while a wrong split does not.
  Rows older than every connection (XML import, then connect) keep the previous
  behaviour, and an empty read means the account is being created in the same
  uncommitted transaction and is therefore the only candidate.

  This fixes the split going forward. Rows already forked stay forked; merging
  them is a separate, opt-in repair, because it has to drop one side of every
  colliding second and that is not something a migration should do unasked.

## `/timeseries` reads a comma-joined `types` list, and says how long each sample's window is

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: FastAPI only understands the repeated `types=a&types=b` form. A client
  that joined the list (`types=a,b`, which the Sleep Validation Hub did) got a
  400 on every sync, reported as a failed timeseries pull while every night
  looked like one with no HRV series, so Oura's 5-minute sleep RMSSD, stored
  here all along, never reached the hub. The route now splits comma-joined
  values before the enum check. An unknown name in a joined list is still
  refused, the same as it is in the repeated form.

  Oura's sleep `hrv` and `heart_rate` arrays are 300-second windows, but a
  `/timeseries` row carried nothing to say so. A consumer re-windowing a chest
  strap onto the sample had to guess, and guessed Apple's ~60 s SDNN window.
  The Oura save path now stamps `provider_metadata.interval_seconds`, and raw
  `/timeseries` rows expose it as `interval_seconds`: null where no provider
  stated a window, never inferred from cadence. Existing rows pick it up on the
  next sleep sync, because the upsert fills `provider_metadata` when the stored
  value differs.

## Polar and Garmin 5-minute HRV reach `/timeseries` as windows

- **Area**: backend
- **Status**: active; extends the entry above
- **On conflict**: keep ours
- **Why**: a validation study reads each wearable's 5-minute RMSSD against a
  chest strap, window by window. Oura's reached `/timeseries` with its window
  stated. The other two makers whose APIs publish the series did not:
  - **Polar:** Nightly Recharge's `hrv_samples` (AccessLink v3, keyed "HH:MM",
    5-minute RMSSD) were parsed and discarded. They are now stored, each at its
    window start. The keys are a wall clock with no offset, so each night is
    placed on the same night's sleep record (`sleep_start_time` carries the
    offset). A night with no sleep record is skipped and logged rather than put
    on a guessed zone. The sync fetches sleep once and shares it between the two
    tasks. This mapping follows the published v3 field names and has not yet
    been checked against a live payload.
  - **Garmin:** `hrvValues` state their window from the payload's own offset
    spacing (300 s in every payload seen; a single value states none).
    `lastNightAvg` sits in the same series at the sleep start and is now
    flagged `is_daily_total`, so it is not read as the first window and is left
    out of bucketed reads, as Google's daily HRV already is.

## Google Health defaults to list, not reconcile

- **Area**: backend
- **Status**: active; follows from "OW is a complete store, not the reconciler"
- **On conflict**: keep ours
- **Why**: `dataPoints:reconcile` returns one stream merged across every source
  on the Google account, with no device attribution. That is what the Fitbit
  app shows, and it is the right default for step totals. For a study that
  compares devices it is fatal: a Fitbit Air, an Amazfit strap relayed through
  Health Connect and a ring on one account become a single series under no
  device, and nothing downstream can separate them again. List mode keeps each
  source's points, each tagged with its device.

  The fork therefore defaults `google_use_reconcile` to `False`, and
  `.env.example` does the same. Two things follow:
  - A deployment whose `.env` sets `GOOGLE_USE_RECONCILE=true` explicitly keeps
    that value. This change does not reach it, so check the `.env`.
  - Rows already written under reconcile stay under their merged,
    device-less source. The switch applies from the next sync onward.

## Sleep-onset latency and WASO derived from stage intervals

- **Area**: backend
- **Status**: active, upstreamable
- **On conflict**: keep ours; `derived_from_stages` is one additive field on
  `SleepSession` and one call in `EventRecordService.get_sleep_sessions`, so
  re-apply both on top of upstream's version of either file
- **Why**: Muse S reaches this fork only as an Apple Health relay, which carries a
  total awake figure and no WASO or latency (HealthKit has no latency type). The
  total differs from WASO by the latency, so it cannot stand in for it, and the
  sleep-validation study scoring devices against the headband needs both.
  `app/algorithms/sleep_onset.py` derives them from the stored intervals for any
  source that has them. Onset is the first sleep interval; WASO runs to the end
  of the session, and wake after the final sleep interval is reported beside it.
  It is served under its own name rather than written into `stages`, because it
  is a figure this fork computed and not one the source stated.
  Deliberately separate from `SleepScoreService._parse_wearable_stages_for_interruptions`,
  which is upstream's and feeds the sleep score: that one ends WASO at the final
  awakening and treats `in_bed` and `unknown` intervals as sleep, so an Apple
  session's `in_bed` window can put onset at the session start, depending on
  interval order. Changing it would
  change every sleep score; it is left as upstream wrote it.

## A "Gold standard" account classification (`reference`)

- **Area**: backend, frontend, docs
- **Status**: active
- **On conflict**: keep ours; `AccountType` is fork-only, so an upstream change
  can only collide with the description strings, which are regenerated into
  `docs/openapi.json`
- **Why**: A validation study connects the criterion rig (a Polar account holding
  an H10 chest strap) beside the devices it scores, often under the same user.
  `validation` names the arm under test, so the rig had no word of its own and was
  classified `validation` or `other` - the opposite side of the comparison, or
  nothing. The Sleep Validation Hub reads this classification to decide which
  account's `rr_interval` series is a participant's cardiac reference, so it has
  to be a value a consumer can filter on rather than an account label. Stored as a
  plain string like the rest of the set: no migration.

## Sources are linked to devices from the rows that show their data

- **Area**: backend, frontend, docs
- **Status**: active
- **On conflict**: keep ours; in `event_record_repository.get_records_with_filters`
  re-add `selectinload(DataSource.device)` on top of upstream's query, and keep the
  three identity keys in `health_score_repository.get_recovery_summaries`
- **Why**: A source with no device reads "Device info not available" wherever its data
  is shown, and the only way to attribute it was the Devices tab - where it is one of a
  list of bare provider/model strings, away from the night or workout that makes it
  recognisable. `DataSourceInfo` now takes the user id and, on any row that names its
  data source, shows the login e-mail of the account it came through and a "Map device"
  control that opens the Devices tab's own link dialog (moved to
  `components/user/link-data-source-dialog.tsx`, not copied). Daily aggregates (sleep,
  activity and body summaries) group several sources into one row and carry no
  `data_source_id`, so they stay read-only: linking from one would have to guess which
  source was meant.

  Two backend changes make that work. The event read path (sleep sessions, workouts,
  cycles) never loaded `DataSource.device`, so `SourceMetadata` sent the device id with
  no name and a source linked by hand still read "Device info not available" -
  `get_records_with_filters` now eager-loads it, one `IN` query per page. And recovery
  summaries, which are one score from one source, now carry `data_source_id`,
  `user_connection_id` and `original_source_name` like the event rows already did.

  That last change would have split the Compare tab: its columns joined a sleep summary
  to a recovery row by `data_source_id`, falling back to a composite, and only the
  recovery row can now name its source. The columns key on what both summaries carry
  (provider, writer, model, `device_id`) instead, and a column names a data source only
  when every row in it agrees on one - a sleep summary can pool two accounts'
  model-less sources, so its column cannot borrow the id of the recovery row beside it.

## `useOAuthConnect` takes a `redirectPath`

- **Area**: frontend
- **Status**: active; upstreamable
- **On conflict**: keep ours; the option is additive, and `redirectUri` still wins
- **Why**: The fork's "Add account" dialog sends the operator back to the user's page,
  and built that URL from `window.location.origin` while rendering. The user page is
  server-rendered first, where there is no `window`, so every `/users/{id}` load threw
  and React fell back to rendering the page on the client. `redirectPath` is resolved
  against the origin inside `connect()`, where the hook already resolved its own
  default, so a caller can name the return page without touching `window` itself.


## Sleep merging never joins two accounts' nights

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours; re-apply `_account_scope` in
  `EventRecordRepository.find_adjacent_sleep_record` and the `user_connection_id`
  argument at both call sites (`EventRecordService._create_or_merge_sleep_inner`,
  `app/services/sdk/sleep_service.py`) on top of upstream's version
- **Why**: `create_or_merge_sleep` joins adjacent fragments of one night into one
  record, and found the fragment to join by provider and source alone. Two units of
  one brand worn the same night, each on its own account - the setup this fork adds
  several accounts for - share both, so the second night was merged into the first at
  write time. The merged record is rebuilt from the second-arriving record (its
  account, its `external_id`, the widened window, concatenated stages) and the first
  account's record is **deleted**. Every path that saves sleep through it was exposed:
  WHOOP, Oura, Polar, Suunto, Ultrahuman, Withings, Google Health, Garmin's
  `save_sleep_data`, and the Apple SDK. Garmin's webhook batch path bulk-inserts and
  never merged.

  The lookup now takes the account the new session arrives through, resolved the way
  `_build_creation` files it (the record's data source, else its
  `user_connection_id`, else the connection the unit of work bound). When the
  user's data sources in that provider/source scope carry at most one account, the
  lookup is unchanged. With two or more, a session joins only its own account's
  nights, and a connection-less import joins only other imports. Accounts are read
  from the data sources rather than `user_connection`, because Polar's v4 account
  files its data under `polar`.

  NULL is deliberately *not* its own scope when there is one account. The Apple export
  importer relies on an imported night (no account) merging with the same night synced
  by the app (the SDK account) - see `XMLService._wrap_sleep_data`. With a single
  account there is no one else's night to join, so that reconciliation is kept; with
  two, an import cannot say whose night it is and is left apart. Over-split, never
  over-merge.

  **Nights merged before this cannot be split from what is stored**, because the
  losing account's record was deleted. To find likely victims, run this read-only
  query. A row is a night one account holds while a sibling account of the same user
  and provider holds none on that date - the shape a merge leaves. It is a candidate,
  not proof: the sibling may just not have been worn.

  ```sql
  -- Sleep nights that may have absorbed a sibling account's night (read-only).
  -- A candidate is a night one account holds while another account of the same user
  -- and provider holds no night on the same local date - the shape a cross-account
  -- merge leaves behind. It is a candidate, not proof: the sibling may simply not
  -- have been worn. Confirm against the provider before acting on it.
  WITH nights AS (
      SELECT ds.user_id,
             ds.provider,
             ds.user_connection_id,
             er.id AS record_id,
             er.start_datetime,
             er.end_datetime,
             (er.end_datetime + COALESCE(er.zone_offset, '+00:00')::interval)::date AS night
      FROM event_record er
      JOIN data_source ds ON ds.id = er.data_source_id
      WHERE er.category = 'sleep'
        AND ds.user_connection_id IS NOT NULL
  )
  SELECT n.user_id,
         n.provider,
         n.night,
         n.user_connection_id AS holds_the_night,
         n.record_id,
         n.start_datetime,
         n.end_datetime,
         sib.id               AS sibling_without_a_night,
         sib.account_email    AS sibling_email
  FROM nights n
  JOIN user_connection sib
    ON sib.user_id = n.user_id
   AND sib.provider = n.provider
   AND sib.id <> n.user_connection_id
  WHERE NOT EXISTS (
      SELECT 1 FROM nights o
      WHERE o.user_connection_id = sib.id
        AND o.night = n.night
  )
  ORDER BY n.user_id, n.provider, n.night;
  ```

  To recover a flagged night, re-fetch both accounts from the provider with the fix
  deployed. First confirm the provider can still return the night:
  `POST /api/v1/providers/{provider}/users/{user_id}/sync/historical` takes
  `connection_id` and `days` (90 by default, up to 365; Garmin is capped at 30), and
  providers' own history limits apply. Then delete the merged record and run the
  historical sync for each of the two accounts over that range; both nights come back
  as separate records. Deleting first is what makes this independent of whether the
  provider sends a stable `external_id` for sleep. For a night older than the
  provider will return, leave the record and exclude it from analysis - deleting it
  would lose the half that survived.


## Daily summaries are per account, not pooled across accounts

- **Area**: backend, frontend
- **Status**: active; supersedes the sleep-summary half of "Sources are linked to
  devices from the rows that show their data" (sleep summaries now carry both ids, so
  a Compare column holding one can name its source)
- **On conflict**: keep ours; re-add `DataSource.user_connection_id` to the group-by of
  every daily aggregate upstream touches, and keep the account in the activity
  cursor
- **Why**: The daily sleep and activity aggregates grouped on provider, source and
  model - the whole of `data_source` identity before this fork added the account to
  it. Garmin sends no model with sleep, so two Garmin accounts on one participant fell
  into one group, and every daily figure pooled both:
  - sleep durations and stage minutes were added (a 400- and a 380-minute night read
    as one 780-minute night, on the priority-filtered path too);
  - each night's vitals averaged both accounts' heart rate, because the laterals that
    attach them matched on the same three columns;
  - each row carried both accounts' sessions;
  - steps and energy were summed;
  - active and intensity minutes were counted from per-minute buckets holding both
    units' steps or heart rate;
  - the live/archive merge treated one account's archived day as already covered by
    the other's live day and dropped it.

  `get_sleep_summaries` now groups on the account and the data source id (one group
  is one data source), scopes its vitals and sessions to that id, and returns both
  ids on `SourceMetadata`. The five activity queries (live aggregate, archive, active
  minutes, intensity minutes, workout aggregates) group on the account, and the
  service joins them and merges the archive on (date, source, model, account). The
  activity cursor gains the account as a fourth field; three-field cursors issued
  before this still decode. The rows are now ordered by the full cursor key rather
  than by date alone - the cursor compares on that key, so a date-only order could
  skip or repeat a row at a page boundary on any day with several sources. For the
  same reason the cursor now stores a missing source as empty, as the sort does,
  rather than as `unknown`, which sorted after `apple` and skipped it.

  `_filter_by_priority` needed nothing: it keeps the first of each day's sorted
  candidates, so finer groups add candidates without adding winners. The Compare tab
  keys its columns on the account as well.

## An account's device can change over time: dated device history

- **Area**: backend, frontend
- **Status**: active
- **On conflict**: keep ours. Upstream's `ensure_data_source` and the two bulk writers
  (`EventRecordRepository.bulk_create`, `DataPointSeriesRepository.bulk_create`) are
  where it hooks in: re-apply the record-time argument (`recorded_at`) and the shared
  `DataSourceRepository.resolve_bulk_data_sources` on top of whatever upstream changes
  there, and keep `data_source.device_model_origin` on every insert.
- **Why**: `user_connection.device_label` names the device behind an account and never
  when. For a provider that reports no device (Garmin wellness, Whoop), a wearer who
  switches model had every later record filed under the old one, with nothing on the
  row to reveal it. `user_connection_device_period` states the periods; ingest takes the
  label covering each record's *own* time (sleep start, sample time), never ingest time,
  so late syncs and backfills land on the device worn then. A stretch no period covers
  resolves to no label rather than the nearest period. A model the payload carried
  still wins.

  The two bulk writers each carried a copy of the same data-source grouping; they now
  share `resolve_bulk_data_sources`, which returns one id per creator. That also closes
  a latent pooling bug: the old per-identity map was keyed on (user, model, source)
  without the account, so a batch holding two accounts' identical identities filed the
  first account's rows under the second's source.

  `data_source.device_model_origin` (`provider` | `label`) records who named a source's
  device, so a re-file by date can move rows only off label-derived sources. It is not
  backfilled: a model equal to the label could still be the provider's own report, and
  a guessed origin would let a re-file move stamped data. Re-file is a separate,
  dry-run-by-default endpoint, scoped to one account, that reports conflicts and
  archived days straddling a switch instead of forcing them. An undated `device_label`
  edit on an account with a history is refused (409) rather than silently turned into a
  new period with a switch date nobody gave. See `docs/dev-guides/device-registry.mdx`.


## Dated device history is detected from the provider's workouts

- **Area**: backend, frontend
- **Status**: active
- **On conflict**: keep ours. Upstream files touched:
  `app/constants/devices_map/device_types.py` (the Garmin watch families marked "fork" -
  keep them if upstream reworks the keyword table) and
  `app/services/providers/garmin/data_247.py` (`entry_source` on the bulk activity path -
  re-apply in `_build_activity_record`).
- **Why**: the history above was typed by hand, and the dialog seeded it with today's
  watch "from the start" - wrong for any account that had worn more than one. Garmin,
  Polar, Suunto and Fitbit name the device on every workout and nowhere else, so the
  account's workouts already date each switch. Detection reads them
  (`app/utils/device_switch_detection.py`): a period per change of watch/band/ring,
  dated to the new device's first workout, no smoothing; a Celery beat task keeps it
  current and re-files after a change. Hand edits set
  `user_connection.device_timeline_detect_from`, after which detection only appends.

  Re-file on those four providers now also takes rows off provider-named and
  unrecorded-origin sources, keeping the captures (workouts, samples inside them,
  archived days). Without it, nights filed under a label spelled exactly as Garmin
  spells the watch share the watch's source and could never move - whether detection
  or a person dated them. Other providers keep the stricter rule.

  The keyword table names the rest of Garmin's wrist line (MARQ, Descent, quatix, Lily,
  Bounce); before, those fell to OTHER, which both ranked them below every typed device
  and kept them out of detection. The bulk Garmin activity path now
  records `entry_source` like the push path, so a typed-in activity is never taken for
  a sighting of the watch. See `docs/dev-guides/device-registry.mdx`.

## Polar registers each account under its own member-id

- **Area**: backend
- **Status**: active; upstreamable only together with several accounts per user,
  since upstream's one-account-per-user makes the user id unique already
- **On conflict**: keep ours; re-apply `PolarOAuth._member_id` and the status handling
  in `PolarOAuth._register_user` on top of upstream's `polar/oauth.py`
- **Why**: AccessLink v3 serves data only for users registered with the client through
  `POST /v3/users`, and that registration takes a partner-chosen `member-id`. Upstream
  sends the OW user id. Once a user can hold several Polar accounts, the second
  account's registration reuses the first one's member-id, and Polar refuses it with
  409 ("User already registered to partner or duplicated member-id"). The response was
  never read, so the connection was saved as if nothing had happened. Every AccessLink
  read on that account then answered 403, which `Polar247Data.load_and_save_all` turns
  into a zero count per data type: the account synced nothing (sleep, activity,
  continuous HR, Nightly Recharge, exercises) with nothing on screen to say why. No
  webhooks arrive for an unregistered user either.

  The member-id is now `<user id>-<Polar user id>`, unique per account. Existing
  registrations are unaffected: a reconnect of an account that is already registered
  gets 409 "already registered", which is logged at info and is harmless. The
  registration outcome is logged either way; a refusal other than 409 is logged as an
  error naming the status, and 403 there means the account holder has not accepted
  Polar's mandatory consents (fixed at account.polar.com).

  **An account connected before this fix stays unregistered until it is re-authorised.**
  Reconnect that specific account (`connection_id=<uuid>` on the authorize route, or
  the account's reconnect action on the dashboard); the callback registers it. What
  AccessLink then serves for nights before the registration is Polar's call, not ours.

## Apple RMSSD is imported, not dropped

- **Area**: backend
- **Status**: upstreamable
- **On conflict**: reconcile (keep the mapping whichever side names the enum member)
- **Why**: iOS/watchOS 27 added `HKQuantityTypeIdentifierHeartRateVariabilityRMSSD`,
  the first HRV type besides SDNN that HealthKit has carried since iOS 11. Neither
  upstream mapped it, so both the SDK sync and the Apple Health XML import discarded
  every RMSSD sample, and the XML path did not even count them as skipped.

  It maps to the existing `heart_rate_variability_rmssd` series, in ms like SDNN, and
  never to the SDNN series: they are different statistics. The consequence to know:
  the resilience score reads RMSSD only (its SDNN fallback is disabled pending
  validation), so it starts computing for Apple users with iOS 27 data, where before
  it returned nothing for them.

  Which Apple reading lands where comes from the Health app's own descriptions (iOS 27,
  Series 12 and Ultra 4), since the HealthKit docs say nothing: "Recovery HRV" is
  computed "using the RMSSD formula" and "Heart Rate Variability" "using the SDNN
  formula". So Recovery HRV is the Apple value to compare with another provider's
  RMSSD. The Health app does not state the measurement window, and we store only a
  sample's start time, so check the window before pooling.

## Apple HRV samples state their window (`interval_seconds`)

- **Area**: backend
- **Status**: upstreamable
- **On conflict**: reconcile (keep `with_measurement_window` on both Apple import paths)
- **Why**: HealthKit gives an HRV sample's window as its start and end, and a row keeps
  only the start, so an Apple RMSSD or SDNN value could not be lined up with a
  chest-strap recording over the same span. An Ultra 4 on watchOS 27 writes both
  statistics over shared windows, mostly 300 s but also 60 s to 352 s, so assuming five
  minutes is wrong for some of them.

  Both the SDK sync and the XML import now put the window length in
  `provider_metadata["interval_seconds"]`, the key the timeseries API already returns
  for Oura's, Garmin's and Polar's HRV windows. A sample whose end is not after its start
  states no window. The XML import also keeps an HRV record's `<MetadataEntry>` values
  (Apple tags each with `HKAlgorithmVersion`), which the SDK path already stored; other
  XML record types still store no metadata. The SDK side of the same feature is on the
  `claude/awesome-galileo-5kj2l3` branch of the iOS SDK fork, which requests
  `heartRateVariabilityRMSSD` on iOS 27.

## Dashboard: upstream's SvelteKit portal in `frontend/`, the fork's React app in `frontend-react/`

- **Area**: frontend, tooling
- **Status**: active, temporary until the port in [SVELTE_PORT.md](./SVELTE_PORT.md) is done
- **On conflict**: take theirs in `frontend/`; keep ours in `frontend-react/`
- **Why**: upstream replaced its React dashboard with a SvelteKit portal (`8ce9aa99`) and
  deleted the React app. About 6,000 lines of the fork's screens (several accounts per
  provider, devices, Compare and its hypnograms, source attribution, FIT download, the
  relay notice, the version footer) exist only in React. Taking upstream outright would
  have dropped them; keeping React in `frontend/` would have conflicted with every upstream
  frontend commit from now on.

  So `frontend/` is upstream's portal, which every future sync takes cleanly, and the
  fork's React app moved unchanged to `frontend-react/`. That is what
  `docker-compose.prod.yml` and `.github/workflows/build.yml` build and serve; the portal
  is built beside it as `open-wearables-portal` and can be previewed with
  `--profile portal`. CI runs both apps' checks. The fork's screens are ported to the
  portal one at a time (SVELTE_PORT.md lists them in order), then the serve switch flips
  and `frontend-react/` is deleted. Until then, a fork frontend change goes in
  `frontend-react/` and, if it is already ported, in `frontend/` too.

## Device types: one inference module, upstream's, with the fork's rules folded in

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile (keep the fork's priority numbers and the rules marked "fork" in
  `app/constants/devices_map/device_types.py`; take any new upstream keyword)
- **Why**: both sides built device-type inference independently - the fork in
  `schemas/enums/device_type.py`, upstream in `constants/devices_map/` (#1721, #1729).
  Upstream's is the better base (a keyword table, accent folding, Samsung model codes,
  twelve new types), so it is the one module now, and the fork's callers import from it.
  Kept from the fork:
  - **Ranking.** EEG 0 and chest strap 1, ahead of the wrist and finger sensors, for the
    reasons in `DEFAULT_DEVICE_TYPE_PRIORITY`. Upstream ranks chest straps 6 with `other`.
    Upstream's new types take 9-20, each on its own number: existing numbers are never
    renumbered because seeding is additive, and a tie has nothing to break it.
  - **EEG and headband**, matched before "band" so a Muse is not a wrist band.
    Health Connect's `head_mounted` stays `headband` (the fork's existing rows carry it);
    a model naming an EEG product still promotes it to `eeg`.
  - **Optical arm sensors stay `band`**, not upstream's `hr_sensor`, which ranks below
    every wearable and would demote a Verity Sense below a ring.
  - **"chest", TICKR, H7/H9/H10 anywhere in the string; COROS watches; LG `LM-` phones.**
  - **The platform report wins unless inference adds modality** (`reconcile_device_type`),
    now combined with upstream's rule that a vague report (phone, other) loses to a specific
    inference.
  - **iPads relay like iPhones.** Upstream split iPads into `tablet`; the relay test in
    `services/devices/identity.py` now asks for any `HANDSET_DEVICE_TYPES`, so an iPad
    running the Muse app is still recognised as the carrier.

  Data sources follow upstream's re-resolution policy (`next_device_type`: cloud rows take
  the newly inferred type on each sync, SDK rows only upgrade from unset) with two fork
  rules: a row always stores a value, `unknown` included, and a sync that resolves nothing
  never erases a known type. The inference it re-resolves with is the fork's, so a sensor
  declared on the connection still decides the type.

  Upstream #1902 added one exception to the SDK rule, kept here: a third-party writer's
  row keyed by the iPhone/Watch that relayed it (`is_host_model`) is re-resolved on every
  sync, because its stored type came from the host. Upstream gets there by dropping the
  host model from `infer_device_type`; the fork's `_infer_from_strings` already reads the
  writer's name over a handset model, so only the re-resolution was taken, and a result of
  `unknown` still leaves the stored type alone. The one place the two still differ: a
  writer whose name names no device (Strava on an iPhone) stays `phone` here and becomes
  `unknown` upstream.

## The device-type backfill uses the fork's classifier

- **Area**: backend (data migration)
- **Status**: active until upstream removes the script (~2026-12-01)
- **On conflict**: keep ours
- **Why**: upstream's `backfill_device_types.py` runs at every startup and re-resolves every
  cloud-provider data source with the bare classifier, which never sees
  `user_connection.sensor_label`. Run as written it would reclassify each Strava source a
  person marked as recorded with an ECG strap from `chest_strap` back to `watch`. It now
  resolves through `DataSourceRepository._infer_device_type`, the same path live sync uses.
  Upstream's host-row recompute (#1902) is applied to that result, as in live sync.

## SDK device types are read only from routes that classify the hardware

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`extract_reported_device_type`, not upstream's `extract_device_type`)
- **Why**: upstream (#1721) passes the SDK's `deviceType` into data-source creation on every
  route. On the Apple route that value is the iOS SDK's own guess from the handset's
  productType, so every relayed stream claims "phone" - the case the fork already fixed.
  Upstream's plumbing is kept (records carry `device_type` through to the data source), fed
  by the fork's route-filtered extractor.

## Polar Nightly Recharge: 5-minute windows from the fork's writer, nightly averages as day values

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile (keep `normalize_nightly_recharge_hrv` as the only RMSSD window writer, and
  `_recharge_times` with the night's own sleep start as the only anchor)
- **Why**: both sides added Nightly Recharge time series. The fork writes Polar's 5-minute
  RMSSD windows at their true times, anchored on the night's sleep record. Upstream #2058
  (2026-11-05) adds the same windows for HRV and breathing rate, and stores the four-hour HRV
  and breathing averages as the night's day values (period rows in the aggregate table).
  Taken: the day values (Polar's own nightly figure, which a day read now returns, matching
  the fork's preference for the provider's nightly figure) and the per-window breathing rate.
  The HRV windows stay with the fork's writer, so they are not written twice. Breathing windows
  are placed with `_recharge_times` on the night's sleep start; a night with no sleep record to
  anchor on gets its score and day values, no windows. The single breathing-rate sample the fork
  used to write at sleep start is dropped: the average is now the day value, and a mean in the
  window series would weight per-night statistics toward it. Upstream's `_stored_sleep_starts`
  is not carried: it looks nights up by `sleep-<date>`, and fork nights carry the bare date (the
  sync fetches the window's sleep records itself). Rows stored before keep the old single
  breathing sample at sleep start until Polar re-sends the night.
  `_recharge_times` takes upstream's rule for the night's first key: it is moved to the day nearest
  the sleep start, which covers a first window just before a midnight sleep start as well as the
  fork's case of a 23:xx start with a 00:xx first window.

## Upstream's totals and page-scoped activity apply the fork's read rules

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile
- **Why**: upstream added `/totals` endpoints for workouts, sleep and activity, and made
  activity summaries aggregate only the page's days (`a28f5314`). Both now apply the
  redundant-relay plan the matching list applies, so a total never counts a copy the list
  leaves out, and both accept `include_redundant_relays`. Upstream's activity rewrite also
  dropped `filter_by_priority` (it always collapsed) and keyed its cursor on
  (date, source, device); the fork's parameter and its account-aware cursor are kept inside
  upstream's windowed paging.

## Apple hardware is named from one table, at read time; phones are never named by model

`app/utils/device_registry.py` kept a second, shorter Apple table that was consulted
before the full one in `app/constants/devices_map/apple.py`, and it named `Watch7,5` -
the Ultra 2 - a Series 8. Detection copied that name into `Device.model_display` when
it created each device, so the wrong name was stored as well as shown. The short table
is gone; detection no longer copies a derived name onto a device, and the hardware
table names `model_raw` when the device is read. A code the table learns later, or a
name it corrects, then reaches every device already stored. Migration `c4e8a1d2f6b7`
clears the stored Series 8 copies. An Apple code newer than the table reads as its
family plus the code (`Apple Watch (Watch9,1)`), and detection logs it so the table
can be updated.

Phones are not shown by model anywhere a device is named: `observed_devices` leaves
them out, `source.device_name` names the relayed maker or says `iPhone`, a phone in
the registry is called `iPhone` unless a person labelled it, and the dashboard drops
phone codes from source lines, tooltips and the "relayed by" note. The raw strings are
unchanged in storage and in `source.device`, which is what consumers key on (the
Sleep Validation Hub's OW origin key is `device`, not `device_name`).

## An Apple Watch under its owner's name is first-party Apple data

`resolve_ingestion_route` called a source relayed whenever its name was not the
platform's brand. An Apple Watch writes under the name its owner gave it ("JOSHUA A's
Apple Watch"), so every watch that had been named read as relayed, and a consumer that
keeps only first-party Apple HRV - the Sleep Validation Hub's SDNN pairing - dropped
those nights. Apple Watch hardware (`Watch*` codes) writing under a name that says
"Apple Watch" is now `direct`. An app writing from the watch ("AutoSleep") and a watch
renamed past recognition keep the conservative answer, since nothing on the row can
then tell the watch's own data from an app's.

## Workout CSV export, and CORS exposes the export headers

- **Area**: backend, frontend, docs
- **Status**: active
- **On conflict**: keep ours. In `app/middlewares.py` only `expose_headers` is ours, so
  if upstream adds its own list, take the union.
- **Why**: Researchers need a workout's samples out of OW with the devices kept apart,
  which nothing upstream provides beyond Garmin's raw `.fit` file.
  `app/services/workout_export_service.py` serves
  `GET /users/{id}/events/workouts/{workout_id}/export` (every source's samples in the
  window, `wide` on a 1-s grid or `long` untouched) and
  `GET /users/{id}/events/workouts/export` (one row per workout). Documented in
  `docs/dev-guides/workout-export.mdx`. The wide layout is deliberately limited to
  `timestamp_utc` followed by data columns only, with no elapsed-time column, because the
  Second-by-Second HR Validity Tool reads every column after the first as a device.
  The dashboard runs on another origin than the API, so it can read
  `Content-Disposition` and the `X-Export-*` counts only if CORS exposes them. That is
  the one change to an otherwise upstream-identical file. `split_comma_types` in
  `routes/v1/timeseries.py` lost its leading underscore so the export route can reuse it.

## An account is either one declared device or files each record under its own

- **Area**: backend, frontend, docs
- **Status**: active
- **On conflict**: keep ours. Upstream files touched: `user_connection_service.update_account`
  (re-apply the call to `_apply_device_attribution` after upstream's update), the account
  schema (`device_attribution` computed field), `data_source_repository.py`
  (`for_connection`, `retype_for_declaration`) and `schemas/enums/__init__.py`.
- **Why**: a validation study runs a gold-standard Strava account, whose every workout was
  recorded with an ECG strap through a watch or head unit, beside validation accounts that
  each carry whatever devices sync to them. Strava already filed each activity under the
  device its metadata names (`device_name`, else the upload source), and `sensor_label`
  already declared a strap under a recorder - but only through the API, with nothing on
  screen saying which way an account was being read. Three gaps made the declaration less
  than "this account is one device":

  - The declared sensor grouped on (sensor, recorder), as an inferred relay groups on
    (writer, host), so one strap recorded by a watch on runs and a head unit on rides was
    two devices. A declaration is about the whole account, so it now keys on the sensor
    and the account alone, on every route. A device created under the old key is found
    through it and given the new one (`legacy_declared_sensor_claims`), so no duplicate
    appears on the next sync - but only when every source on it came through the same
    account, because off Strava the old keys were not scoped to one.
  - Setting or clearing it changed only future syncs. Existing rows kept the old type,
    and attribution is write-once for detection, so they also stayed on the old device.
    Changing `sensor_label` now re-types and re-files the account's data sources
    (`DeviceDetectionService.reattribute`) in the same transaction as the change. It
    leaves a source a person detached, and one whose device has a history row from
    anyone but a process (`system:*` actors), since re-filing those would overwrite a
    person's judgement. Withdrawing the declaration puts each source back on the device
    it was moved off, from the history, rather than re-resolving from the stored model
    string: ingest can attribute on stronger identifiers (an Apple device id, an Oura
    ring) that the data source does not keep. It runs only on a change, for the same
    reason - re-resolving an Apple account's sources on every save could move them.
  - A declared sensor on a record that named no recorder created a device with no name.
    It now creates the sensor's device with no host.

  `device_attribution` (`per_record` | `single_device`) is derived from `sensor_label`
  rather than stored beside it, so the two cannot disagree; the dashboard's Edit account
  dialog sets it as a two-way choice. `/data-sources` rows carry both beside the account
  classification they already denormalise, so a consumer naming sources - the HR validity
  tool - can name a gold-standard source for its strap rather than the watch in
  `device_model`. Touches upstream's `priority_service.py` and `data_source.py` schema.

## Polar intraday steps are placed at true UTC with the day's sleep-record offset

- **Area**: backend
- **Status**: active, upstreamable
- **On conflict**: reconcile (keep `sleep_starts` placement and `_clear_of_daily_totals` in
  `polar/data_247.py`; take any new upstream sample handling)
- **Why**: upstream (#1746) writes the intraday step samples Polar's daily-activity row
  carries. Their timestamps are a zoneless local clock ("2024-01-15T07:10") and the row has
  no offset, so read as UTC every bout lands off by the wearer's offset - a 07:10 walk in
  Ohio in summer stored at 03:10. The same failure the fork already fixed for exercises and
  v4 PPI. Each day is now placed with the offset Polar stated on that day's sleep record
  (the night ending that morning, else the night starting that evening); a day with
  neither gets its totals and no intraday samples, as Nightly Recharge HRV does. The
  webhook path fetches that day's sleep for the same purpose. Daily totals keep upstream's
  stamp (local midnight read as UTC) so existing rows still match; because the series key
  has no is_daily_total, an intraday sample landing exactly on a UTC midnight - one bin a
  day at most - is stamped one second later rather than overwriting a total or being
  dropped. A day spent travelling across zones is still placed with one offset.

## Withings sleep HRV records which Withings field each value came from

- **Area**: backend
- **Status**: active, until Withings' window for `sdnn_1` is confirmed
- **On conflict**: keep ours (`provider_metadata["withings_field"]`)
- **Why**: upstream (#1756) maps Withings `/v2/sleep` `rmssd` and `sdnn_1` onto the shared
  RMSSD and SDNN series. The payload states no window, and `sdnn_1` reads as a 1-minute
  SDNN, not comparable with Apple's or a 5-minute SDNN. The window could not be confirmed
  from Withings' reference (rendered client-side, unfetchable here), so no
  `interval_seconds` is invented; each value instead carries the field it came from, so an
  analysis can set these apart. Add `interval_seconds` once the window is known.

## Meals follow the record listings' rules

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile
- **Why**: upstream's nutrition (#1674) added meals as event records with their own upsert.
  They resolve data sources through the fork's per-account, dated-history resolver
  (`EventRecordRepository._resolve_values`), and the meals listing applies and reports the
  redundant-relay plan and accepts `include_redundant_relays`, like every other listing.

## A Garmin workout's own heart rate is the only heart_rate inside it

- **Area**: backend
- **Status**: active; upstreamable (the collision exists upstream too)
- **On conflict**: reconcile. Keep the two calls in `Garmin247Data.process_items_batch`
  (`_drop_all_day_hr_inside_workouts` before the write for dailies, epochs and health
  snapshots; `_clear_hr_under_activities` before the write for activityDetails) and the
  filter in the three per-type `save_*` methods, whatever upstream does around them.
  `EventRecordRepository.get_workout_spans_holding_samples_off_grid` and
  `DataPointSeriesRepository.delete_in_window` are additions only.
- **Why**: Garmin's all-day heart rate (dailies' `timeOffsetHeartRateSamples`, one value
  every 15 s), the 15-minute epoch mean and the health snapshot's average carry no
  device, so they resolve to the same data source as an activity's per-second
  `activityDetails` samples, and the upsert key is (source, series type, second).
  Whichever arrived last owned every second both had. Garmin re-sends dailies through
  the day, so the all-day value usually won. A run read back from `/timeseries` or the
  workout export then held a one-minute average on every :00/:15/:30/:45 second, plus
  all-day values wherever the run had auto-paused. Checked against the watch's own FIT
  export for a 5 Oct 2026 run (fēnix 9 Pro and Cirqa, both direct Garmin accounts):
  every other second matched exactly, while 147 of the 151 grid seconds differed (SD
  12 bpm). Agreement with a chest strap fell visibly: the Cirqa's CCC went from 0.966
  to 0.929 and its limits of agreement widened from ±5.9 to ±8.5 bpm. Bias barely
  moved, so a bias-only check would not have caught it.

  Now, inside a workout whose own heart rate is stored, nothing else is. An
  activityDetails write first deletes the heart_rate rows in the activity's span on the
  sources its samples resolve to. An all-day write leaves out samples inside a workout
  on the same account that already holds a heart_rate sample off the 15 s grid, which
  only a workout's trace can produce: dailies offsets count from a local midnight and
  every UTC offset is a whole number of 15-minute steps. A workout without its own heart
  rate, an account without `INGEST_WORKOUT_SAMPLES`, or a workout whose samples have not
  arrived yet keeps the all-day feed, because that is then the only heart rate for the
  stretch. Another account's workout never thins this account's feed.

  Rows written before this change keep the all-day values until Garmin delivers the
  activity again. Re-run the Garmin backfill for the account
  (`POST /api/v1/garmin/users/{user_id}/sync/historical?connection_id=…`, last 30 days)
  to have activityDetails re-sent. Garmin may answer 409 for a range it already
  backfilled, and then the old rows stay. The Second-by-Second HR Validity Tool drops a
  directly connected Garmin's grid seconds inside a workout on read for that reason.
  Known limit, not addressed here: two Garmin devices recording one workout on **one**
  account (a watch and an Edge) still share a data source, because the samples carry no
  device. This fork's one-account-per-device setup avoids it.

## Every time-series row records the feed that wrote it, and feeds are ranked

- **Area**: backend, docs
- **Status**: active; upstreamable (the collision is upstream's too)
- **On conflict**: reconcile. Keep `data_point_series.route_id` and the ranking in
  `DataPointSeriesRepository._insert_data_points`, both the batch dedup (`_replaces`) and
  the `AND (... rank >= rank)` on the merge. Keep the `route=` argument on every sample
  construction; `tests/schemas/test_sample_routes.py` fails on any that lacks one, so a
  sync that adds an upstream writer surfaces here. Route ids in
  `app/schemas/enums/sample_route.py` are stored: never renumber them.
- **Why**: a row is keyed on (data source, series type, second), and a provider with two
  feeds for one series resolves both to one source, so the last write owned every
  second they shared and nothing on the row could show it. The Garmin entry above was
  one case. A sweep of every write path found more:
  - Oura's `/heartrate` and the 5-min sleep series share a source every night.
  - Polar's continuous and sleep HR share one too.
  - Google Health's and SensorBio's daily HRV sits among the per-sample values, and
    Suunto's nightly HRV is in the same position.

  Every writer now names its route, stored on the row, and raw `/timeseries` exposes
  `route` and `route_kind`. The kind ranks the route (workout > intraday > window >
  summary), and a lower-ranked feed never overwrites a higher-ranked one. Daily totals
  are kept out of the ranking: a total and a sample on one instant are two measurements,
  and ranking would only pick which to lose. Readers, and the Second-by-Second HR
  Validity Tool, keep the workout-kind rows inside a span that has them.
  `scripts/audit_heart_rate_feeds.py` checks the stored data against this, including
  Garmin workouts against their own kept FIT files.

## Polar continuous HR is placed at true UTC; sleep HR before midnight lands on its night

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: continuous HR came as a zoneless local clock and was read as UTC, so every
  sample sat off by the wearer's offset. On a 5 Oct 2026 run, the samples stored at the
  run's real instant were the wearer asleep at 02:44. It is now placed like the intraday
  steps: with the offset of that day's sleep record, and skipped when there is none.
  Sleep HR for a night starting at 23:5x with its first sample after midnight landed
  24 h early; it now uses `_recharge_times`, as Nightly Recharge HRV does. Rows stored
  before this sit at the wrong instants and carry no route. A Polar re-sync writes the
  correct ones, and the stale rows in the re-synced window are the Polar heart-rate rows
  still without a route.

## Overlapping Strava activities on one source are filed apart

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: two activities recorded at once, such as two device-less FIT uploads or two
  units of one model, resolved to one data source. The second one's streams overwrote
  the first's at every shared second and filled its gaps. A device records one activity
  at a time, so an overlap on one source means two recorders.
  `StravaWorkouts._apart_from_overlapping_activity` files the second one under
  `<source> (activity <id>)`. The name is deterministic, so a re-delivery lands on the
  same source.

## Apple Health XML series are keyed on the writing app

- **Area**: backend
- **Status**: active; supersedes the series half of "Apple XML source identity"
- **On conflict**: keep ours
- **Why**: every series row an XML import wrote carried `source="apple_health_xml"`. Each
  writer naming no device model (Polar Flow, Oura, WHOOP), and every Apple Watch (all
  model "Watch"), therefore shared one series, and at whole-second precision a shared
  second kept only the last. Rows are now keyed on `sourceName`, as the SDK route keys on
  the HKSource name, with the provider pinned to `apple`. That matters because "Oura"
  must not read as Oura's own connection. An import made before this keeps its rows on
  the old source, so delete those before re-importing an export, or the history is
  stored twice.

## Apple sleeping wrist temperature is skin_temperature, not body_temperature

- **Area**: backend
- **Status**: mapping merged upstream (the-momentum/open-wearables#1971, 0.11.0); the
  relabel script and the coverage-doc line naming it stay fork-only
- **On conflict**: keep ours, unless upstream lands the dedicated series proposed in
  the-momentum/open-wearables#1324, then take theirs and relabel these rows again
- **Why**: the SDK metric map, shared by the mobile SDK and the Apple Health XML import,
  filed `HKQuantityTypeIdentifierAppleSleepingWristTemperature` under `body_temperature`
  beside `HKQuantityTypeIdentifierBodyTemperature`. The first is the watch's overnight
  wrist skin temperature, the second a thermometer's core reading a few degrees higher,
  so any analysis that read `body_temperature` mixed two constructs. A night's wrist
  value also read as a hypothermic body temperature in the body summary. Wrist
  temperature now maps to `skin_temperature`, where Google Health's nightly wrist
  temperature, WHOOP, Ultrahuman and Polar's skin sensor already land. Visible effects:
  the body summary's `latest.skin_temperature_celsius` carries it and
  `body_temperature_celsius` no longer does. The React dashboard has no skin card, so it
  stops showing the value. It fires `series.skin_temperature.created` instead of
  `series.body_temperature.created`; the grouped `body_temperature.created` event is
  unchanged. Apple now covers `skin_temperature` in the coverage docs. No score reads
  either series. Rows written before the change are moved by
  `scripts/data_migrations/relabel_apple_wrist_temp_to_skin_temp.py`. It is not wired
  into startup: a row keeps no HealthKit type, so the script finds wrist temperature by
  its Apple Watch data source (see its docstring), and that rule should be checked with
  `--dry-run` against a deployment before applying.

## Disconnect, deregistration and stale-ping checks act on one account

- **Area**: backend
- **Status**: active, upstreamable
- **On conflict**: reconcile (keep `connection_id` scoping in `UserConnectionRepository.disconnect`,
  the `connection` argument to `deregister_from_provider`, and the `active_connection` scope in
  `garmin/handlers/lifecycle._current_grant_is_active`)
- **Why**: two upstream fixes assumed one account per provider. #1814 clears tokens on
  disconnect and refreshes an expired token before deregistering; its token clearing matched
  (user, provider), so disconnecting one of a participant's two Garmin accounts would have wiped
  the other's tokens and stopped it syncing. #1822 asks Garmin whether the current grant is still
  active before honouring a deregistration ping; it fetched the token by (user, provider), so a
  stale ping for the newer account would be checked with the older one's token, mismatch, and
  revoke an account still connected. Both now act on the named account: the token clearing is
  scoped like the revoke, deregistration fetches each account's own token, user deletion
  deregisters each account with its own, and the grant check runs in the pinged account's scope.
  Tests for each fail without the change.

## Beat-to-beat capture from Apple Watch heartbeat series

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (the `APPLE_HEARTBEAT_SERIES` mapping in
  `constants/series_types/sdk/metric_types.py`, `UNARCHIVED_SERIES` in
  `repositories/archival_repository.py`, the two routers in `api/routes/v1/__init__.py`);
  the `beat_capture` model, schema, repository, service and routes are fork-only
- **Why**: a validation study needs the beat times behind Apple Watch HRV, not only the
  SDNN/RMSSD summaries. HealthKit keeps them as `HKHeartbeatSeriesSample` on the phone,
  so the decision of what to collect has to reach the phone: `beat_capture_setting` holds
  a participant's mode (`off`, `sleep`, `all_day`; no row means `BEAT_CAPTURE_DEFAULT_MODE`,
  default `sleep`) and `beat_capture_window` holds spans a researcher asked for, which the
  phone uploads in any mode and reports back on. The forked iOS SDK reads them from
  `GET /sdk/users/{id}/beat-capture` after each sync and sends one record per beat with
  type `HKDataTypeIdentifierHeartbeatSeries`: the interval since the previous beat,
  stamped with the beat's own time to the millisecond, with `seriesId`, `beatIndex` and
  `precededByGap` in the metadata. It maps to `pulse_to_pulse_interval`, never
  `rr_interval`, because the series is optical. Gap-spanning intervals are kept and
  flagged rather than dropped so every beat time stays recoverable. Archival now skips
  `rr_interval` and `pulse_to_pulse_interval`: averaging a day of beat intervals into one
  archive row would destroy exactly what these series are kept for (Polar's PPI and RR were
  exposed to the same loss); retention still deletes them.

## Every user records which app created it, from the creating credential

- **Area**: backend, frontend, docs
- **Status**: active, upstreamable
- **On conflict**: keep ours; reconcile by re-applying it on top of upstream's change. Keep
  `RequestCreatorDep` on `POST /users` (`api/routes/v1/users.py`); the required `created_by`
  argument of `UserService.create` (an upstream caller that does not pass one is a creation
  path that has to choose a value, not a call to patch with a default); the four `created_by_*`
  / `created_via` columns and the `created_by_api_key_name` column property on `models/user.py`;
  `UserCreatedVia`, `UserCreatedBy`, the hidden source fields and the `created_by` computed field
  in `schemas/model_crud/user_management/user.py`, plus the `created_by` filter on
  `UserQueryParams` and `UserRepository._apply_filters`; `SEED_CREATOR` in
  `services/seed_data/service.py`; and the attribution carry-over in
  `ApiKeyService.rotate_api_key`. `services/user_attribution.py`, migration `1bc6845b061f`,
  `tests/api/v1/test_user_attribution.py` and `frontend-react/src/components/users/created-by.tsx`
  are fork-only. `docs/openapi.json` is regenerated, never merged by hand.
- **Why**: several apps (AMS, Sleep Hub, others) create participants in one Open Wearables
  instance, and nothing said which one created a given user. The answer has to come from the
  request's credential, not the payload, so it cannot be claimed and no app needs a code change
  beyond using its own API key. `ApiKeyDep` could not supply it: it returns a bare id that is
  either a developer or a key, and is used everywhere, so its meaning stays as is and
  `RequestCreatorDep` (same order and same 401) runs only where users are created. An API key
  records `api_key` with the key's id and a snapshot of its name; a developer JWT records
  `portal` with the developer; the seed generator records `seed`. Users that existed before
  have NULL `created_via` and read as unknown, since nothing records who made them.
  `created_by.label` is the key's name *now* (a correlated subquery loaded with the row, not a
  relationship, so `DELETE /users` can still serialize the deleted user), falling back to the
  snapshot once the key is deleted. Rotation is delete-plus-create upstream, which would have
  orphaned every user of a rotated key; the same app holds the new key, so its users move to
  it. All additions to `UserRead` are new fields, so existing clients are unaffected. The
  dashboard shows a Created by column, filter and detail field in `frontend-react/` only; the
  SvelteKit portal row is in SVELTE_PORT.md. Documented in
  `docs/developer-portal/settings/credentials.mdx` ("One API key per app") with a pointer from
  `docs/dev-guides/integration-guide.mdx`.

## Stable data source identity is per account

- **Area**: backend, database, data migration
- **Status**: active
- **On conflict**: reconcile (keep `provider_device_id` as the name of upstream's provider device
  identifier, `user_connection_id` in all three identity indexes, the fork's resolution in
  `DataSourceRepository` with `_match` for upstream's tiers, and the per-account and
  per-device guards in `scripts/data_migrations/merge_duplicate_data_sources.py`; keep that
  script out of `scripts/start/app.sh`)
- **Why**: upstream #1781 keys a data source on the provider's device id, then the writing app's
  id with the model, then model + source, and #1864 runs a script at startup that merges sources
  split by placeholder models and deletes events duplicated across a user's sources. Adopted, with
  four changes:
  1. Upstream adds `data_source.device_id` as a text column for the provider's identifier. Here
     `device_id` is the device-registry foreign key (and the attributed device in API metadata),
     so the provider's identifier is `provider_device_id` everywhere: column, creator schemas,
     `SourceMetadata` and the data-source listing. Upstream's migration `2a52f24a8ccf` is reduced to
     adding the columns under that name.
  2. Upstream's three unique indexes match on (user, provider) and drop the account from
     `uq_data_source_identity`. Each tier here includes `user_connection_id`, as the model + source
     key already did, so two units of one model on two accounts stay two sources. The indexes are
     built by the fork's `d7a3c9e15b20`, after the merge revision, so they cannot run before the
     fork's own `b5d41c7a9e02` on a fresh database.
  3. Matching (`DataSourceRepository._match`) follows upstream's order within one account, and
     stamps the ids onto a row written before they were known, so history stays on one source.
     Upstream's host-model rewrite - replacing a relaying iPhone's model with the producing
     device's and merging the two - was left out here at first, and adopted with upstream #1882
     (2026-11-04): see "A relaying iPhone's code is not a third-party writer's model".
  4. The merge script matches within one account; never merges sources attributed to two
     different registry devices; drops an event only when its copies cannot be two units (one
     provider device id, one registry device and one non-null model at most); carries
     attribution and `device_history` to the surviving source; and clears `device_model_origin`
     when it renames a model away. Upstream's version, run against this fork's data, deletes an
     event because an identical one exists on another account - the tests in
     `TestMergeStaysWithinOneAccount` fail against it. It moves and deletes study data, so it is
     not run at startup: run `--dry-run`, read the counts, then run it by hand.

## Workout HR fallback, source names and summary paging stay per unit

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile (keep the account, registry-device and model checks in
  `DataSourceRepository.get_writer_siblings`; keep `_follow_writer_name` and `_is_newer_version`
  in the fork's resolution; keep `page_by_date` on the sleep and recovery summary reads with the
  per-day choice in `SummariesService._filter_by_priority`)
- **Why**: three upstream changes in the 2026-10-15 sync, adopted with fork changes.
  - **#1866** falls back to the same writer's heart rate for a workout's average when the workout's
    own source has none. It groups a writer by (user, provider, app id or source), which puts a
    participant's second Garmin on another account - or a bike computer beside the watch, both
    writing as "garmin" - into the fallback, so a workout could take another unit's heart rate.
    Here a sibling must be on the same account, must not be attributed to a different registry
    device, and must not report a different model. The cloud dailies of the same watch still
    count. The tests in `TestResolveAvgHrStaysOnOneUnit` fail against upstream's grouping.
  - **#1873** keeps an app-keyed source's name current and only moves the firmware version up.
    Ported into the fork's resolution, single and bulk paths.
  - **#1844 / #1845** page sleep and recovery summaries by day rather than by row, so a page holds
    `limit` days and a day is never split across pages. Upstream does it by moving the per-day
    source choice into SQL and always applying it. The fork's choice has tie-breaks a SQL rank
    lacks (the row that measured something, the registry's device type), honours
    `filter_by_priority=false` and hides redundant relays, so it stays in the service; the
    repositories page by day instead (`page_by_date`) whenever the service will keep one source
    per day. Upstream's paging tests pass unchanged against it.
- **Also noted**: #1597's `data_type_coverage` is per (user, provider), not per account, so a
  second account of one provider that stops syncing is masked by the first. Left as upstream has
  it; a per-account key is a follow-up. Deleting one account's data clears coverage only when it
  was the provider's last account with data.

## Images run as non-root, for OSU Container Services

- **Area**: tooling
- **Status**: active
- **On conflict**: keep ours
- **Why**: Production moves to Ohio State's Container Services Kubernetes platform, which
  rejects containers running as UID 0. `backend/Dockerfile` adds `appuser` (UID 1001,
  group 0), gives it `/root_project` (beat writes `celerybeat.pid` and its schedule
  there), points `HOME` and `UV_CACHE_DIR` at `/tmp` because `uv run` writes a cache under
  `$HOME`, and ends with a numeric `USER 1001`. `frontend-react/Dockerfile` ends with `USER
  1000`, the base image's `node` user. Numeric so Kubernetes can check `runAsNonRoot`
  without reading `/etc/passwd`. This also changes the `:latest` images the Portainer
  deployment pulls: a named volume created root-owned (e.g. `fit_files` with
  `STORE_FIT_FILES=true`) needs `chown -R 1001:0` once. Deployment runbook:
  [CONTAINER_SERVICES.md](./CONTAINER_SERVICES.md).

## Upstream's Docker Hub publishing workflow removed

- **Area**: tooling
- **Status**: active
- **On conflict**: keep ours (re-delete `.github/workflows/publish-images.yml` if a sync brings it back)
- **Why**: Upstream's `publish-images.yml` pushes multi-arch images to `themomentum/*` on
  Docker Hub nightly and on release. This fork has no credentials for those repositories,
  so every scheduled run failed. The fork publishes through `build.yml` to
  `ghcr.io/michael-dial/*` instead, which is what both Portainer and Container Services pull.
  (Before the repo moved to the Michael-Dial org it was `ghcr.io/dial203/*`; see
  `CONTAINER_SERVICES.md`.)

## Database credentials are URL-encoded

- **Area**: backend
- **Status**: upstreamable
- **On conflict**: keep ours; take theirs if upstream escapes credentials the same way
- **Why**: `Settings.db_uri` pasted `DB_USER` and `DB_PASSWORD` into the SQLAlchemy URL
  unescaped. With a managed-Postgres password, `@` moved part of the password into the
  host, a `%XX` sequence was silently decoded to a different password, and some mixes
  failed to parse at all. `db_uri` now URL-encodes both, as `redis_url` already did.
  `migrations/env.py` doubles `%` before handing the URL to Alembic's ConfigParser, which
  otherwise rejects the encoded URL. `scripts/init/create_svix_db.py` and
  `scripts/data_migrations/backfill_garmin_sleep_end_datetime.py` built libpq `key=value`
  strings by hand, which break on spaces or quotes; they now pass keyword arguments
  (`make_conninfo` in the backfill, matching `backfill_is_daily_total.py`).

## Polar AccessLink v4 is folded into Polar everywhere

- **Area**: backend / frontend / docs
- **Status**: active
- **On conflict**: keep ours. When upstream adds a place that enumerates `ProviderName`
  (provider lists, settings, coverage, connection counts), skip add-on grants there too.
- **Why**: The v4 grant is stored as its own `polar_v4` connection row because it comes from
  a separate OAuth server, and that row leaked out as a second provider: in the provider
  list and settings, the coverage matrix ("Polar V4" column), the user list, a user's
  connections, and the dashboard connection counts. Only the React pairing page filtered it.
  `ADD_ON_GRANTS` in `app/schemas/enums/provider.py` now maps the grant to its host, and
  every surface that lists providers or connections skips it: the provider list reports
  `add_on_grants: ["polar_v4"]` on Polar instead, and the connections list folds the v4 row
  into the Polar connection as `add_on_grants`. The on/off switch moved from the
  `polar_v4` provider setting, which no longer appears in the settings page, to
  `POLAR_V4_ENABLED`. Disconnecting the last Polar account now revokes the v4 grant as well.
  The enum value, the `/oauth/polar_v4/callback` URL registered with Polar, and the token
  row are unchanged.

## A Garmin epoch slot's activity-type rows are summed, not overwritten

- **Area**: backend
- **Status**: active; upstreamable (the collision exists upstream too)
- **On conflict**: keep ours (`Garmin247Data.normalize_epochs` grouping by slot, and
  `process_items_batch` normalizing a push's epochs together after its loop)
- **Why**: Garmin sends one epoch row per 15-minute slot per activity type: a slot spent
  partly sitting and partly walking arrives as a SEDENTARY and a WALKING row with the same
  `startTimeInSeconds`, each holding the steps and kcal of its own type. Every row was
  written at the slot start and the series key (source, type, second) kept the last one,
  so per-slot steps and active kcal undercounted. A slot's rows are now combined before
  the write: steps and kcal summed, the mean heart rate weighted by `activeTimeInSeconds`.
  The rows have to arrive in one push to meet; a slot whose activity types Garmin pushes
  separately still ends up with the last push's rows only (not yet seen in a live payload).
  Upstream fixed the same collision in #1913 (2026-11-04). Its robustness is taken into the
  fork's version: a malformed epoch is skipped and reported once rather than failing the push, a
  repeated (slot, activity type) counts once with the later row winning, the slot's window and
  ids follow its latest epoch, and a non-numeric steps or kcal value is left out of the sum. The
  fork's time-weighted heart rate and midnight stamp stay; upstream appends each activity type's
  mean as its own row at one key, so the last one wins.
  Upstream #2038 (2026-11-05) closes the cross-push gap above: a push's epochs are joined in Redis
  per slot and activity type for 15 minutes, under a transaction lock per slot. Taken with two fork
  changes: the stored fields include the mean heart rate (upstream keeps only steps, kcal and active
  time, so the fork's time-weighted heart rate came back empty for every joined slot), and the Redis
  and lock keys carry the account, so two Garmin accounts of one user never sum each other's slots.

## A Garmin day's first epoch is stamped clear of the dailies' totals

- **Area**: backend
- **Status**: active; upstreamable (the collision exists upstream too)
- **On conflict**: keep ours (the `summed` stamp in `Garmin247Data.normalize_epochs`)
- **Why**: the dailies' totals sit at the day's `startTimeInSeconds`, local midnight, and the
  day's first epoch starts on the same instant. Wellness summaries carry no device, so both
  resolve to one data source, and the key has no is_daily_total: whichever arrived last
  replaced the other for steps and active kcal. An epoch arriving after the dailies left a
  15-minute count flagged as an intraday sample where the day's total belonged; dailies
  arriving after it erased the slot's count. An epoch slot that starts at local midnight
  (by its own `startTimeOffsetInSeconds`) now has its steps and kcal stamped one second
  later, as Polar's intraday steps are (`_clear_of_daily_totals`). Heart rate is not
  moved: it is not a daily total, and the all-day grid must stay on multiples of 15 s.
  Rows already stored keep whichever value won until Garmin re-sends the day.

## A Polar day with no sleep record is placed by a nearby record's offset

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`Polar247Data._day_utc_offset` and `_fallback_utc_offsets`, the
  `utc_offsets` argument of `normalize_daily_activity` and `normalize_continuous_hr`, and
  the UTC stamp on the daily totals)
- **Why**: continuous HR and intraday steps are placed at true UTC with the offset of that
  day's sleep record (the two entries above), and a day the watch was not worn to bed was
  skipped, so daytime-only wear lost all its intraday data. Such a day now falls back to
  the offset v4 PPI is placed with (`PolarV4Data.ppi_utc_offsets`): the stored Polar record
  nearest its local midnight within three days (exercises state the device's own offset),
  else the v4 account timezone. The sleep record still comes first. A day none of these
  places is still skipped rather than stored at a guess; the account timezone needs a v4
  grant with `profile:read`, so a v3-only account without a nearby exercise keeps the old
  behaviour.
  The daily totals' stamp (local midnight read as UTC) was a naive datetime while the
  intraday samples were tz-aware; written in one batch, the coverage span compared the two
  and raised, so any day whose steps could be placed lost its totals and samples alike.
  The stamp is now explicitly UTC, the same instant as before.

## A live Polar pull re-reads the last three days

- **Area**: backend
- **Status**: active; upstreamable (the gap is upstream's too)
- **On conflict**: keep ours (`ProviderCapabilities.live_pull_lookback`, `live_pull_lookback` in
  `sync_vendor_data_task.py`, `POLAR_PULL_LOOKBACK`, and the empty-list handling in
  `PolarWorkouts.get_workouts_from_api`)
- **Why**: a live pull starts at the connection's last sync, and Polar's 24/7 endpoints are
  keyed by the day the data was recorded. That data reaches AccessLink only when the watch
  syncs with Flow, so anything uploaded after its day had passed was never requested: with
  hourly pulls, a night, a day of continuous HR, or the evening hours of a US day (already
  the next date in UTC) were lost for good, and Nightly Recharge's 5-minute HRV for a night
  outside the window was dropped for want of the sleep record that places it. Only exercises,
  which Polar lists for 30 days, kept arriving. Every live Polar pull now starts at least
  `POLAR_PULL_LOOKBACK` (default 3 days) before the last sync; the global
  `PULL_SYNC_LOOKBACK` still applies when it is longer. Re-read days upsert. The cost is one
  sleep request per stored night and, for v4 users, one PPI request per extra day; the range
  endpoints are one request either way.
  An empty exercise list (an empty body from `/v3/exercises`) also no longer fails the
  workouts step: the API client reports it as a 500 around a JSON decode error, which marked
  every pull of a participant with no recent exercise as completed with errors.

## Bulk export of every raw time-series row: `GET /users/{id}/export/series`

- **Area**: backend, docs
- **Status**: active; upstreamable
- **On conflict**: keep ours. `app/services/series_export_service.py`, the route in
  `app/api/routes/v1/timeseries.py`, `DataPointSeriesRepository.iter_samples` and
  `TimeSeriesService.iter_export_samples` are fork-only additions; `StreamingDbSession`
  in `app/database.py` is one line beside `DbSession`. If upstream changes
  `_apply_sample_filters` or `_to_sample`, take theirs - both new paths call them so
  the export inherits whatever `/timeseries` does.
- **Why**: a study-wide recompute read every participant's season through
  `/timeseries` at 1000 rows a page, which for a night of 1 Hz data and beat-to-beat
  RR is hundreds of round trips per participant per night, each one re-planning the
  same query under a keyset. The export is the same rows, with the same fields and
  the same bounds, in one streamed response: `yield_per` on the ORM query opens a
  server-side cursor, the session is held for the request rather than the endpoint
  (FastAPI's `scope="request"` on the same `_get_db_dependency`, so a test override
  still reaches it and the auth dependency shares the one session), and rows are
  written as the cursor delivers them, so memory does not grow with the window.

  Two things are deliberately not inherited from `/timeseries`: the priority filter
  and the relay dedup. Method comparison needs both arms - the maker's feed and the
  aggregator's copy, both units of one model - and which to keep is the consumer's
  rule. NDJSON lines are `TimeSeriesSample` as `/timeseries` renders it, through the
  same `_to_sample`, so the two cannot drift; CSV flattens the `source` object into
  named columns, read off the schema. No row count is announced up front, because a
  count is a second scan of the window before the first byte.

## A `manual` provider for reference instruments that have no API

- **Area**: backend, docs
- **Status**: active
- **On conflict**: keep ours. `ProviderName.MANUAL` and `UNLISTED_PROVIDERS` in
  `app/schemas/enums/provider.py`, the `manual` case in `ProviderFactory`, route ids
  140-141 in `app/schemas/enums/sample_route.py` (stored; never renumber), the
  `vendor_stage` field on `SleepStage`, and the `UNLISTED_PROVIDERS` skip in
  `_build_coverage` and `listed_providers`. The import itself
  (`app/services/manual_import_service.py`, `app/schemas/manual_import.py`,
  `app/api/routes/v1/import_manual.py`, `app/services/providers/manual/`) is
  fork-only. If upstream adds a sentinel-skip of its own, fold ours into it.
- **Why**: a validation study scores nights against instruments no wearable platform
  serves - a PSG export, a Kubios analysis of a Polar H10, an EEG headband's file -
  and the Sleep Validation Hub kept those in its own tables, which made it a second
  measurement store with its own attribution to get wrong. They now land here, on a
  `user_connection` with `provider=manual` created as `account_type=reference` (the
  classification the hub already filters on), one `data_source` per instrument keyed
  on the label, written through `create_or_merge_sleep` and the ordinary series
  upsert so a file sent twice is stored once. Both columns are plain strings, so no
  migration.

  The value is a real enum member with a strategy, not a bare string, because
  `sync_vendor_data_task`, the connections listing and `priority_service` call
  `ProviderFactory.get_provider(connection.provider)` on every connection, and the
  periodic sync does so without catching `ValueError`: a `manual` row would have
  stopped every user's sync. The strategy declares nothing to pull, so the sync skips
  it. `UNLISTED_PROVIDERS` replaces the two hard-coded sentinel checks so the admin
  provider list, the coverage matrix (and `docs/providers/coverage.mdx` generated
  from it) and source-string inference all leave it out from one definition.

  The stage alphabet is the instrument's. `SleepStage.stage` stays `SleepStageType`,
  because the response contract, the merge arithmetic and the frontend's hypnogram
  all read a closed set; the new `vendor_stage` carries the label verbatim, `stage`
  is OW's word only where the label already was one, and a foreign label files as
  `unknown` with **null** totals - the fold from N1/N2/N3 to light/deep is the hub's
  comparison-time rule (`foldStage`), and a total summed over a fold this store did
  not make would be a synthesised figure. A declared `interval_seconds` files the
  rows under a window-kind route (`manual.windows`) rather than being inferred from
  sample spacing, for the same reason the Oura and Apple windows are stated, never
  guessed.

## OW native health scores follow upstream's deprecation

- **Area**: backend, frontend
- **Status**: active
- **On conflict**: take theirs
- **Why**: Upstream deprecated its own Sleep Score and Resilience Score (#1968): from
  2026-11-06 it stops computing new `provider: internal` scores and removes the code,
  which moves to a separately licensed extension. Decided 2026-10-23 not to keep the
  scoring code as a fork divergence or adopt the extension. When the removal lands, take
  upstream's deletion as is. Scores already computed stay in the database and are still
  returned by `/health-scores`; provider scores (Garmin, Oura, Whoop, Polar, ...) are
  unaffected. The React dashboard's scores section
  (`frontend-react/src/components/user/scores-section.tsx`) keeps showing historical
  internal scores; if the removal breaks an import there, drop the internal-score
  handling rather than restore the code.

## Upstream aggregates (2026-11 sync): what the fork keeps on the new tables

Upstream moved day and session values out of `data_point_series` (renamed `series_sample`)
into `series_aggregate` / `event_record_aggregate`, rolled up every 15 minutes, and read
summaries, workout statistics and `/timeseries` at `1day`/`1week`/`1month` from them
(#1929-#1941, #2026). Taken whole; the entries below are what the fork kept on top.

### Polar exercise retiming is not run twice

- **Area**: backend (data)
- **Status**: active
- **On conflict**: keep ours; never carry `fix_polar_workout_utc_offset.py`
- **Why**: Upstream #2019 fixes Polar exercises stored twice their UTC offset away and
  ships a startup script that retimes stored rows. The fork fixed the same bug in
  2026-09 (`96e2530f`) and retimed the stored exercises and their RR beats in alembic
  `c6d2a8f4e1b3`. Upstream's script would move every exercise it can't re-read from
  Polar's 30-day window by twice its offset again, and not its RR beats. The script and
  its test are removed, its `app.sh` hook is gone, and merge revision `d8b3f1a6c2e4`
  records it in `data_migration` as completed, so a later sync that brings it back skips it.

### Account-aware day reads

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile (keep the account in the key)
- **Why**: Upstream's `daily_activity` groups by provider, source, model and type, which
  adds two accounts' days together (two Whoops: doubled steps). The fork keys it on
  `user_connection_id` too, applies the relay-dedup plan to day rows
  (`RelayDedupPlan.hides_day`: an aggregator's day is dropped where the brand's own API
  covers it, by overlap), and keeps `filter_by_priority=false`. The archive merge in
  summaries is gone: the aggregate backfill copies archived days into the day rows.
  `/timeseries` at `1day`+ has no relay dedup (day rows carry no per-sample time); with
  `filter_by_priority` it still returns one source per series.

### Sleep summaries: per data source, no borrowed vitals

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile
- **Why**: Upstream reads a night's vitals from its sleeps' aggregates (adopted), keyed
  by (date, provider, source, model). The fork keys nights by (date, data source), so
  two accounts' nights never pool, and drops upstream's fallback to the user's other
  data sources' samples: a night reports its own source's vitals, or none (an Oura
  night once showed a Whoop HRV). Added on top: resting HR, and the provider's day value
  for the wake-up day (Oura's daily SpO2 is stamped at 00:00 UTC, before a US night
  starts). The sleep source is still chosen in Python after the read
  (`_filter_by_priority`), so every source's timelines on a page are loaded.

### Apple sleep sessions: fork Redis layout, upstream grouping

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile
- **Why**: Upstream #1876 keeps one Redis hash per user, a field per writer app, with
  Apple's own sources (Watch, iPhone) sharing one session. The fork keeps its string key
  per scope and its active-member set, so sessions open at deploy keep being finalised,
  and adopts the grouping: scope = provider + writer (`apple` for Apple's own, else the
  app id; with no app id, source name and device model) + account. Ported: the
  Apple-Watch quiet-upload finish (`is_ready_to_finish`), null for unmeasured stages
  (#1953), writer-scoped adjacent lookup. The Watch flag reads the Apple writer and a
  `Watch*` model, not the SDK's deviceType, which on Apple names the handset.

### Token cache, refresh lock and dead-grant state per account

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: Upstream #1950 caches tokens on the session keyed (user, provider); a sync
  walks a user's accounts on one session, so account B was fetched with A's token and
  its data filed under B. Keyed with the active connection; the refresh lock is per
  connection, the dead-grant counter per account, and revokes run in that account's scope.

### Polar sleep keeps the bare date as its external_id

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: Upstream #1870 keys Polar nights `sleep-<date>`; the fork's nights already
  carry `<date>`. Taking upstream's form would leave every stored night unmatched and
  re-append it on each re-read. `dedupe_polar_sleep.py` writes the bare date too.

## A relaying iPhone's code is not a third-party writer's model

- **Area**: backend
- **Status**: active
- **On conflict**: reconcile (keep the account in every key, `_relayed_host_model`'s label
  exception and the fork's version of `clear_relayed_host_models.py`)
- **Why**: iOS SDKs before open_wearables_ios_sdk #73 report `productType` as every record's
  model, which for Oura, Garmin Connect or Polar Flow is the iPhone that ran the app. Upstream
  #1882 drops that code at ingest, merges the writer's rows across it and clears stored ones
  at startup. The fork had kept the code as a provider capture (see "Stable data source
  identity is per account"); adopted now, because the code says nothing about the unit and
  the fixed iOS SDK otherwise opens a second source for every third-party writer. Changes
  to upstream's version:
  1. Matching (`_match`) treats a stored host code as no model on the writer's single row,
     and an id-less legacy row keyed by the code is stamped (`_relayed_legacy_row`), both
     within one account. `_learn_model` replaces the code with the producing device's model,
     or clears it, and never learns a host code. A model a label put there is never touched.
  2. The startup cleanup keys rows by `provider_device_id` (upstream's `device_id`; the fork's
     is the registry link and plays no part), groups a writer per account, clears
     `device_model_origin` with the model (`ck_data_source_device_model_origin`; upstream's
     script fails that constraint on every boot), and types with the fork's classifier, so a
     declared sensor still wins and an unknown resolution keeps the stored type.
  3. Type: the SDK's reported type was already ignored on the Apple route
     (`extract_reported_device_type`), so upstream's change to drop it is not needed.
  Registry: a source already attributed keeps its device. A new relayed source from an older
  SDK no longer has a model for detection to group on, so it stays unattributed until a
  person links it (the over-split direction).

## SDK sync status and Garmin body battery are per user, not per account

- **Area**: backend
- **Status**: known gap
- **On conflict**: take upstream
- **Why**: Upstream #2030's `/sdk/users/{id}/sync/status` reads every historical run of (user,
  provider), so with two phones on one SDK provider the second is told the first one's export
  finished. No fork SDK calls it yet; scope it to the connection before one does. Garmin body
  battery scores (#2011) carry no data source, so two Garmin accounts on one user share a day's
  row and the higher peak wins; this predates the change.

## Manual import: a provenance tag, and sleep totals without a timeline

- **Area**: backend, docs
- **Status**: active
- **On conflict**: keep ours (fork-only files: `app/schemas/manual_import.py`,
  `app/services/manual_import_service.py`; no upstream file changes).
- **Why**: the Sleep Validation Hub's history (2022-04 onward) is being imported into
  OW so the HPC Validation Hub reads every night from one store. Two things the
  manual import could not say:

  A **provenance tag**. A backfilled night is otherwise indistinguishable from one
  the instrument sent live, so a bad batch could not be withdrawn without guessing.
  The optional `provenance` slug goes into the existing `provider_metadata` JSON on
  every record and row a request writes (no migration). A same-`external_id`
  replacement keeps the row it had, so the service writes the tag onto the returned
  record itself rather than relying on the merge path to carry it.

  **Totals without stages.** Several of the hub's instruments (typed-in sleep
  references, CSV workbooks, totals-only device exports) published sums and no
  timeline. Requiring a stage list would have forced a synthesised hypnogram, which
  is exactly what the hub forbids. `totals` stores what was stated: a stage not stated
  is null, the record has no intervals, and `provider_metadata.totals = "stated"`
  says where the figures came from. `totals_source` on the result is additive.

  Whole-night reference figures (Kubios RMSSD, SDNN, mean HR) needed no change: a
  sample under the same label inside the night is averaged onto it by the sleep
  summary, which a test now pins.

## Provider app credentials editable in the dashboard

- **Area**: backend, frontend, docs
- **Status**: active
- **On conflict**: keep ours, and reconcile new reads. Every upstream line that reads a
  provider credential from `settings` (`settings.<provider>_client_id`, `_client_secret`,
  `_default_scope`, webhook tokens, `settings.oauth_redirect_uri(...)`) is replaced in the
  fork by `provider_credentials.text/secret/secret_value/scope/redirect_uri(...)` from
  `app/services/provider_credentials.py`. On a sync, take upstream's change and re-apply that
  substitution; a credential upstream adds goes into `_FIELDS` there. A read left on `settings`
  still works, but ignores what was saved in the dashboard.
- **Why**: changing a provider's client ID, secret, redirect URI or scopes meant editing
  `.env` on the server and restarting the API and workers. The lab rotates and adds
  developer apps often enough that this belongs in the dashboard. Values saved under
  Settings → Providers → App settings go into the fork-only `provider_credential` table, one
  row per field, and win over the environment; with no row the environment applies, so an
  instance configured only through `.env` behaves exactly as before. Each process caches the
  rows for 15 s, which is how the Celery workers pick a change up without a restart. Secrets
  are Fernet-encrypted with a key derived from `SECRET_KEY` (OAuth tokens in `user_connection`
  are not, but an app secret outlives any one token and is worth the line of code); a
  `SECRET_KEY` change leaves them unreadable, so they are ignored and flagged for re-entry
  rather than failing every request. The GET never returns a secret, only whether one is set
  and (for one of 12+ characters) its last four. Behavioural settings (lookbacks, `STRAVA_ENRICH_ACTIVITY_DETAIL`,
  `GOOGLE_USE_RECONCILE`, `API_BASE_URL`) stay env-only on purpose: they are deployment
  choices, not app registration.

  The UI is in `frontend-react/` (the served dashboard); the SvelteKit portal row is in
  SVELTE_PORT.md. Sensor Bio keeps its odd default callback (`/oauth/callback/sensorbio`,
  which no route serves) so a registered app is not silently broken by this change; it can
  now be overridden from the dashboard.

## Source selection: upstream's modes are options, the fork's defaults stay

- **Area**: backend, MCP
- **Status**: active
- **On conflict**: reconcile
- **Why**: Upstream #2020/#2022 add `source_selection` (`all`, `per_range`, `per_period`,
  `per_session`, `reconcile`). Taken as opt-in options, with these fork rules (decided 2026-11-05):
  1. Summaries stay winner-only. Upstream's `fill` would have a day name the winning source while
     taking steps, distance, energy or heart rate from other devices; a row is one source here, as
     MCP and the React dashboard assume. `_filter_by_priority` ranks with `SourceRanking`, no fill.
  2. Sleep's `filter_by_priority` keeps meaning one source per night, now spelled
     `source_selection=per_period`; upstream maps it to `per_session` (overlap hiding).
     `per_session` is available on sleep and workouts.
  3. Every new path is fed the relay plan: the per-session winner ranks on the rows relay dedup
     leaves, so an aggregator's copy can never outrank the maker's own session and then be hidden,
     leaving the night or workout with no session at all.
  4. MCP asks for every source's workouts (upstream asks `per_session`): a strap's session beside
     a watch's is the comparison a validation study needs.
  5. `reconcile` (merging movement series across sources) stays available but is blind to accounts
     and relay visibility; keep `RECONCILE_ENABLED` off, since its stored pseudo-source is not
     excluded by the fork's own readers.

## Recovery summaries for every provider (upstream #2039): declined for now

- **Area**: backend
- **Status**: declined (revisit)
- **On conflict**: keep ours (`summaries_service.get_recovery_summaries`,
  `health_score_repository.get_recovery_summaries`)
- **Why**: Upstream rebuilds recovery days from resting HR, HRV, SpO2, sleep and scores, with metric
  fill across sources. As written it groups by provider/source/model without the account (pooling a
  user's two accounts), drops the unfiltered path the React compare view uses, relay dedup and
  page-by-date. Porting it properly is about two days; declined on 2026-11-05. Upstream's
  `get_recovery_scores` is not carried; `night_values` and `daily_sleep_totals` merged but are unused.

## Provider sleep scores at the wake-up (#2034): not across a user's accounts

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`_providers_with_several_accounts` in `health_score_repository.py`, the
  ambiguity guard in `restamp_provider_sleep_scores.py`)
- **Why**: Garmin and Whoop sleep scores carry no data source, so upstream's replace-earlier-scores
  rule deletes every unlinked score of (user, provider) inside a night. With two accounts, account
  A's night would delete account B's score whenever B woke inside it. For a provider the user has
  several accounts with, stored scores are not deleted (a re-sent night may then keep its earlier
  score beside the new one), and the restamp script leaves a score whose start second matches two
  accounts' nights where it is.

## Account scope on upstream's new deferred tasks

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours
- **Why**: Three upstream additions resolve a token or a data source from (user, provider) in a task
  or webhook path, which on a multi-account user means the oldest account: the SDK sleep retry
  (#1916, `save_sdk_sleep` now takes `connection_id`), the Strava stream retry and stored-stream
  probe (#1891, `connection_id` kwarg; the probe matches the provenance source, model and account),
  and the Strava deauthorization and delete confirmations (#2041, run under `active_connection`).

## Apple Health XML percentages rescaled by feed, not by source name

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`scale_apple_xml_percentages.py` filters `route_id`)
- **Why**: Upstream #1965's script finds XML samples by `data_source.source = 'apple_health_xml'`.
  The fork files XML records under the writer's source, shared with SDK uploads, so the name finds
  almost none, and widening to those sources would multiply SDK percentages by 100. It filters on
  the `apple_xml.records` route instead; XML rows stored before samples carried a route id are left.

## SECRET_KEY must be at least 32 characters (upstream #2043)

- **Area**: deployment
- **Status**: active
- **On conflict**: take upstream
- **Why**: The app now refuses to start with a shorter key. Replacing a short production key signs
  everyone out, invalidates SDK tokens and makes the Fernet-encrypted `provider_credential` secrets
  unreadable, so check the deployed key's length before rolling this image out.


## A night's vitals say whose number they are; the provider's nightly figure first

- **Area**: backend, frontend-react
- **Status**: active
- **On conflict**: keep ours (`_sleep_physiology` / `_NIGHT_FROM_SAMPLES` in `event_record_repository.py`,
  `vitals_provenance` on `SleepSummary`, `readVital` in `compare-section.tsx`)
- **Why**: A sleep summary's vitals were one coalesce: the provider's figure sent with the sleep, else OW's
  mean of the device's samples inside the sleep, else the provider's day value. On 2026-11-05 a Pixel
  Watch's Google Health sync delivered only the last eleven 5-minute HRV windows of the night, so the
  summary reported their mean, 82 ms, over Google's own nightly HRV of 61 ms, and nothing in the
  response showed which kind of number it was. Now both are read apart. The headline is the provider's
  figure for the sleep, then its day value for the series whose day value is a nightly figure (HRV,
  SpO2, respiratory rate, resting HR), then OW's mean; heart rate keeps OW's mean ahead of the day value,
  because a provider's heart_rate day value (Google's daily rollUp) is a 24-hour mean.
  `vitals_provenance` names which one each field carries (`computed_by`) and gives both, OW's with its
  sample count. Consumers reading `avg_hrv_rmssd_ms` through OW (the validation hubs) now get the
  vendor's nightly figure where the vendor publishes one, which is what a validation scores.

## Apple's resting HR is read for the night's wake-up day, not only inside the sleep

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`_DAY_VALUE_SAMPLES`, `day_sample_avg` in `_NIGHT_FROM_SAMPLES`,
  `event_record_repository.py`)
- **Why**: Apple writes one `HKQuantityTypeIdentifierRestingHeartRate` sample a day, stamped minutes after
  local midnight (an Ultra 4, 2026-10-20 to 10-26: 00:00:42 to 00:05:16 EDT), and the SDK files it as a
  sample, not a day aggregate. A night's resting HR was the mean of the source's samples inside the
  sleep, so it was present when the wearer fell asleep before that stamp and absent when they fell
  asleep after it: on 2026-10-26 sleep began at 00:04:38 and the sample was at 00:04:17, 21 seconds
  early, and the night had none. The same watch reported a resting HR "sometimes". When a sleep holds
  no sample of its own, the source's resting-HR sample(s) stamped on the local day the sleep ended
  (by the sleep's `zone_offset`, UTC without one) are now its day value, reported as the provider's
  with scope `day`. Never another day's and never another source's. A sample inside the sleep still
  comes first and is unchanged, so no night that had a value changes. It is Apple's daily figure,
  not a mean of the night; consumers scoring an overnight mean read `avg_heart_rate_bpm`.

## Apple's Bluetooth accessory services, the bundle id as writer, and dated source observations

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours. Upstream files touched: `app/constants/devices_map/device_types.py`
  (`is_accessory_writer`), `app/repositories/data_source_repository.py` (`_match` rule 3,
  `_relayed_legacy_row`, `_learn_model`, `next_device_type`'s `device_model` argument and the
  re-type of a row that learned its model), `app/services/sdk/device_resolution.py` (accessory
  sources named by `HKDevice.name`), `app/services/sdk/import_service.py` (the observation pass) and
  `app/schemas/providers/mobile_sdk/sync_request.py` (three new optional `SourceInfo` fields).
- **Why**: On 2026-11-04 a participant's AirPods Pro heart rate arrived from
  `com.apple.heartratecoordinatord` and a Bluetooth heart-rate sensor's from
  `com.apple.BTLEServer`. HealthKit names both sources "Bluetooth Device". Keyed on that name they
  shared a `healthkit_bundle` claim and were proposed as one device. The AirPods source had started
  life phone-keyed (an older SDK reported the iPhone as the model), so it was grouped as a relay
  under "Bluetooth Device", learned "AirPods Pro" later, kept the phone's type, and left a second,
  empty "AirPods Pro" device typed `phone` beside it. Fixes:
  - Where a data source stores the writer's bundle id, claims and grouping keys use it, not the
    display name (`identity.data_source_writer_id`). Relayed devices keyed by the old name-based
    pair are still found through it (`DeviceDetectionService._find_by_writer_name`).
  - An accessory writer is never claimed, never treated as the phone writing about itself, and its
    records with and without a model never converge into one source.
  - A row typed as a handset whose own model names something else is re-typed from the model, and a
    row that learns its model is re-typed outright.
  - `data_source_observation` keeps every distinct description of a source's hardware and software
    (accessory name, manufacturer, hardware/firmware/software versions, app version, OS), dated by
    the records that carried it, read through `GET /users/{id}/devices/source-observations`.
    Previously all but the model, one software version and the manufacturer were dropped, so a
    firmware or app update partway through a study left no trace.

  Existing devices are not rewritten: attribution stays write-once. The live AirPods case is
  repaired by a person accepting the pending "AirPods Pro / Bluetooth Device" proposal and setting
  the type. See `docs/dev-guides/device-registry.mdx`.

## Strava webhooks carry a callback token derived from SECRET_KEY (upstream #2044)

- **Area**: backend, deployment
- **Status**: active
- **On conflict**: take upstream (the fork's `provider_credentials` lookups for the Strava verify token
  and the Withings token stay; both fall back to the environment, which upstream now derives)
- **Why**: the callback URL gains a secret path segment and the token-less URL is refused.
  `register_strava_token_callback.py` re-registers the subscription once at startup while Strava
  is in webhook mode. After a new `SECRET_KEY` or `API_BASE_URL`, re-register by hand with
  `POST /api/v1/providers/strava/webhooks/subscriptions`.


## Heart-rate samples by the sensor each one states

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours. Upstream file touched: `app/api/routes/v1/timeseries.py` (one route,
  `/users/{user_id}/timeseries/heart-rate-sensors`, declared before `/timeseries`); the rest is new files
  (`repositories/heart_rate_sensor_repository.py`, `services/heart_rate_sensor_service.py`,
  `schemas/responses/activity/heart_rate_sensors.py`).
- **Why**: A chest strap paired to an Apple Watch is written under the Watch's source, so strap and wrist heart
  rate share one data source and nothing on the row tells them apart. The SDK route already stores each
  sample's HealthKit metadata (`series_sample.provider_metadata`), which states the sensor location; nothing
  read it. The endpoint counts a window's heart-rate samples by source and stated location and returns the
  runs of one source's samples that share a location (one gaps-and-islands statement), so a switch inside a
  workout is visible. Values are mapped from HealthKit's raw `HKHeartRateSensorLocation` codes; an unknown
  code is kept verbatim and a sample with none is `not_stated`.

## Oura nights name the ring that recorded them

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours. Upstream files touched: `app/schemas/providers/oura/imports.py`
  (`OuraSleepJSON.ring_id`), `app/services/providers/oura/data_247.py` (sleep save stamps the ring and
  records it; ring-configuration fetch logs the id comparison) and `app/services/event_record_service.py`
  (`merge_provider_metadata` on the three sleep merge paths, which had kept only one side's
  `provider_metadata`).
- **Why**: A participant who changes rings writes both rings' nights to one Oura data source, and nothing
  said which night came from which. Oura stamps `ring_id` on every sleep document; it was parsed away. It
  is now kept on the night, on its in-sleep HR/HRV samples, and as a `data_source_observation` per ring
  dated by its nights: the record of which ring was worn when. `ring_configuration` firmware is not dated
  onto past nights (it is the ring's current firmware), and the two Oura id namespaces are compared in a
  log line rather than assumed equal. See `docs/dev-guides/device-registry.mdx`.

## Every provider route records the unit it names

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours. Upstream files touched: `suunto/workouts.py`, `withings/data_247.py`,
  `fitbit/workouts.py`, `polar/data_247.py` (each records a source observation after saving), the Suunto
  gear schema (`productType`), `data_source_observation` (`device_serial_number`, migration 5d2e8a1c7b90).
- **Why**: Device identifiers that providers send were parsed and dropped: Suunto's watch serial number and
  hardware version, Withings' per-measurement `deviceid` (a scale and a cuff on one account share a data
  source), Fitbit's tracker id, Polar Elixir's `source_device_id`. Each is now a dated source observation, as
  Oura's `ring_id` is. Nothing is re-keyed, so no stream's history is split; the record says which unit
  wrote which span. A failure while recording never costs the sync its data. See the per-route table in
  `docs/dev-guides/device-registry.mdx`.
- **Google Health**: each point's `dataSource.recordingMethod`, `platform` and `application.packageName` were
  never read, so a hand-typed (`MANUAL`) value entered as a measurement and a relayed point could not be told
  from a native one. They are kept on each sample/record and in the dated record; nothing is filtered (report,
  don't repair). `users/me/pairedDevices` (scope already requested, never called) registers each paired unit by
  Google's id; written from the spec, logged as `oauth_google_paired_devices` until a live account confirms the
  shape; the MAC address is not stored.

## HealthKit condensed series and inferred naps (upstream #2061, #2059): taken as is

- **Area**: backend
- **Status**: active
- **On conflict**: take upstream
- **Why**: HealthKit merges a first-party workout's heart rate, energy and distance samples more than
  about a month old into one series sample and deletes the originals on the phone; uploaded again, it
  counted them twice and overwrote the first original at its key. Ingest now drops such a series when
  the originals are held, and `repair_condensed_series` (background, once) restores an overwritten
  original or deletes the stored series. It only touches heart rate, active/basal energy and
  walking/cycling distance from Apple's own sources, so HRV and beat-to-beat series are untouched.
  Deletions are permanent: dry-run it on a deployment first.
  Sleep from providers that send no nap flag (SDK providers, SensorBio, Ultrahuman, Withings) is now
  flagged as a nap when it is 15 min to under 3 h, starts 06:00-20:00 local time and sits away from
  the day's main sleep; `classify_sleep_naps` (background, once) reclassifies stored sleep per data
  source. Research note: a shift worker's daytime sleep under 3 h is a nap by this rule and leaves the
  main-sleep summary; 3 h or more never is.


## Polar exercise samples are read by both key spellings

- **Area**: backend
- **Status**: active; upstreamable (upstream's `HRSamplesJSON` carries the same kebab-case aliases)
- **On conflict**: keep ours (`HRSamplesJSON`'s `AliasChoices` and `_type_as_text`, and
  `PolarWorkouts._report_no_rr`)
- **Why**: the published AccessLink spec writes an exercise's sample arrays as
  `{"recording-rate": 5, "sample-type": "1"}`, and `HRSamplesJSON` read only those keys. `/v3/exercises`
  sends `{"recording_rate": 1, "sample_type": 11}`: snake_case keys, integer type (live payload,
  2026-11-12, all 38 listed exercises of an H10 account). Every sample therefore parsed with no type, the
  search for type 11 found nothing, and every chest-strap session stored its workout and no RR beat. Nothing
  failed and nothing was logged: the result looked exactly like a session recorded without a strap. Both
  spellings are read now and an integer type is kept as text. The tests had passed throughout because their
  fixtures were written from the spec; the new ones use the live shape.
  An exercise that yields no RR now says why: sample arrays with no readable type are an error with
  `alert=True` (the mapping no longer matches the payload), typed arrays without type 11 are logged as a
  strapless session. `PolarV4Data.rr_rows_for_session` likewise logs how many v4 sessions it listed and
  matched when it returns nothing, since the v3 fallback hides it: the account that showed this holds a v4
  grant and no v4 beat had landed either.
  Stored workouts are not touched. The next pull re-lists the last 30 days of exercises, finds each already
  stored, and writes its beats (upserted on source, type and `recorded_at`); older sessions need the v4
  backfill or the Flow RR CSV import.


## Whoop's sleep respiratory rate is filed as its figure for the sleep

- **Area**: backend
- **Status**: active; upstreamable (upstream keeps `score.respiratory_rate` only in the sleep score's
  components too)
- **On conflict**: keep ours (`SLEEP_SCALAR_SERIES` in `whoop/coverage.py`, `Whoop247Data._save_sleep_scalars`,
  and `scripts/data_migrations/resync_whoop_sleep_respiratory_rate.py` in `scripts/start/app.sh`)
- **Why**: Whoop states a respiratory rate on every scored sleep (`/v2/activity/sleep`, `score.respiratory_rate`).
  It was kept only in the sleep health score's `components`, which no summary reads, so every Whoop night
  reached `/summaries/sleep` with `avg_respiratory_rate` empty, while the same strap's direct road in the sleep
  hub carried it (night of 2026-11-13: 12.5 br/min direct, nothing through OW). It is now written as a
  `respiratory_rate` sample stamped at the sleep's start and tied to the stored record, so the summary reads it
  as the provider's figure with scope `sleep`, the way Oura's `average_breath` arrives. A sleep merged into a
  longer record contributes only when it ends that record, so the merged night carries the figure of the sleep
  its recovery is scored on whatever order the segments sync in. The resting HR needed no change here: the
  recovery's `resting_heart_rate` was already filed on the sleep and published as `resting_heart_rate_bpm`
  (`avg_heart_rate_bpm` stays empty for Whoop, which sends no heart-rate samples).
  Stored nights are not filled from the score components: Whoop sleep scores carry no data source, so on a
  profile with two Whoop accounts a score cannot be told apart from the other strap's at the same wake time.
  Instead the startup migration queues one historical `sync_vendor_data` per active Whoop connection that holds
  sleep, from a day before its earliest stored sleep, so each night goes through the live path under its own
  account. Runs once per instance (data_migration).

## Polar late nights (upstream #2066): checked by the fork's night id, within one account

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`Polar247Data._unstored_late_nights`, `user_connection_id` on
  `EventRecordRepository.sleep_windows`)
- **Why**: Polar lists a night as available only after the watch syncs, often once its date has left
  the sync window; upstream now fetches those late nights unless one is already stored. Upstream checks
  `sleep-<date>`, and fork nights carry the bare date, so the check never matched and a night Polar
  lists without times would be fetched on every sync. Both its checks (by id, then by overlap) also read
  every Polar night of the user: with two Polar accounts worn the same night, one account's stored night
  would stop the other's late night from ever being fetched. Both checks now use the bare date and stay
  within the account being synced.

## Health Connect through the Google Health API: `provenance` on each row, `platform=` to select it

- **Area**: backend, docs
- **Status**: active
- **On conflict**: keep ours (`SourceProvenance`, `PlatformFilterParams`, `platform_conditions`, the
  `provenance` field on `TimeSeriesSample`, `Workout` and `SleepSession`, the CSV export's provenance columns)
- **Why**: Before upstream's provider split (#1634) one `google` provider held both the mobile SDK's Health
  Connect uploads and the Google Health API, so Health Connect data reached through the cloud was read under
  the same name as the SDK's. After the split the cloud copy lives under `google_health`, filed under one data
  source per device with `source = google_health_api`, and the only trace of its route is Google's
  `dataSource.platform`, kept in each row's `provider_metadata` since the source-provenance change but never
  returned or filterable. A study that reads Health Connect without the SDK could not tell those points from
  Fitbit's. Each Google sample, workout and sleep session now returns `provenance` (platform, recording method,
  writing app, verbatim), and `platform=` selects rows by it on `/timeseries`, `/export/series`,
  `/events/workouts` and `/events/sleep`. It is a row condition kept out of `SourceFilterParams` on purpose:
  those also narrow queries over `DataSource` alone and over per-source aggregates, which cannot see a row's
  platform, so the reads that cannot apply it (period resolutions, priority selections, per-night sleep) refuse
  it with a 400 rather than return every platform's rows or an empty series. Nothing is re-keyed and no data
  source is split; the split itself is left as upstream made it.

## Polar profile thresholds and per-exercise loads are kept, each in its own series

- **Area**: backend, docs
- **Status**: active; upstreamable
- **On conflict**: keep ours (`polar_*` series ids 250-259, `PHYSICAL_INFO_SERIES`,
  `EXERCISE_SESSION_SERIES` and `TRAINING_LOAD_PRO_SERIES` in `polar/coverage.py`,
  `Polar247Data.normalize_physical_info`, `PolarWorkouts._session_values`, routes 31 and 32, and the
  workout's `provider_metrics` with `WORKOUT_PROVIDER_METRICS` and `get_workout_provider_metrics`)
- **Why**: AccessLink states the user's aerobic and anaerobic thresholds, VO2max and maximum and resting
  heart rate (`GET /v3/users/physical-info`), and per exercise a running index, a training load and Training
  Load Pro's cardio, muscle and perceived load (`/v3/exercises`). None was stored: the exercise schema parsed
  the per-exercise figures and dropped them, and physical info was never fetched.
  The profile figures are settings, not measurements. Polar dates the profile (`modified`), not the field,
  and states no source for any of them (only `weight_source`), so a threshold from a fitness test and one
  typed in or left at an age default are indistinguishable. Each therefore has its own `polar_*` series and
  never shares one with a measured value: `polar_profile_resting_heart_rate` is not `resting_heart_rate`,
  `polar_profile_vo2_max` is not `vo2_max`. Each row is stamped at `modified`, so an unchanged threshold is
  re-stamped when the weight changes; a row means "the setting as of then".
  The per-exercise figures are session values of the workout they describe, in event_record_aggregate.
  Nothing returned a provider's session value outside the fixed workout_details statistics, so the workout
  response gains `provider_metrics` (additive): the provider's own figure per series, absent when not
  reported. The interpretation labels and `user-rpe` are not kept, as an aggregate row holds one number.
  Keys are read in both spellings, as the exercise samples are (entry above): the spec writes kebab-case and
  `/v3/exercises` has sent snake_case. A Training Load Pro object whose loads all parse to nothing while it
  holds unread keys logs an error with `alert=True`, naming the keys. Written against the spec; not yet seen
  in a live payload. An exercise skipped because a v4 session holds it files no figures.

## FIT files: per-workout figures, the thresholds in effect, and the zone basis are kept

- **Area**: backend, docs
- **Status**: active; upstreamable
- **On conflict**: keep ours (`_SESSION_FIELD_MAP`, `_THRESHOLD_FIELD_MAP`, `session_metrics` and
  `undocumented_messages` in `fit_parser.py`, `calc_type`/`resting_hr` on `HRZones`/`PowerZones`,
  `Garmin247Data._save_fit_session_values`, route 14, series ids 63-67)
- **Why**: Garmin's activity FIT files carry each workout's aerobic and anaerobic Training Effect and training
  load (session 24, 137, 168), and the threshold heart rate and FTP the zones were computed from (time_in_zone,
  zones_target). Only the zone times and two of the thresholds were kept, inside `hr_zones`/`power_zones`, and
  nothing said what the zones were a percentage of, so a %LTHR zone set and a %max-HR one read the same.
  The figures are now session values of the workout (`provider_metrics`), so the threshold in effect can be
  followed across a participant's activities, and the zones carry `calc_type` and the resting HR. The session's
  own time_in_zone wins over the file-wide zones_target (the sport's thresholds over the default). A multisport
  file gives no per-workout figure: its sessions each carry their own and the workout record is one of them or
  none. Zero is left out: a Training Effect of 0 is an unscored session.
  Garmin's physiological metrics message (140, lactate threshold pace, recovery time) is not in the FIT profile
  and is reported stripped from partner files. It is not decoded; each parse logs which undocumented messages
  and field numbers arrived, so a live file settles whether anything is there to decode.

## Workouts matched on external_id stay within their account

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`_workout_key` and `_fetch_workouts_by_external_id` in
  `event_record_repository.py` carry the account; `DataSourceRepository.provider_of` is upstream's helper,
  added here because the fork's repository did not have it)
- **Why**: upstream #2078 matches a re-delivered workout to the stored one by user, provider and
  `external_id`, and moves the stored row to the newest times. Here a user can hold several accounts of one
  provider, each its own recorder; an id one of them happens to share must not retime the other's workout.
  The key adds the account the record files under (its own `user_connection_id`, else the active one, the
  same fallback `ensure_data_source` uses), so the match never crosses accounts. The startup dedupe script
  is upstream's unchanged: it groups by data source, which in the fork is already per account.

## OAuth authorize needs a caller; the React dashboard sends one

- **Area**: backend, frontend-react
- **Status**: active
- **On conflict**: merge both (upstream's auth, provider-enabled and redirect allowlist checks run first,
  then the fork's `connection_id`/`new_account`/`account_*` handling and Polar v4 chaining; on a provider
  error the fork's declined-chained-grant continuation runs before upstream's error redirect)
- **Why**: upstream #2098/#2093 close the open redirect and make `/oauth/{provider}/authorize` take an API
  key, developer token, SDK token or connect token. The React dashboard called it with no credentials, so
  every Connect button would have answered 401. `useOAuthConnect` now sends the signed-in developer's
  bearer token, or a pairing link's connect token as `X-Open-Wearables-Connect-Token`. "Copy pairing link"
  mints a token (`POST /users/{id}/connect-token`) and adds it as `?t=`; the pair page keeps it for the tab so
  "connect another" still works. Links copied before this release carry no token and stop working. The
  callback now returns to `redirect_uri` with `status`, so the React success page shows the error page
  unless `status=success`, and the user page toasts a failed "add account".

## Garmin webhook token: the client ID still comes from stored provider credentials

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`provider_credentials.text("garmin_client_id")` in
  `garmin/webhook_handler.py`, in both `verify_signature` and `report_rejected_webhook_url`)
- **Why**: upstream #2064 authenticates Garmin webhooks with a token in the callback path and logs a
  rejected request that carries our `garmin-client-id`. Upstream reads the client ID from `settings`; the
  fork keeps provider credentials editable from the dashboard, so both checks read the stored value.
  The tokenless URLs stay accepted while `GARMIN_ACCEPT_WEBHOOKS_WITHOUT_TOKEN` is true (upstream's
  default); set the token URL in the Garmin portal (`make garmin_webhook_url`), then turn it off.

## Worker start script: upstream's version replaces the fork's

- **Area**: backend
- **Status**: superseded upstream
- **On conflict**: take theirs (`scripts/start/worker.sh`, `tests/scripts/test_worker_start_script.py`)
- **Why**: the fork stopped the container when either Celery worker exited, so a dead I/O worker could
  not leave SDK uploads queued with nothing consuming them. Upstream #2100 does the same for any number of
  workers (`wait -n`), with extension queues, so the fork's polling loop and its tests are dropped.

## Test infrastructure follows upstream; raw payload storage reconfigures cleanly

- **Area**: backend tests
- **Status**: active
- **On conflict**: merge both
- **Why**: upstream now runs tests in parallel (xdist), in random order (pytest-randomly), strict, with the
  database and Redis set up only for tests that ask. Fork-only tests were adjusted, not skipped: the
  provider-credentials fixture asks for `db` only when a credential is read; removed fixtures
  (`mock_celery_app`, `mock_celery_tasks`) are dropped from fork tests that only listed them; exact
  response dicts include the fork's `created_by`; autospec'd mocks receive `self`. Random order exposed
  `raw_payload_storage.configure()` keeping an S3 client from an earlier configuration, which
  `get_fit_file` then read from with storage turned off; `configure()` now resets the client and bucket.
  Production calls it once at startup, so behaviour there is unchanged.

## Sleep matched on external_id stays within its account

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`_external_key` carries the account; `find_sleep_by_external_id` takes
  `user_connection_id` and applies `_account_scope`; `claim_sleep_stored_without_id` passes the account;
  `dedupe_sleep_by_external_id.py` groups by `(user, provider, account, external_id)`)
- **Why**: upstream #2118 matches a re-delivered night by user, provider and `external_id` before adjacency,
  and its startup script deletes all but the newest night of each such group. The fork's Polar nights are
  filed under the bare date, so two Polar accounts of one participant share that id for the same night:
  unscoped, the second account's night would replace the first's at ingest, and the script would delete one
  of them. The lookup follows the fork's `_account_scope` rule (scoped only when the user holds two or more
  accounts of the provider, so an import still reconciles with the app-synced night); the script compares
  accounts exactly, so it never deletes across them. Upstream #2078's workout matching was scoped the same
  way.

## SDK sleep: upstream #1904 on the fork's per-stream sessions

- **Area**: backend
- **Status**: active
- **On conflict**: merge both
- **Why**: an upload may now open a session with `awake`; it becomes a night only once a sleep stage
  follows, and leading awake is trimmed on the merged night. The fork keeps one session per stream
  (`session_scope`: provider, writer app, device, account), so upstream's rule that the first sleep sample
  re-assigns the session's source is reduced to its offset: the scope already fixes source and device.

## Polar physical info: the fork's series, not upstream's weight and vo2_max

- **Area**: backend, docs
- **Status**: active (upstream #2127 declined in part)
- **On conflict**: keep ours (see "Polar profile thresholds and per-exercise loads are kept")
- **Why**: upstream writes the profile's VO2max into `vo2_max` and its weight into `weight`. They are profile
  settings Polar dates only as a whole (`modified`), typed in or left at a default as often as measured, so
  they stay out of the measured series. Weight is not imported for now; a `polar_profile_weight` series would
  be the place if it is wanted.

## device_history.created_at is the wall clock

- **Area**: backend
- **Status**: active
- **Why**: it defaulted to `now()`, the transaction's start, so the events one request writes shared one
  timestamp and the history's newest-first order among them was arbitrary (upstream's single-transaction test
  fixture made `test_linking_a_source_moves_it_and_is_recorded` flaky). Migration `e4b9c2d7a1f3` sets the
  default to `clock_timestamp()`; existing rows are unchanged.

## Events stored twice across a source without an account are deduplicated by hand

- **Area**: backend
- **Status**: active (manual script, not run at startup)
- **Why**: before data sources carried their account, a provider's events were stored under a source with
  `user_connection_id` NULL. A later historical sync through the account stored them again under the account's
  source, so one night or workout existed twice (found on the home server: about 250 Oura, Garmin, Polar and
  Health Connect records, April to October 2026). `dedupe_connectionless_twins.py` deletes the copy without an
  account only when the account's source holds an exact twin (same user, provider, category and external_id),
  moving scores, details and session aggregates the keeper lacks onto it. Samples and records without an
  external_id are left alone: nothing matches them exactly. Dry run by default; `--apply` deletes.

## series_sample loses id and is_daily_total (upstream #2155, #2166)

- **Area**: backend
- **Status**: active
- **On conflict**: take theirs, then remove `id=uuid4()` and `is_daily_total` from fork-only sample code
- **Why**: upstream identifies a sample by `(data_source_id, series_type_definition_id, recorded_at)` and keeps
  day values only in the aggregate tables. The fork followed: its route-ranked upsert keeps the metadata merge
  and the route ranking but loses the "daily totals are left out of the ranking" exception (there is no
  column left to read; a day value reaches `series_aggregate` through its `period`). Fork-only tests that read
  the column or a sample's id now read the key. `TimeSeriesSampleCreate.is_daily_total` stays: upstream still
  uses it on the ingest path.
  **Deploy precondition**: upstream's migration `020b44b2a5a2` refuses to run until the aggregate backfill has
  recorded `aggregate_backfill:history_recent` and `aggregate_backfill:history_all` in `data_migration`. On the
  home server it had never run (next entry), so the backfill must finish before this deploys.

## The aggregate backfill says when it is waiting on the manual data source merge

- **Area**: backend
- **Status**: active
- **Why**: the backfill starts only after `merge_duplicate_data_sources`, which the fork runs by hand (it
  moves and deletes data). On the home server the merge had never been run, so from the day the aggregate
  tables arrived the backfill skipped every 15 minutes with a quiet `waiting_for_data_source_merge`, and no
  history reached the aggregate tables. The skip now logs a warning with `alert=True` naming the script and
  its dry-run command. (Run on the home server 2026-12-08: 5 sources renamed, 3 merged, 1 left apart for
  different devices, 726 duplicate events removed.)

## SDK connection creation is serialized by an advisory lock, not ON CONFLICT

- **Area**: backend
- **Status**: active
- **On conflict**: keep ours (`ensure_sdk_connection` in `user_connection_repository.py`)
- **Why**: upstream #2174 stops concurrent first SDK batches from failing by inserting with
  `ON CONFLICT (user_id, provider)`. The fork has no unique index on `(user_id, provider)` (a user may hold
  several accounts per provider), so it takes `pg_advisory_xact_lock` keyed by user, provider and account
  e-mail before the lookup; the second batch then finds the first one's row.

## OW native scores removed (upstream #2164)

- **Area**: backend
- **Status**: active (as decided earlier: take upstream's removal)
- **Why**: `app/algorithms` is gone; the fork's `sleep_onset.py` (sleep onset metrics for sleep details) moved
  to `app/utils/sleep_onset.py`. Fork tests of the internal score recompute were removed with the feature.
  Provider scores, stored internal scores and the fork's recovery summaries are unchanged.

## Manual series: a unit that names itself, what it was collected as, and withdrawing a write

- **Area**: backend, docs
- **Status**: active
- **On conflict**: keep ours (fork-only files: `app/schemas/manual_import.py`,
  `app/services/manual_import_service.py`, `app/api/routes/v1/import_manual.py`,
  `app/services/devices/detection.py`; `app/schemas/utils/provenance.py` gains two fields).
- **Why**: the HPC Validation Hub's own app now records the reference chest strap (a Polar H10)
  over Bluetooth and the hub writes its beats here through the manual import. Until now the strap
  was a label (`Polar H10 253AC921` as both device_model and source): OW could not say which maker,
  which serial or which firmware, and the registry device was keyed by that string. Three changes:

  **`device` on a series write** (`manufacturer`, `model`, `serial`, `firmware`, `device_type`):
  what the unit states about itself, not what a person typed. The serial is the data source's
  `provider_device_id` (so one unit is one source whatever it is called) and a STRONG `serial`
  identity on the registry device; firmware is the source's `software_version` and the device's
  `firmware_version`, each change a `device_history` row (a run spanning a firmware update
  compares two things). A serial a person entered on the device is never replaced. Rows written
  earlier under a label that differs from the unit's model are not adopted: the label does not say
  which unit wrote them.

  **Detection never joins two serials on a model string.** A participant's replacement strap
  shares the first one's model string; detection matched that weak claim and filed the second
  strap under the first strap's device, and the shared model string then raised a link proposal.
  Now a model-string match is refused when the found device holds a different strong claim of
  the same kind on the same route, and a weak claim another unit already holds raises no proposal
  when the ingest carried a strong one. This applies to every route with a strong claim
  (Oura's config id, HealthKit device ids, Garmin summary prefixes): two units, two devices, as the
  module's "over-split, never over-merge" rule already said.

  **`writing_app` and `collection`** go on every row (`provider_metadata.application`,
  `.collection`) beside the existing `provenance` tag, and reads show all three in `provenance`
  (`writing_app`, `collection`, `import_batch`). A reader of OW alone can then tell an overnight
  criterion recording made by the study's app from a device under test.

  **`DELETE /users/{user_id}/import/manual/provenance/{tag}`** deletes the rows and records a tag
  wrote, searching only the user's `manual` sources (optionally one account). Before it a write
  could not leave: a night filed under the wrong participant stayed there, and a recording placed
  again under a new method could not replace its rows (the upsert key is the instant, and a
  re-placed beat lands on another one). Sources are kept; event coverage is recomputed; series
  coverage is cleared only when nothing manual is left.

  Also pinned by a test: two beats in one second are two rows (the key is the full instant).
