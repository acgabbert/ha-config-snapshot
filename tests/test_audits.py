"""Tests for scripts/snapshot.py and the audit scripts.

Run from the repository root:

    .venv/bin/python -m unittest discover -s tests

Everything is synthetic: a small config tree with registries, helpers, and
dashboards is written to a temporary directory, and snapshot.REPO, CONFIG,
and STORAGE (and each audit's REPORT) are pointed at it. Nothing reads the
real snapshot in config/ or writes to reports/.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import snapshot  # noqa: E402


def load_script(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


dead = load_script("audit_dead_references", "audit-dead-references.py")
orphans = load_script("audit_orphans", "audit-orphans.py")
inventory = load_script("audit_inventory", "audit-inventory.py")
literal_ips = load_script("audit_literal_ips", "audit-literal-ips.py")
duplicates = load_script("audit_duplicates", "audit-duplicates.py")

# --- Fixture -----------------------------------------------------------------

KITCHEN_DEVICE = "a" * 32
PHONE_DEVICE = "b" * 32
BRIDGE_DEVICE = "c" * 32
DISABLED_DEVICE = "d" * 32
MISSING_DEVICE = "f0" * 16

CONFIGURATION_YAML = """\
default_config:
homeassistant:
  name: Test
rest_command:
  ping_service:
    url: http://192.0.2.1/ping
template: !include templates.yaml
sensor: !include sensors.yaml
switch:
  - platform: remote_rpi_gpio
    host: 192.0.2.2
    ports:
      17: Garage Relay
recorder:
  exclude:
    entity_globs:
      - sensor.presence_target_?_*
    entities:
      - sensor.kitchen_temp
"""

TEMPLATES_YAML = """\
- sensor:
    - name: "Derived Temp"
      state: "{{ states('sensor.kitchen_temp') }}"
    - name: "Registered Temp"
      unique_id: registered_temp
      state: "{{ 1 }}"
    - name: "{{ 'Templated' }}"
      state: "1"
    - default_entity_id: sensor.explicit_id
      name: Something Else
      state: "1"
- unique_id: block
  sensor:
    - name: Inner
      unique_id: inner
      state: "1"
"""

SENSORS_YAML = """\
- platform: time_date
  name: Date Sensor
"""

# Line numbers in this file are asserted below.
AUTOMATIONS_YAML = f"""\
- id: "1001"
  alias: Kitchen motion
  triggers:
    - trigger: state
      entity_id: binary_sensor.kitchen_motion
  conditions:
    - condition: template
      value_template: "{{{{ is_state('sun.sun', 'below_horizon') and states.sensor.derived_temp.state | float < 20 }}}}"
    - condition: zone
      entity_id: person.someone
      zone: zone.home
  actions:
    - action: light.turn_on
      target:
        entity_id: light.kitchen
        device_id: {MISSING_DEVICE}
        area_id: attic
    - action: notify.mobile_app_test_phne
      data:
        message: hi
    - action: script.turn_on
      target:
        entity_id: script.morning
    - action: script.nonexistent
    - action: rest_command.ping_servce
    - action: python_script.do_thing
    - action: frobnicate.run
    - action: hue.activate_scene
    - action: "{{{{ 'light.turn_off' }}}}"
- id: "1002"
  alias: Uses disabled
  description: mentions light.not_a_reference
  triggers:
    - trigger: state
      entity_id: switch.old_plug
      device_id: {KITCHEN_DEVICE}
  actions:
    - service: light.turn_off
      target:
        entity_id: light.kitchn
    - action: notify.mobile_app_test_phone
      data:
        message: !secret notify_message
"""

SCRIPTS_YAML = """\
morning:
  alias: Morning
  sequence:
    - action: input_boolean.turn_on
      target:
        entity_id: input_boolean.guest_mode
loop_script:
  sequence:
    - action: script.loop_script
unused_script:
  sequence:
    - delay: 1
"""

SCENES_YAML = """\
- id: "2001"
  name: Movie
  entities:
    light.kitchen:
      state: "off"
