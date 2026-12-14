# Home Assistant configuration snapshot

A template for keeping a reviewed, versioned, **read-only** copy of part of a
Home Assistant configuration in git, so that coding agents (Claude Code, Codex,
and similar) can inventory, audit, and propose cleanups to automations,
scripts, scenes, helpers, dashboards, and the device/entity/area model
**without any access to Home Assistant itself**.

The idea:

- Home Assistant stays authoritative. The repository is filled by importing a
  backup you downloaded; nothing here connects to or writes to Home Assistant.
- Secrets are kept out by construction: an allowlist of paths, summaries
  instead of credential-bearing files, a sensitive-value scan that blocks the
  import, and gitleaks as a second net.
- Agents read the snapshot and audit reports and propose changes as pull
  requests. You apply them in Home Assistant, take a new backup, and
  re-import. The diff confirms the change landed.
- `AGENTS.md` tells agents the rules: no live access, `config/` is generated,
  the allowlist is a review boundary.

## Before you start

- **Keep your repository private.** Even with secrets removed, the snapshot
  maps your home: device and room names, presence and alarm logic, MAC
  addresses, and LAN IPs. Create your repository from this template as
  private.
- **The scan is not a guarantee.** It catches common credential shapes, not
  every secret an integration might store in YAML. Review the first import by
  hand before you commit it, and review every diff after.
- **Agents still need limits.** `AGENTS.md` is an instruction, not a sandbox.
  If your agent can reach Home Assistant on the network, or a token is in its
  environment, the policy is all that stops it. Run agents where they have
  no Home Assistant credentials.

## Layout

