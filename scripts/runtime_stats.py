#!/usr/bin/env python3
"""Runtime statistics, stage A, from a Home Assistant recorder database.

Writes two aggregate reports, stats/automation-activity.md and
stats/recorder-volume.md, from the recorder database (home-assistant_v2.db)
in a backup. The design is docs/runtime-stats-stage-a.md.

The importer runs this after a successful import when given --stats:

    .venv/bin/python scripts/import-backup.py --stats ~/Downloads/<backup>.tar

It opens the database read-only, from the importer's temporary directory,
and reads the registry, automations.yaml, scripts.yaml and blueprints from the
snapshot the import just wrote. The reports hold entity IDs, aliases,
integration names, counts and UTC dates only: no state values, attributes,
event payloads, context or user IDs, nothing finer than a day, and no row for
presence entities or presence-linked automations and scripts.

Running this module directly (--database) is for tests only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshot  # noqa: E402  (shared YAML node helpers)

SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS.parent
DEFAULT_STATS_DIR = REPO_ROOT / "stats"

DB_NAME = "home-assistant_v2.db"
DB_MEMBERS = (DB_NAME, f"{DB_NAME}-wal")  # -shm is rebuilt by SQLite

# Schema versions the queries were checked against. Supporting a new one is a
# deliberate change: check every queried table and column against the new schema.
SUPPORTED_SCHEMA_VERSIONS = frozenset({53})

EXCLUDED_DOMAINS = frozenset({"person", "device_tracker", "zone"})
# Integrations whose entities are presence by another name.
PRESENCE_PLATFORMS = frozenset({"proximity", "mobile_app"})

TOP_ENTITIES = 50
CONCENTRATION = (0.01, 0.05, 0.10)

ACTIVITY_REPORT = "automation-activity.md"
VOLUME_REPORT = "recorder-volume.md"
WINDOW_LINE_RE = re.compile(r"^- Window: (\d{4}-\d{2}-\d{2}) to (\d{4}-\d{2}-\d{2})", re.MULTILINE)
STANDARD_TAG_PREFIX = "tag:yaml.org,2002:"


class StatsSkipped(Exception):
    """Stats cannot be produced from this database; the import still stands."""


# --- Database ---------------------------------------------------------------


def connect(db: Path) -> sqlite3.Connection:
    wal = db.with_name(db.name + "-wal")
    if wal.exists():
        # A read-only open cannot replay a WAL without its -shm file. The
        # database is a throwaway copy in a temporary directory; query_only
        # stops writes through this connection.
        conn = sqlite3.connect(db)
    else:
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def schema_version(conn) -> int | None:
    if "schema_changes" not in tables(conn):
        return None
    return conn.execute("SELECT MAX(schema_version) FROM schema_changes").fetchone()[0]


@dataclass
class Window:
    lo: float
    hi: float

    @property
    def days(self) -> float:
        # A window shorter than a day still counts as one, so rates stay sane.
        return max((self.hi - self.lo) / 86400, 1.0)

    @property
    def first(self) -> date:
        return day(self.lo)

    @property
    def last(self) -> date:
        return day(self.hi)


def day(ts: float) -> date:
    return datetime.fromtimestamp(ts, tz=timezone.utc).date()


def window(conn) -> Window:
    lo1, hi1 = conn.execute("SELECT MIN(last_updated_ts), MAX(last_updated_ts) FROM states").fetchone()
    lo2, hi2 = conn.execute("SELECT MIN(time_fired_ts), MAX(time_fired_ts) FROM events").fetchone()
    los = [v for v in (lo1, lo2) if v is not None]
    his = [v for v in (hi1, hi2) if v is not None]
    if not los or not his:
        raise StatsSkipped("the recorder database has no states or events")
    return Window(min(los), max(his))


@dataclass
class Runs:
    count: Counter = field(default_factory=Counter)
    last: dict[str, float] = field(default_factory=dict)
    unattributed: int = 0


def runs_by_entity(conn, event_type: str) -> Runs:
    """Count events of one type per entity_id in their event data."""
    runs = Runs()
    row = conn.execute("SELECT event_type_id FROM event_types WHERE event_type = ?", (event_type,)).fetchone()
    if row is None:
        return runs
    for data, fired in conn.execute(
        """
        SELECT d.shared_data, e.time_fired_ts
        FROM events e LEFT JOIN event_data d ON d.data_id = e.data_id
        WHERE e.event_type_id = ?
        """,
        (row[0],),
    ):
        entity_id = None
        if data:
            try:
                entity_id = json.loads(data).get("entity_id")
            except (ValueError, AttributeError):
                entity_id = None
        if not isinstance(entity_id, str):
            runs.unattributed += 1
            continue
        runs.count[entity_id] += 1
        if fired is not None and fired > runs.last.get(entity_id, float("-inf")):
            runs.last[entity_id] = fired
    return runs


def latest_states(conn, prefix: str) -> dict[str, str]:
    """Latest recorded state per entity whose ID starts with prefix."""
    # SQLite returns the bare column from the row that holds MAX().
    rows = conn.execute(
        """
        SELECT m.entity_id, s.state, MAX(s.last_updated_ts)
        FROM states s JOIN states_meta m ON m.metadata_id = s.metadata_id
        WHERE m.entity_id LIKE ? ESCAPE '\\'
        GROUP BY s.metadata_id
        """,
        (prefix.replace("_", "\\_") + "%",),
    )
    return {entity_id: state for entity_id, state, _ in rows}


@dataclass
class EntityVolume:
    entity_id: str
    rows: int
    attribute_only: int

    @property
    def domain(self) -> str:
        return self.entity_id.split(".", 1)[0]


def entity_volume(conn) -> list[EntityVolume]:
    counts = {
        metadata_id: (rows, attr_only)
        for metadata_id, rows, attr_only in conn.execute(
            """
            SELECT metadata_id, COUNT(*), SUM(last_changed_ts IS NOT NULL)
            FROM states GROUP BY metadata_id
            """
        )
    }
    out = []
    for metadata_id, entity_id in conn.execute("SELECT metadata_id, entity_id FROM states_meta"):
        rows, attr_only = counts.get(metadata_id, (0, 0))
        out.append(EntityVolume(entity_id, rows, attr_only or 0))
    return out


def long_term_statistic_ids(conn) -> set[str]:
    if "statistics_meta" not in tables(conn):
        return set()
    return {r[0] for r in conn.execute("SELECT statistic_id FROM statistics_meta")}


# --- Snapshot ---------------------------------------------------------------


@dataclass
class Snapshot:
    """The parts of the fresh config/ tree the reports need."""

    config: Path
    entities: dict[str, dict]  # entity_id -> registry entry
    by_registry_id: dict[str, str]  # registry id -> entity_id
    devices: dict[str, dict]  # devices and child devices, by id
    automations: dict[str, yaml.Node]  # automations.yaml id -> node
    scripts: dict[str, yaml.Node]  # scripts.yaml key -> node
    blueprint_cache: dict[tuple[str, str], yaml.Node | None] = field(default_factory=dict)

    @classmethod
    def load(cls, config: Path) -> Snapshot:
        storage = config / ".storage"
        entities = {e["entity_id"]: e for e in _storage(storage, "core.entity_registry").get("entities", [])}
        device_data = _storage(storage, "core.device_registry")
        devices = {d["id"]: d for d in device_data.get("devices", [])}
        # Child devices (HA 2026.12+) too, so an entity on a switch port
        # resolves for area and label targets.
        devices.update(snapshot.resolve_child_devices(devices, device_data.get("child_devices") or []))
        automations: dict[str, yaml.Node] = {}
        root = _compose(config / "automations.yaml")
        if isinstance(root, yaml.SequenceNode):
            for item in root.value:
                auto_id = snapshot.scalar_value(snapshot.node_get(item, "id"))
                if auto_id is not None:
                    automations[auto_id] = item
        scripts: dict[str, yaml.Node] = {}
        root = _compose(config / "scripts.yaml")
        if isinstance(root, yaml.MappingNode):
            for k, v in root.value:
                if isinstance(k, yaml.ScalarNode):
                    scripts[k.value] = v
        return cls(
            config=config,
            entities=entities,
            by_registry_id={e["id"]: eid for eid, e in entities.items() if "id" in e},
            devices=devices,
            automations=automations,
            scripts=scripts,
        )

    def registry_ids(self, domain: str) -> list[str]:
        return sorted(eid for eid in self.entities if eid.startswith(domain + "."))

    def config_node(self, entity_id: str) -> yaml.Node | None:
        entry = self.entities.get(entity_id)
        unique_id = entry.get("unique_id") if entry else None
        if entity_id.startswith("automation."):
            return self.automations.get(unique_id) if unique_id else None
        if entity_id.startswith("script."):
            key = unique_id or entity_id.split(".", 1)[1]
            return self.scripts.get(key)
        return None

    def alias(self, entity_id: str) -> str:
        node = self.config_node(entity_id)
        value = snapshot.scalar_value(snapshot.node_get(node, "alias")) if node is not None else None
        if value:
            return value
        entry = self.entities.get(entity_id) or {}
        return entry.get("name") or entry.get("original_name") or ""

    def blueprint(self, kind: str, path: str) -> yaml.Node | None:
        key = (kind, path)
        if key not in self.blueprint_cache:
            file = (self.config / "blueprints" / kind / path).resolve()
            base = (self.config / "blueprints" / kind).resolve()
            node = None
            if file.is_relative_to(base) and file.is_file():
                node = _compose(file)
            self.blueprint_cache[key] = node
        return self.blueprint_cache[key]


def _storage(storage: Path, name: str) -> dict:
    path = storage / name
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("data", {})


def _compose(path: Path):
    if not path.is_file():
        return None
    return snapshot.compose(path)


# --- Presence rule ----------------------------------------------------------
#
# docs/runtime-stats-stage-a.md, "Presence-linked automations and scripts".
# An automation is presence-linked if any trigger or condition, including
# disabled and nested ones, references a presence entity, a presence trigger
# or condition type, a device_tracker device trigger, or a proximity or
# mobile_app entity. Anything that cannot be resolved counts as
# presence-linked (fail closed).

TRIGGER_KEYS = ("triggers", "trigger")
CONDITION_KEYS = ("conditions", "condition")
ACTION_KEYS = ("actions", "action", "sequence")
TYPE_KEYS = frozenset({"trigger", "platform", "condition"})
TARGET_KEYS = frozenset({"area_id", "device_id", "floor_id", "label_id"})
CALL_RE = re.compile(r"(?<![\w.])((?:script|automation)\.[a-z0-9_]+)")


@dataclass
class Verdict:
    linked: bool = False
    reasons: list[str] = field(default_factory=list)

    def flag(self, reason: str) -> None:
        self.linked = True
        if reason not in self.reasons:
            self.reasons.append(reason)


class Resolver:
    def __init__(self, snap: Snapshot):
        self.snap = snap

    # Values -------------------------------------------------------------

    def resolved_scalars(self, node, inputs: dict | None, blueprint_inputs, verdict: Verdict) -> Iterator[snapshot.Scalar]:
        """Scalars under node, with !input replaced by the use's input value."""
        for s in snapshot.iter_scalars(node, "", ()):
            if s.tag == "!input":
                if inputs is None:
                    verdict.flag("unresolved !input")
                    continue
                value = self.input_value(s.value, inputs, blueprint_inputs)
                if value is None:
                    verdict.flag(f"blueprint input {s.value!r} has no value")
                    continue
                # Keep the key the !input sat under, so entity_id/device_id
                # rules still apply to the substituted value.
                for inner in snapshot.iter_scalars(value, "", ()):
                    yield snapshot.Scalar("", 0, s.path + inner.path, inner.value, inner.tag, inner.is_key)
            elif not s.is_key and not s.tag.startswith(STANDARD_TAG_PREFIX) and s.tag != "?":
                verdict.flag(f"unresolvable tag {s.tag}")
            else:
                yield s

    def input_value(self, name: str, inputs: dict, blueprint_inputs):
        if name in inputs:
            return inputs[name]
        default = _find_input_default(blueprint_inputs, name)
        return default

    # Entities -----------------------------------------------------------

    def check_entity(self, entity_id: str, verdict: Verdict) -> None:
        domain = entity_id.split(".", 1)[0]
        if domain in EXCLUDED_DOMAINS:
            verdict.flag(f"{domain} entity")
            return
        platform = (self.snap.entities.get(entity_id) or {}).get("platform")
        if platform in PRESENCE_PLATFORMS:
            verdict.flag(f"{platform} entity")

    def target_entities(self, key: str, value: str) -> Iterable[str]:
        snap = self.snap
        if key == "device_id":
            return [eid for eid, e in snap.entities.items() if e.get("device_id") == value]
        if key == "area_id":
            return self._area_entities({value})
        if key == "floor_id":
            areas = self._areas_on_floor(value)
            return self._area_entities(areas)
        if key == "label_id":
            out = [eid for eid, e in snap.entities.items() if value in (e.get("labels") or [])]
            devices = {d for d, dev in snap.devices.items() if value in (dev.get("labels") or [])}
            out += [eid for eid, e in snap.entities.items() if e.get("device_id") in devices]
            return out
        return []

    def _area_entities(self, areas: set[str]) -> list[str]:
        out = []
        for eid, e in self.snap.entities.items():
            area = e.get("area_id")
            if area is None and e.get("device_id"):
                area = (self.snap.devices.get(e["device_id"]) or {}).get("area_id")
            if area in areas:
                out.append(eid)
        return out

    def _areas_on_floor(self, floor: str) -> set[str]:
        path = self.snap.config / ".storage" / "core.area_registry"
        areas = _storage(path.parent, path.name).get("areas", [])
        return {a["id"] for a in areas if a.get("floor_id") == floor}

    # Rule ---------------------------------------------------------------

    def check_scalars(self, scalars: Iterable[snapshot.Scalar], verdict: Verdict) -> None:
        for s in scalars:
            if s.is_key:
                continue
            value = s.value
            key = s.key
            if snapshot._is_template(value):
                verdict.flag("template")
                continue
            if key in TYPE_KEYS:
                domain = value.split(".", 1)[0]
                if value == "zone" or domain in EXCLUDED_DOMAINS:
                    verdict.flag(f"{value} {key}")
                continue
            if key == "domain":
                if value in EXCLUDED_DOMAINS or value in PRESENCE_PLATFORMS:
                    verdict.flag(f"{value} device {s.path[0] if s.path else ''}".strip())
                continue
            if key in TARGET_KEYS:
                for eid in self.target_entities(key, value):
                    self.check_entity(eid, verdict)
                continue
            if key == "entity_id" and snapshot.DEVICE_ID_RE.match(value):
                # Device triggers and conditions name entities by registry ID.
                eid = self.snap.by_registry_id.get(value)
                if eid is None:
                    verdict.flag("unknown entity registry ID")
                else:
                    self.check_entity(eid, verdict)
                continue
            for eid in snapshot.ENTITY_IN_TEXT_RE.findall(value):
                self.check_entity(eid, verdict)

    def calls_resolvable(self, node, kind: str) -> bool:
        """Whether the scripts an item calls can be read from the snapshot."""
        if node is None:
            return False
        use = snapshot.node_get(node, "use_blueprint")
        if use is None:
            return True
        path = snapshot.scalar_value(snapshot.node_get(use, "path"))
        return bool(path) and self.snap.blueprint(kind, path) is not None

    def item_parts(self, node, kind: str, verdict: Verdict):
        """(trigger/condition scalars, action scalars) for an automation or script."""
        use = snapshot.node_get(node, "use_blueprint")
        if use is None:
            tc = [snapshot.node_get(node, k) for k in TRIGGER_KEYS + CONDITION_KEYS]
            acts = [snapshot.node_get(node, k) for k in ACTION_KEYS]
            return (
                [s for n in tc for s in self.resolved_scalars(n, None, None, verdict)],
                [s for n in acts for s in self.resolved_scalars(n, None, None, verdict)],
            )
        path = snapshot.scalar_value(snapshot.node_get(use, "path"))
        bp = self.snap.blueprint(kind, path) if path else None
        if bp is None:
            verdict.flag("blueprint not found")
            return [], []
        inputs = _mapping(snapshot.node_get(use, "input"))
        bp_inputs = snapshot.node_get(bp, "blueprint", "input")
        tc_nodes = [snapshot.node_get(bp, k) for k in TRIGGER_KEYS + CONDITION_KEYS]
        act_nodes = [snapshot.node_get(bp, k) for k in ACTION_KEYS]
        # Blueprint variables feed templates; a template in a trigger or
        # condition already fails closed, so variables need no separate rule.
        tc = [s for n in tc_nodes for s in self.resolved_scalars(n, inputs, bp_inputs, verdict)]
        acts = [s for n in act_nodes for s in self.resolved_scalars(n, inputs, bp_inputs, verdict)]
        # Inputs may name scripts the blueprint calls through a template.
        acts += [s for v in inputs.values() for s in snapshot.iter_scalars(v, "", ())]
        return tc, acts