"""


def entity(entity_id, platform, unique_id, config_entry_id=None, **extra):
    e = {
        "entity_id": entity_id,
        "id": "reg-" + entity_id,
        "platform": platform,
        "unique_id": unique_id,
        "config_entry_id": config_entry_id,
        "disabled_by": None,
        "device_id": None,
        "area_id": None,
        "name": None,
        "original_name": None,
    }
    e.update(extra)
    return e


def device(device_id, name, config_entry_id, **extra):
    d = {
        "id": device_id,
        "name": name,
        "name_by_user": None,
        "config_entry_id": config_entry_id,
        "disabled_by": None,
        "identifiers": [["zha", device_id]],
        "area_id": None,
        "via_device_id": None,
        "entry_type": None,
    }
    d.update(extra)
    return d


ENTITIES = [
    entity("binary_sensor.kitchen_motion", "zha", "z1", "e_zha", device_id=KITCHEN_DEVICE),
    entity("light.kitchen", "zha", "z2", "e_zha", device_id=KITCHEN_DEVICE, area_id="kitchen"),
    entity("switch.old_plug", "zha", "z3", "e_zha", disabled_by="user"),
    entity("sensor.kitchen_temp", "zha", "z4", "e_zha"),
    entity("sensor.registered_temp", "template", "registered_temp"),
    entity("sensor.inner", "template", "block-inner"),
    entity("sensor.removed_template", "template", "gone_uid"),
    entity("automation.kitchen_motion", "automation", "1001"),
    entity("automation.uses_disabled", "automation", "1002"),
    entity("automation.deleted", "automation", "9999"),
    entity("script.morning", "script", "morning"),
    entity("script.loop_script", "script", "loop_script"),
    entity("script.unused_script", "script", "unused_script"),
    entity("script.removed", "script", "removed"),
    entity("scene.movie", "homeassistant", "2001"),
    entity("input_boolean.guest_mode", "input_boolean", "guest_mode"),
    entity("input_boolean.vacation", "input_boolean", "vacation"),
    entity("input_number.gone", "input_number", "gone"),
    entity("sensor.plug_energy_cost", "energy", "sensor.removed_plug_energy_grid_cost"),
    entity("sensor.temp_cost", "energy", "sensor.kitchen_temp_grid_cost"),
    entity("sensor.odd_energy", "energy", "something_else"),
    entity("person.someone", "person", "p1"),
]

DEVICES = [
    device(KITCHEN_DEVICE, "Kitchen sensor", "e_zha", area_id="kitchen"),
    device(PHONE_DEVICE, "Test Phone", "e_mobile", identifiers=[["mobile_app", "x"]]),
    device(BRIDGE_DEVICE, "Hue bridge", "e_hue"),
    device(DISABLED_DEVICE, "Old plug", "e_zha", disabled_by="user"),
]

AREAS = [
    {"id": "kitchen", "name": "Kitchen", "floor_id": "ground"},
    {"id": "garage", "name": "Garage", "floor_id": "ground"},
]

FLOORS = [
    {"floor_id": "ground", "name": "Ground"},
    {"floor_id": "upper", "name": "Upper"},
]

CONFIG_ENTRIES = [
    {"entry_id": "e_zha", "domain": "zha", "title": "ZHA", "source": "user", "disabled_by": None},
    {"entry_id": "e_mobile", "domain": "mobile_app", "title": "Test Phone", "source": "registration", "disabled_by": None},
    {"entry_id": "e_hue", "domain": "hue", "title": "Hue", "source": "user", "disabled_by": "user"},
]

LOVELACE = {
    "config": {
        "views": [
            {
                "title": "Home",
                "cards": [
                    {"type": "tile", "entity": "light.kitchen",
                     "tap_action": {"action": "more-info"}},
                    {"type": "button", "entity": "media_player.missing",
                     "tap_action": {"action": "perform-action",
                                    "perform_action": "script.morning"}},
                ],
            }
        ]
    }
}

LOVELACE_OPS = {"config": {"views": [{"path": "ops", "cards": [
    {"type": "entity", "entity": "input_boolean.guest_mode"}]}]}}


class FixtureCase(unittest.TestCase):
    """Builds the synthetic snapshot and points snapshot.py at it."""

    files = {
        "configuration.yaml": CONFIGURATION_YAML,
        "templates.yaml": TEMPLATES_YAML,
        "sensors.yaml": SENSORS_YAML,
        "automations.yaml": AUTOMATIONS_YAML,
        "scripts.yaml": SCRIPTS_YAML,
        "scenes.yaml": SCENES_YAML,
    }

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.config = self.repo / "config"
        self.storage = self.config / ".storage"
        self.storage.mkdir(parents=True)
        for name, text in self.files.items():
            (self.config / name).write_text(text, encoding="utf-8")
        self.write_storage("core.entity_registry", {"entities": ENTITIES})
        self.write_storage("core.device_registry", {"devices": DEVICES})
        self.write_storage("core.area_registry", {"areas": AREAS})
        self.write_storage("core.floor_registry", {"floors": FLOORS})
        self.write_storage("input_boolean", {"items": [
            {"id": "guest_mode", "name": "Guest mode"},
            {"id": "vacation", "name": "Vacation"},
        ]})
        self.write_storage("lovelace", LOVELACE)
        self.write_storage("lovelace.dashboard_ops", LOVELACE_OPS)
        self.write_storage("lovelace_dashboards", {"items": [
            {"id": "dashboard_ops", "title": "Ops"}]})
        (self.storage / "core.config_entries.summary.json").write_text(
            json.dumps({"entries": CONFIG_ENTRIES}, indent=2), encoding="utf-8"
        )
        for name, value in (("REPO", self.repo), ("CONFIG", self.config),
                            ("STORAGE", self.storage)):
            patcher = mock.patch.object(snapshot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_storage(self, name, data):
        (self.storage / name).write_text(
            json.dumps({"data": data}, indent=2, sort_keys=True), encoding="utf-8"
        )

    def run_main(self, module, *args) -> tuple[int, str]:
        report = self.repo / "reports" / f"{module.__name__}.md"
        out = io.StringIO()
        with mock.patch.object(module, "REPORT", report), \
                mock.patch.object(sys, "argv", ["audit", *args]), redirect_stdout(out):
            code = module.main()
        return code, report.read_text(encoding="utf-8")


def section(report: str, heading: str) -> str:
    """The body of one '## heading' section of a report."""
    m = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", report, re.M | re.S)
    assert m, heading
    return m.group(1)


def summary_counts(report: str) -> dict[str, list[int]]:
    counts = {}
    for line in report.split("\n## ")[0].splitlines():
        m = re.match(r"^\| (.+?) \| (\d+) \|(?: (\d+) \|)?$", line)
        if m:
            counts[m.group(1)] = [int(x) for x in m.groups()[1:] if x is not None]
    return counts


# Registry IDs for device triggers and actions, which name their entity by
# registry ID rather than entity ID.
PLUG_REG_ID = "e" * 32  # switch.old_plug, disabled by user
GONE_REG_ID = "ab" * 16  # in no registry entry


def add_registry_id_automation(case: "FixtureCase") -> None:
    """Give switch.old_plug a 32-hex registry ID and append an automation
    whose device trigger names it, and whose device action names a registry
    ID that does not exist. The new automation starts at line 44."""
    entities = [dict(e, id=PLUG_REG_ID) if e["entity_id"] == "switch.old_plug" else e
                for e in ENTITIES]
    case.write_storage("core.entity_registry", {"entities": entities})
    extra = textwrap.dedent(f"""\
        - id: "1003"
          alias: Device steps
          triggers:
            - trigger: device
              device_id: {KITCHEN_DEVICE}
              entity_id: {PLUG_REG_ID}
              domain: switch
              type: turned_on
          actions:
            - type: turn_on
              device_id: {KITCHEN_DEVICE}
              entity_id: {GONE_REG_ID}
              domain: light
        """)
    (case.config / "automations.yaml").write_text(
        AUTOMATIONS_YAML + extra, encoding="utf-8")


# --- snapshot.py -------------------------------------------------------------


class EntityInTextTest(unittest.TestCase):
    def find(self, text):
        return [m.group(1) for m in snapshot.ENTITY_IN_TEXT_RE.finditer(text)]

    def test_template_references(self):
        self.assertEqual(
            self.find("{{ is_state('light.a', 'on') and states.sensor.b.state }}"),
            ["light.a", "sensor.b"],
        )

    def test_longer_domain_is_not_split(self):
        self.assertEqual(self.find("binary_sensor.door"), ["binary_sensor.door"])
        self.assertEqual(self.find("my_sensor.x"), [])

    def test_non_entities(self):
        self.assertEqual(self.find("/local/light.html"), [])
        self.assertEqual(self.find("http://www.light.example/x"), [])
        self.assertEqual(self.find("notarealdomain.thing"), [])
        self.assertEqual(self.find("light.turn_on("), [])


class SlugifyTest(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(snapshot.slugify("Someone’s iPhone"), "someones_iphone")
        self.assertEqual(snapshot.slugify("Someone's iPhone 17 Pro"), "someones_iphone_17_pro")
        self.assertEqual(snapshot.slugify("  Garage -- Relay "), "garage_relay")


class SnapshotTest(FixtureCase):
    def refs(self, kind):
        return {(r.target, r.file, r.line, r.owner)
                for r in snapshot.iter_references() if r.kind == kind}

    def test_entity_references(self):
        targets = {t for t, *_ in self.refs("entity")}
        for expected in (
            "binary_sensor.kitchen_motion",  # trigger entity_id
            "sun.sun", "sensor.derived_temp",  # inside a template
            "zone.home", "person.someone",
            "light.kitchen",  # target, scene mapping key, dashboard
            "script.morning",  # target entity_id
            "media_player.missing", "input_boolean.guest_mode",
            "sensor.kitchen_temp",  # templates.yaml
        ):
            self.assertIn(expected, targets)

    def test_non_reference_keys_and_tags_are_skipped(self):
        targets = {t for t, *_ in self.refs("entity")}
        self.assertNotIn("light.not_a_reference", targets)  # description
        self.assertNotIn("sensor.explicit_id", targets)  # default_entity_id
        self.assertNotIn("light.turn_on", targets)  # action
        self.assertNotIn("light.turn_off", targets)  # service, templated action
        # recorder entity_globs pattern; the old behavior read its prefix as an ID
        self.assertFalse(any(t.startswith("sensor.presence_target") for t in targets))
        # recorder exclude entities are still references
        self.assertIn(
            ("sensor.kitchen_temp", "config/configuration.yaml", 19,
             "recorder"),
            self.refs("entity"),
        )

    def test_templated_action_names_are_not_entities(self):
        (self.config / "scripts.yaml").write_text(SCRIPTS_YAML + textwrap.dedent("""\
            pulse:
              sequence:
                - variables:
                    first: "{{ 'cover.close_cover' if is_state('cover.door', 'open') else 'cover.open_cover' }}"
                    other: "{{ 'switch.toggle' }}"
                - action: "{{ first }}"
            """), encoding="utf-8")
        targets = {t for t, *_ in self.refs("entity")}
        self.assertIn("cover.door", targets)
        self.assertNotIn("cover.close_cover", targets)
        self.assertNotIn("cover.open_cover", targets)
        # An action-shaped ID that is in the registry is still a reference.
        self.write_storage("core.entity_registry", {"entities": ENTITIES + [
            entity("switch.toggle", "template", "toggle_switch"),
        ]})
        targets = {t for t, *_ in self.refs("entity")}
        self.assertIn("switch.toggle", targets)

    def test_reference_location_and_owner(self):
        self.assertIn(
            ("binary_sensor.kitchen_motion", "config/automations.yaml", 5,
             "automation 'Kitchen motion'"),
            self.refs("entity"),
        )
        self.assertIn(
            ("light.kitchen", "config/scenes.yaml", 4, "scene 'Movie'"),
            self.refs("entity"),
        )
        self.assertIn(
            ("input_boolean.guest_mode", "config/scripts.yaml", 6, "script.morning"),
            self.refs("entity"),
        )
        owners = {o for t, f, _, o in self.refs("entity") if f.startswith("config/.storage/")}
        self.assertEqual(owners, {"dashboard 'Overview' view 'Home'",
                                  "dashboard 'Ops' view 'ops'"})

    def test_registry_id_references(self):
        add_registry_id_automation(self)
        owner = "automation 'Device steps'"
        self.assertIn(("switch.old_plug", "config/automations.yaml", 49, owner),
                      self.refs("entity"))
        self.assertEqual(self.refs("entity_registry_id"),
                         {(GONE_REG_ID, "config/automations.yaml", 55, owner)})
        # Neither is mistaken for a device reference.
        self.assertEqual({t for t, *_ in self.refs("device")},
                         {MISSING_DEVICE, KITCHEN_DEVICE})

    def test_device_and_area_references(self):
        self.assertEqual(
            {t for t, *_ in self.refs("device")}, {MISSING_DEVICE, KITCHEN_DEVICE}
        )
        self.assertEqual({t for t, *_ in self.refs("area")}, {"attic"})

    def test_action_calls(self):
        calls = {(c.target, c.owner) for c in snapshot.iter_action_calls()}
        self.assertIn(("light.turn_on", "automation 'Kitchen motion'"), calls)
        self.assertIn(("light.turn_off", "automation 'Uses disabled'"), calls)  # service:
        self.assertIn(("script.morning", "dashboard 'Overview' view 'Home'"), calls)
        self.assertIn(("script.loop_script", "script.loop_script"), calls)
        targets = {t for t, _ in calls}
        self.assertNotIn("more-info", targets)
        self.assertEqual(sum(1 for c in snapshot.iter_action_calls()
                             if c.target == "light.turn_off"), 1)  # templated skipped

    def test_yaml_defined_entities(self):
        found = snapshot.yaml_defined_entities()
        self.assertEqual(
            set(found),
            {"sensor.derived_temp", "sensor.explicit_id", "sensor.date_sensor",
             "switch.garage_relay"},
        )
        self.assertEqual(found["sensor.derived_temp"], "config/templates.yaml:2")
        self.assertEqual(found["switch.garage_relay"], "config/configuration.yaml:13")

    def test_mobile_app_notify_services(self):
        phones = snapshot.mobile_app_notify_services()
        self.assertEqual(set(phones), {"mobile_app_test_phone"})
        self.assertEqual(phones["mobile_app_test_phone"]["id"], PHONE_DEVICE)

    def test_small_helpers(self):
        self.assertEqual(snapshot.yaml_section_keys("rest_command"), {"ping_service"})
        self.assertIn("default_config", snapshot.yaml_integrations())
        self.assertEqual(snapshot.custom_component_domains(), set())
        self.assertEqual(snapshot.dashboard_titles(),
                         {"lovelace": "Overview", "lovelace.dashboard_ops": "Ops"})


# --- audit-dead-references.py ------------------------------------------------


class DeadReferencesTest(FixtureCase):
    def classify(self):
        entities = snapshot.entity_registry()
        problems, unverifiable = dead.classify_actions(
            snapshot.iter_action_calls(), entities, {"morning", "loop_script", "unused_script"}
        )
        return ({c.target: (why, match) for c, why, match in problems},
                {c.target: why for c, why in unverifiable})

    def test_classify_actions(self):
        problems, unverifiable = self.classify()
        self.assertEqual(problems, {
            "notify.mobile_app_test_phne": (
                "no mobile_app device with this name", "`notify.mobile_app_test_phone`"),
            "script.nonexistent": ("no such script", ""),
            "rest_command.ping_servce": (
                "no such rest_command", "`rest_command.ping_service`"),
            "frobnicate.run": ("integration not set up", ""),
            "hue.activate_scene": ("integration disabled", ""),
        })
        self.assertEqual(set(unverifiable), {"python_script.do_thing"})

    def test_disabled_phone_and_script(self):
        global DEVICES, ENTITIES
        devices = [dict(d, disabled_by="user") if d["id"] == PHONE_DEVICE else d
                   for d in DEVICES]
        self.write_storage("core.device_registry", {"devices": devices})
        entities = [dict(e, disabled_by="user") if e["entity_id"] == "script.loop_script"
                    else e for e in ENTITIES]
        self.write_storage("core.entity_registry", {"entities": entities})
        problems, _ = self.classify()
        self.assertEqual(problems["notify.mobile_app_test_phone"][0], "device disabled by user")
        self.assertEqual(problems["script.loop_script"][0], "script disabled by user")

    def test_report(self):
        code, report = self.run_main(dead)
        self.assertEqual(code, 0)
        self.assertEqual(summary_counts(report), {
            "Entities missing from the registry": [2, 2],
            "Entities disabled in the registry": [1, 1],
            "Entity registry IDs missing from the registry": [0, 0],
            "Devices missing from the registry": [1, 1],
            "Devices disabled in the registry": [0, 0],
            "Entities whose device is missing from the registry": [0, 0],
            "Areas missing from the registry": [1, 1],
            "Actions with no provider": [5, 5],
            "Actions not verifiable from the snapshot (informational)": [1, 1],
            # Not sensor.explicit_id: its `default_entity_id:` is a
            # definition, not a reference.
            "Entities defined in YAML without `unique_id` (informational)": [1, 1],
        })
        missing = section(report, "Entities missing from the registry")
        self.assertIn("| `light.kitchn` | `light.kitchen` | `config/automations.yaml:40` "
                      "automation 'Uses disabled' |", missing)
        self.assertIn("`media_player.missing`", missing)
        self.assertNotIn("| `zone.home`", missing)
        self.assertNotIn("| `sensor.derived_temp`", missing)
        self.assertIn("`switch.old_plug` | user |",
                      section(report, "Entities disabled in the registry"))

    def test_check_exit_codes(self):
        code, _ = self.run_main(dead, "--check")
        self.assertEqual(code, 1)

    def test_registry_id_references(self):
        add_registry_id_automation(self)
        _, report = self.run_main(dead)
        counts = summary_counts(report)
        self.assertEqual(counts["Entity registry IDs missing from the registry"], [1, 1])
        # The resolved ID points at a disabled entity: one more reference.
        self.assertEqual(counts["Entities disabled in the registry"], [2, 1])
        self.assertIn(
            f"| `{GONE_REG_ID}` | `config/automations.yaml:55` automation 'Device steps' |",
            section(report, "Entity registry IDs missing from the registry"))
        self.assertIn("`config/automations.yaml:49` automation 'Device steps'",
                      section(report, "Entities disabled in the registry"))

    def test_check_fails_on_missing_registry_id_alone(self):
        self.write_storage("lovelace", {"config": {"views": []}})
        (self.config / "automations.yaml").write_text(textwrap.dedent(f"""\
            - id: "1"
              alias: Only this
              triggers:
                - trigger: device
                  device_id: {KITCHEN_DEVICE}
                  entity_id: {GONE_REG_ID}
                  domain: switch
                  type: turned_on
              actions: []
            """), encoding="utf-8")
        code, _ = self.run_main(dead, "--check")
        self.assertEqual(code, 1)

    def test_check_passes_on_clean_snapshot(self):
        (self.config / "automations.yaml").write_text("[]\n", encoding="utf-8")
        self.write_storage("lovelace", {"config": {"views": []}})
        code, report = self.run_main(dead, "--check")
        self.assertEqual(code, 0)
        self.assertIn("## Actions with no provider", report)


# --- audit-orphans.py ---------------------------------------------------------


class OrphansTest(FixtureCase):
    def test_stale_registry_entries(self):
        stale, unverifiable = orphans.stale_registry_entries(
            snapshot.entity_registry(), orphans.helper_items()
        )
        self.assertEqual({e["entity_id"]: why for e, why in stale}, {
            "automation.deleted": "no item with this ID in `automations.yaml`",
            "script.removed": "no item with this ID in `scripts.yaml`",
            "input_number.gone": "not in `.storage/input_number`",
            "sensor.removed_template": "no `template` YAML with `unique_id: gone_uid`",
            "sensor.plug_energy_cost": (
                "energy cost sensor; source `sensor.removed_plug_energy` is not in the registry"),
        })
        self.assertEqual({e["entity_id"]: why for e, why in unverifiable}, {
            "person.someone": "`.storage/person` is not captured",
            "sensor.odd_energy": "unrecognized energy unique_id",
        })

    def test_self_call_is_not_a_use(self):
        used = orphans.usage(snapshot.entity_registry())
        self.assertFalse(used.get("script.loop_script"))
        self.assertEqual(used["script.morning"],
                         {"automation 'Kitchen motion'", "dashboard 'Overview' view 'Home'"})

    def test_report(self):
        code, report = self.run_main(orphans)
        self.assertEqual(code, 0)
        self.assertEqual(summary_counts(report), {
            "Stale registry entries (source removed)": [5],
            "Helpers nothing uses": [1],
            "Scripts nothing calls": [2],
            "Scenes nothing activates": [1],
            "Disabled integrations": [1],
            "Entities disabled by user": [1],
            "Devices disabled by user": [1],
            "Devices with no entities (informational)": [3],
            "Child devices with no entities": [0],
            "Child devices whose parent is missing": [0],
            "Areas with no devices or entities": [1],
            "Floors with no areas": [1],
            "Registry entries not verifiable from the snapshot (informational)": [2],
        })
        self.assertIn("| `input_boolean.vacation` | Vacation |  |",
                      section(report, "Helpers nothing uses"))
        scripts = section(report, "Scripts nothing calls")
        self.assertIn("`script.loop_script`", scripts)
        self.assertIn("`script.unused_script`", scripts)
        self.assertNotIn("script.removed", scripts)  # stale, listed there instead
        self.assertIn("| hue | Hue | user | 1 | 0 |", section(report, "Disabled integrations"))
        self.assertIn("| Garage | ground |", section(report, "Areas with no devices or entities"))
        self.assertIn("| Upper |", section(report, "Floors with no areas"))

    def test_stale_used_entries_are_listed_first(self):
        text = AUTOMATIONS_YAML.replace("light.kitchn", "script.removed")
        (self.config / "automations.yaml").write_text(text, encoding="utf-8")
        _, report = self.run_main(orphans)
        rows = [l for l in section(report, "Stale registry entries").splitlines()
                if l.startswith("| `")]
        self.assertTrue(rows[0].startswith("| `script.removed` |"))
        self.assertTrue(rows[0].endswith("automation 'Uses disabled' |"))

    def test_check_exit_codes(self):
        code, _ = self.run_main(orphans, "--check")
        self.assertEqual(code, 1)
        clean = [e for e in ENTITIES if e["entity_id"] not in {
            "automation.deleted", "script.removed", "input_number.gone",
            "sensor.removed_template", "sensor.plug_energy_cost"}]
        self.write_storage("core.entity_registry", {"entities": clean})
        code, _ = self.run_main(orphans, "--check")
        self.assertEqual(code, 0)


class InventoryTest(FixtureCase):
    # Registry ID of light.kitchen in the fixture's entity registry is
    # "reg-light.kitchen"; device triggers use a 32-hex registry ID, so one
    # is added for this test.
    REG_ID = "e" * 32

    def setUp(self):
        super().setUp()
        entities = [dict(e) for e in ENTITIES]
        for e in entities:
            if e["entity_id"] == "light.kitchen":
                e["id"] = self.REG_ID
        self.write_storage("core.entity_registry", {"entities": entities})
        extra = textwrap.dedent(f"""\
            - id: "1003"
              alias: Remote
              trigger: []
              action:
                - type: turn_on
                  device_id: {KITCHEN_DEVICE}
                  entity_id: {self.REG_ID}
                  domain: light
                - type: turn_on
                  device_id: {KITCHEN_DEVICE}
                  entity_id: {GONE_REG_ID}
                  domain: light
            """)
        (self.config / "automations.yaml").write_text(
            AUTOMATIONS_YAML + extra, encoding="utf-8")

    def names(self):
        return inventory.Names(
            snapshot.entity_registry(), snapshot.device_registry(),
            snapshot.area_registry(),
            {e["entry_id"]: e for e in snapshot.config_entries()},
        )

    def test_describe_trigger(self):
        names = self.names()
        cases = [
            ({"trigger": "state", "entity_id": ["light.kitchen"], "to": "on",
              "for": {"minutes": 5}},
             "state `light.kitchen`, → on, for 0:05:00"),
            ({"platform": "numeric_state", "entity_id": "sensor.kitchen_temp", "below": 2},
             "numeric_state `sensor.kitchen_temp`, below 2"),
            ({"trigger": "device", "device_id": KITCHEN_DEVICE, "domain": "binary_sensor",
              "type": "opened", "entity_id": self.REG_ID},
             "device Kitchen sensor: binary_sensor opened, `light.kitchen`"),
            ({"trigger": "device", "device_id": MISSING_DEVICE, "domain": "mqtt",
              "type": "action", "subtype": "on", "enabled": False},
             "device missing device `f0f0f0f0…`: mqtt action on *(disabled)*"),
            ({"trigger": "time", "at": ["07:00:00", "input_datetime.wake"]},
             "time 07:00:00, `input_datetime.wake`"),
            ({"trigger": "event.received", "target": {"entity_id": "event.button"},
              "options": {"event_type": ["KeyPressed"]}},
             "event.received `event.button`, event_type KeyPressed"),
            ({"trigger": "zone.occupancy_cleared",
              "options": {"zone": "zone.home", "for": {"minutes": 30}}},
             "zone.occupancy_cleared `zone.home`, for 0:30:00"),
            ({"trigger": "webhook", "webhook_id": "REDACTED"}, "webhook"),
        ]
        for trigger, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(inventory.describe_trigger(trigger, names), expected)

    def test_registry_id_resolution(self):
        names = self.names()
        self.assertEqual(names.entity(self.REG_ID), "light.kitchen")
        self.assertEqual(names.entity("light.kitchen"), "light.kitchen")
        self.assertTrue(names.entity("1" * 32).startswith("missing registry ID"))

    def test_report(self):
        code, report = self.run_main(inventory)
        self.assertEqual(code, 0)
        self.assertEqual(summary_counts(report), {
            "Integrations (config entries)": [3],
            "Floors": [2],
            "Areas": [2],
            "Devices": [4],
            "Child devices (counted with their parent)": [0],
            "Entities": [22],
            "Helpers": [6],
            "Dashboards": [2],
            "Automations": [3],
            "Scripts": [3],
            "Scenes": [1],
            "Blueprints": [0],
        })
        self.assertIn("| hue | Hue | user | user | 1 | 0 |", section(report, "Integrations"))
        areas = section(report, "Areas")
        self.assertIn("| Ground | Kitchen | 1 | 2 |", areas)  # light direct, motion via device
        self.assertIn("| Ground | Garage | 0 | 0 |", areas)
        self.assertIn("|  | (no area) | 3 | 20 |", areas)
        devices = section(report, "Devices by area")
        self.assertIn("### Kitchen", devices)
        self.assertIn("| Kitchen sensor | zha |  |  | 2 |  |", devices)
        self.assertIn("| Old plug | zha |  |  | 0 | disabled by user |", devices)
        self.assertIn("| `input_boolean.guest_mode` |  | input_boolean | UI | 2 |",
                      section(report, "Helpers"))
        self.assertIn("| `sensor.derived_temp` | `config/templates.yaml:2` | 1 |",
                      section(report, "Helpers"))
        dash = section(report, "Dashboards")
        self.assertIn("| Ops | `lovelace.dashboard_ops` |  | ops | 1 |", dash)
        self.assertIn("| Overview | `lovelace` |  | Home | 2 |", dash)

        autos = section(report, "Automations")
        kitchen = next(l for l in autos.splitlines() if l.startswith("| Kitchen motion"))
        self.assertIn("(line 1) | single | state `binary_sensor.kitchen_motion` |", kitchen)
        self.assertIn("`light.turn_on`<br>`notify.mobile_app_test_phne`", kitchen)
        self.assertIn("missing device", kitchen)
        remote = next(l for l in autos.splitlines() if l.startswith("| Remote"))
        self.assertIn("| (none) |", remote)
        self.assertIn("`light.kitchen`<br>device 'Kitchen sensor'<br>"
                      "missing registry ID abababab…", remote)

        scripts = section(report, "Scripts")
        self.assertIn(
            "| `script.morning` (line 1) | Morning | single |  | `input_boolean.turn_on` | "
            "`input_boolean.guest_mode` | automation 'Kitchen motion'<br>"
            "dashboard 'Overview' view 'Home' |", scripts)
        self.assertIn("| `script.loop_script` (line 7) |  | single |  | "
                      "`script.loop_script` |  |  |", scripts)
        self.assertIn("| `scene.movie` | Movie | `light.kitchen` |  |",
                      section(report, "Scenes"))


# --- audit-literal-ips.py -----------------------------------------------------

PLUG_DEVICE = "1a" * 16

ESPHOME_PLUG_YAML = """\
substitutions:
  name: plug-1
  friendly_name: Plug 1
