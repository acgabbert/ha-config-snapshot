"""Tests for scripts/import-backup.py: scan, redaction, allowlist, includes,
normalization, and the import's failure paths.

Run from the repository root:

    .venv/bin/python -m unittest discover -s tests

Everything is synthetic: config files written inline and unprotected backup
archives built in a temporary directory. Nothing reads the real snapshot or a
real backup.

Credential-shaped fixtures (webhook URLs, user:password@ URLs) are built by
concatenation so that gitleaks, which scans this file too, does not match
them in the source. Fixture values are low-entropy on purpose for the same
reason.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tarfile
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))


def load_importer():
    spec = importlib.util.spec_from_file_location("import_backup", SCRIPTS / "import-backup.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


importer = load_importer()

DISCORD_URL = "https://discord.com/api/" + "webhooks/" + "123/" + "notreal"
SLACK_URL = "https://hooks.slack.com/" + "services/" + "T0/B0/notreal"
TEAMS_URL = "https://example.webhook.office.com/" + "webhookb2/notreal"
TELEGRAM_URL = "https://api.telegram.org/" + "bot123:notreal/sendMessage"
USERPASS_URL = "https://user" + ":notreal" + "@example.com/feed"
QUERY_TOKEN_URL = "https://example.com/api?" + "token" + "=notreal"


def scan(text: str, redact: bool = False) -> tuple[str, list[str]]:
    data, findings, _ = importer.scan_and_redact("f.yaml", text.encode(), redact)
    return data.decode(), [f.kind for f in findings]


# --- Sensitive-value scan ---------------------------------------------------


class ScanFindings(unittest.TestCase):
    """Each kind the scan must catch, one line at a time."""

    CASES = {
        "webhook_id: notreal-hook-id": "webhook_id",
        '"webhook_id": "notreal-hook-id",': "webhook_id",
        "password: notreal": "literal password",
        "  api_key: notreal": "literal api_key",
        "token: 'notreal'": "literal token",
        "client_secret: notreal": "literal client_secret",
        '"access_token": "notreal",': "literal access_token",
        "code: 1234": "literal code",
        "arm_code: 1234": "literal arm_code",
        "pin: 0000": "literal pin",
        "Authorization: Bearer notreal": "authorization header",
        "authorization: 'Basic notreal'": "authorization header",
        f"url: {DISCORD_URL}": "credential in URL",
        f"url: {SLACK_URL}": "credential in URL",
        f"url: {TEAMS_URL}": "credential in URL",
        f"url: {TELEGRAM_URL}": "credential in URL",
        f"resource: {USERPASS_URL}": "credential in URL",
        f"resource: {QUERY_TOKEN_URL}": "credential in URL",
        "latitude: 51.5007": "coordinates",
        '"longitude": -0.1246,': "coordinates",
    }

    def test_each_kind_is_found(self):
        for line, kind in self.CASES.items():
            with self.subTest(line=line):
                out, kinds = scan(line + "\n")
                self.assertIn(kind, kinds)
                self.assertEqual(out, line + "\n", "the scan alone must not change the text")

    def test_finding_reports_line_number_not_value(self):
        text = "a: 1\nb: 2\npassword: notreal\n"
        _, findings, _ = importer.scan_and_redact("x/y.yaml", text.encode(), False)
        self.assertEqual([(f.path, f.line, f.kind) for f in findings], [("x/y.yaml", 3, "literal password")])
        self.assertNotIn("notreal", repr(findings))


class ScanAllowed(unittest.TestCase):
    """Values the scan must accept, so real config is not blocked."""

    SAFE = (
        "webhook_id: !secret notreal_hook",
        "webhook_id: REDACTED_0123456789abcdef",
        "password: !secret notreal_pw",
        "api_key: !env_var NOTREAL",
        "token: \"{{ states('input_text.notreal') }}\"",
        "code: '{{ trigger.code }}'",
        "code: \"{% if x %}1{% endif %}\"",
        "password:",
        "password: ''",
        '"password": "",',
        "code: null",
        "pin: ~",
        "latitude: !secret home_lat",
        "latitude: \"{{ state_attr('zone.home', 'latitude') }}\"",
        "url: https://example.com/path/to/thing",
        "url: https://example.com/api?entity=light.kitchen",
        "name: Token reader",
        "barcode: 1234",
        "zipcode: 12345",
        "description: The pin on the left",
        "secret_mode: true",
    )

    def test_no_finding(self):
        for line in self.SAFE:
            with self.subTest(line=line):
                _, kinds = scan(line + "\n")
                self.assertEqual(kinds, [])


class WebhookRedaction(unittest.TestCase):
    def test_redacts_with_stable_placeholder(self):
        text = "trigger:\n  - platform: webhook\n    webhook_id: notreal-hook-id\n"
        out, kinds = scan(text, redact=True)
        self.assertEqual(kinds, [])
        self.assertNotIn("notreal-hook-id", out)
        placeholder = importer.webhook_placeholder("notreal-hook-id")
        self.assertIn(f"webhook_id: {placeholder}\n", out)
        self.assertEqual(scan(text, redact=True)[0], out, "same ID, same placeholder")

    def test_keeps_quotes_and_json(self):
        out, _ = scan('{"webhook_id": "notreal-hook-id", "x": 1}\n', redact=True)
        placeholder = importer.webhook_placeholder("notreal-hook-id")
        self.assertEqual(out, f'{{"webhook_id": "{placeholder}", "x": 1}}\n')

    def test_idempotent(self):
        once, _ = scan("webhook_id: notreal-hook-id\n", redact=True)
        data, findings, redacted = importer.scan_and_redact("f.yaml", once.encode(), True)
        self.assertEqual(data.decode(), once)
        self.assertEqual((findings, redacted), ([], 0))

    def test_secret_reference_untouched(self):
        out, kinds = scan("webhook_id: !secret notreal_hook\n", redact=True)
        self.assertEqual((out, kinds), ("webhook_id: !secret notreal_hook\n", []))

    def test_redaction_does_not_hide_other_findings(self):
        _, kinds = scan("webhook_id: notreal-hook-id\npassword: notreal\n", redact=True)
        self.assertEqual(kinds, ["literal password"])


# --- Personal-identifier redaction ------------------------------------------


class PersonalRedaction(unittest.TestCase):
    def redact(self, text: str) -> tuple[str, dict[str, int]]:
        data, counts = importer.redact_personal(text.encode())
        return data.decode(), counts

    def test_email_stable_and_case_insensitive(self):
        out, counts = self.redact("a: Person.One@Example.com\nb: person.one@example.com\n")
        self.assertNotIn("example.com", out.lower())
        first, second = (line.split(": ")[1] for line in out.splitlines())
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("@redacted.invalid"))
        self.assertEqual(counts["email"], 2)

    def test_email_in_json(self):
        out, _ = self.redact('{"user": "someone@example.org"}\n')
        self.assertRegex(out, r'^\{"user": "redacted-[0-9a-f]{12}@redacted\.invalid"\}$')

    def test_serial_number_key(self):
        out, counts = self.redact('{"serial_number": "NOTREAL123", "model": "X"}\n')
        self.assertEqual(out, '{"serial_number": "REDACTED", "model": "X"}\n')
        self.assertEqual(counts["serial number"], 1)

    def test_serial_inline(self):
        for text, expected in (
            ("name: Plug s/n: NOTREAL123\n", "name: Plug s/n: REDACTED\n"),
            ("serial: NOTREAL123\n", "serial: REDACTED\n"),
            ("Serial number NOTREAL123\n", "Serial number REDACTED\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.redact(text)[0], expected)

    def test_idempotent(self):
        text = 'a: someone@example.org\n{"serial_number": "NOTREAL123"}\nserial: NOTREAL123\n'
        once, _ = self.redact(text)
        twice, counts = self.redact(once)
        self.assertEqual(twice, once)
        self.assertEqual(counts["email"], 0)

    def test_leaves_other_text(self):
        text = "mac: AA:BB:CC:DD:EE:FF\nhost: 192.168.1.50\nentity_id: sensor.serial_port\n"
        self.assertEqual(self.redact(text), (text, {"email": 0, "serial number": 0}))


# --- Allowlist --------------------------------------------------------------


class Allowlist(unittest.TestCase):
    def test_never(self):
        for rel in ("secrets.yaml", "packages/secrets.yaml", "a/b/secrets.yaml", ".storage/auth",
                    ".storage/auth_provider.homeassistant", ".storage/onboarding",
                    ".storage/core.config", ".cloud/remote_ui"):
            with self.subTest(rel=rel):
                self.assertTrue(importer.is_never(rel))
                self.assertFalse(importer.is_candidate(rel))

    def test_not_never(self):
        for rel in (".storage/core.config_entries", ".storage/core.device_registry", "automations.yaml", "my_secrets.yaml"):
            with self.subTest(rel=rel):
                self.assertFalse(importer.is_never(rel))

    def test_candidates(self):
        yes = ("configuration.yaml", "packages/x.yml", "blueprints/automation/a/b.yaml", ".storage/lovelace",
               "custom_components/foo/manifest.json")
        no = ("custom_components/foo/__init__.py", "custom_components/foo/config.yaml", ".storage/sub/x",
              "home-assistant_v2.db", "home-assistant.log", "www/x.png", "tts/x.mp3", "deps/x")
        for rel in yes:
            with self.subTest(rel=rel):
                self.assertTrue(importer.is_candidate(rel))
        for rel in no:
            with self.subTest(rel=rel):
                self.assertFalse(importer.is_candidate(rel))

    def test_select_storage(self):
        names = ("core.device_registry", "core.entity_registry", "core.area_registry", "core.floor_registry",
                 "core.label_registry", "counter", "timer", "schedule", "lovelace", "lovelace.dash_x",
                 "lovelace_dashboards", "lovelace_resources", "input_boolean", "input_datetime",
                 "auth", "auth_provider.homeassistant", "core.config", "core.config_entries", "onboarding",
                 "core.restore_state", "http", "person", "mobile_app", "core.uuid")
        files = {f".storage/{n}": b"{}" for n in names}
        files["automations.yaml"] = b""
        selected = {rel.removeprefix(".storage/") for rel in importer.select_storage(files)}
        self.assertEqual(selected, set(names[:14]))


# --- ESPHome ----------------------------------------------------------------


def scan_esphome(text: str) -> list[str]:
    _, findings, _ = importer.scan_and_redact("esphome/plug-1.yaml", text.encode(), False)
    return [f.kind for f in findings]


class ESPHomeScan(unittest.TestCase):
    FOUND = {
        "    key: notreal": "literal key",
        '    key: "notreal="': "literal key",
        "  password: notreal": "literal password",
        "  ota_password: notreal": "literal ota_password",
        "  wifi_password: 'notreal'": "literal wifi_password",
        "  api_encryption_key: notreal": "literal api_encryption_key",
        "  wifi_psk: notreal": "literal wifi_psk",
        "  password: ${wifi_password}x": "literal password",
        "  pin: 1234": "literal pin",
        "  pin: GPIO12x": "literal pin",
        "  pin: notreal": "literal pin",
        "  pin: P1234": "literal pin",
        "  pin: P15x": "literal pin",
    }
    SAFE = (
        "    key: !secret api_key",
        "  password: ${wifi_password}",
        '  password: "${wifi_password}"',
        "  ota_password: !secret ota_password",
        "  key:",
        "  ssid: Notreal Fallback",
        "  keypad_name: hall",
        "    pin: GPIO12",
        "    pin: gpio5  # relay",
        '    pin: "GPIO0"',
        "    pin: D5",
        "    pin: A0",
        "    pin: P15",
        '    pin: "P26"',
        "    pin: 13",
        "    pin: ${relay_pin}",
        "  pin:",
    )

    def test_found(self):
        for line, kind in self.FOUND.items():
            with self.subTest(line=line):
                self.assertEqual(scan_esphome(line + "\n"), [kind])

    def test_safe(self):
        for line in self.SAFE:
            with self.subTest(line=line):
                self.assertEqual(scan_esphome(line + "\n"), [])

    def test_rules_apply_only_to_esphome(self):
        """Outside esphome/, `key:` and substitution references keep the general rules."""
        self.assertEqual(scan("key: notreal\n")[1], [])
        self.assertEqual(scan("password: ${x}\n")[1], ["literal password"])
        self.assertEqual(scan("pin: GPIO12\n")[1], ["literal pin"])
        self.assertEqual(scan("pin: 12\n")[1], ["literal pin"])
        self.assertEqual(scan("pin: P15\n")[1], ["literal pin"])


class ESPHomeSelection(unittest.TestCase):
    def test_select(self):
        files = {rel: b"" for rel in (
            "esphome/plug-1.yaml", "esphome/plug-2.yml", "esphome/common/s31.yaml",
            "esphome/secrets.yaml", "esphome/common/secrets.yaml", "esphome/.esphome/build/x/x.yaml",
            "esphome/.hidden/x.yaml", "esphome/archive/old.yaml", "esphome/README.md",
            "esphome/plug-1.bin", "configuration.yaml", "packages/esphome.yaml",
        )}
        self.assertEqual(sorted(importer.select_esphome(files)),
                         ["esphome/common/s31.yaml", "esphome/plug-1.yaml", "esphome/plug-2.yml"])

    def test_build_dir_is_never(self):
        self.assertTrue(importer.is_never("esphome/.esphome/build/plug-1/src/main.cpp"))
        self.assertTrue(importer.is_never("esphome/secrets.yaml"))


# --- !include resolution ----------------------------------------------------


class Includes(unittest.TestCase):
    def resolve(self, files: dict[str, str]) -> tuple[set[str], str]:
        err = io.StringIO()
        with redirect_stderr(err):
            selected = importer.resolve_includes({k: v.encode() for k, v in files.items()})
        return selected, err.getvalue()

    def test_reachable_files(self):
        files = {
            "configuration.yaml": (
                "automation: !include automations.yaml\n"
                "script: !include 'scripts.yaml'\n"
                "sensor: !include_dir_merge_list sensors/\n"
                "template: !include_dir_named templates\n"
                "# old: !include commented.yaml\n"
                "  # also: !include commented2.yaml\n"
                "missing: !include missing.yaml\n"
                "bad: !include secrets.yaml\n"
            ),
            "automations.yaml": "[]\n",
            "scripts.yaml": "{}\n",
            "sensors/a.yaml": "- platform: x\n  sub: !include ../nested/b.yaml\n",
            "sensors/deep/c.yml": "[]\n",
            "sensors/readme.txt": "x\n",
            "templates/t.yaml": "{}\n",
            "nested/b.yaml": "{}\n",
            "commented.yaml": "{}\n",
            "commented2.yaml": "{}\n",
            "unreferenced.yaml": "{}\n",
            "secrets.yaml": "x: y\n",
            "packages/p.yaml": "{}\n",
            "packages/secrets.yaml": "x: y\n",
            "blueprints/automation/b.yaml": "{}\n",
        }
        selected, err = self.resolve(files)
        self.assertEqual(selected, {
            "configuration.yaml", "automations.yaml", "scripts.yaml", "sensors/a.yaml", "sensors/deep/c.yml",
            "templates/t.yaml", "nested/b.yaml", "packages/p.yaml", "blueprints/automation/b.yaml",
        })
        self.assertIn("not found in backup: missing.yaml", err)
        self.assertIn("never captured: secrets.yaml", err)

    def test_include_cycle_terminates(self):
        selected, _ = self.resolve({"configuration.yaml": "a: !include a.yaml\n", "a.yaml": "b: !include configuration.yaml\n"})
        self.assertEqual(selected, {"configuration.yaml", "a.yaml"})

    def test_escape_is_refused(self):
        for target in ("../outside.yaml", "/etc/hosts", "sub/../../outside.yaml", ".."):
            for kind in ("!include", "!include_dir_named"):
                with self.subTest(target=target, kind=kind), self.assertRaises(importer.ImportError_):
                    self.resolve({"configuration.yaml": f"x: {kind} {target}\n"})

    def test_escape_from_nested_file(self):
        with self.assertRaises(importer.ImportError_):
            self.resolve({"configuration.yaml": "x: !include sub/a.yaml\n", "sub/a.yaml": "y: !include ../../up.yaml\n"})


# --- Normalization ----------------------------------------------------------


class Normalization(unittest.TestCase):
    def test_registry(self):
        doc = {
            "version": 1,
            "data": {
                "entities": [
                    {"id": "b", "entity_id": "light.b", "modified_at": "2026-11-18", "options": {"x": {"modified_at": 1}}},
                    {"id": "a", "entity_id": "light.a", "modified_at": "2026-11-17"},
                ],
                "deleted_entities": [{"id": "z"}],
            },
        }
        out = importer.normalize_storage("core.entity_registry", json.dumps(doc).encode())
        parsed = json.loads(out)
        self.assertEqual([e["id"] for e in parsed["data"]["entities"]], ["a", "b"])
        self.assertNotIn("deleted_entities", parsed["data"])
        self.assertNotIn("modified_at", out.decode())
        self.assertTrue(out.endswith(b"}\n"))
        self.assertIn(b'\n  "data": {', out, "pretty-printed")

        doc["data"]["entities"].reverse()
        self.assertEqual(importer.normalize_storage("core.entity_registry", json.dumps(doc).encode()), out)

    def test_device_registry_drops_deleted(self):
        doc = {"data": {"devices": [{"id": "2"}, {"id": "1"}], "deleted_devices": [{"id": "0"}]}}
        parsed = json.loads(importer.normalize_storage("core.device_registry", json.dumps(doc).encode()))
        self.assertEqual(parsed, {"data": {"devices": [{"id": "1"}, {"id": "2"}]}})

    def test_device_registry_sorts_child_devices(self):
        doc = {"data": {
            "devices": [{"id": "p"}],
            "child_devices": [{"id": "c2", "parent_device_id": "p"},
                              {"id": "c1", "parent_device_id": "p"}],
        }}
        out = importer.normalize_storage("core.device_registry", json.dumps(doc).encode())
        self.assertEqual([c["id"] for c in json.loads(out)["data"]["child_devices"]], ["c1", "c2"])
        doc["data"]["child_devices"].reverse()
        self.assertEqual(importer.normalize_storage("core.device_registry", json.dumps(doc).encode()), out)

    def test_other_storage_keeps_lists(self):
        doc = {"data": {"items": [{"id": "b"}, {"id": "a"}], "deleted_devices": [1]}}
        parsed = json.loads(importer.normalize_storage("input_boolean", json.dumps(doc).encode()))
        self.assertEqual(parsed, doc)

    def test_config_entries_summary(self):
        doc = {"data": {"entries": [
            {"entry_id": "2", "domain": "zha", "title": "Z", "source": "user", "disabled_by": None,
             "data": {"password": "notreal"}, "options": {"token": "notreal"}, "unique_id": "u"},
            {"entry_id": "1", "domain": "met", "title": "Home", "source": "onboarding", "disabled_by": "user"},
        ]}}
        out = importer.summarize_config_entries(json.dumps(doc).encode())
        parsed = json.loads(out)
        self.assertEqual([e["domain"] for e in parsed["entries"]], ["met", "zha"])
        self.assertEqual(set(parsed["entries"][0]), set(importer.CONFIG_ENTRY_FIELDS))
        self.assertNotIn(b"notreal", out)

    def test_manifest_summary(self):
        doc = {"domain": "foo", "name": "Foo", "version": "1.0", "documentation": "https://x", "issue_tracker": "https://y",
               "requirements": ["pkg==1"], "codeowners": ["@someone"], "config_flow": True}
        parsed = json.loads(importer.summarize_manifest(json.dumps(doc).encode()))
        self.assertEqual(set(parsed), set(importer.MANIFEST_FIELDS))


# --- run(): end to end ------------------------------------------------------

REGISTRY = {"version": 1, "data": {"entities": [{"id": "1", "entity_id": "light.a"}], "deleted_entities": []}}


def base_files() -> dict[str, bytes]:
    return {
        "configuration.yaml": b"automation: !include automations.yaml\nrecorder:\n",
        "automations.yaml": b"- id: '1'\n  alias: A\n  triggers: []\n  actions: []\n",
        "secrets.yaml": b"x: notreal\n",
        ".storage/core.entity_registry": json.dumps(REGISTRY).encode(),
        ".storage/core.config_entries": json.dumps({"data": {"entries": [
            {"entry_id": "1", "domain": "x", "title": "X", "source": "user", "disabled_by": None, "data": {"password": "notreal"}},
        ]}}).encode(),
        ".storage/auth": b'{"data": {"users": []}}',
        ".storage/core.config": b'{"data": {"latitude": 51.5}}',
        ".storage/onboarding": b"{}",
        ".storage/core.restore_state": b"{}",
        "custom_components/foo/manifest.json": json.dumps({"domain": "foo", "version": "1", "requirements": ["x"]}).encode(),
        "custom_components/foo/__init__.py": b"PASSWORD = 'notreal'\n",
        "home-assistant_v2.db": b"SQLite format 3\x00",
        "home-assistant.log": b"log\n",
        ".cloud/remote": b"x",
    }


class ImportRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.output = self.root / "out" / "config"
        self.stats = self.root / "out" / "stats"

    def tearDown(self):
        self.tmp.cleanup()

    def backup(self, files: dict[str, bytes], metadata: bool = True, inner: bool = True) -> Path:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for rel, data in files.items():
                info = tarfile.TarInfo(f"./data/{rel}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        members = []
        if metadata:
            members.append(("backup.json", json.dumps({"name": "t", "slug": "t", "protected": False}).encode()))
        if inner:
            members.append(("homeassistant.tar.gz", buf.getvalue()))
        path = self.root / "backup.tar"
        with tarfile.open(path, "w") as outer:
            for name, data in members:
                info = tarfile.TarInfo(f"./{name}")
                info.size = len(data)
                outer.addfile(info, io.BytesIO(data))
        return path

    def run_import(self, backup: Path, redact: bool = False, esphome: bool = False) -> tuple[int, str, str]:
        args = Namespace(backup=str(backup), key_stdin=False, redact_webhook_ids=redact, esphome=esphome,
                         output=str(self.output), stats=False, stats_output=str(self.stats))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err), redirect_stdout(out):
            code = importer.run(args)
        return code, out.getvalue(), err.getvalue()

    def existing_output(self) -> Path:
        self.output.mkdir(parents=True)
        marker = self.output / "marker.yaml"
        marker.write_text("previous import\n")
        return marker

    def written(self) -> set[str]:
        return {p.relative_to(self.output).as_posix() for p in self.output.rglob("*") if p.is_file()}

    def test_writes_only_the_allowlist(self):
        code, out, err = self.run_import(self.backup(base_files()))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.written(), {
            "configuration.yaml", "automations.yaml", ".storage/core.entity_registry",
            ".storage/core.config_entries.summary.json", "custom_components/foo/manifest.json",
        })
        everything = b"".join((self.output / rel).read_bytes() for rel in self.written())
        self.assertNotIn(b"notreal", everything)
        self.assertNotIn(b"requirements", everything)
        self.assertFalse(self.stats.exists())
        self.assertIn("Not captured", out)
        self.assertIn("core.restore_state", out)

    def test_replaces_previous_output(self):
        marker = self.existing_output()
        code, _, err = self.run_import(self.backup(base_files()))
        self.assertEqual(code, 0, err)
        self.assertFalse(marker.exists())

    def test_reimport_is_byte_identical(self):
        files = base_files()
        self.assertEqual(self.run_import(self.backup(files))[0], 0)
        first = {rel: (self.output / rel).read_bytes() for rel in self.written()}
        registry = json.loads(files[".storage/core.entity_registry"])
        registry["data"]["entities"][0]["modified_at"] = "2026-11-19T00:00:00"
        registry["data"]["deleted_entities"] = [{"id": "gone"}]
        files[".storage/core.entity_registry"] = json.dumps(registry).encode()
        self.assertEqual(self.run_import(self.backup(files))[0], 0)
        self.assertEqual({rel: (self.output / rel).read_bytes() for rel in self.written()}, first)

    def test_scan_finding_writes_nothing(self):
        marker = self.existing_output()
        files = base_files()
        files["automations.yaml"] += b"- id: '2'\n  actions:\n    - action: rest_command.x\n      data:\n        password: notreal\n"
        code, out, err = self.run_import(self.backup(files))
        self.assertEqual(code, 2)
        self.assertIn("automations.yaml:", err)
        self.assertIn("literal password", err)
        self.assertNotIn("notreal", err + out)
        self.assertEqual(self.written(), {"marker.yaml"})
        self.assertEqual(marker.read_text(), "previous import\n")

    def test_webhook_fails_without_flag_and_redacts_with_it(self):
        files = base_files()
        files["automations.yaml"] = b"- id: '1'\n  triggers:\n    - trigger: webhook\n      webhook_id: notreal-hook-id\n"
        code, _, err = self.run_import(self.backup(files))
        self.assertEqual(code, 2)
        self.assertIn("automations.yaml:4: webhook_id", err)
        self.assertFalse(self.output.exists())

        code, out, err = self.run_import(self.backup(files), redact=True)
        self.assertEqual(code, 0, err)
        self.assertIn("Redacted 1 webhook ID(s)", out)
        text = (self.output / "automations.yaml").read_text()
        self.assertNotIn("notreal-hook-id", text)
        self.assertIn(importer.webhook_placeholder("notreal-hook-id"), text)

    def test_personal_identifiers_redacted_in_storage(self):
        files = base_files()
        files[".storage/core.device_registry"] = json.dumps({"data": {"devices": [
            {"id": "1", "serial_number": "NOTREAL123", "name_by_user": "someone@example.org"},
        ]}}).encode()
        code, out, err = self.run_import(self.backup(files))
        self.assertEqual(code, 0, err)
        text = (self.output / ".storage/core.device_registry").read_text()
        self.assertNotIn("NOTREAL123", text)
        self.assertNotIn("example.org", text)
        self.assertIn("Redacted 1 email(s).", out)

    def test_include_escape_writes_nothing(self):
        marker = self.existing_output()
        files = base_files()
        files["configuration.yaml"] = b"automation: !include ../outside.yaml\n"
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(importer.ImportError_, "escapes /config"):
            self.run_import(self.backup(files))
        self.assertEqual(self.written(), {marker.name})

    def test_selection_regression_is_refused(self):
        """The never-list guard before writing holds even if selection lets a path through."""
        files = base_files()
        files["configuration.yaml"] = b"x: !include secrets.yaml\n"
        with mock.patch.object(importer, "is_candidate", lambda rel: True), \
             mock.patch.object(importer, "resolve_includes", lambda f: {"configuration.yaml", "secrets.yaml"}), \
             redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(importer.ImportError_, "never-captured"):
            self.run_import(self.backup(files))
        self.assertFalse(self.output.exists())

    def test_layout_errors(self):
        no_config = {k: v for k, v in base_files().items() if k != "configuration.yaml"}
        for name, backup, message in (
            ("no backup.json", lambda: self.backup(base_files(), metadata=False), "backup.json not found"),
            ("no core archive", lambda: self.backup(base_files(), inner=False), "No Home Assistant core archive"),
            ("no configuration.yaml", lambda: self.backup(no_config), "configuration.yaml not found"),
        ):
            with self.subTest(name), redirect_stdout(io.StringIO()), self.assertRaisesRegex(importer.ImportError_, message):
                self.run_import(backup())
        self.assertFalse(self.output.exists())

    def test_esphome_opt_in(self):
        files = base_files()
        files["esphome/plug-1.yaml"] = b"api:\n  encryption:\n    key: !secret api_key\n"
        files["esphome/secrets.yaml"] = b"api_key: notreal\n"
        files["esphome/.esphome/storage/plug-1.yaml.json"] = b"{}"

        code, out, err = self.run_import(self.backup(files))
        self.assertEqual(code, 0, err)
        self.assertFalse(any(rel.startswith("esphome/") for rel in self.written()))
        self.assertIn("esphome/ (1)", out)

        code, out, err = self.run_import(self.backup(files), esphome=True)
        self.assertEqual(code, 0, err)
        self.assertEqual({rel for rel in self.written() if rel.startswith("esphome/")}, {"esphome/plug-1.yaml"})

    def test_esphome_literal_key_writes_nothing(self):
        files = base_files()
        files["esphome/plug-1.yaml"] = b"api:\n  encryption:\n    key: notreal\n"
        code, out, err = self.run_import(self.backup(files), esphome=True)
        self.assertEqual(code, 2)
        self.assertIn("esphome/plug-1.yaml:3: literal key", err)
        self.assertNotIn("notreal", err + out)
        self.assertFalse(self.output.exists())

    def test_esphome_flag_without_files_warns(self):
        code, _, err = self.run_import(self.backup(base_files()), esphome=True)
        self.assertEqual(code, 0, err)
        self.assertIn("no ESPHome YAML", err)

    def test_missing_backup(self):
        with self.assertRaisesRegex(importer.ImportError_, "Backup not found"):
            self.run_import(self.root / "nope.tar")


if __name__ == "__main__":
    unittest.main()
