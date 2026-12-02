#!/usr/bin/env python3
"""Report duplicated and overlapping automations, scripts, and YAML entities.

Duplicates are items whose definitions are identical once labels (alias,
name, ID, description) are set aside. Overlaps are automations that react
to the same trigger source, entities that more than one automation or
script acts on, and action steps repeated across them. Each one is a
consolidation candidate to confirm in Home Assistant, not a fault.

Reads only the snapshot in config/ and writes reports/duplicates.md.
Never connects to Home Assistant.

    .venv/bin/python scripts/audit-duplicates.py          # write the report
    .venv/bin/python scripts/audit-duplicates.py --check  # also exit 1 on identical items
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshot  # noqa: E402
from snapshot import as_list, code, describe_trigger  # noqa: E402

REPORT = snapshot.REPO / "reports" / "duplicates.md"

# Integrations that only derive entities from other entities. Set up in the
# UI, their definitions live in core.config_entries, which is captured only
# as a summary, so they cannot be compared.
DERIVED_PLATFORMS = frozenset({
    "derivative", "filter", "group", "history_stats", "integration", "min_max",
    "statistics", "switch_as_x", "template", "threshold", "tod", "trend",
    "utility_meter",
})
# Keys that label an automation or script without changing what it does.
ITEM_LABEL_KEYS = frozenset({"id", "alias", "description", "icon"})
# Keys that label a YAML-defined entity without changing what it does.
ENTITY_LABEL_KEYS = frozenset({
    "name", "unique_id", "default_entity_id", "object_id", "icon", "friendly_name",
})
# Pre-2024.10 singular keys, which HA still accepts, mapped to the plural.
PLURAL_KEYS = {"trigger": "triggers", "condition": "conditions", "action": "actions"}
# Keys the UI editor writes empty; `data: {}` acts the same as no `data`.
EMPTY_DROPPED = frozenset({"data", "metadata", "target", "variables"})
# Step keys that hold nested action sequences.
NESTED_SEQUENCE_KEYS = ("then", "else", "sequence", "default", "parallel")
TEMPLATE_SHOWN = 80
STEP_SHOWN = 100


@dataclass(frozen=True)
class Actor:
    """An automation or script, as the report names it."""

    label: str  # "Alias (line N)" or "`script.x` (line N)"
    kind: str  # "automation" or "script"


def table(header: list[str], rows: list[list[str]], align: str = "") -> list[str]:
    """A Markdown table; `align` is one character per column, "r" for right."""
    if not rows:
        return ["None.", ""]
    seps = [" ---: |" if a == "r" else " --- |" for a in align.ljust(len(header), "l")]
    out = ["| " + " | ".join(header) + " |", "|" + "".join(seps)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return out + [""]


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", str(text)).strip()


def short(text: str, limit: int) -> str:
    text = squash(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --- Canonical form ----------------------------------------------------------


def canon(value, names: snapshot.Names, drop: frozenset = frozenset(),
          trigger: bool = False):
    """A comparable form of a YAML value.

    Step labels (`alias`) and `enabled: true` are dropped at every level, and
    `drop` keys at the top level only, as are empty `data:`, `metadata:`,
    `target:`, and `variables:`. Singular keys become plural,
    `service:` becomes `action:`, `platform:` in a trigger becomes
    `trigger:`, registry IDs under `entity_id:` resolve to entity IDs, entity
    ID lists are sorted, and whitespace in strings is collapsed so that a
    reflowed template compares equal.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            k = str(k)
            if k in drop or k == "alias" or (k == "enabled" and v is True):
                continue
            if k in EMPTY_DROPPED and v in ({}, None):
                continue
            if k == "service" and isinstance(v, str):
                k = "action"
            elif k in PLURAL_KEYS and isinstance(v, (list, dict)):
                k = PLURAL_KEYS[k]
            elif k == "platform" and trigger:
                k = "trigger"
            if k == "entity_id":
                ids = [names.entity(x) if isinstance(x, str) else x for x in as_list(v)]
                out[k] = sorted(ids, key=str) if len(ids) != 1 else ids
                continue
            out[k] = canon(v, names, trigger=k in ("triggers", "wait_for_trigger"))
        return out
    if isinstance(value, list):
        return [canon(v, names, trigger=trigger) for v in value]
    if isinstance(value, str):
        return squash(value)
    return value


def key_of(value) -> str:
    return json.dumps(value, sort_keys=True, default=str)


# --- Triggers ----------------------------------------------------------------