esphome:
  name: ${name}
  friendly_name: ${friendly_name}
wifi:
  ssid: !secret wifi_ssid
  # use_address: 192.0.2.99
  manual_ip:
    static_ip: 192.0.2.10
    gateway: 192.0.2.1
    subnet: 255.255.255.0
"""

ESPHOME_DHCP_YAML = """\
esphome:
  name: plug-2
  friendly_name: Plug 2
wifi:
  use_address: 198.51.100.7
"""


class LiteralIpsTest(FixtureCase):
    def setUp(self):
        super().setUp()
        devices = [
            dict(d, configuration_url="http://192.0.2.20:8080/admin",
                 sw_version="1.2.3.4", connections=[["mac", "aa:aa:aa:aa:aa:aa"]])
            if d["id"] == KITCHEN_DEVICE else d
            for d in DEVICES
        ] + [
            device(PLUG_DEVICE, "Plug 1", "e_esp", name_by_user="Desk Lamp",
                   connections=[["mac", "bb:bb:bb:bb:bb:bb"]]),
            device("2b" * 16, "Tailnet host", "e_ts",
                   configuration_url="https://login.tailscale.com/admin/machines/100.101.102.103"),
        ]
        self.write_storage("core.device_registry", {"devices": devices})
        entries = CONFIG_ENTRIES + [
            {"entry_id": "e_esp", "domain": "esphome", "title": "Plug 1",
             "source": "zeroconf", "disabled_by": None},
            {"entry_id": "e_ts", "domain": "tailscale", "title": "Tailnet",
             "source": "user", "disabled_by": None},
            {"entry_id": "e_mqtt", "domain": "mqtt", "title": "192.0.2.30",
             "source": "user", "disabled_by": None},
        ]
        (self.storage / "core.config_entries.summary.json").write_text(
            json.dumps({"entries": entries}, indent=2), encoding="utf-8")
        esphome = self.config / "esphome"
        esphome.mkdir()
        (esphome / "plug-1.yaml").write_text(ESPHOME_PLUG_YAML, encoding="utf-8")
        (esphome / "plug-2.yaml").write_text(ESPHOME_DHCP_YAML, encoding="utf-8")
        self.reservations = self.repo / "reservations.yaml"
        self.reservations.write_text(textwrap.dedent("""\
            reservations:
              - hostname: plug-1
                ipv4: 192.0.2.10
                mac: "BB:BB:BB:BB:BB:BB"
              - hostname: old-sensor
                ipv4: 192.0.2.20
                mac: "CC:CC:CC:CC:CC:CC"
            """), encoding="utf-8")

    def by_address(self, report):
        rows = {}
        for line in section(report, "By address").splitlines():
            m = re.match(r"^\| `([\d.]+)` \| (.*) \|$", line)
            if m:
                rows[m.group(1)] = m.group(2).split(" | ")
        return rows

    def test_report_without_reservations(self):
        code, report = self.run_main(literal_ips)
        self.assertEqual(code, 0)
        self.assertIn("Reservations: not checked.", report)
        rows = self.by_address(report)
        self.assertEqual(set(rows), {
            "100.101.102.103",  # tailscale device URL
            "192.0.2.1",  # rest_command URL and the ESPHome gateway
            "192.0.2.2",  # remote_rpi_gpio host
            "192.0.2.10", "192.0.2.20", "192.0.2.30", "198.51.100.7",
        })  # not 1.2.3.4 (sw_version), 255.255.255.0, or the commented 192.0.2.99
        self.assertEqual(len(rows["192.0.2.10"]), 3)  # no Reservation column
        self.assertEqual(rows["100.101.102.103"][0], "Tailscale")
        self.assertEqual(rows["192.0.2.10"][:2], ["192.0.2.0/24", "Desk Lamp"])
        self.assertEqual(rows["192.0.2.20"][1], "Kitchen sensor")
        # A gateway does not belong to the node that names it.
        self.assertEqual(rows["192.0.2.1"][1], "")
        self.assertIn("ESPHome gateway: plug-1", rows["192.0.2.1"][2])
        self.assertIn("rest_command (`url`)", rows["192.0.2.1"][2])
        self.assertIn("integration title: mqtt (192.0.2.30)", rows["192.0.2.30"][2])

        yaml_rows = section(report, "In automations, scripts, YAML, and dashboards")
        self.assertIn("| `192.0.2.1` |  | `config/configuration.yaml:6` rest_command | `url` |",
                      yaml_rows)
        self.assertIn("| `192.0.2.2` |  | `config/configuration.yaml:11` switch", yaml_rows)
        esp = section(report, "ESPHome nodes")
        self.assertIn("| plug-1 | Desk Lamp | static IP | `192.0.2.10` | "
                      "`config/esphome/plug-1.yaml:11` |", esp)
        self.assertIn("| plug-1 | Desk Lamp | gateway | `192.0.2.1` |", esp)
        self.assertIn("| plug-2 |  | use_address | `198.51.100.7` |", esp)
        self.assertIn("| Kitchen sensor | zha | `192.0.2.20` | 8080 |",
                      section(report, "Device configuration URLs"))
        self.assertIn("| mqtt (192.0.2.30) | `192.0.2.30` |  | 0 |",
                      section(report, "Integration titles"))

    def test_reservations(self):
        code, report = self.run_main(
            literal_ips, "--reservations", str(self.reservations))
        self.assertEqual(code, 0)
        self.assertIn("checked against `reservations.yaml`\n(2 reservations).", report)
        rows = self.by_address(report)
        self.assertEqual(rows["192.0.2.10"][3], "`plug-1`")
        self.assertEqual(rows["192.0.2.20"][3], "`old-sensor` (MAC differs from the HA device)")
        self.assertEqual(rows["192.0.2.30"][3], "")

    def test_bad_reservations_file(self):
        self.reservations.write_text("hosts: []\n", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.run_main(literal_ips, "--reservations", str(self.reservations))

    def test_find_ips_skips_invalid_and_versions(self):
        def scalar(value, key="url"):
            return snapshot.Scalar("f", 1, (key,), value, "tag:yaml.org,2002:str")
        self.assertEqual(list(literal_ips.find_ips(scalar("http://10.0.0.5:81/x"))),
                         [("10.0.0.5", "81")])
        self.assertEqual(list(literal_ips.find_ips(scalar("999.1.1.1 and 1.2.3.4.5"))), [])
        self.assertEqual(list(literal_ips.find_ips(scalar("10.0.0.5", "sw_version"))), [])


class DuplicatesTest(FixtureCase):
    """The base fixture's templates.yaml already holds three entities with
    `state: "1"` under different names (one templated, one with
    default_entity_id, one in a block with its own unique_id)."""

    KITCHEN_REG_ID = "1f" * 16
    AUTO_LINE = AUTOMATIONS_YAML.count("\n") + 1
    SCRIPT_LINE = SCRIPTS_YAML.count("\n") + 1

    def setUp(self):
        super().setUp()
        entities = [dict(e, id=self.KITCHEN_REG_ID) if e["entity_id"] == "light.kitchen"
                    else e for e in ENTITIES]
        entities.append(entity("sensor.ui_average", "min_max", "mm1", "e_mm"))
        self.write_storage("core.entity_registry", {"entities": entities})
        extra = textwrap.dedent(f"""\
            - id: "1101"
              alias: Kitchen motion off
              trigger:
                - platform: state
                  entity_id: binary_sensor.kitchen_motion
                  to: "off"
                - trigger: time
                  at: "07:00:00"
                  enabled: false
              action:
                - service: light.turn_off
                  target:
                    entity_id: light.kitchen
                  data: {{}}
                - choose:
                    - conditions: []
                      sequence:
                        - action: notify.mobile_app_test_phone
                          data:
                            message: Kitchen
            - id: "1102"
              alias: Morning notice
              triggers:
                - trigger: time
                  at: "07:00:00"
              actions:
                - action: notify.mobile_app_test_phone
                  data:
                    message: Kitchen
            - id: "1103"
              alias: Morning notice copy
              description: the same as 1102 in the older syntax
              trigger:
                - platform: time
                  at: "07:00:00"
              action:
                - alias: Tell the phone
                  service: notify.mobile_app_test_phone
                  data:
                    message: "Kitchen"
                  metadata: {{}}
            - id: "1104"
              alias: Device action
              triggers: []
              actions:
                - type: turn_on
                  device_id: {KITCHEN_DEVICE}
                  entity_id: {self.KITCHEN_REG_ID}
                  domain: light
            - id: "1105"
              alias: Battery
              use_blueprint:
                path: someone/low-battery.yaml
                input: {{}}
            """)
        (self.config / "automations.yaml").write_text(
            AUTOMATIONS_YAML + extra, encoding="utf-8")
        (self.config / "scripts.yaml").write_text(SCRIPTS_YAML + textwrap.dedent("""\
            evening:
              alias: Evening
              sequence:
                - action: input_boolean.turn_on
                  target:
                    entity_id: input_boolean.guest_mode
            """), encoding="utf-8")

    def names(self):
        return snapshot.Names(
            snapshot.entity_registry(), snapshot.device_registry(),
            snapshot.area_registry(),
            {e["entry_id"]: e for e in snapshot.config_entries()},
        )

    def auto(self, alias, offset):
        return f"{alias} (line {self.AUTO_LINE + offset})"

    def test_canon(self):
        names = self.names()
        old = {"trigger": [{"platform": "state", "entity_id": "light.kitchen"}],
               "action": [{"service": "light.turn_on", "data": {}, "alias": "x",
                           "target": {"entity_id": self.KITCHEN_REG_ID}}]}
        new = {"triggers": [{"trigger": "state", "entity_id": ["light.kitchen"]}],
               "actions": [{"action": "light.turn_on", "enabled": True,
                            "target": {"entity_id": "light.kitchen"}}]}
        self.assertEqual(duplicates.canon(old, names), duplicates.canon(new, names))
        self.assertEqual(duplicates.canon("{{ a\n   + b }}", names), "{{ a + b }}")
        # `platform:` outside a trigger is an integration, not renamed.
        self.assertEqual(
            duplicates.canon({"platform": "filter", "entity_id": "sensor.x"}, names),
            {"platform": "filter", "entity_id": ["sensor.x"]})
        self.assertEqual(
            duplicates.canon({"id": "1", "alias": "A", "mode": "single"}, names,
                             duplicates.ITEM_LABEL_KEYS),
            {"mode": "single"})

    def test_trigger_subjects(self):
        names = self.names()
        cases = [
            ({"trigger": "state", "entity_id": ["light.kitchen", "switch.old_plug"],
              "to": "on"},
             ["state `light.kitchen`", "state `switch.old_plug`"]),
            ({"platform": "numeric_state", "entity_id": "sensor.kitchen_temp",
              "attribute": "x", "below": 2},
             ["numeric_state `sensor.kitchen_temp` attribute x"]),
            ({"trigger": "device", "device_id": KITCHEN_DEVICE, "domain": "light",
              "type": "turned_on", "entity_id": self.KITCHEN_REG_ID},
             ["device Kitchen sensor: light turned_on `light.kitchen`"]),
            ({"trigger": "time", "at": ["07:00:00", "input_datetime.wake"]},
             ["time 07:00:00", "time `input_datetime.wake`"]),
            ({"trigger": "sun", "event": "sunset", "offset": "00:20:00"}, ["sun sunset"]),
            ({"trigger": "template", "value_template": "{{ a\n  and b }}"},
             ["template {{ a and b }}"]),
            ({"trigger": "webhook", "webhook_id": "REDACTED"}, []),
            ({"trigger": "light.turned_off", "target": {"entity_id": "light.kitchen"}},
             ["light.turned_off `light.kitchen`"]),
            ({"trigger": "calendar", "event": "start", "entity_id": "calendar.x",
              "id": "t1"},
             ['calendar {"entity_id": ["calendar.x"], "event": "start", '
              '"trigger": "calendar"}']),
        ]
        for trigger, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(duplicates.trigger_subjects(trigger, names), expected)

    def test_step_targets(self):
        names = self.names()
        self.assertEqual(duplicates.step_targets(
            {"action": "light.turn_on", "target": {
                "entity_id": ["light.kitchen", "{{ x }}"], "device_id": KITCHEN_DEVICE,
                "area_id": "kitchen"}}, names),
            ["`light.kitchen`", "device 'Kitchen sensor'", "area 'Kitchen'"])
        self.assertEqual(duplicates.step_targets(
            {"type": "turn_on", "device_id": KITCHEN_DEVICE,
             "entity_id": self.KITCHEN_REG_ID, "domain": "light"}, names),
            ["`light.kitchen`"])
        self.assertEqual(duplicates.step_targets({"scene": "scene.movie"}, names),
                         ["`scene.movie`"])
        self.assertEqual(duplicates.step_targets(
            {"condition": "device", "device_id": KITCHEN_DEVICE, "domain": "light",
             "type": "is_on"}, names), [])
        self.assertEqual(duplicates.step_targets({"delay": 1}, names), [])

    def test_iter_steps_finds_nested(self):
        seq = [{"if": [], "then": [{"action": "a.b"}],
                "else": [{"choose": [{"sequence": [{"action": "c.d"}]}],
                          "default": [{"repeat": {"sequence": [{"action": "e.f"}]}}]}]}]
        actions = [s["action"] for s in duplicates.iter_steps(seq) if "action" in s]
        self.assertEqual(actions, ["a.b", "c.d", "e.f"])

    def test_report(self):
        code, report = self.run_main(duplicates)
        self.assertEqual(code, 0)
        counts = {k: v[0] for k, v in summary_counts(report).items()}
        self.assertEqual(counts, {
            "Identical automations (groups)": 1,
            "Identical scripts (groups)": 1,
            "Identical YAML-defined entities (groups)": 1,
            "Trigger sources shared by more than one automation": 2,
            "Entities acted on by more than one automation or script": 2,
            "Action steps with data repeated in more than one automation or "
            "script (informational)": 1,
            "Blueprint automations and scripts, not compared (informational)": 1,
            "Derived helpers set up in the UI, not compared (informational)": 1,
        })

        self.assertIn(
            f"| 1 | {self.auto('Morning notice', 20)}<br>"
            f"{self.auto('Morning notice copy', 29)} |",
            section(report, "Identical automations"))
        self.assertIn(
            f"| 1 | `script.morning` (line 1)<br>`script.evening` (line {self.SCRIPT_LINE}) |",
            section(report, "Identical scripts"))
        ents = section(report, "Identical YAML-defined entities")
        self.assertIn("| 1 | sensor | {{ 'Templated' }} (`config/templates.yaml:7`)<br>"
                      "Something Else (`config/templates.yaml:9`)<br>"
                      "Inner (`config/templates.yaml:14`) |", ents)

        triggers = section(report, "Trigger sources shared by more than one automation")
        self.assertIn(
            "| state `binary_sensor.kitchen_motion` | 2 | Kitchen motion (line 1): "
            "state `binary_sensor.kitchen_motion`<br>"
            f"{self.auto('Kitchen motion off', 0)}: "
            "state `binary_sensor.kitchen_motion`, → off |", triggers)
        # The disabled 07:00 trigger in 1101 is not counted.
        self.assertIn(
            f"| time 07:00:00 | 2 | {self.auto('Morning notice', 20)}: time 07:00:00<br>"
            f"{self.auto('Morning notice copy', 29)}: time 07:00:00 |", triggers)

        targets = section(report, "Entities acted on by more than one automation or script")
        self.assertIn(
            "| `light.kitchen` | 3 | Kitchen motion (line 1): `light.turn_on`<br>"
            f"{self.auto('Kitchen motion off', 0)}: `light.turn_off`<br>"
            f"{self.auto('Device action', 41)}: `device action light turn_on` |", targets)
        self.assertIn(
            "| `input_boolean.guest_mode` | 2 | `script.morning` (line 1): "
            "`input_boolean.turn_on`<br>"
            f"`script.evening` (line {self.SCRIPT_LINE}): `input_boolean.turn_on` |",
            targets)

        steps = section(report, "Action steps with data repeated in more than one "
                                "automation or script")
        self.assertIn(
            '| `notify.mobile_app_test_phone` `{"data": {"message": "Kitchen"}}` | 3 | '
            f"{self.auto('Kitchen motion off', 0)}<br>{self.auto('Morning notice', 20)}<br>"
            f"{self.auto('Morning notice copy', 29)} |", steps)

        not_compared = section(report, "Not compared")
        self.assertIn(f"| {self.auto('Battery', 49)} |", not_compared)
        self.assertIn("| min_max | 1 | `sensor.ui_average` |", not_compared)

    def test_check_exit_codes(self):
        self.assertEqual(self.run_main(duplicates, "--check")[0], 1)
        (self.config / "templates.yaml").write_text(
            '- sensor:\n    - name: A\n      state: "1"\n', encoding="utf-8")
        (self.config / "scripts.yaml").write_text(SCRIPTS_YAML, encoding="utf-8")
        (self.config / "automations.yaml").write_text(AUTOMATIONS_YAML, encoding="utf-8")
        code, report = self.run_main(duplicates, "--check")
        self.assertEqual(code, 0)
        self.assertIn("## Identical automations\n\nSame", report)



# --- Child devices (core.device_registry `child_devices`, HA 2026.12) --------

SWITCH_DEVICE = "ac" * 16  # a made-up network switch, the parent
PORT_1 = "a1" * 16
PORT_2 = "a2" * 16
EMPTY_PORT = "a3" * 16  # child with no entities
STRAY_PORT = "a4" * 16  # child whose parent is not in the registry
GONE_PARENT = "af" * 16
DANGLING_DEVICE = "ad" * 16  # neither a device nor a child device


def child(device_id, name, parent, **extra):
    c = {
        "id": device_id,
        "name": name,
        "name_by_user": None,
        "area_id": None,
        "disabled_by": None,
        "labels": [],
        "config_entry_id": "e_net",
        "config_subentry_id": None,
        "created_at": "2026-12-01T00:00:00+00:00",
        "parent_device_id": parent,
    }
    c.update(extra)
    return c


CHILD_DEVICES = [
    child(PORT_1, "Port 1", SWITCH_DEVICE, area_id="garage"),
    child(PORT_2, "Port 2", SWITCH_DEVICE),
    child(EMPTY_PORT, "Port 3", SWITCH_DEVICE, disabled_by="user"),
    child(STRAY_PORT, "Port 9", GONE_PARENT),
]

CHILD_ENTITIES = [
    entity("sensor.test_switch_uptime", "netgear_x", "n1", "e_net", device_id=SWITCH_DEVICE),
    entity("switch.test_switch_port_1_poe", "netgear_x", "n2", "e_net", device_id=PORT_1),
    entity("sensor.test_switch_port_1_rx", "netgear_x", "n3", "e_net", device_id=PORT_1,
           disabled_by="integration"),
    entity("switch.test_switch_port_2_poe", "netgear_x", "n4", "e_net", device_id=PORT_2),
    entity("switch.stray_port_poe", "netgear_x", "n5", "e_net", device_id=STRAY_PORT),
    entity("sensor.dangling", "netgear_x", "n6", "e_net", device_id=DANGLING_DEVICE),
]


class ChildDevicesTest(FixtureCase):
    """A parent switch with child port devices, as UniFi registers them."""

    def setUp(self):
        super().setUp()
        devices = DEVICES + [
            device(SWITCH_DEVICE, "Test switch", "e_net", manufacturer="Example Networks",
                   model="XS-8", area_id="kitchen"),
        ]
        self.write_storage("core.device_registry",
                           {"devices": devices, "child_devices": CHILD_DEVICES})
        self.write_storage("core.entity_registry", {"entities": ENTITIES + CHILD_ENTITIES})
        entries = CONFIG_ENTRIES + [
            {"entry_id": "e_net", "domain": "netgear_x", "title": "Test network",
             "source": "user", "disabled_by": None},
        ]
        (self.storage / "core.config_entries.summary.json").write_text(
            json.dumps({"entries": entries}, indent=2), encoding="utf-8")
        extra = textwrap.dedent(f"""\
            - id: "1003"
              alias: Port power
              triggers:
                - trigger: device
                  device_id: {PORT_1}
                  domain: netgear_x
                  type: link_down
              actions:
                - action: switch.turn_off
                  target:
                    device_id: {PORT_2}
            """)
        (self.config / "automations.yaml").write_text(AUTOMATIONS_YAML + extra, encoding="utf-8")

    # snapshot.py -------------------------------------------------------------

    def test_registry_api(self):
        self.assertNotIn(PORT_1, snapshot.device_registry())
        children = snapshot.child_device_registry()
        self.assertEqual(set(children), {PORT_1, PORT_2, EMPTY_PORT, STRAY_PORT})
        port = children[PORT_1]
        # Own name and area; manufacturer, model, and entry from the parent.
        self.assertEqual((port["name"], port["area_id"]), ("Port 1", "garage"))
        self.assertEqual((port["manufacturer"], port["model"]), ("Example Networks", "XS-8"))
        self.assertEqual(port["config_entry_id"], "e_net")
        self.assertFalse(port["parent_missing"])
        self.assertTrue(children[STRAY_PORT]["parent_missing"])
        self.assertIsNone(children[STRAY_PORT]["manufacturer"])
        devices = snapshot.all_devices()
        self.assertEqual(snapshot.rollup_device_id(devices, PORT_1), SWITCH_DEVICE)
        self.assertEqual(snapshot.rollup_device_id(devices, SWITCH_DEVICE), SWITCH_DEVICE)
        self.assertEqual(snapshot.rollup_device_id(devices, DANGLING_DEVICE), DANGLING_DEVICE)

    def test_names_qualify_children(self):
        names = snapshot.Names(snapshot.entity_registry(), snapshot.all_devices(), {}, {})
        self.assertEqual(names.device(PORT_1), "Port 1 (Test switch)")
        self.assertEqual(names.device(STRAY_PORT), "Port 9")
        self.assertEqual(names.device(SWITCH_DEVICE), "Test switch")

    def test_registry_without_child_devices_key(self):
        self.write_storage("core.device_registry", {"devices": DEVICES})
        self.assertEqual(snapshot.child_device_registry(), {})
        self.assertEqual(snapshot.all_devices(), snapshot.device_registry())

    # Audits ------------------------------------------------------------------

    def test_inventory_rolls_up(self):
        _, report = self.run_main(inventory)
        counts = summary_counts(report)
        self.assertEqual(counts["Devices"], [5])
        self.assertEqual(counts["Child devices (counted with their parent)"], [4])
        devices = section(report, "Devices by area")
        # Its own entity plus three on ports 1 and 2.
        self.assertIn("| Test switch | netgear_x | Example Networks | XS-8 | 4 (1 disabled) "
                      "| 3 child devices |", devices)
        self.assertNotIn("| Port ", devices)
        # Port 1 is in the garage: its entities count there, not under the switch.
        self.assertIn("| Ground | Garage | 0 | 2 |", section(report, "Areas"))
        self.assertIn("device 'Port 1 (Test switch)'", section(report, "Automations"))

    def test_no_false_dead_references(self):
        code, report = self.run_main(dead, "--check")
        self.assertEqual(code, 1)  # the base fixture has findings of its own
        counts = summary_counts(report)
        self.assertEqual(counts["Devices missing from the registry"], [1, 1])  # MISSING_DEVICE only
        self.assertEqual(counts["Entities whose device is missing from the registry"], [1, 1])
        missing = section(report, "Entities whose device is missing from the registry")
        self.assertIn(f"`{DANGLING_DEVICE}`", missing)
        self.assertIn("`sensor.dangling`", missing)
        self.assertNotIn("stray_port", missing)  # resolves to a child, even an orphaned one
        self.assertNotIn(PORT_1, section(report, "Devices missing or disabled"))
        self.assertNotIn(PORT_2, section(report, "Devices missing or disabled"))

    def test_disabled_child_reference(self):
        text = (self.config / "automations.yaml").read_text().replace(PORT_2, EMPTY_PORT)
        (self.config / "automations.yaml").write_text(text, encoding="utf-8")
        _, report = self.run_main(dead)
        self.assertEqual(summary_counts(report)["Devices disabled in the registry"], [1, 1])
        self.assertIn(f"`{EMPTY_PORT}` (Port 3) | disabled by user |",
                      section(report, "Devices missing or disabled"))

    def test_orphans(self):
        _, report = self.run_main(orphans)
        counts = summary_counts(report)
        self.assertEqual(counts["Child devices with no entities"], [1])
        self.assertEqual(counts["Child devices whose parent is missing"], [1])
        self.assertIn("| Port 3 | Test switch | netgear_x (Test network) |",
                      section(report, "Child devices with no entities"))
        self.assertIn(f"| Port 9 | `{GONE_PARENT}` | netgear_x (Test network) | 1 |",
                      section(report, "Child devices whose parent is missing"))
        empty = section(report, "Devices with no entities")
        self.assertNotIn("Test switch", empty)
        self.assertNotIn("Port", empty)
        # Port 1 puts a device in the garage, so the area is no longer empty.
        self.assertNotIn("Garage", section(report, "Areas with no devices or entities"))
        self.assertIn("device 'Port 3' (child of 'Test switch')",
                      section(report, "Entities and devices disabled by user"))

    def test_duplicates_names_children(self):
        path = self.config / "automations.yaml"
        path.write_text(path.read_text() + textwrap.dedent(f"""\
            - id: "1004"
              alias: Port power off at night
              triggers:
                - trigger: time
                  at: "23:00:00"
              actions:
                - action: switch.turn_off
                  target:
                    device_id: {PORT_2}
            """), encoding="utf-8")
        _, report = self.run_main(duplicates)
        shared = section(report, "Entities acted on by more than one automation or script")
        self.assertIn("| device 'Port 2 (Test switch)' | 2 |", shared)
        self.assertNotIn("missing device", shared)

    def test_literal_ips_in_child_devices(self):
        children = [dict(CHILD_DEVICES[0], name="Port 1 (192.0.2.41)")] + CHILD_DEVICES[1:]
        devices = DEVICES + [device(SWITCH_DEVICE, "Test switch", "e_net",
                                    configuration_url="http://192.0.2.40/")]
        self.write_storage("core.device_registry", {"devices": devices, "child_devices": children})
        _, report = self.run_main(literal_ips)
        urls = section(report, "Device configuration URLs")
        self.assertIn("| Test switch | netgear_x | `192.0.2.40` |", urls)
        self.assertIn("| Port 1 (192.0.2.41) | netgear_x | `192.0.2.41` |", urls)
        # The integration has one device; its ports do not count.
        self.assertEqual(snapshot.child_device_registry()[PORT_1]["config_entry_id"], "e_net")


if __name__ == "__main__":
    unittest.main()
