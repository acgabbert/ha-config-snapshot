"""Tests for scripts/runtime_stats.py and import-backup.py --stats.

Run from the repository root:

    .venv/bin/python -m unittest discover -s tests

Everything is synthetic: a SQLite database built from a hand-written subset
of recorder schema 53 (only the tables and columns the queries use, from
Home Assistant's homeassistant/components/recorder/db_schema.py), a small
config tree, and an unprotected backup archive built in a temporary
directory. Nothing reads the real snapshot or a real backup.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import sqlite3
import sys
import tarfile
import tempfile
import textwrap
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import runtime_stats as rs  # noqa: E402


def load_importer():
    spec = importlib.util.spec_from_file_location("import_backup", SCRIPTS / "import-backup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


importer = load_importer()

# --- Fixture: recorder schema 53 (subset) -----------------------------------

DDL = """
CREATE TABLE schema_changes (change_id INTEGER PRIMARY KEY, schema_version INTEGER, changed DATETIME);
CREATE TABLE recorder_runs (run_id INTEGER PRIMARY KEY, start DATETIME, "end" DATETIME, closed_incorrect BOOLEAN, created DATETIME);
CREATE TABLE states_meta (metadata_id INTEGER PRIMARY KEY, entity_id VARCHAR(255));
CREATE TABLE state_attributes (attributes_id INTEGER PRIMARY KEY, hash BIGINT, shared_attrs TEXT);
CREATE TABLE states (
    state_id INTEGER PRIMARY KEY, entity_id CHAR(0), state VARCHAR(255), attributes CHAR(0),
    event_id SMALLINT, last_changed CHAR(0), last_changed_ts FLOAT, last_reported_ts FLOAT,
    last_updated CHAR(0), last_updated_ts FLOAT, old_state_id INTEGER, attributes_id INTEGER,
    context_id CHAR(0), context_user_id CHAR(0), context_parent_id CHAR(0), origin_idx SMALLINT,
    context_id_bin BLOB, context_user_id_bin BLOB, context_parent_id_bin BLOB, metadata_id INTEGER
);
CREATE TABLE event_types (event_type_id INTEGER PRIMARY KEY, event_type VARCHAR(64));
CREATE TABLE event_data (data_id INTEGER PRIMARY KEY, hash BIGINT, shared_data TEXT);
CREATE TABLE events (
    event_id INTEGER PRIMARY KEY, event_type CHAR(0), event_data CHAR(0), origin CHAR(0),
    origin_idx SMALLINT, time_fired CHAR(0), time_fired_ts FLOAT, context_id CHAR(0),
    context_user_id CHAR(0), context_parent_id CHAR(0), data_id INTEGER, context_id_bin BLOB,
    context_user_id_bin BLOB, context_parent_id_bin BLOB, event_type_id INTEGER
);
CREATE TABLE statistics_meta (
    id INTEGER PRIMARY KEY, statistic_id VARCHAR(255), source VARCHAR(32),
    unit_of_measurement VARCHAR(255), unit_class VARCHAR(255), has_mean BOOLEAN,
    has_sum BOOLEAN, name VARCHAR(255), mean_type SMALLINT
);
"""

# 2026-11-08 06:13:27 UTC; the window runs ten days from here.
T0 = 1794118407.0
DAY = 86400.0
STATE_VALUES = ("23.5", "23.6", "not_home", "home_state_marker")


def build_db(path: Path, schema: int = 53) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(DDL)
    conn.execute("INSERT INTO schema_changes (schema_version) VALUES (?)", (schema,))
    meta: dict[str, int] = {}

    def state(entity_id: str, value: str, ts: float, attr_only: bool = False) -> None:
        if entity_id not in meta:
            meta[entity_id] = conn.execute("INSERT INTO states_meta (entity_id) VALUES (?)", (entity_id,)).lastrowid
        conn.execute(
            "INSERT INTO states (state, last_updated_ts, last_changed_ts, metadata_id, context_id_bin) VALUES (?, ?, ?, ?, ?)",
            (value, ts, ts - 60 if attr_only else None, meta[entity_id], b"\x01" * 16),
        )

    types: dict[str, int] = {}

    def event(event_type: str, data: dict | None, ts: float) -> None:
        if event_type not in types:
            types[event_type] = conn.execute("INSERT INTO event_types (event_type) VALUES (?)", (event_type,)).lastrowid
        data_id = None
        if data is not None:
            data_id = conn.execute("INSERT INTO event_data (shared_data) VALUES (?)", (json.dumps(data),)).lastrowid
        conn.execute(
            "INSERT INTO events (event_type_id, data_id, time_fired_ts, context_user_id_bin) VALUES (?, ?, ?, ?)",
            (types[event_type], data_id, ts, b"\x02" * 16),
        )

    def runs(entity_id: str, n: int, event_type: str = "automation_triggered") -> None:
        for i in range(n):
            event(event_type, {"name": entity_id, "entity_id": entity_id, "source": "state of sensor.chatty"}, T0 + DAY * (i % 10) + 3600)

    event("homeassistant_start", None, T0)
    runs("automation.busy", 20)
    runs("automation.off_one", 1)
    runs("automation.presence_person", 5)
    runs("automation.presence_proximity", 3)
    runs("automation.deleted_one", 2)
    runs("script.normal", 3, "script_started")
    runs("script.notify_me", 4, "script_started")
    runs("script.chain", 1, "script_started")
    event("automation_triggered", {"name": "no id"}, T0 + 100)
    event("homeassistant_stop", None, T0 + 10 * DAY)

    # A presence automation busy enough to make the top 50 by state rows.
    for i in range(40):
        state("automation.presence_person", "on", T0 + 100 + i * 60)
    state("automation.deleted_one", "on", T0 + 60)
    for eid, value in (
        ("automation.busy", "on"),
        ("automation.idle", "on"),
        ("automation.off_one", "off"),
        ("automation.presence_person", "on"),
    ):
        state(eid, value, T0 + 50)
    for i in range(100):
        state("sensor.chatty", STATE_VALUES[i % 2], T0 + i * 600)
    for i in range(30):
        state("image.cam", "2026-11-09T01:02:03+00:00", T0 + i * 1200, attr_only=True)
    for i in range(10):
        state("device_tracker.phone", "not_home", T0 + i * 3000)
    for i in range(5):
        state("person.someone", "home_state_marker", T0 + i * 3000)
    state("sensor.temp_lts", "21.0", T0 + 10)
    state("sensor.home_nearest_distance", "4", T0 + 20)
    conn.execute("INSERT INTO states_meta (entity_id) VALUES ('sensor.no_rows')")
    conn.execute("INSERT INTO statistics_meta (statistic_id, source) VALUES ('sensor.temp_lts', 'recorder')")
    conn.commit()
    conn.close()


# --- Fixture: config tree ---------------------------------------------------

AUTOMATIONS = """
- id: a1
  alias: Busy | lights
  triggers:
  - trigger: state
    entity_id: sensor.chatty
  actions:
  - action: script.normal