def trigger_subjects(t, names: snapshot.Names) -> list[str]:
    """What a trigger reacts to, one string per entity, time, or event.

    Two triggers with a subject in common fire on the same thing, even if
    their `to:`, `for:`, or offset differ; the report shows each in full.
    """
    if not isinstance(t, dict):
        return []
    platform = str(t.get("trigger") or t.get("platform") or "?")

    def ents(value) -> list[str]:
        return [names.entity(x) for x in as_list(value) if isinstance(x, str)]

    if platform in ("state", "numeric_state"):
        attr = f" attribute {t['attribute']}" if t.get("attribute") else ""
        return [f"{platform} `{e}`{attr}" for e in ents(t.get("entity_id"))]
    if platform == "device":
        what = " ".join(str(t[k]) for k in ("domain", "type", "subtype") if t.get(k))
        ent = t.get("entity_id")
        suffix = f" `{names.entity(ent)}`" if isinstance(ent, str) else ""
        return [f"device {names.device(str(t.get('device_id', '')))}: {what}{suffix}"]
    if platform == "time":
        return [
            f"time `{v}`" if snapshot.ENTITY_ID_RE.match(str(v)) else f"time {v}"
            for v in as_list(t.get("at"))
        ]
    if platform == "time_pattern":
        return ["time_pattern " + " ".join(
            f"{k}={t[k]}" for k in ("hours", "minutes", "seconds") if k in t)]
    if platform in ("sun", "homeassistant"):
        return [f"{platform} {t.get('event', '')}"]
    if platform == "event":
        return [f"event {e}" for e in as_list(t.get("event_type"))]
    if platform == "mqtt":
        return [f"mqtt topic {t.get('topic', '')}"]
    if platform == "zone":
        return [f"zone `{e}` {t.get('event', '')} {t.get('zone', '')}".strip()
                for e in ents(t.get("entity_id"))]
    if platform == "template":
        return [f"template {squash(t.get('value_template', ''))}"]
    if platform == "webhook":
        return []  # webhook IDs may be redacted placeholders; not compared
    if "." in platform:
        # New-style triggers: `trigger: light.turned_off` with a target.
        target = t.get("target") if isinstance(t.get("target"), dict) else {}
        subjects = [f"{platform} `{e}`" for e in ents(target.get("entity_id"))]
        subjects += [f"{platform} {names.device(str(d))}"
                     for d in as_list(target.get("device_id"))]
        subjects += [f"{platform} area {names.area(str(a))}"
                     for a in as_list(target.get("area_id"))]
        options = t.get("options") if isinstance(t.get("options"), dict) else {}
        for key in ("zone", "entity_id"):
            subjects += [f"{platform} `{e}`" for e in ents(options.get(key))]
        return subjects or [platform]
    rest = {k: v for k, v in t.items() if k not in ("id", "enabled", "for", "alias")}
    return [f"{platform} {key_of(canon(rest, names))}"]


# --- Action steps ------------------------------------------------------------


def iter_steps(sequence):
    """Every step in an action sequence, nested ones included."""
    for step in as_list(sequence):
        if not isinstance(step, dict):
            continue
        yield step
        for key, value in step.items():  # in document order
            if key in NESTED_SEQUENCE_KEYS:
                yield from iter_steps(value)
            elif key == "choose":
                for option in as_list(value):
                    if isinstance(option, dict):
                        yield from iter_steps(option.get("sequence"))
            elif key == "repeat" and isinstance(value, dict):
                yield from iter_steps(value.get("sequence"))


def step_action(step: dict) -> str | None:
    """The action a step performs, or None for control flow and conditions."""
    action = step.get("action", step.get("service"))
    if isinstance(action, str) and snapshot.ACTION_RE.match(action.strip()):
        return action.strip()
    if all(k in step for k in ("device_id", "domain", "type")) and "condition" not in step:
        return f"device action {step['domain']} {step['type']}"
    if isinstance(step.get("scene"), str):
        return "scene"
    return None


