# Runtime statistics, stage A: design

Status: built (`scripts/runtime_stats.py`, `import-backup.py --stats`,
`tests/test_runtime_stats.py`). For the exact presence rule, this document is
authoritative.

Stage A adds two committed reports built from the recorder database
(`home-assistant_v2.db`) in a backup: **automation activity** and **recorder
volume**. Stage B (availability) comes later and is out of scope here except
where noted.

The queries target recorder schema version 53. If your database has a
different schema version, `runtime_stats.py` refuses to run until the queries
are checked against it.

## Assumptions about the recorder database

1. **Automation runs come from `automation_triggered` events.** Every event
   carries event data with the automation's `entity_id`. Recorded automation
   states cannot be relied on to carry `last_triggered`, so the attribute
   route is not used.
2. **Automation state rows are noise for counting.** Each run writes about two
   rows (the `current` attribute goes up, then back down).
3. **The database covers about 10 days** (the recorder's default
   `purge_keep_days`). Every number is "in the last ~10 days before the
   backup", not a running total.
4. **Recorder volume is usually concentrated.** Sensors typically dominate
   the state rows, and a small share of entities holds most of them. Camera
   or `image` entities with rotating attributes can also be heavy.
5. **Context uses the binary columns only** (`context_*_bin`). The text
   `context_*` columns are empty at this schema version.
6. **The registry and database can disagree.** Some registry automations may
   not fire in the window, and automations deleted or renamed inside the
   window can be in the database but not the registry.

## Outputs

Two Markdown reports in a new `stats/` directory, in the same style as
`reports/`: a generated-by header, a summary table, then detail tables.
They are regenerated on each import and committed with the snapshot.

**No running totals.** Each import replaces the reports; the series over time
is the reports' Git history. Imports more than ~10 days apart leave gaps, and
the reports say so instead of pretending to cover them.

Each report's header gives:

- backup date and HA version (from the backup metadata);
- recorder schema version;
- window: first and last day covered (day precision) and its length in days.

Rates are per day of the window, so reports from different imports compare.

### `stats/automation-activity.md`

One row per automation in the snapshot's entity registry, sorted by runs:

| Column | Source |
| --- | --- |
| Automation | `entity_id` from the registry |
| Alias | `alias` in `automations.yaml`, matched on the registry `unique_id` |
| Runs | count of `automation_triggered` events for that `entity_id` |
| Runs/day | runs ÷ window days |
| Last run (UTC) | date (UTC, day precision) of the latest event. The column header says UTC: the home time zone is in `core.config`, which is never captured, so an evening run can show as the next day |
| State | `on`/`off` from the automation's latest state row in the window, so a disabled automation is not read as dead; `unknown` when the window has no state row for it (an automation that neither ran nor was restarted or toggled). Registry `disabled_by` is not a substitute: it is a different setting from the on/off switch |

Sections:

- **Summary:** automations in the registry, ran in the window, did not run,
  turned off, in the database but not the registry.
- **Busiest:** the table above, top first. No threshold; the ranking is the
  finding.
- **Did not run in the window (and are on):** cleanup or breakage candidates.
  The report states that a 10-day window misses seasonal and rare
  automations, so these are leads to check, not verdicts. It cross-links
  `reports/dead-references.md`, since a dead trigger entity is a common cause.
- **In the database but not the registry:** entity IDs only, as a sign of a
  rename or deletion inside the window.
- **Scripts:** the same table for scripts, from `script_started` events
  (`entity_id` in the event data) and `scripts.yaml` aliases.

A "run" is one `automation_triggered` event. HA fires it after the
automation's conditions pass, so a run means the actions started. Triggers
that failed their conditions are not recorded and cannot be counted.

### `stats/recorder-volume.md`

- **By domain:** entities, state rows, share, rows/day.
- **Top 50 entities by state rows**, with:

  | Column | Source |
  | --- | --- |
  | Entity | `states_meta.entity_id` |
  | Integration | `platform` from the entity registry |
  | Rows, rows/day, share, cumulative share | `states` |
  | Attribute-only rows | rows whose `last_changed_ts` is set, i.e. the state did not change but attributes did. A high share points at a churning attribute (a rotating `entity_picture` token, for example) rather than a chatty sensor |
  | Long-term statistics | whether `statistics_meta` has this entity. Excluding such an entity from the recorder also stops its long-term statistics, so this column says what an exclusion would cost |

- **Concentration:** the share held by the top 1%, 5%, and 10% of entities.

The top 50 leaves out presence entities and presence-linked automations and
scripts, as well as automations and scripts not in the registry. Each
automation run writes about two state rows, so an automation's row count is
its run count by another name. (Added while building.)

The report ends with a note that it suggests candidates for `recorder:`
`exclude:` and does not change anything; any change goes through the normal
"Proposing changes" flow.

## Privacy rules for committed output

The reports commit entity IDs, aliases, integration names, counts, and dates.
Entity IDs and aliases are already in the committed snapshot, so this adds
counts, not identifiers. They never contain:

- state values, attributes, event payloads, or context/user IDs;
- times finer than a day;
- any row for `person`, `device_tracker`, or `zone` entities, for entities
  whose registry `platform` is `proximity` or `mobile_app`, or for
  presence-linked automations and scripts as defined below (their counts and
  last-run dates would show when people come and go). These entities
  appear only as one aggregate line in the domain table.

### Presence-linked automations and scripts

An automation is **presence-linked** if any of its triggers or conditions,
including disabled ones and nested `and`/`or`/`not` conditions, references:

- an entity in the `person`, `device_tracker`, or `zone` domain, wherever it
  appears (`entity_id`, `zone`, or under a new-style trigger's `options`);
- a trigger or condition type in those domains, either the old style
  (`trigger: zone`, `condition: zone`) or the new purpose-specific style
  (`trigger: zone.occupancy_cleared`, `condition: zone.occupancy_is_not_detected`);
- a `device` trigger or condition with `domain: device_tracker`;
- an entity whose registry `platform` is `proximity` or `mobile_app`.
  Proximity sensors (distance, direction of travel) and phone sensors are
  presence by another name: an automation such as "notify when heading
  home" may trigger only on a proximity sensor.

A script is presence-linked if a presence-linked automation calls it
(`action: script.<id>` or `script.turn_on` with that target), followed
through scripts calling scripts.

**Fail closed.** If any trigger, condition, or the automation itself cannot
be resolved (a template, a blueprint input that names no literal entity, or
an automation not found in `automations.yaml`), it is treated as
presence-linked. If the scripts a presence-linked automation or script calls
cannot be read (it is not found, or its blueprint is missing), every script
is treated as presence-linked.

Presence-linked automations and scripts get no row in any table. The report
gives their count only, and lists their aliases in a section that says they
are suppressed, without runs, rates, dates, or state. Over-suppression is
acceptable: for example, an automation that watches a computer's
`device_tracker` is hidden too.

The rule is applied to the snapshot that the import just wrote, so a new
presence automation is covered from its first import. The tests include each
of the cases above.

## How it runs

The importer gains a `--stats` flag:

```sh
.venv/bin/python scripts/import-backup.py --stats ~/Downloads/<backup>.tar
```

- One key prompt and one pass over the core archive. While reading the config
  tree, the importer also streams `home-assistant_v2.db` and its `-wal` into
  its existing temporary directory. This guarantees the snapshot and the
  stats come from the same backup. `read_config_tree` holds candidate files
  in memory, so the database cannot simply become a candidate: the loop
  gains a separate branch, active only with `--stats`, that copies those two
  members to disk in chunks. They are never added to the in-memory file set,
  the allowlist, or `is_candidate`.
- Stats run only after the import itself succeeded (layout recognized, scan
  passed, `config/` written), and read the registry and `automations.yaml`
  from the fresh snapshot.
- The query code lives in an importable module, `scripts/runtime_stats.py`,
  with a `main` that also takes `--database <file>` for tests. Database
  extraction and `connect` (including WAL handling) live there too.
- If the backup has no database (taken without history), the importer warns
  and skips stats; the import itself still succeeds.
- If the schema version is not one the queries were checked against
  (currently 53), the importer warns and skips stats instead of guessing, as
  for a backup with no database. The import itself still succeeds and exits
  0; the existing reports in `stats/` are left as they were, and their header
  still names the older backup. Supporting a new version is a deliberate
  change.
- **The sensitive-value scan covers the reports.** The importer runs the same
  scan over both reports before writing them to `stats/`. A finding prints as
  `file:line: kind` and stops stats (no report is written); the config import
  stands. `gitleaks` covers `stats/` like any other committed path.
- **Outside the drift check.** The reports change on every import, so the
  empty-diff check (re-import a newer backup, expect no diff) covers `config/`
  only. Commit `stats/` in the same commit as the snapshot it was built from.
- The temporary directory, and the database copy in it, are removed on exit
  as now. Nothing from the database lands in the checkout except the two
  reports.

Without `--stats`, the importer behaves exactly as today, so a quick config
import does not pay for extracting a database that can run to several GB.

## Tests

Tests use the standard library's `unittest` (`tests/`, run with
`.venv/bin/python -m unittest`), so no new dependency. The schema-53 DDL is
written by hand from Home Assistant's `homeassistant/components/recorder/db_schema.py`
at the version that introduced schema 53, limited to the tables and columns
the queries use.

A small synthetic SQLite database created by the test from that DDL,
with a few automations (one busy, one idle, one off, one deleted, one with no
state row in the window, and presence-linked ones for each rule: a `person`
trigger, a `zone` condition nested in `not`, a new-style `zone.*` trigger
with the zone under `options`, a proximity-sensor trigger, and a templated
trigger), a script called only by a presence-linked automation, a chatty sensor, an attribute-churning entity, and a
`device_tracker`. Checks: counts and rates, the off/idle split, presence
suppression, excluded domains absent from entity tables, schema-version
skip (import exits 0, existing reports untouched), the scan running over
the reports, and that no output line contains a state value or a time finer
than a day.

## Later, not stage A

- **Effects of automations:** state rows whose `context_parent_id_bin` matches
  an `automation_triggered` event's `context_id_bin` show what each automation
  actually changed. Useful for the duplicates-and-overlaps audit. Must apply
  the presence-linked rule to the automations it reports.
- **Top trigger source per automation** (the event data's `source`), also for
  overlaps.
- **Stage B, availability:** must drop rows near `homeassistant_start` and
  stop, or it mostly measures restarts.

## Decisions on the review questions

Decided during design review:

1. **Day-precision last run:** yes, with the presence-linked rule above
   (proximity and phone sensors, new-style zone triggers and conditions,
   scripts those automations call, and fail-closed suppression).
2. **Volume report size:** top 50 entities. The cumulative-share column shows
   where 80% falls.
3. **`--database`:** test-only and hidden. Real runs go through
   `import-backup.py --stats`, so the snapshot and the stats always come
   from the same backup.

The first `--stats` run is reviewed by hand (`git diff -- stats/`) before
anything is committed, checking the presence suppression first.