- id: a2
  alias: Idle
  triggers:
  - trigger: state
    entity_id: binary_sensor.door
  actions: []
- id: a3
  alias: Turned off
  triggers:
  - trigger: time
    at: "07:00:00"
  actions: []
- id: a4
  alias: No state row
  triggers:
  - trigger: sun
    event: sunset
  actions: []
- id: a5
  alias: Person arrives
  triggers:
  - trigger: state
    entity_id: person.someone
    to: home
  actions:
  - action: script.notify_me
- id: a6
  alias: Nested zone condition
  triggers:
  - trigger: state
    entity_id: binary_sensor.door
  conditions:
  - condition: not
    conditions:
    - condition: zone
      entity_id: sensor.not_presence
      zone: zone.work
      enabled: false
  actions: []
- id: a7
  alias: New-style zone trigger
  triggers:
  - trigger: zone.occupancy_cleared
    options:
      zone: zone.home
  actions: []
- id: a8
  alias: Proximity only
  triggers:
  - trigger: numeric_state
    entity_id: sensor.home_nearest_distance
    below: 5
  actions: []
- id: a9
  alias: Templated trigger
  triggers:
  - trigger: template
    value_template: "{{ is_state('binary_sensor.door', 'on') }}"
  actions: []
- id: a10
  alias: Device tracker device trigger
  triggers:
  - trigger: device
    domain: device_tracker
    device_id: 0123456789abcdef0123456789abcdef
    entity_id: fedcba9876543210fedcba9876543210
    type: leaves
  actions: []
