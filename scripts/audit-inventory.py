#!/usr/bin/env python3
"""Write an inventory of what the Home Assistant snapshot contains.

Integrations, areas, devices by area with their entity counts, entities by
domain, helpers, dashboards, and every automation, script, and scene with its
triggers, the actions it calls, and the entities and devices it references.
It reports no findings; the other audits build on it.

Reads only the snapshot in config/ and writes reports/inventory.md.
Never connects to Home Assistant.

    .venv/bin/python scripts/audit-inventory.py
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshot  # noqa: E402

REPORT = snapshot.REPO / "reports" / "inventory.md"

# UI helpers kept in .storage/<domain>.
STORAGE_HELPER_DOMAINS = (
    "counter", "input_boolean", "input_button", "input_datetime", "input_number",
    "input_select", "input_text", "schedule", "timer",
)
# Integrations that only derive entities from other entities. Their entities
# are listed as helpers whether set up in the UI or in YAML.
DERIVED_PLATFORMS = frozenset({
    "derivative", "filter", "group", "history_stats", "integration", "min_max",
    "statistics", "switch_as_x", "template", "threshold", "tod", "trend",
    "utility_meter",
})
# Shared with the duplicates audit; defined in snapshot.py.
NO_AREA = snapshot.NO_AREA
Names = snapshot.Names
as_list = snapshot.as_list
code = snapshot.code
describe_trigger = snapshot.describe_trigger
load_yaml = snapshot.load_yaml


def table(header: list[str], rows: list[list[str]], align: str = "") -> list[str]:
    """A Markdown table; `align` is one character per column, "r" for right."""
    if not rows:
        return ["None.", ""]
    seps = [" ---: |" if a == "r" else " --- |" for a in align.ljust(len(header), "l")]
    out = ["| " + " | ".join(header) + " |", "|" + "".join(seps)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return out + [""]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args()

    entities = snapshot.entity_registry()
    devices = snapshot.device_registry()
    children = snapshot.child_device_registry(devices)
    all_devices = {**devices, **children}
    areas = snapshot.area_registry()
    floors = {f["floor_id"]: f for f in snapshot.load_json("core.floor_registry")["floors"]}
    entries = {e["entry_id"]: e for e in snapshot.config_entries()}
    names = Names(entities, all_devices, areas, entries)
    used = snapshot.usage()

    # References and action calls, grouped by owner.
    refs: dict[str, set[str]] = defaultdict(set)
    dev_refs: dict[str, set[str]] = defaultdict(set)
    for r in snapshot.iter_references():
        if r.kind == "entity":
            refs[r.owner].add(r.target)
        elif r.kind == "entity_registry_id":
            dev_refs[r.owner].add(names.entity(r.target))
        elif r.kind == "device":
            dev_refs[r.owner].add(names.device(r.target))
    calls: dict[str, set[str]] = defaultdict(set)
    for c in snapshot.iter_action_calls():
        calls[c.owner].add(c.target)

    automations, auto_root = load_yaml("automations.yaml")
    scripts, script_root = load_yaml("scripts.yaml")
    scenes, scene_root = load_yaml("scenes.yaml")

    def referenced(owner: str) -> str:
        items = [f"`{e}`" for e in sorted(refs.get(owner, ()))]
        items += [d if d.startswith("missing registry ID") else f"device '{d}'"
                  for d in sorted(dev_refs.get(owner, ()))]
        return "<br>".join(items)

    # Counts.
    entry_entities = Counter(e["config_entry_id"] for e in entities.values())
    entry_devices = Counter(d["config_entry_id"] for d in devices.values())
    # Keyed by the regular device: a child device's entities roll up to its
    # parent, so a switch counts the entities of all its ports.
    device_entities: dict[str, list[dict]] = defaultdict(list)
    for e in entities.values():
        if e["device_id"]:
            device_entities[snapshot.rollup_device_id(all_devices, e["device_id"])].append(e)
    device_children = Counter(c["parent_device_id"] for c in children.values())

    def entity_area(e: dict) -> str | None:
        if e.get("area_id"):
            return e["area_id"]
        d = all_devices.get(e.get("device_id") or "")
        return d.get("area_id") if d else None

    area_devices = Counter(d["area_id"] for d in devices.values())
    area_entities = Counter(entity_area(e) for e in entities.values())

    helpers = [
        e for eid, e in sorted(entities.items())
        if e["platform"] in STORAGE_HELPER_DOMAINS or e["platform"] in DERIVED_PLATFORMS
    ]
    dashboards = snapshot.dashboard_titles()
    dashboard_meta = {
        f"lovelace.{i['id']}": i
        for i in (snapshot.load_json("lovelace_dashboards").get("items", [])
                  if (snapshot.STORAGE / "lovelace_dashboards").exists() else [])
    }
    dashboard_files = [
        path for path in sorted(snapshot.STORAGE.glob("lovelace*"))
        if path.name not in ("lovelace_dashboards", "lovelace_resources")
    ]
    blueprint_files = sorted(
        p.relative_to(snapshot.CONFIG / "blueprints").as_posix()
        for p in (snapshot.CONFIG / "blueprints").rglob("*.yaml")
    ) if (snapshot.CONFIG / "blueprints").exists() else []

    automations = automations or []
    scripts = scripts or {}
    scenes = scenes or []

    lines = [
        "# Inventory",
        "",
        "Generated by `scripts/audit-inventory.py` from the snapshot in",
        "`config/`. Do not edit by hand; re-run the script after each import.",
        "",
        "What the snapshot contains, with no findings. Entity and device",
        "references are found the same way as in `dead-references.md`. Runtime",
        "facts (whether an automation is on, when it last ran) are in `stats/`.",
        "",
        "| Item | Count |",
        "| --- | ---: |",
    ]
    for label, n in (
        ("Integrations (config entries)", len(entries)),
        ("Floors", len(floors)),
        ("Areas", len(areas)),
        ("Devices", len(devices)),
        ("Child devices (counted with their parent)", len(children)),
        ("Entities", len(entities)),
        ("Helpers", len(helpers)),
        ("Dashboards", len(dashboard_files)),
        ("Automations", len(automations)),
        ("Scripts", len(scripts)),
        ("Scenes", len(scenes)),
        ("Blueprints", len(blueprint_files)),
    ):
        lines.append(f"| {label} | {n} |")
    lines.append("")

    # --- Integrations ---------------------------------------------------------
    lines += [
        "## Integrations",
        "",
        "One row per config entry. *Devices* and *Entities* count registry",
        "entries whose primary config entry this is.",
        "",
    ]
    lines += table(
        ["Integration", "Title", "Source", "Disabled by", "Devices", "Entities"],
        [
            [e["domain"], e["title"], e["source"], e["disabled_by"] or "",
             entry_devices[e["entry_id"]], entry_entities[e["entry_id"]]]
            for e in sorted(entries.values(), key=lambda e: (e["domain"], e["title"]))
        ],
        "llllrr",
    )
    yaml_keys = sorted(snapshot.yaml_integrations())
    lines += ["Configured in `configuration.yaml`: " + code(yaml_keys) + ".", ""]
    custom = sorted(snapshot.custom_component_domains())
    lines += ["Custom components: " + (code(custom) if custom else "none") + ".", ""]

    # --- Areas ----------------------------------------------------------------
    lines += [
        "## Areas",
        "",
        "*Entities* counts entities in the area directly or through their",
        "device.",
        "",
    ]
    area_rows = []
    for a in sorted(areas.values(), key=lambda a: (
            floors.get(a.get("floor_id") or "", {}).get("name", "~"), a["name"])):
        floor = floors.get(a.get("floor_id") or "", {}).get("name", "")
        area_rows.append([floor, a["name"], area_devices[a["id"]], area_entities[a["id"]]])
    area_rows.append(["", NO_AREA, area_devices[None], area_entities[None]])
    lines += table(["Floor", "Area", "Devices", "Entities"], area_rows, "llrr")

    # --- Devices --------------------------------------------------------------
    lines += [
        "## Devices by area",
        "",
        "*Entities* is the device's registry entities, with how many are",
        "disabled, including those of its child devices (switch ports,",
        "firewall policies; `child_devices` in the device registry), which",
        "are not listed separately. Service entries (an integration's own",
        "device) are marked.",
        "",
    ]
    for area_id in sorted({d["area_id"] for d in devices.values()},
                          key=lambda a: (a is None, names.area(a))):
        group = sorted((d for d in devices.values() if d["area_id"] == area_id),
                       key=lambda d: names.device(d["id"]).lower())
        lines += [f"### {names.area(area_id)}", ""]
        rows = []
        for d in group:
            ents = device_entities.get(d["id"], [])
            disabled = sum(1 for e in ents if e["disabled_by"])
            notes = [n for n in (
                "service" if d.get("entry_type") == "service" else "",
                f"disabled by {d['disabled_by']}" if d["disabled_by"] else "",
                f"via {names.device(d['via_device_id'])}" if d.get("via_device_id") else "",
                f"{device_children[d['id']]} child devices" if device_children[d["id"]] else "",
            ) if n]
            rows.append([
                names.device(d["id"]), names.entry(d["config_entry_id"]),
                d.get("manufacturer") or "", d.get("model") or "",
                f"{len(ents)}" + (f" ({disabled} disabled)" if disabled else ""),
                "; ".join(notes),
            ])
        lines += table(["Device", "Integration", "Manufacturer", "Model", "Entities", "Notes"],
                       rows, "llllr")

    # --- Entities by domain ---------------------------------------------------
    lines += ["## Entities by domain", ""]
    by_domain: dict[str, list[dict]] = defaultdict(list)
    for eid, e in entities.items():
        by_domain[eid.split(".")[0]].append(e)
    lines += table(
        ["Domain", "Entities", "Disabled", "Hidden", "Config", "Diagnostic", "No device"],
        [
            [f"`{dom}`", len(es),
             sum(1 for e in es if e["disabled_by"]),
             sum(1 for e in es if e.get("hidden_by")),
             sum(1 for e in es if e.get("entity_category") == "config"),
             sum(1 for e in es if e.get("entity_category") == "diagnostic"),
             sum(1 for e in es if not e["device_id"])]
            for dom, es in sorted(by_domain.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ],
        "lrrrrrr",
    )

    # --- Helpers --------------------------------------------------------------
    yaml_defined = snapshot.yaml_defined_entities()
    lines += [
        "## Helpers",
        "",
        "UI helpers (`input_*`, `counter`, `timer`, `schedule`) and entities",
        "derived from other entities (template, group, utility meter, and so",
        "on), set up in the UI or in YAML. *Used by* counts automations,",
        "scripts, scenes, YAML, and dashboard views that reference it.",
        "",
    ]
    lines += table(
        ["Entity", "Name", "Platform", "Set up in", "Used by"],
        [
            [f"`{e['entity_id']}`", e.get("name") or e.get("original_name") or "",
             e["platform"], "UI" if e["config_entry_id"] or
             e["platform"] in STORAGE_HELPER_DOMAINS else "YAML",
             len(used.get(e["entity_id"], ()))]
            for e in helpers
        ],
        "llllr",
    )
    if yaml_defined:
        lines += [
            "Defined in YAML without `unique_id`, so not in the registry:",
            "",
        ]
        lines += table(["Entity", "Defined at", "Used by"], [
            [f"`{eid}`", f"`{where}`", len(used.get(eid, ()))]
            for eid, where in sorted(yaml_defined.items())
        ], "llr")

    # --- Dashboards -----------------------------------------------------------
    lines += [
        "## Dashboards",
        "",
        "*Entities* is the distinct entities a dashboard references.",
        "",
    ]
    dash_rows = []
    for path in dashboard_files:
        title = dashboards.get(path.name, path.name)
        meta = dashboard_meta.get(path.name) or dashboard_meta.get(f"lovelace.{path.name}", {})
        root = snapshot.compose(path)
        views = snapshot.node_get(root, "data", "config", "views")
        strategy = snapshot.scalar_value(
            snapshot.node_get(root, "data", "config", "strategy", "type"))
        view_names = [
            (snapshot.scalar_value(snapshot.node_get(v, "title"))
             or snapshot.scalar_value(snapshot.node_get(v, "path")) or str(i)).strip()
            for i, v in enumerate(getattr(views, "value", []))
        ]
        owner_prefix = f"dashboard '{title}'"
        ents = set().union(*(v for k, v in refs.items()
                             if k == owner_prefix or k.startswith(owner_prefix + " view")))
        dash_rows.append([
            title, f"`{meta.get('url_path', path.name)}`",
            "yes" if meta.get("require_admin") else "",
            f"strategy: {strategy}" if strategy else ", ".join(view_names),
            len(ents),
        ])
    lines += table(["Dashboard", "URL path", "Admin only", "Views", "Entities"],
                   dash_rows, "llllr")

    # --- Automations ----------------------------------------------------------
    lines += [
        "## Automations",
        "",
        "In `automations.yaml` order. *Calls* is the literal actions",
        "performed; *References* is every entity and device the automation",
        "names, in triggers, conditions, and actions (blueprint inputs",
        "included).",
        "",
    ]
    auto_rows = []
    for i, a in enumerate(automations):
        node = auto_root.value[i]
        owner = snapshot._yaml_owner("config/automations.yaml", auto_root, (i,))
        alias = a.get("alias") or a.get("id") or str(i)
        bp = a.get("use_blueprint")
        if bp:
            triggers = f"blueprint `{bp.get('path', '')}`"
            mode = ""
        else:
            triggers = "<br>".join(
                describe_trigger(t, names) for t in as_list(a.get("triggers", a.get("trigger")))
            ) or "(none)"
            mode = a.get("mode", "single")
        auto_rows.append([
            f"{alias} (line {node.start_mark.line + 1})", mode, triggers,
            "<br>".join(f"`{c}`" for c in sorted(calls.get(owner, ()))),
            referenced(owner),
        ])
    lines += table(["Automation", "Mode", "Triggers", "Calls", "References"], auto_rows)

    # --- Scripts --------------------------------------------------------------
    lines += [
        "## Scripts",
        "",
        "*Called by* is what references or calls the script.",
        "",
    ]
    script_rows = []
    for key, s in scripts.items():
        s = s if isinstance(s, dict) else {}
        eid = f"script.{key}"
        node = next((k for k, _ in getattr(script_root, "value", [])
                     if getattr(k, "value", None) == str(key)), None)
        fields = list((s.get("fields") or {}).keys())
        script_rows.append([
            f"`{eid}` (line {node.start_mark.line + 1})" if node else f"`{eid}`",
            s.get("alias") or "", s.get("mode", "single"), code(fields),
            "<br>".join(f"`{c}`" for c in sorted(calls.get(eid, ()))),
            referenced(eid),
            "<br>".join(sorted(used.get(eid, ()))),
        ])
    lines += table(
        ["Script", "Name", "Mode", "Fields", "Calls", "References", "Called by"], script_rows)

    # --- Scenes ---------------------------------------------------------------
    lines += ["## Scenes", ""]
    scene_ids = {
        str(e["unique_id"]): eid for eid, e in entities.items()
        if e["platform"] == "homeassistant" and eid.startswith("scene.")
    }
    scene_rows = []
    for sc in scenes:
        eid = scene_ids.get(str(sc.get("id")), "")
        scene_rows.append([
            f"`{eid}`" if eid else "", sc.get("name") or "",
            "<br>".join(f"`{e}`" for e in sorted((sc.get("entities") or {}).keys())),
            "<br>".join(sorted(used.get(eid, ()))),
        ])
    lines += table(["Scene", "Name", "Entities", "Activated by"], scene_rows)

    # --- Blueprints -----------------------------------------------------------
    lines += ["## Blueprints", ""]
    bp_users: dict[str, list[str]] = defaultdict(list)
    for a in automations:
        bp = a.get("use_blueprint")
        if bp:
            bp_users[f"automation/{bp.get('path', '')}"].append(a.get("alias") or a.get("id"))
    for key, s in scripts.items():
        bp = s.get("use_blueprint") if isinstance(s, dict) else None
        if bp:
            bp_users[f"script/{bp.get('path', '')}"].append(f"script.{key}")
    lines += table(
        ["Blueprint", "Used by"],
        [[f"`{b}`", "<br>".join(bp_users.get(b, []))] for b in blueprint_files],
    )

    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    print(f"{len(devices)} devices, {len(entities)} entities, "
          f"{len(automations)} automations, {len(scripts)} scripts")
    print(f"wrote {REPORT.relative_to(snapshot.REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