def _mapping(node) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        return {}
    return {k.value: v for k, v in node.value if isinstance(k, yaml.ScalarNode)}


def _find_input_default(bp_inputs, name: str):
    """The default of a blueprint input, looking inside input sections."""
    for key, spec in _mapping(bp_inputs).items():
        spec_map = _mapping(spec)
        if key == name:
            return spec_map.get("default")
        if "input" in spec_map:  # a section
            found = _find_input_default(spec_map["input"], name)
            if found is not None:
                return found
    return None


@dataclass
class Presence:
    automations: dict[str, Verdict]  # registry automation -> verdict
    scripts: dict[str, Verdict]  # registry script -> verdict

    def linked(self, entity_id: str) -> bool:
        verdict = self.automations.get(entity_id) or self.scripts.get(entity_id)
        return verdict is None or verdict.linked


def classify(snap: Snapshot) -> Presence:
    resolver = Resolver(snap)
    automations: dict[str, Verdict] = {}
    scripts: dict[str, Verdict] = {}
    calls: dict[str, set[str]] = {}
    # Items whose calls cannot be read (no config, or a missing blueprint).
    # Once one of them is linked, any script may be its callee.
    unknown_calls: set[str] = set()

    for eid in snap.registry_ids("automation"):
        verdict = Verdict()
        node = snap.config_node(eid)
        if not resolver.calls_resolvable(node, "automation"):
            unknown_calls.add(eid)
        if node is None:
            verdict.flag("not found in automations.yaml")
            calls[eid] = set()
        else:
            tc, acts = resolver.item_parts(node, "automation", verdict)
            resolver.check_scalars(tc, verdict)
            calls[eid] = _calls(acts)
        automations[eid] = verdict

    for eid in snap.registry_ids("script"):
        verdict = Verdict()
        node = snap.config_node(eid)
        if not resolver.calls_resolvable(node, "script"):
            unknown_calls.add(eid)
        if node is None:
            calls[eid] = set()
        else:
            # Scripts are linked only through their callers; their own
            # resolution problems matter only once a caller is linked.
            _, acts = resolver.item_parts(node, "script", Verdict())
            calls[eid] = _calls(acts)
        scripts[eid] = verdict

    # Scripts and automations called by a linked item are linked, followed
    # through scripts calling scripts and automation.trigger.
    queue = [eid for eid, v in automations.items() if v.linked]
    seen = set(queue)
    while queue:
        caller = queue.pop()
        kind = caller.split(".", 1)[0]
        if caller in unknown_calls:
            # Fail closed: its callees cannot be read, so every script is
            # treated as called by it.
            callees = [(eid, f"may be called by unresolved presence-linked {kind}") for eid in scripts]
        else:
            callees = []
        callees += [(eid, f"called by presence-linked {kind}") for eid in calls.get(caller, ())]
        for callee, reason in callees:
            target = automations.get(callee) or scripts.get(callee)
            if target is None:
                continue
            target.flag(reason)
            if callee not in seen:
                seen.add(callee)
                queue.append(callee)
    return Presence(automations, scripts)