def step_targets(step: dict, names: snapshot.Names) -> list[str]:
    """Entities, devices, and areas a step acts on."""
    action = step_action(step)
    if action is None:
        return []
    if action == "scene":
        return [f"`{step['scene']}`"]
    if action.startswith("device action"):
        ent = step.get("entity_id")
        if isinstance(ent, str):
            return [f"`{names.entity(ent)}`"]
        return [f"device '{names.device(str(step.get('device_id', '')))}'"]
    out = []
    target = step.get("target") if isinstance(step.get("target"), dict) else {}
    data = step.get("data") if isinstance(step.get("data"), dict) else {}
    for source in (target, step, data):
        for v in as_list(source.get("entity_id")):
            if isinstance(v, str) and (e := names.entity(v)) and snapshot.ENTITY_ID_RE.match(e):
                out.append(f"`{e}`")
        for v in as_list(source.get("device_id")):
            if isinstance(v, str) and snapshot.DEVICE_ID_RE.match(v):
                out.append(f"device '{names.device(v)}'")
        for v in as_list(source.get("area_id")):
            if isinstance(v, str) and not snapshot._is_template(v):
                out.append(f"area '{names.area(v)}'")
    return out


def describe_step(step_key: str) -> str:
    """The canonical step without its action, shortened for a table cell."""
    step = json.loads(step_key)
    action = step.pop("action", None) or step_action(step) or ""
    if action.startswith("device action"):
        for k in ("domain", "type", "device_id"):
            step.pop(k, None)
    rest = json.dumps(step, sort_keys=True, ensure_ascii=False) if step else ""
    return f"`{action}`" + (f" `{short(rest, STEP_SHOWN)}`" if rest else "")


# --- YAML-defined entities ---------------------------------------------------


@dataclass(frozen=True)
class YamlEntity:
    domain: str
    label: str
    location: str  # "config/file.yaml:line"
    key: str  # canonical definition


def yaml_entities(names: snapshot.Names) -> list[YamlEntity]:
    """Entities defined in the captured YAML, with comparable definitions.

    Trigger-based template entities carry their block's triggers and actions
    in the definition, so two entities only match if those match too.
    """
    out: list[YamlEntity] = []

    def add(domain, item, node, file, context=None):
        if not isinstance(item, dict) or node is None:
            return
        label = (item.get("name") or item.get("default_entity_id")
                 or item.get("unique_id") or "(unnamed)")
        definition = {"domain": domain,
                      "entity": canon(item, names, ENTITY_LABEL_KEYS)}
        if context:
            definition["block"] = context
        out.append(YamlEntity(domain, str(label), f"{file}:{node.start_mark.line + 1}",
                              key_of(definition)))

    data, root = snapshot.load_yaml("templates.yaml")
    file = "config/templates.yaml"
    for i, block in enumerate(as_list(data)):
        if not isinstance(block, dict):
            continue
        context = canon({k: v for k, v in block.items()
                         if k not in snapshot.ENTITY_DOMAINS},
                        names, frozenset({"unique_id"}))
        for domain, items in block.items():
            if domain in snapshot.ENTITY_DOMAINS:
                for j, item in enumerate(as_list(items)):
                    add(domain, item, snapshot.node_get(root, i, domain, j), file, context)

    data, root = snapshot.load_yaml("sensors.yaml")
    for i, item in enumerate(as_list(data)):
        add("sensor", item, snapshot.node_get(root, i), "config/sensors.yaml")

    for name in ("mqtt.yaml", "configuration.yaml"):
        data, root = snapshot.load_yaml(name)
        if not isinstance(data, dict):
            continue
        for domain, items in data.items():
            if domain in snapshot.ENTITY_DOMAINS and isinstance(items, list):
                for j, item in enumerate(items):
                    add(domain, item, snapshot.node_get(root, domain, j), f"config/{name}")
    return out