- id: a11
  alias: Blueprint plain
  use_blueprint:
    path: local/motion.yaml
    input:
      motion: binary_sensor.motion
- id: a12
  alias: Blueprint presence input
  use_blueprint:
    path: local/motion.yaml
    input:
      motion: person.someone
"""

SCRIPTS_YAML = """
normal:
  alias: Normal script
  sequence: []
notify_me:
  alias: Notify me
  sequence:
  - action: script.turn_on
    target:
      entity_id: script.chain
chain:
  alias: Chained
  sequence: []
"""

BLUEPRINT = """
blueprint:
  name: Motion
  domain: automation
  input:
    motion:
      name: Motion sensor
triggers:
- trigger: state
  entity_id: !input motion
actions: []
"""


def registry_entry(entity_id: str, unique_id: str, platform: str, reg_id: str | None = None) -> dict:
    return {
        "entity_id": entity_id,
        "unique_id": unique_id,
        "platform": platform,
        "id": reg_id or hashlib.md5(entity_id.encode()).hexdigest(),
        "device_id": None,
        "area_id": None,
        "labels": [],
    }


def config_files() -> dict[str, bytes]:
    entities = [registry_entry(f"automation.{name}", uid, "automation") for name, uid in (
        ("busy", "a1"), ("idle", "a2"), ("off_one", "a3"), ("no_state", "a4"),
        ("presence_person", "a5"), ("presence_nested_zone", "a6"), ("presence_new_zone", "a7"),
        ("presence_proximity", "a8"), ("templated", "a9"), ("presence_device", "a10"),
        ("blueprint_plain", "a11"), ("blueprint_presence", "a12"),
    )]
    entities += [registry_entry(f"script.{name}", name, "script") for name in ("normal", "notify_me", "chain")]
    entities += [
        registry_entry("sensor.chatty", "c1", "mqtt"),
        registry_entry("image.cam", "c2", "frigate"),
        registry_entry("sensor.home_nearest_distance", "c3", "proximity"),
        registry_entry("device_tracker.phone", "c4", "mobile_app", reg_id="fedcba9876543210fedcba9876543210"),
        registry_entry("person.someone", "c5", "person"),
        registry_entry("sensor.temp_lts", "c6", "mqtt"),
    ]
    registry = {"version": 1, "minor_version": 18, "key": "core.entity_registry", "data": {"entities": entities}}
    empty = lambda key, list_key: {"version": 1, "key": key, "data": {list_key: []}}  # noqa: E731
    return {
        "configuration.yaml": b"automation: !include automations.yaml\nscript: !include scripts.yaml\n",
        "automations.yaml": textwrap.dedent(AUTOMATIONS).encode(),
        "scripts.yaml": textwrap.dedent(SCRIPTS_YAML).encode(),
        "blueprints/automation/local/motion.yaml": textwrap.dedent(BLUEPRINT).encode(),
        ".storage/core.entity_registry": json.dumps(registry).encode(),
        ".storage/core.device_registry": json.dumps(empty("core.device_registry", "devices")).encode(),
        ".storage/core.area_registry": json.dumps(empty("core.area_registry", "areas")).encode(),
    }


def write_config(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    return root


METADATA = {"date": "2026-11-18T08:41:07.123456+00:00", "homeassistant": {"version": "2026.10.1"}, "protected": False}


def plain_scan(path, data):
    return importer_scan(path, data)


def importer_scan(path: str, data: bytes):
    return rs.importer_scan(importer)(path, data)


# --- Tests ------------------------------------------------------------------


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = write_config(self.root / "config", config_files())
        self.db = self.root / "home-assistant_v2.db"
        build_db(self.db)
        self.stats = self.root / "stats"

    def tearDown(self):
        self.tmp.cleanup()

    def run_stats(self, **kw) -> tuple[bool, str]:
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            ok = rs.run_stats(kw.get("db", self.db), self.config, self.stats, METADATA, kw.get("scan", importer_scan))
        return ok, err.getvalue()

    def report(self, name: str) -> str:
        return (self.stats / name).read_text()


class PresenceRule(Base):
    def test_verdicts(self):
        presence = rs.classify(rs.Snapshot.load(self.config))
        linked = {eid for eid, v in {**presence.automations, **presence.scripts}.items() if v.linked}
        self.assertEqual(
            linked,
            {
                "automation.presence_person",
                "automation.presence_nested_zone",  # zone condition nested in not, disabled
                "automation.presence_new_zone",  # zone.* trigger, zone under options
                "automation.presence_proximity",  # proximity sensor only
                "automation.templated",  # fail closed
                "automation.presence_device",  # device_tracker device trigger
                "automation.blueprint_presence",  # person entity through !input
                "script.notify_me",  # called by a linked automation
                "script.chain",  # called by a linked script
            },
        )



class ChildDeviceTargets(Base):
    """Entities on child devices (HA 2026.12 `child_devices`) resolve for
    area, label, and device targets."""

    SWITCH, PORT = "ac" * 16, "a1" * 16

    def setUp(self):
        super().setUp()
        registry = self.config / ".storage" / "core.device_registry"
        registry.write_text(json.dumps({"data": {
            "devices": [{"id": self.SWITCH, "name": "Test switch", "area_id": "rack",
                         "labels": [], "manufacturer": "Example Networks"}],
            "child_devices": [{"id": self.PORT, "name": "Port 1", "area_id": "office",
                               "labels": ["poe"], "parent_device_id": self.SWITCH,
                               "config_entry_id": None}],
        }}))
        path = self.config / ".storage" / "core.entity_registry"
        doc = json.loads(path.read_text())
        doc["data"]["entities"].append(dict(
            registry_entry("device_tracker.port_client", "c7", "mobile_app"), device_id=self.PORT))
        path.write_text(json.dumps(doc))
        self.resolver = rs.Resolver(rs.Snapshot.load(self.config))

    def test_snapshot_includes_children(self):
        port = self.resolver.snap.devices[self.PORT]
        self.assertEqual((port["area_id"], port["manufacturer"]), ("office", "Example Networks"))

    def test_targets(self):
        target = self.resolver.target_entities
        self.assertEqual(list(target("area_id", "office")), ["device_tracker.port_client"])
        self.assertEqual(list(target("area_id", "rack")), [])  # the child keeps its own area
        self.assertEqual(list(target("label_id", "poe")), ["device_tracker.port_client"])
        self.assertEqual(list(target("device_id", self.PORT)), ["device_tracker.port_client"])

    def test_registry_without_child_devices_key(self):
        registry = self.config / ".storage" / "core.device_registry"
        registry.write_text(json.dumps({"data": {"devices": []}}))
        snap = rs.Snapshot.load(self.config)
        self.assertEqual(snap.devices, {})
        self.assertEqual(list(rs.Resolver(snap).target_entities("area_id", "office")), [])

class UnreadableCallees(Base):
    """A linked item whose calls cannot be read suppresses every script."""

    ALL_SCRIPTS = {"script.normal", "script.notify_me", "script.chain"}

    def add(self, entities: list[dict], automations: str = "", scripts: str = "") -> None:
        path = self.config / ".storage" / "core.entity_registry"
        registry = json.loads(path.read_text())
        registry["data"]["entities"] += entities
        path.write_text(json.dumps(registry))
        if automations:
            with (self.config / "automations.yaml").open("a") as f:
                f.write(textwrap.dedent(automations))
        if scripts:
            with (self.config / "scripts.yaml").open("a") as f:
                f.write(textwrap.dedent(scripts))

    def linked(self) -> set[str]:
        presence = rs.classify(rs.Snapshot.load(self.config))
        return {eid for eid, v in {**presence.automations, **presence.scripts}.items() if v.linked}

    def test_automation_not_in_config(self):
        self.add([registry_entry("automation.missing_config", "a99", "automation")])
        linked = self.linked()
        self.assertIn("automation.missing_config", linked)
        self.assertLessEqual(self.ALL_SCRIPTS, linked)

    def test_automation_blueprint_missing(self):
        self.add(
            [registry_entry("automation.blueprint_gone", "a13", "automation")],
            automations="""
            - id: a13
              alias: Blueprint gone
              use_blueprint:
                path: local/gone.yaml
                input:
                  motion: binary_sensor.motion
            """,
        )
        linked = self.linked()
        self.assertIn("automation.blueprint_gone", linked)
        self.assertLessEqual(self.ALL_SCRIPTS, linked)

    def test_linked_script_blueprint_missing(self):
        # script.notify_me is called by a presence automation; a script it
        # calls whose blueprint is missing may call any script.
        self.add(
            [registry_entry("script.bp_gone", "bp_gone", "script")],
            scripts="""
            bp_gone:
              alias: Blueprint gone
              use_blueprint:
                path: local/gone.yaml
            """,
        )
        path = self.config / "scripts.yaml"
        path.write_text(path.read_text().replace("entity_id: script.chain", "entity_id: [script.chain, script.bp_gone]"))
        self.assertLessEqual(self.ALL_SCRIPTS | {"script.bp_gone"}, self.linked())

    def test_unlinked_unreadable_script_harmless(self):
        self.add([registry_entry("script.not_in_config", "not_in_config", "script")])
        linked = self.linked()
        self.assertNotIn("script.normal", linked)
        self.assertNotIn("script.not_in_config", linked)


class ActivityReport(Base):
    def setUp(self):
        super().setUp()
        ok, err = self.run_stats()
        self.assertTrue(ok, err)
        self.text = self.report(rs.ACTIVITY_REPORT)

    def row(self, entity_id: str) -> list[str] | None:
        for line in self.text.splitlines():
            if line.startswith(f"| `{entity_id}` "):
                return [c.strip() for c in line.strip("|").split(" | ")]
        return None

    def test_header(self):
        self.assertIn("- Backup: 2026-11-18, Home Assistant 2026.10.1", self.text)
        self.assertIn("- Recorder schema: 53", self.text)
        self.assertIn("- Window: 2026-11-08 to 2026-11-18 (10.0 days, UTC)", self.text)

    def test_counts_and_rates(self):
        self.assertEqual(self.row("automation.busy"), ["`automation.busy`", "Busy \\| lights", "20", "2.00", "2026-11-17", "on"])
        self.assertEqual(self.row("automation.off_one")[2:], ["1", "0.10", "2026-11-08", "off"])
        self.assertIn("| `automation_triggered` events with no entity_id | 1 |", self.text)

    def test_off_idle_unknown(self):
        self.assertEqual(self.row("automation.idle")[2:], ["0", "0.00", "-", "on"])
        self.assertEqual(self.row("automation.no_state")[2:], ["0", "0.00", "-", "unknown"])
        idle = self.text.split("## Did not run")[1].split("## Presence")[0]
        self.assertIn("`automation.idle`", idle)
        self.assertIn("`automation.no_state`", idle)
        self.assertNotIn("`automation.off_one`", idle)
        self.assertIn("| Turned off | 1 |", self.text)

    def test_presence_suppressed(self):
        for eid in ("automation.presence_person", "automation.presence_proximity", "script.notify_me", "script.chain"):
            self.assertIsNone(self.row(eid), eid)
            self.assertIn(f"- `{eid}`", self.text)
        self.assertEqual(self.row("script.normal")[2:], ["3", "0.30", "2026-11-10"])

    def test_db_only(self):
        section = self.text.split("## In the database but not the registry")[1]
        self.assertIn("- `automation.deleted_one`", section)
        self.assertIsNone(self.row("automation.deleted_one"))


class VolumeReport(Base):
    def setUp(self):
        super().setUp()
        ok, err = self.run_stats()
        self.assertTrue(ok, err)
        self.text = self.report(rs.VOLUME_REPORT)

    def test_excluded_domains_only_aggregate(self):
        for eid in ("device_tracker.phone", "person.someone"):
            self.assertNotIn(eid, self.text)
        self.assertIn(
            "| device_tracker, person, zone; mobile_app and proximity entities"
            " (combined; not reported per entity) | 3 | 16 |",
            self.text,
        )
        self.assertNotIn("| device_tracker |", self.text)

    def test_presence_platform_entities_only_aggregate(self):
        # A proximity sensor is presence by another name: no row of its own,
        # and not counted in its domain's line.
        self.assertNotIn("sensor.home_nearest_distance", self.text)
        self.assertIn("| sensor | 3 | 101 |", self.text)  # chatty, temp_lts, no_rows

    def test_top_entities(self):
        self.assertIn("| `sensor.chatty` | mqtt | 100 | 10 |", self.text)
        self.assertIn("| `image.cam` | frigate | 30 | 3 |", self.text)
        self.assertIn("| 30 (100.0%) | no |", self.text)
        self.assertRegex(self.text, r"\| `sensor\.temp_lts` \| mqtt \| 1 \|.*\| yes \|")
        self.assertNotIn("sensor.no_rows", self.text)

    def test_presence_automations_not_in_top(self):
        top = self.text.split("## Top")[1]
        self.assertNotIn("automation.presence_person", top)
        self.assertNotIn("automation.deleted_one", top)
        self.assertIn("`automation.busy`", top)


class Privacy(Base):
    def test_no_values_or_times(self):
        ok, err = self.run_stats()
        self.assertTrue(ok, err)
        for name in (rs.ACTIVITY_REPORT, rs.VOLUME_REPORT):
            for n, line in enumerate(self.report(name).splitlines(), 1):
                self.assertNotRegex(line, r"\d{1,2}:\d{2}", f"{name}:{n} has a time")
                for value in STATE_VALUES + ("2026-11-09T01", "state of sensor"):
                    self.assertNotIn(value, line, f"{name}:{n} has a state value or payload")


class FailSafe(Base):
    def seed_reports(self):
        self.stats.mkdir()
        for name in (rs.ACTIVITY_REPORT, rs.VOLUME_REPORT):
            (self.stats / name).write_text("old\n")

    def assert_untouched(self):
        for name in (rs.ACTIVITY_REPORT, rs.VOLUME_REPORT):
            self.assertEqual(self.report(name), "old\n")

    def test_unknown_schema_skips(self):
        self.db.unlink()
        build_db(self.db, schema=54)
        self.seed_reports()
        ok, err = self.run_stats()
        self.assertFalse(ok)
        self.assertIn("schema version 54", err)
        self.assert_untouched()

    def test_no_database_skips(self):
        self.seed_reports()
        ok, err = self.run_stats(db=self.root / "missing.db")
        self.assertFalse(ok)
        self.assertIn("no recorder database", err)
        self.assert_untouched()

    def test_scan_finding_stops_stats(self):
        automations = (self.config / "automations.yaml").read_text().replace("alias: Idle", "alias: 'Idle password: hunter2'")
        (self.config / "automations.yaml").write_text(automations)
        self.seed_reports()
        ok, err = self.run_stats()
        self.assertFalse(ok)
        self.assertRegex(err, r"stats/automation-activity\.md:\d+: literal password")
        self.assertNotIn("hunter2", err)
        self.assert_untouched()

    def test_gap_note(self):
        self.stats.mkdir()
        (self.stats / rs.ACTIVITY_REPORT).write_text("- Window: 2026-10-01 to 2026-10-11 (10.0 days, UTC)\n")
        ok, err = self.run_stats()
        self.assertTrue(ok, err)
        self.assertIn("**Gap:** the previous report ended 2026-10-11", self.report(rs.ACTIVITY_REPORT))

    def test_no_gap_note_when_overlapping(self):
        self.stats.mkdir()
        (self.stats / rs.ACTIVITY_REPORT).write_text("- Window: 2026-10-30 to 2026-11-09 (10.0 days, UTC)\n")
        ok, err = self.run_stats()
        self.assertTrue(ok, err)
        self.assertNotIn("**Gap:**", self.report(rs.ACTIVITY_REPORT))


class ImporterEndToEnd(unittest.TestCase):
    """import-backup.py with an unprotected synthetic backup."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.output = self.root / "out" / "config"
        self.stats = self.root / "out" / "stats"

    def tearDown(self):
        self.tmp.cleanup()

    def backup(self, schema: int = 53, with_db: bool = True) -> Path:
        members = dict(config_files())
        if with_db:
            db = self.root / "src.db"
            if db.exists():
                db.unlink()
            build_db(db, schema)
            members["home-assistant_v2.db"] = db.read_bytes()
        inner = io.BytesIO()
        with tarfile.open(fileobj=inner, mode="w:gz") as tar:
            for rel, data in members.items():
                info = tarfile.TarInfo(f"./data/{rel}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        path = self.root / "backup.tar"
        with tarfile.open(path, "w") as outer:
            for name, data in (("backup.json", json.dumps({**METADATA, "name": "t", "slug": "t"}).encode()), ("homeassistant.tar.gz", inner.getvalue())):
                info = tarfile.TarInfo(f"./{name}")
                info.size = len(data)
                outer.addfile(info, io.BytesIO(data))
        return path

    def run_import(self, backup: Path, stats: bool) -> tuple[int, str]:
        args = Namespace(backup=str(backup), key_stdin=False, redact_webhook_ids=False, esphome=False,
                         output=str(self.output), stats=stats, stats_output=str(self.stats))
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = importer.run(args)
        return code, err.getvalue()

    def test_stats_written(self):
        code, err = self.run_import(self.backup(), stats=True)
        self.assertEqual(code, 0, err)
        self.assertTrue((self.output / "automations.yaml").is_file())
        self.assertFalse(any(p.name.startswith("home-assistant_v2") for p in self.output.rglob("*")))
        self.assertIn("| `automation.busy` |", (self.stats / rs.ACTIVITY_REPORT).read_text())
        self.assertTrue((self.stats / rs.VOLUME_REPORT).is_file())

    def test_without_stats_flag(self):
        code, err = self.run_import(self.backup(), stats=False)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.stats.exists())

    def test_unknown_schema_import_still_succeeds(self):
        self.stats.mkdir(parents=True)
        (self.stats / rs.ACTIVITY_REPORT).write_text("old\n")
        code, err = self.run_import(self.backup(schema=54), stats=True)
        self.assertEqual(code, 0, err)
        self.assertIn("runtime statistics skipped", err)
        self.assertTrue((self.output / "automations.yaml").is_file())
        self.assertEqual((self.stats / rs.ACTIVITY_REPORT).read_text(), "old\n")

    def test_backup_without_database(self):
        code, err = self.run_import(self.backup(with_db=False), stats=True)
        self.assertEqual(code, 0, err)
        self.assertIn("no recorder database", err)
        self.assertFalse((self.stats / rs.ACTIVITY_REPORT).exists())


if __name__ == "__main__":
    unittest.main()