def _calls(scalars: Iterable[snapshot.Scalar]) -> set[str]:
    out = set()
    for s in scalars:
        if not s.is_key:
            out.update(CALL_RE.findall(s.value))
    return out


# --- Reports ----------------------------------------------------------------


def md(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def pct(part: float, whole: float) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "-"


def ha_version(metadata: dict) -> str:
    ha = metadata.get("homeassistant")
    version = ha.get("version") if isinstance(ha, dict) else ha
    return str(version or "unknown")


def header(title: str, metadata: dict, schema: int, win: Window, previous: tuple[date, date] | None) -> list[str]:
    backup_day = str(metadata.get("date") or "")[:10] or "unknown"
    lines = [
        f"# {title}",
        "",
        "Generated by `scripts/import-backup.py --stats` from the recorder database in",
        "the backup. Do not edit by hand; it is replaced on each import with `--stats`.",
        "Design: `docs/runtime-stats-stage-a.md`.",
        "",
        f"- Backup: {backup_day}, Home Assistant {ha_version(metadata)}",
        f"- Recorder schema: {schema}",
        f"- Window: {win.first.isoformat()} to {win.last.isoformat()} ({win.days:.1f} days, UTC)",
        "",
        "Every number covers this window only; there are no running totals. The",
        "series over time is this file's Git history.",
    ]
    if previous is not None:
        _, prev_last = previous
        if (win.first - prev_last).days > 1:
            lines += [
                "",
                f"**Gap:** the previous report ended {prev_last.isoformat()}; nothing between then",
                f"and {win.first.isoformat()} is covered by any report.",
            ]
    return lines


def previous_window(path: Path) -> tuple[date, date] | None:
    if not path.is_file():
        return None
    m = WINDOW_LINE_RE.search(path.read_text(encoding="utf-8"))
    if not m:
        return None
    return date.fromisoformat(m[1]), date.fromisoformat(m[2])


def activity_report(snap, presence, auto_runs: Runs, script_runs: Runs, states: dict[str, str], win: Window, head: list[str]) -> str:
    registry = snap.registry_ids("automation")
    shown = [eid for eid in registry if not presence.linked(eid)]
    hidden = [eid for eid in registry if presence.linked(eid)]

    def state_of(eid: str) -> str:
        value = states.get(eid)
        return value if value in ("on", "off") else "unknown"

    def last_run(eid: str, runs: Runs) -> str:
        ts = runs.last.get(eid)
        return day(ts).isoformat() if ts is not None else "-"

    ran = [eid for eid in shown if auto_runs.count[eid]]
    idle = [eid for eid in shown if not auto_runs.count[eid]]
    off = [eid for eid in shown if state_of(eid) == "off"]
    unknown = [eid for eid in shown if state_of(eid) == "unknown"]
    db_only = sorted(eid for eid in auto_runs.count if eid not in snap.entities)

    lines = head + [
        "",
        "A run is one `automation_triggered` event: the automation's conditions",
        "passed and its actions started. Triggers that failed their conditions are",
        "not recorded and cannot be counted. Dates are UTC days, so an evening run",
        "can show as the next day.",
        "",
        "## Summary",
        "",
        "| | Automations |",
        "| --- | ---: |",
        f"| In the registry | {len(registry)} |",
        f"| Presence-linked (suppressed, not counted below) | {len(hidden)} |",
        f"| Ran in the window | {len(ran)} |",
        f"| Did not run in the window | {len(idle)} |",
        f"| Turned off | {len(off)} |",
        f"| State unknown (no state row in the window) | {len(unknown)} |",
        f"| In the database but not the registry | {len(db_only)} |",
    ]
    if auto_runs.unattributed:
        lines.append(f"| `automation_triggered` events with no entity_id | {auto_runs.unattributed} |")

    lines += [
        "",
        "## Busiest",
        "",
        "Every automation not suppressed, most runs first. There is no threshold;",
        "the ranking is the finding.",
        "",
        "| Automation | Alias | Runs | Runs/day | Last run (UTC) | State |",
        "| --- | --- | ---: | ---: | --- | --- |",
    ]
    for eid in sorted(shown, key=lambda e: (-auto_runs.count[e], e)):
        n = auto_runs.count[eid]
        lines.append(
            f"| `{eid}` | {md(snap.alias(eid))} | {n} | {n / win.days:.2f} | {last_run(eid, auto_runs)} | {state_of(eid)} |"
        )

    idle_on = [eid for eid in idle if state_of(eid) != "off"]
    lines += [
        "",
        "## Did not run in the window (and are not off)",
        "",
        f"A {win.days:.0f}-day window misses seasonal and rare automations, so these are",
        "leads to check, not verdicts. A dead trigger entity is a common cause; see",
        "[dead references](../reports/dead-references.md). State `unknown` means the",
        "window has no state row for the automation, so it may be off.",
        "",
    ]
    if idle_on:
        lines += ["| Automation | Alias | State |", "| --- | --- | --- |"]
        lines += [f"| `{eid}` | {md(snap.alias(eid))} | {state_of(eid)} |" for eid in idle_on]
    else:
        lines.append("None.")

    lines += [
        "",
        "## Presence-linked (suppressed)",
        "",
        "These automations trigger or are conditioned on presence (people, device",
        "trackers, zones, proximity or phone sensors), are called by one that is, or",
        "could not be resolved. Their runs, dates and state are not reported, since",
        "they would show when people come and go. Rule: `docs/runtime-stats-stage-a.md`.",
        "",
    ]
    lines += [f"- `{eid}` {md(snap.alias(eid))}".rstrip() for eid in sorted(hidden)] or ["None."]

    lines += [
        "",
        "## In the database but not the registry",
        "",
        "Automations that ran in the window but are no longer in the registry, a",
        "sign of a rename or deletion inside the window.",
        "",
    ]
    lines += [f"- `{eid}`" for eid in db_only] or ["None."]

    scripts = snap.registry_ids("script")
    s_shown = [eid for eid in scripts if not presence.linked(eid)]
    s_hidden = [eid for eid in scripts if presence.linked(eid)]
    lines += [
        "",
        "## Scripts",
        "",
        "From `script_started` events. A run is one start, whether a person, an",
        "automation, or another script started it.",
        "",
        f"Scripts in the registry: {len(scripts)}; presence-linked (suppressed): {len(s_hidden)}.",
        "",
    ]
    if s_shown:
        lines += ["| Script | Alias | Runs | Runs/day | Last run (UTC) |", "| --- | --- | ---: | ---: | --- |"]
        for eid in sorted(s_shown, key=lambda e: (-script_runs.count[e], e)):
            n = script_runs.count[eid]
            lines.append(f"| `{eid}` | {md(snap.alias(eid))} | {n} | {n / win.days:.2f} | {last_run(eid, script_runs)} |")
    if s_hidden:
        lines += ["", "Suppressed (called by a presence-linked automation or script):", ""]
        lines += [f"- `{eid}` {md(snap.alias(eid))}".rstrip() for eid in sorted(s_hidden)]
    return "\n".join(lines) + "\n"


def is_presence_entity(snap, entity_id: str) -> bool:
    """An entity reported only in the combined presence line."""
    if entity_id.split(".", 1)[0] in EXCLUDED_DOMAINS:
        return True
    return (snap.entities.get(entity_id) or {}).get("platform") in PRESENCE_PLATFORMS


PRESENCE_LINE_LABEL = (
    f"{', '.join(sorted(EXCLUDED_DOMAINS))}; {' and '.join(sorted(PRESENCE_PLATFORMS))} entities"
    " (combined; not reported per entity)"
)


def volume_report(snap, presence, volumes: list[EntityVolume], lts: set[str], win: Window, head: list[str]) -> str:
    total = sum(v.rows for v in volumes)
    by_domain_rows: Counter[str] = Counter()
    by_domain_entities: Counter[str] = Counter()
    excluded_rows = excluded_entities = 0
    for v in volumes:
        if is_presence_entity(snap, v.entity_id):
            excluded_rows += v.rows
            excluded_entities += 1
        else:
            by_domain_rows[v.domain] += v.rows
            by_domain_entities[v.domain] += 1

    lines = head + [
        "",
        f"State rows in the window: {total:,} across {len(volumes):,} entities"
        f" ({total / win.days:,.0f} rows/day).",
        "",
        "## By domain",
        "",
        "| Domain | Entities | State rows | Share | Rows/day |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for domain in sorted(by_domain_rows, key=lambda d: (-by_domain_rows[d], d)):
        n = by_domain_rows[domain]
        lines.append(f"| {domain} | {by_domain_entities[domain]:,} | {n:,} | {pct(n, total)} | {n / win.days:,.0f} |")
    if excluded_entities:
        lines.append(
            f"| {PRESENCE_LINE_LABEL} | {excluded_entities:,} "
            f"| {excluded_rows:,} | {pct(excluded_rows, total)} | {excluded_rows / win.days:,.0f} |"
        )

    ranked = sorted(volumes, key=lambda v: (-v.rows, v.entity_id))
    lines += ["", "## Concentration", "", "| Busiest | Entities | Share of state rows |", "| --- | ---: | ---: |"]
    for share in CONCENTRATION:
        n = max(1, math.ceil(len(ranked) * share))
        lines.append(f"| {share:.0%} | {n:,} | {pct(sum(v.rows for v in ranked[:n]), total)} |")

    # Each automation run writes about two state rows, so a presence-linked
    # automation's (or script's) row count is its run count by another name.
    # Automations and scripts not in the registry cannot be checked: skip them.
    top = [
        v for v in ranked
        if v.rows
        and not is_presence_entity(snap, v.entity_id)
        and not (v.domain in ("automation", "script") and presence.linked(v.entity_id))
    ][:TOP_ENTITIES]
    lines += [
        "",
        f"## Top {TOP_ENTITIES} entities",
        "",
        "Presence entities and presence-linked automations and scripts are left out.",
        "",
        "Attribute-only rows are state rows where the state did not change but an",
        "attribute did; a high share points at a churning attribute (a rotating",
        "`entity_picture` token, for example) rather than a chatty sensor. Long-term",
        "statistics: excluding such an entity from the recorder also stops its",
        "long-term statistics (energy, history graphs beyond the window).",
        "",
        "| Entity | Integration | Rows | Rows/day | Share | Cumulative | Attribute-only | Long-term statistics |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    cumulative = 0
    for v in top:
        cumulative += v.rows
        platform = (snap.entities.get(v.entity_id) or {}).get("platform") or "-"
        lines.append(
            f"| `{v.entity_id}` | {md(platform)} | {v.rows:,} | {v.rows / win.days:,.0f} | {pct(v.rows, total)} "
            f"| {pct(cumulative, total)} | {v.attribute_only:,} ({pct(v.attribute_only, v.rows)}) "
            f"| {'yes' if v.entity_id in lts else 'no'} |"
        )
    lines += [
        "",
        "This report suggests candidates for `recorder:` `exclude:` and changes",
        "nothing. Any change goes through \"Proposing changes\" in the README.",
    ]
    return "\n".join(lines) + "\n"


# --- Entry point ------------------------------------------------------------

Scan = Callable[[str, bytes], tuple[bytes, list]]


def build_reports(db: Path, config: Path, stats_dir: Path, metadata: dict) -> dict[str, bytes]:
    """Return {report name: content}. Raises StatsSkipped or sqlite3.Error."""
    if not db.is_file():
        raise StatsSkipped("the backup has no recorder database (taken without history?)")
    snap = Snapshot.load(config)
    presence = classify(snap)
    conn = connect(db)
    try:
        version = schema_version(conn)
        if version not in SUPPORTED_SCHEMA_VERSIONS:
            raise StatsSkipped(
                f"recorder schema version {version} is not one the queries were checked against "
                f"({', '.join(map(str, sorted(SUPPORTED_SCHEMA_VERSIONS)))})"
            )
        win = window(conn)
        auto_runs = runs_by_entity(conn, "automation_triggered")
        script_runs = runs_by_entity(conn, "script_started")
        states = latest_states(conn, "automation.")
        volumes = entity_volume(conn)
        lts = long_term_statistic_ids(conn)
    finally:
        conn.close()

    previous = previous_window(stats_dir / ACTIVITY_REPORT)
    return {
        ACTIVITY_REPORT: activity_report(
            snap, presence, auto_runs, script_runs, states, win,
            header("Automation activity", metadata, version, win, previous),
        ).encode(),
        VOLUME_REPORT: volume_report(
            snap, presence, volumes, lts, win, header("Recorder volume", metadata, version, win, previous)
        ).encode(),
    }


def run_stats(db: Path, config: Path, stats_dir: Path, metadata: dict, scan: Scan) -> bool:
    """Build, scan and write the reports. Never raises; returns True if written.

    On any problem the existing reports in stats_dir are left as they were.
    """
    try:
        reports = build_reports(db, config, stats_dir, metadata)
    except StatsSkipped as exc:
        print(f"warning: runtime statistics skipped: {exc}. The config import stands.", file=sys.stderr)
        return False
    except (sqlite3.Error, OSError, ValueError, yaml.YAMLError) as exc:
        print(
            f"warning: runtime statistics skipped ({type(exc).__name__}: {exc}). The config import stands.",
            file=sys.stderr,
        )
        return False

    findings = []
    for name in sorted(reports):
        reports[name], file_findings = scan(f"stats/{name}", reports[name])
        findings += file_findings
    if findings:
        print("warning: sensitive-value scan failed on the statistics; no report written:", file=sys.stderr)
        for f in findings:
            print(f"  {f.path}:{f.line}: {f.kind}", file=sys.stderr)
        print("The config import stands.", file=sys.stderr)
        return False

    stats_dir.mkdir(parents=True, exist_ok=True)
    for name, data in reports.items():
        tmp = stats_dir / f".{name}.tmp"
        tmp.write_bytes(data)
        tmp.replace(stats_dir / name)
    print(f"Wrote {len(reports)} statistics reports to {stats_dir}")
    return True


def importer_scan(importer) -> Scan:
    """The importer's redaction and sensitive-value scan, as used for config/."""

    def scan(path: str, data: bytes):
        data, _ = importer.redact_personal(data)
        data, findings, _ = importer.scan_and_redact(path, data, redact_webhooks=False)
        return data, findings

    return scan


def load_importer():
    spec = importlib.util.spec_from_file_location("import_backup", SCRIPTS / "import-backup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--database", required=True, help="Plain SQLite file (tests only; use import-backup.py --stats)")
    parser.add_argument("--config", default=str(REPO_ROOT / "config"))
    parser.add_argument("--stats-dir", default=str(DEFAULT_STATS_DIR))
    parser.add_argument("--metadata", help="backup.json-style metadata as JSON")
    args = parser.parse_args()
    metadata = json.loads(args.metadata) if args.metadata else {}
    ok = run_stats(Path(args.database), Path(args.config), Path(args.stats_dir), metadata, importer_scan(load_importer()))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