# --- Report ------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true",
        help="exit 1 if identical automations, scripts, or YAML entities are found",
    )
    args = parser.parse_args()

    entities = snapshot.entity_registry()
    names = snapshot.Names(
        entities, snapshot.device_registry(), snapshot.area_registry(),
        {e["entry_id"]: e for e in snapshot.config_entries()},
    )

    automations, auto_root = snapshot.load_yaml("automations.yaml")
    scripts, script_root = snapshot.load_yaml("scripts.yaml")
    automations = automations if isinstance(automations, list) else []
    scripts = scripts if isinstance(scripts, dict) else {}

    # (actor, triggers, action sequence) for every automation and script.
    actors: list[tuple[Actor, list, list]] = []
    blueprint_uses: list[Actor] = []
    identical_autos: dict[str, list[Actor]] = defaultdict(list)
    for i, a in enumerate(automations):
        if not isinstance(a, dict):
            continue
        line = snapshot.node_get(auto_root, i).start_mark.line + 1
        actor = Actor(f"{a.get('alias') or a.get('id') or 'automation'} (line {line})",
                      "automation")
        identical_autos[key_of(canon(a, names, ITEM_LABEL_KEYS))].append(actor)
        if "use_blueprint" in a:
            blueprint_uses.append(actor)
            continue
        triggers = as_list(a.get("triggers", a.get("trigger")))
        actions = as_list(a.get("actions", a.get("action")))
        actors.append((actor, triggers, actions))

    identical_scripts: dict[str, list[Actor]] = defaultdict(list)
    for name, s in scripts.items():
        if not isinstance(s, dict):
            continue
        line = next(k.start_mark.line + 1 for k, _ in script_root.value
                    if k.value == name)
        actor = Actor(f"`script.{name}` (line {line})", "script")
        identical_scripts[key_of(canon(s, names, ITEM_LABEL_KEYS))].append(actor)
        if "use_blueprint" in s:
            blueprint_uses.append(actor)
            continue
        actors.append((actor, [], as_list(s.get("sequence"))))

    dup_autos = [g for g in identical_autos.values() if len(g) > 1]
    dup_scripts = [g for g in identical_scripts.values() if len(g) > 1]

    by_definition: dict[str, list[YamlEntity]] = defaultdict(list)
    for e in yaml_entities(names):
        by_definition[e.key].append(e)
    dup_entities = [g for g in by_definition.values() if len(g) > 1]

    # Shared trigger subjects: {subject: {actor: [trigger descriptions]}}.
    subjects: dict[str, dict[Actor, list[str]]] = defaultdict(lambda: defaultdict(list))
    for actor, triggers, _ in actors:
        for t in triggers:
            if isinstance(t, dict) and t.get("enabled") is False:
                continue
            for subject in dict.fromkeys(trigger_subjects(t, names)):
                subjects[subject][actor].append(describe_trigger(t, names))
    shared_triggers = sorted(
        ((s, users) for s, users in subjects.items() if len(users) > 1),
        key=lambda p: (-len(p[1]), p[0]),
    )

    # Targets and repeated steps: {target: {actor: [actions]}}, {step: {actors}}.
    targets: dict[str, dict[Actor, set[str]]] = defaultdict(lambda: defaultdict(set))
    steps: dict[str, set[Actor]] = defaultdict(set)
    for actor, _, actions in actors:
        for step in iter_steps(actions):
            action = step_action(step)
            if action is None or step.get("enabled") is False:
                continue
            for target in step_targets(step, names):
                targets[target][actor].add(action)
            nested = {k: v for k, v in step.items()
                      if k not in NESTED_SEQUENCE_KEYS and k not in ("choose", "repeat")}
            if nested.get("data"):
                steps[key_of(canon(nested, names))].add(actor)
    shared_targets = sorted(
        ((t, users) for t, users in targets.items() if len(users) > 1),
        key=lambda p: (-len(p[1]), p[0]),
    )
    repeated_steps = sorted(
        ((s, users) for s, users in steps.items() if len(users) > 1),
        key=lambda p: (-len(p[1]), p[0]),
    )

    ui_derived: dict[str, list[str]] = defaultdict(list)
    for eid, e in sorted(entities.items()):
        if e["platform"] in DERIVED_PLATFORMS and e["config_entry_id"]:
            ui_derived[e["platform"]].append(eid)

    lines = [
        "# Duplicates and overlaps",
        "",
        "Generated by `scripts/audit-duplicates.py` from the snapshot in",
        "`config/`. Do not edit by hand; re-run the script after each import.",
        "",
        "Duplicates are automations, scripts, and YAML-defined entities whose",
        "definitions are identical apart from labels (alias, name, ID,",
        "description, icon). Overlaps are automations that react to the same",
        "trigger source, entities that more than one automation or script",
        "acts on, and action steps repeated across them. Each row is a",
        "consolidation candidate to confirm in Home Assistant, not a fault:",
        "a light that an automation turns on and another turns off is",
        "expected.",
        "",
        "Scanned: `automations.yaml`, `scripts.yaml`, `templates.yaml`,",
        "`sensors.yaml`, `mqtt.yaml`, and entity platforms in",
        "`configuration.yaml`. Disabled triggers and steps (`enabled: false`)",
        "are skipped. Not seen: what blueprint automations trigger on and do",
        "(only their inputs are captured), whether an automation is turned",
        "off (see `stats/`), templated targets, scenes, dashboards, and",
        "helpers set up in the UI, whose definitions are not captured.",
        "",
        "| Finding | Count |",
        "| --- | ---: |",
    ]
    summary = [
        ("Identical automations (groups)", dup_autos),
        ("Identical scripts (groups)", dup_scripts),
        ("Identical YAML-defined entities (groups)", dup_entities),
        ("Trigger sources shared by more than one automation", shared_triggers),
        ("Entities acted on by more than one automation or script", shared_targets),
        ("Action steps with data repeated in more than one automation or "
         "script (informational)", repeated_steps),
        ("Blueprint automations and scripts, not compared (informational)",
         blueprint_uses),
        ("Derived helpers set up in the UI, not compared (informational)",
         [e for es in ui_derived.values() for e in es]),
    ]
    for title, items in summary:
        lines.append(f"| {title} | {len(items)} |")
    lines.append("")

    lines += [
        "## Identical automations",
        "",
        "Same triggers, conditions, actions, and mode. Keep one; if both are",
        "on, every action runs twice.",
        "",
    ]
    lines += table(["Group", "Automations"], [
        [str(n), "<br>".join(a.label for a in g)] for n, g in enumerate(dup_autos, 1)
    ], "r")

    lines += ["## Identical scripts", "", "Same sequence, fields, and mode.", ""]
    lines += table(["Group", "Scripts"], [
        [str(n), "<br>".join(a.label for a in g)] for n, g in enumerate(dup_scripts, 1)
    ], "r")

    lines += [
        "## Identical YAML-defined entities",
        "",
        "Same domain and definition (state template, source entity, filters,",
        "and, for trigger-based templates, the block's triggers and actions),",
        "under different names.",
        "",
    ]
    lines += table(["Group", "Domain", "Entities"], [
        [str(n), g[0].domain, "<br>".join(f"{e.label} (`{e.location}`)" for e in g)]
        for n, g in enumerate(dup_entities, 1)
    ], "r")

    lines += [
        "## Trigger sources shared by more than one automation",
        "",
        "Automations that fire on the same entity, device event, time, or",
        "event, with each one's matching triggers in full. Often fine (a",
        "nightly check of the doors and of the garage at the same time);",
        "worth a look when they act on the same things, or when one",
        "automation could hold both as trigger IDs.",
        "",
    ]
    lines += table(["Trigger source", "Automations", "Their triggers"], [
        [short(s, TEMPLATE_SHOWN) if s.startswith("template ") else s,
         str(len(users)),
         "<br>".join(f"{a.label}: {'; '.join(ds)}" for a, ds in users.items())]
        for s, users in shared_triggers
    ], "lr")

    lines += [
        "## Entities acted on by more than one automation or script",
        "",
        "Every entity, device, and area that a step targets, with the",
        "actions each automation or script performs on it. Two automations",
        "that both turn a light on can race or undo each other; one turning",
        "it on and another off is usually a pair.",
        "",
    ]
    lines += table(["Target", "Actors", "Actions"], [
        [t, str(len(users)),
         "<br>".join(f"{a.label}: {code(sorted(acts))}" for a, acts in users.items())]
        for t, users in shared_targets
    ], "lr")

    lines += [
        "## Action steps with data repeated in more than one automation or script",
        "",
        "Identical steps that carry `data:` (action, target, and data), such",
        "as the same notification sent from several places; a candidate for",
        "a script. Steps with only a target are in the previous section.",
        "",
    ]
    lines += table(["Step", "Actors", "In"], [
        [describe_step(s), str(len(users)),
         "<br>".join(a.label for a in sorted(users, key=lambda a: a.label))]
        for s, users in repeated_steps
    ], "lr")

    lines += [
        "## Not compared",
        "",
        "Blueprint automations and scripts: their triggers and actions are in",
        "the blueprint, so only identical inputs are detected (above).",
        "",
    ]
    lines += table(["Blueprint use"], [[a.label] for a in blueprint_uses])
    lines += [
        "Derived helpers set up in the UI (template, min/max, utility meter,",
        "and so on): their sources and templates are in",
        "`core.config_entries`, which is captured only as a summary. Compare",
        "these by name in Home Assistant.",
        "",
    ]
    lines += table(["Platform", "Count", "Entities"], [
        [p, str(len(es)), code(es)] for p, es in sorted(ui_derived.items())
    ], "lr")

    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    for title, items in summary:
        print(f"{len(items):4d}  {title}")
    print(f"wrote {REPORT.relative_to(snapshot.REPO)}")
    return 1 if args.check and (dup_autos or dup_scripts or dup_entities) else 0


if __name__ == "__main__":
    sys.exit(main())