| Path | Contents |
| --- | --- |
| `config/` | Snapshot written by the importer. Mirrors HA's `/config` for the captured paths only. Created on first import |
| `import-allowlist.toml` | Which YAML files and `.storage` files the importer captures |
| `scripts/import-backup.py` | Reads a backup archive, extracts the allowlist, normalizes, scans, writes `config/` |
| `scripts/snapshot.py` | Shared read-only parsing of `config/` for the audit scripts |
| `scripts/audit-*.py` | Audits that read only `config/` and write `reports/` |
| `scripts/runtime_stats.py` | Runtime statistics from the recorder database; run by `import-backup.py --stats` |
| `reports/` | Generated audit reports. Regenerate after each import; do not edit by hand |
| `stats/` | Generated runtime statistics (aggregates only). Written by `--stats`; do not edit by hand |
| `tests/` | Synthetic tests for the importer, the runtime statistics, and the audits; see [Tests](#tests) |
| `docs/` | Design notes, such as the runtime statistics design |
| `.github/workflows/` | `gitleaks` over full history, and the unit tests |
| `AGENTS.md` | Rules for agents working in this repository (`CLAUDE.md` imports it) |
| `.agents/skills/` | Agent skills, such as `review-import` for reviewing a fresh import. Read by Codex and OpenCode; `.claude/skills/` symlinks them for Claude Code |
| `INSTANCE.md` | Notes about your installation. Yours to edit; the template never changes it |

The snapshot lives in `config/` rather than at the repository root so the
importer can replace it wholesale without touching scripts or docs.

## What is captured

Only allowlisted paths. Anything else in `/config` is ignored and listed in the
importer's output so new files can be reviewed and added deliberately.

- The YAML entry points in `import-allowlist.toml` (by default
  `configuration.yaml`, `automations.yaml`, `scripts.yaml`, `scenes.yaml`) and
  every file or directory they reach through `!include` / `!include_dir_*`
  (recursively), plus `packages/` and `blueprints/`. `!secret` references are
  kept; `secrets.yaml` is never read.
- `custom_components/*/manifest.json`, reduced to domain, name, version, and
  source links. No integration code.
- `.storage` device, entity, area, floor, and label registries; UI helpers
  (`input_*`, `counter`, `timer`, `schedule`); dashboards (`lovelace*`). JSON is
  pretty-printed with sorted keys, volatile fields are dropped, and registry
  lists (including the device registry's `child_devices`) are sorted by ID.
  The registries' `deleted_devices` and
  `deleted_entities` lists are dropped: HA purges them on its own schedule,
  so they would churn without any configuration change.
- `.storage/core.config_entries` as a summary only
  (`core.config_entries.summary.json`: entry ID, domain, title, source,
  disabled state). The full file holds credentials and OAuth tokens.
- With `--esphome` only: ESPHome device configurations, `esphome/*.yaml` and
  YAML in its subdirectories (shared packages), as they are. Skipped:
  `esphome/secrets.yaml`, the `esphome/.esphome/` build directory (compiled
  firmware and device state), other hidden directories, and `esphome/archive/`
  (configs of devices deleted in the ESPHome dashboard). See
  [ESPHome](#esphome).

Never captured: `secrets.yaml`, `.storage/auth*`, `.storage/onboarding`,
`.storage/core.config`, the recorder database, logs, `.cloud/`, `tts/`, `www/`,
`deps/`, and add-on configuration.

The recorder database (`home-assistant_v2.db`) itself is never copied into
the repository. Runtime statistics read it from the importer's temporary
directory and commit only aggregates (per-entity and per-automation counts)
under `stats/`; see [Runtime statistics](#runtime-statistics).

To capture more, add the path to `import-allowlist.toml` **and** a matching
re-include line to `.gitignore`. Open the file in a real backup first and
check what it holds.

## Setup

Python 3.11 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -r scripts/requirements.txt
```

`securetar` is needed only for encrypted backups, which is what HA produces
when a backup encryption key is set.

## Importing a backup

1. In HA, download a backup from **Settings → System → Backups**. It must
   include Home Assistant (the core configuration). Keep it outside this
   repository.
2. Run the importer. It prompts for the backup encryption key without echoing
   it. The key is never accepted as a command-line argument.

   ```sh
   .venv/bin/python scripts/import-backup.py ~/Downloads/<backup>.tar
   ```

   To read the key from a password manager CLI instead of typing it, pipe it
   in with `--key-stdin`, for example with Bitwarden:

   ```sh
   bw get password "<vault item name>" | .venv/bin/python scripts/import-backup.py --key-stdin ~/Downloads/<backup>.tar
   ```

3. Run the audits (see [Audits](#audits)).
4. Review `git status` and `git diff`, then commit. Put the backup date and HA
   version (printed by the importer) in the commit message. The
   `review-import` agent skill does this review, step 3, and a summary of
   what changed in one request.

The importer builds the new tree in a temporary directory and replaces
`config/` only if the archive layout is recognized and the sensitive-value scan
passes. It never extracts archive members to disk by their archive paths.

### Sensitive-value scan

Captured files are scanned for:

- `webhook_id` values. A webhook ID is a bearer credential for anyone who can
  reach `/api/webhook/`. Fix it in HA by moving the ID to `!secret`, or run the
  importer with `--redact-webhook-ids` to replace each ID with a stable
  placeholder derived from a hash of the ID. A short, guessable ID can be
  recovered from its hash, so prefer long random IDs.
- Literal `token`, `api_key`, `password`, `client_secret`, and similar keys,
  and `Authorization: Bearer|Basic` headers, that are not `!secret` references
  or templates.
- URLs that carry their own credential: Discord, Slack, Teams, and Telegram
  webhook/bot URLs, `user:password@` URLs, and query strings with `token=`,
  `key=`, `sig=`, and similar. Move these to `!secret` in HA.
- Numeric `latitude` / `longitude` values.
- Literal lock and alarm codes (`code`, `pin`, `passcode`, `arm_code`, and
  similar keys) that are not `!secret` or templates.
- In `esphome/` only: any key whose name ends in `password`, `key`, `secret`,
  `token`, or `psk` (the API encryption `key:`, `ota_password` and
  `wifi_password` substitutions, and so on) with a literal value. A value that
  is wholly one substitution reference, such as `${wifi_password}`, is
  accepted; the substitution's definition is scanned in its place. A `pin:`
  value that names a GPIO (`GPIO12`, `D5`, `A0`, or a one- or two-digit
  number) is accepted too; any other literal `pin:` is still a finding.

Findings print as `file:line: kind`, without the value. The import fails if
any finding is unresolved.

### Always redacted

Personal identifiers with no audit value are replaced in every output file:

- Email addresses become `redacted-<hash>@redacted.invalid`. The hash is
  stable, so the same address still matches across files and imports.
- `serial_number` values and inline `s/n: …` / `serial: …` values become
  `REDACTED`.

MAC addresses and LAN IPs are kept on purpose: network inventory and IP
audits need them. This is one more reason to keep the repository private.

### gitleaks

`.gitleaks.toml` extends gitleaks' default rules with Discord webhook and
`user:password@` URL rules. It runs as a pre-commit hook and in CI
(`.github/workflows/gitleaks.yml`) over full history.

```sh
brew install pre-commit gitleaks   # or your platform's package manager
pre-commit install
gitleaks dir config --config .gitleaks.toml --redact --verbose
```

If the first `gitleaks dir` run flags registry IDs as generic secrets, add a
narrow `[[allowlists]]` entry for that rule and path rather than excluding the
file.

## Audits

Audit scripts read only `config/` and write Markdown reports to `reports/`.
Run them after each import and commit the reports with the snapshot, so a
report's diff shows what the import fixed or broke.

```sh
.venv/bin/python scripts/audit-inventory.py
.venv/bin/python scripts/audit-dead-references.py
.venv/bin/python scripts/audit-orphans.py
.venv/bin/python scripts/audit-duplicates.py
.venv/bin/python scripts/audit-literal-ips.py
```

The audits read the device registry's `devices` and, from Home Assistant
2026.12, its `child_devices`: switch ports, firewall policies, and similar
sub-devices (UniFi uses them) that hold entities for a parent device. A
child keeps its own name, area, and disabled state, and takes manufacturer,
model, and integration from `parent_device_id`. Child devices are not
counted or listed as devices; their entities count toward the parent, and
an entity or reference that names a child resolves to it. Older snapshots
have no `child_devices` key, which is read as an empty list. The runtime
statistics resolve child devices the same way.

- **Inventory** (`reports/inventory.md`): what the snapshot contains, with
  no findings. Integrations (config entries) with their device and entity
  counts, areas, devices by area with entity counts (a parent's count
  includes its child devices' entities), entities by domain,
  helpers (UI helpers and derived entities such as template, min/max, and
  utility meter) with how many things use each, dashboards, and every
  automation, script, and scene with its triggers, the actions it calls,
  and the entities and devices it references.
- **Dead references** (`reports/dead-references.md`): entity, device, and
  area references in automations, scripts, scenes, templates, and dashboards
  that are missing from the registries or disabled there. A string in a
  template that names an entity action, such as `'cover.open_cover'` picked
  in `variables:` for a templated `action:`, is read as an action, not an
  entity, unless the registry has an entity by that ID. Device triggers,
  conditions, and actions name their entity by registry ID (32 hex
  characters) rather than entity ID; these are resolved through the entity
  registry, and an ID that matches no entry is its own finding. A device ID,
  in a reference or in an entity's registry entry, may name a device or a
  child device; one that names neither is a finding. Also actions
  (`action:` / `service:` / `perform_action:`) that nothing provides: phone
  notify actions with no matching `mobile_app` device, scripts and
  `rest_command`s that do not exist, and domains with no loaded integration.
  `--check` exits 1 if any are found.
- **Orphans** (`reports/orphans.md`): the reverse. Registry entries whose
  YAML or `.storage` source is gone (deleted automations, scripts, and
  helpers; removed or commented-out YAML platforms; energy cost sensors
  whose metered entity was removed), helpers, scripts, and scenes nothing
  uses, disabled integrations, user-disabled entities and devices, empty
  devices and areas, child devices with no entities, and child devices
  whose `parent_device_id` is not in the registry. Cleanup candidates, not
  faults. `--check` exits 1
  if stale registry entries are found.
- **Duplicates and overlaps** (`reports/duplicates.md`): automations,
  scripts, and YAML-defined entities whose definitions are identical apart
  from labels (alias, name, ID, description, icon); old and new syntax
  (`service:`/`action:`, `platform:`/`trigger:`, singular/plural keys),
  empty `data: {}`, registry IDs, and reflowed templates compare equal.
  Then the overlaps: trigger sources (entity, device event, time, event)
  that more than one automation fires on, entities, devices, and areas that
  more than one automation or script acts on, and identical steps with
  `data:` repeated across them. Disabled triggers and steps are skipped.
  Blueprint uses and derived helpers set up in the UI (min/max, utility
  meter, UI templates) are listed but not compared: their definitions are
  in the blueprint or in `core.config_entries`, which is captured only as a
  summary. `--check` exits 1 if identical items are found.
- **Literal IPs** (`reports/literal-ips.md`): hard-coded IPv4 addresses,
  useful before a re-addressing or VLAN change. Scans the top-level YAML
  files, dashboards, device and child device registry entries (configuration
  URLs, names), integration titles, and
  ESPHome node configs (static IPs, gateways, `use_address`). One row per
  address with the HA device it belongs to, then a table per source.
  Integration host settings are not captured, so an integration set up by IP
  shows only if its title names the address. `--reservations PATH` takes a
  YAML file of DHCP reservations kept elsewhere (format in the script's
  docstring) and adds a *Reservation* column (hostname, flagged when the
  reserved MAC differs from the HA device's). It is the only audit input
  outside `config/`; without it the report says the check was not run.

## Runtime statistics

Optional. Stage A writes two reports from the recorder database in the
backup: `stats/automation-activity.md` (runs per automation and script,
runs/day, last run date, on/off, the ones that did not run) and
`stats/recorder-volume.md` (state rows by domain, concentration, top 50
entities with attribute-only rows and long-term statistics). The design,
including the privacy rules, is
[docs/runtime-stats-stage-a.md](docs/runtime-stats-stage-a.md).

```sh
.venv/bin/python scripts/import-backup.py --stats ~/Downloads/<backup>.tar
```

- Off by default: without `--stats` the importer does not extract the
  database. With it, the database (often several GB) is copied into the
  importer's temporary directory, so that directory's file system needs the
  space. Set `TMPDIR` to a disk-backed directory outside the checkout if
  `/tmp` is a small tmpfs.
- Stats run only after the config import succeeded. No database, an
  unsupported recorder schema (see `SUPPORTED_SCHEMA_VERSIONS` in
  `scripts/runtime_stats.py`), or a sensitive-value scan finding in a report
  skips the statistics with a warning; the import still exits 0 and existing
  `stats/` files are left as they were.
- Presence: `person`, `device_tracker`, and `zone` entities, and entities of
  the `proximity` and `mobile_app` integrations, appear only as one combined
  line. Automations linked to presence (see the design), the scripts they
  call, and any automation the rule cannot resolve get no runs,
  dates, state, or row counts; they are listed by name as suppressed.
- Review `git diff -- stats/` before committing, and commit `stats/` in the
  same commit as the `config/` it was built from. `stats/` changes on every
  import.
- A new recorder schema version needs a deliberate check: compare every table
  and column the queries use against the new schema before adding the version
  to `SUPPORTED_SCHEMA_VERSIONS`.

## ESPHome

ESPHome device configurations are captured only when asked for:

```sh
.venv/bin/python scripts/import-backup.py --esphome ~/Downloads/<backup>.tar
```

- Opt-in because ESPHome YAML often holds Wi-Fi passwords, OTA passwords, and
  API encryption keys inline. With hardcoded values the scan fails the import
  and lists each `file:line`; move the values to `esphome/secrets.yaml` in the
  ESPHome dashboard and take a new backup.
- `config/` is replaced wholesale, so once ESPHome is captured, pass
  `--esphome` on every import, or the next import deletes `config/esphome/`.
- The files are kept as they are, for review and for comparing devices that
  should share a configuration. Only the literal-IP audit reads them.
- The backup includes them only if the ESPHome add-on keeps its configs in
  `/config/esphome` (its default). The importer warns if `--esphome` finds
  none.

## Tests

Synthetic only: config files, recorder databases, and unprotected backup
archives are built in temporary directories. No test reads `config/`,
`stats/`, or a real backup.

```sh
.venv/bin/python -m unittest discover -s tests
```

- `tests/test_import_backup.py`: the importer. Each sensitive-value scan kind
  and the values it must let through, webhook-ID redaction, email and serial
  redaction, the allowlist and never-captured paths, `!include` resolution
  and escapes, normalization, and `run()` end to end: only allowlisted files
  written, a re-import with only volatile changes is byte-identical, and a
  scan finding, an `!include` escape, or an unrecognized layout leaves
  `config/` as it was.
- `tests/test_runtime_stats.py`: the runtime statistics and
  `import-backup.py --stats`.
- `tests/test_audits.py`: `snapshot.py` and the five audits, against a small
  synthetic snapshot with registries, helpers, and dashboards.
  `snapshot.REPO`, `CONFIG`, and `STORAGE` are patched to the temporary
  directory, so the tests never read `config/` or write `reports/`.

The `tests` workflow (`.github/workflows/tests.yml`) runs them on every pull
request and push to `main`, in a `python:3.13-slim` container on the same
runner as `gitleaks`. Credential-shaped fixtures are built by string
concatenation so `gitleaks` does not match them in the test source; keep new
ones that way rather than allowlisting the tests directory.

## Working with an agent

Point your agent at the repository and ask it to work from the reports, for
example: "Read `reports/orphans.md` and propose a PR removing helpers nothing
uses." Agents that read `AGENTS.md` (or `CLAUDE.md`) pick up the rules
automatically. Fill in `INSTANCE.md` so they know your conventions and
which findings are expected.

## Proposing changes

`config/` is a snapshot, not a deployment source. To propose a consolidation:

1. Edit the snapshot on a branch and open a PR that says what changes in HA
   behavior and how to verify it. Keep each PR small and of one kind.
2. The operator applies it in HA (automation editor YAML view, or the UI for
   helpers, areas, and entities).
3. Take a new backup, re-import, and confirm the diff matches the PR before
   merging.

## Updating from the template

A repository created with **Use this template** starts with a fresh history,
and a fork of a public repository cannot be private, so neither keeps you up
to date automatically. Instead, add the template as a second remote and merge
from it.

One-time setup, in your repository:

```sh
git remote add template https://github.com/<owner>/<template-repo>.git
git remote set-url --push template DISABLED   # never push your snapshot to it
git fetch template
git merge --allow-unrelated-histories template/main
```

The first merge joins the two histories. Resolve conflicts by taking the
template's version of template files (`scripts/`, `tests/`, `docs/`,
`AGENTS.md`, `README.md`, `.github/`, `.gitleaks.toml`, `.agents/skills/`,
`.claude/skills/`) and keeping yours for `INSTANCE.md`,
`import-allowlist.toml`, `.gitignore` re-includes you added, `config/`,
`reports/`, and `stats/`.

After that, each update is an ordinary merge:

```sh
git fetch template
git merge template/main
```

Then re-run the importer and audits, since script changes can change the
output. Commit the regenerated `config/`, `reports/`, and `stats/` separately from the
merge so the diff shows what the new scripts changed.

Keep customizations out of template files where you can (`INSTANCE.md` and
`import-allowlist.toml` exist for this), and merges stay conflict-free.
