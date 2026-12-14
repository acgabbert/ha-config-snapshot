#!/usr/bin/env python3
"""Report literal IP addresses in the Home Assistant snapshot.

Useful before a re-addressing or VLAN change: every hard-coded address in HA
YAML, dashboards, device configuration URLs, integration titles, and ESPHome
node configs, mapped to the HA device it belongs to. Optionally cross-checks
each address against a file of DHCP reservations you keep elsewhere.

Reads only the snapshot in config/ (plus the reservations file when given)
and writes reports/literal-ips.md. Never connects to Home Assistant or the
network.

    .venv/bin/python scripts/audit-literal-ips.py
    .venv/bin/python scripts/audit-literal-ips.py \\
        --reservations ../network/dhcp-reservations.yaml

The reservations file is YAML with a top-level list; only ipv4 is required:

    reservations:
      - {ipv4: 192.0.2.10, hostname: plug-1, mac: "aa:bb:cc:dd:ee:01"}
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import snapshot  # noqa: E402

REPORT = snapshot.REPO / "reports" / "literal-ips.md"

IPV4_RE = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?::(\d{1,5}))?(?![\w.])")
# Keys whose values look like addresses but are not: version strings and
# subnet masks.
SKIP_KEYS = frozenset({
    "sw_version", "hw_version", "version", "min_version", "subnet", "netmask",
})
TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
ESPHOME_ROLES = {
    "static_ip": "static IP",
    "gateway": "gateway",
    "dns1": "DNS",
    "dns2": "DNS",
    "use_address": "use_address",
}


@dataclass(frozen=True)
class Hit:
    ip: str
    port: str
    source: str  # "yaml", "device", "entry", or "esphome"
    file: str
    line: int
    key: str
    what: str  # owner: automation, device, integration, or ESPHome node
    device_id: str | None = None  # the HA device the address belongs to
    entry_id: str | None = None


def ip_kind(ip: str) -> str:
    addr = ipaddress.ip_address(ip)
    if addr in TAILSCALE:
        return "Tailscale"
    if addr.is_loopback:
        return "loopback"
    if addr.is_private:
        return str(ipaddress.ip_network(f"{ip}/24", strict=False))
    return "public"


def find_ips(s: snapshot.Scalar):
    """(ip, port) pairs in one scalar, skipping version strings and masks."""
    if s.is_key or s.key in SKIP_KEYS or s.tag != "tag:yaml.org,2002:str":
        return
    for m in IPV4_RE.finditer(s.value):
        try:
            ipaddress.ip_address(m.group(1))
        except ValueError:
            continue  # 999.1.2.3 and the like
        yield m.group(1), m.group(2) or ""


def yaml_hits():
    """Addresses in HA's own YAML (every top-level file) and dashboards."""
    sources = []
    for path in sorted(snapshot.CONFIG.glob("*.yaml")):
        root = snapshot.compose(path)
        file = snapshot.rel(path)
        sources.append((file, root, lambda p, f=file, r=root: snapshot._yaml_owner(f, r, p)))
    sources += [s for s in snapshot.reference_sources() if "/.storage/" in s[0]]
    for file, root, owner_fn in sources:
        for s in snapshot.iter_scalars(root, file):
            for ip, port in find_ips(s):
                yield Hit(ip, port, "yaml", file, s.line, s.key or "", owner_fn(s.path))


def device_hits(devices):
    """Addresses in device and child device (`child_devices`) entries.

    `devices` must include child devices (snapshot.all_devices()).
    """
    path = snapshot.STORAGE / "core.device_registry"
    root = snapshot.compose(path)
    data = snapshot.load_json("core.device_registry")
    ids = {key: [d["id"] for d in data.get(key) or []] for key in ("devices", "child_devices")}
    for s in snapshot.iter_scalars(root, snapshot.rel(path)):
        if len(s.path) < 3 or s.path[0] != "data" or s.path[1] not in ids:
            continue
        device_id = ids[s.path[1]][s.path[2]]
        for ip, port in find_ips(s):
            yield Hit(ip, port, "device", s.file, s.line, s.key or "",
                      device_name(devices[device_id]), device_id=device_id)


def entry_hits(entries):
    path = snapshot.STORAGE / "core.config_entries.summary.json"
    if not path.exists():
        return
    root = snapshot.compose(path)
    for s in snapshot.iter_scalars(root, snapshot.rel(path)):
        if len(s.path) < 2 or s.path[0] != "entries":
            continue
        entry = entries[s.path[1]]
        for ip, port in find_ips(s):
            yield Hit(ip, port, "entry", s.file, s.line, s.key or "",
                      f"{entry['domain']} ({entry['title']})", entry_id=entry["entry_id"])


def esphome_hits(devices, entries):
    """Addresses in ESPHome node configs, matched to HA devices by friendly name."""
    base = snapshot.CONFIG / "esphome"
    if not base.exists():
        return
    esphome_entries = {e["entry_id"] for e in entries if e["domain"] == "esphome"}
    by_name = {
        d["name"]: d["id"] for d in devices.values()
        if d["config_entry_id"] in esphome_entries and d.get("name")
        and not d.get("parent_device_id")
    }
    for path in sorted(base.rglob("*.yaml")):
        if path.name == "secrets.yaml":
            continue
        root = snapshot.compose(path)
        if root is None:
            continue
        subs = snapshot.node_get(root, "substitutions")
        subs = {k.value: snapshot.scalar_value(v) or "" for k, v in getattr(subs, "value", [])}

        def substitute(text: str | None) -> str | None:
            if not text:
                return text
            return re.sub(r"\$\{?(\w+)\}?", lambda m: subs.get(m.group(1), m.group(0)), text)

        name = substitute(snapshot.scalar_value(snapshot.node_get(root, "esphome", "name")))
        friendly = substitute(
            snapshot.scalar_value(snapshot.node_get(root, "esphome", "friendly_name")))
        node = name or f"package {path.relative_to(base).as_posix()}"
        device_id = by_name.get(friendly or "")
        for s in snapshot.iter_scalars(root, snapshot.rel(path)):
            for ip, port in find_ips(s):
                # Only the node's own address identifies its device; a gateway
                # or DNS server does not.
                own = s.key in ("static_ip", "use_address")
                yield Hit(ip, port, "esphome", s.file, s.line, s.key or "",
                          node, device_id=device_id if own else None,
                          entry_id=None)


def device_name(d: dict) -> str:
    return d.get("name_by_user") or d.get("name") or d["id"]


def device_macs(d: dict) -> set[str]:
    return {c[1].lower() for c in d.get("connections", []) if c[0] == "mac"}


def load_reservations(path: Path) -> dict[str, dict]:
    """{ipv4: reservation} from a reservations file (format in the module docstring)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = data.get("reservations")
    if not isinstance(items, list):
        raise SystemExit(f"{path}: expected a top-level `reservations:` list")
    return {str(r["ipv4"]): r for r in items if isinstance(r, dict) and r.get("ipv4")}


def table(header: list[str], rows: list[list[str]]) -> list[str]:
    if not rows:
        return ["None.", ""]
    out = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return out + [""]


def ip_sort(ip: str):
    return ipaddress.ip_address(ip)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--reservations", type=Path, metavar="PATH",
        help="DHCP reservations YAML (format in the module docstring)",
    )
    args = parser.parse_args()

    # Child devices resolve too, but only regular devices count toward an
    # integration's devices: a switch with 48 ports is still one device.
    devices = snapshot.all_devices()
    entry_list = snapshot.config_entries()
    entries = {e["entry_id"]: e for e in entry_list}
    entry_devices: dict[str, list[str]] = defaultdict(list)
    for d in devices.values():
        if d["config_entry_id"] and not d.get("parent_device_id"):
            entry_devices[d["config_entry_id"]].append(d["id"])
    reservations = load_reservations(args.reservations) if args.reservations else None

    hits = (
        list(yaml_hits()) + list(device_hits(devices))
        + list(entry_hits(entry_list)) + list(esphome_hits(devices, entry_list))
    )
    by_ip: dict[str, list[Hit]] = defaultdict(list)
    for h in hits:
        by_ip[h.ip].append(h)

    def ha_devices(hs: list[Hit]) -> list[str]:
        ids = {h.device_id for h in hs if h.device_id}
        # An integration addressed by IP (in its title) with a single device.
        for h in hs:
            if h.entry_id and len(entry_devices.get(h.entry_id, [])) == 1:
                ids.add(entry_devices[h.entry_id][0])
        return sorted(device_name(devices[i]) for i in ids if i in devices)

    def reservation(ip: str, hs: list[Hit]) -> str:
        r = reservations.get(ip)
        if not r:
            return ""
        macs = set().union(*(device_macs(devices[h.device_id])
                             for h in hs if h.device_id in devices))
        text = f"`{r.get('hostname', '?')}`"
        if macs and r.get("mac") and str(r["mac"]).lower() not in macs:
            text += " (MAC differs from the HA device)"
        return text

    def seen_in(hs: list[Hit]) -> str:
        labels = []
        for h in sorted(hs, key=lambda h: (h.file, h.line)):
            label = {
                "yaml": f"{h.what} (`{h.key}`)",
                "device": f"device URL: {h.what}",
                "entry": f"integration title: {h.what}",
                "esphome": f"ESPHome {ESPHOME_ROLES.get(h.key, h.key)}: {h.what}",
            }[h.source]
            if label not in labels:
                labels.append(label)
        return "<br>".join(labels)

    lines = [
        "# Literal IP addresses",
        "",
        "Generated by `scripts/audit-literal-ips.py` from the snapshot in",
        "`config/`. Do not edit by hand; re-run the script after each import.",
        "",
        "Hard-coded IPv4 addresses that a VLAN or addressing change would",
        "break. Scanned: every top-level YAML file in `config/`, Lovelace",
        "dashboards, device configuration URLs in the device registry,",
        "integration titles, and ESPHome node configs. Not seen: integration",
        "settings (`core.config_entries` is captured only as a summary, so an",
        "integration's host appears only when its title names it), hostnames,",
        "blueprint definitions, and addresses HA discovers at runtime. Subnet",
        "masks and version strings are skipped.",
        "",
    ]
    if reservations is None:
        lines += [
            "Reservations: not checked. Pass `--reservations` with a DHCP",
            "reservations file to fill the *Reservation* column.",
            "",
        ]
    else:
        lines += [
            f"Reservations: checked against `{args.reservations.name}`",
            f"({len(reservations)} reservation{'s' if len(reservations) != 1 else ''}).",
            "A blank *Reservation* means",
            "the address is not in that file, not that the DHCP server has no",
            "reservation for it.",
            "",
        ]

    kinds = defaultdict(set)
    for ip in by_ip:
        kinds[ip_kind(ip)].add(ip)
    lines += ["| Range | Addresses |", "| --- | ---: |"]
    for kind, ips in sorted(kinds.items()):
        lines.append(f"| {kind} | {len(ips)} |")
    lines += [
        "",
        "| Source | References |",
        "| --- | ---: |",
    ]
    for source, label in (
        ("yaml", "HA YAML and dashboards"),
        ("device", "Device configuration URLs"),
        ("entry", "Integration titles"),
        ("esphome", "ESPHome configs"),
    ):
        lines.append(f"| {label} | {sum(1 for h in hits if h.source == source)} |")
    lines.append("")

    lines += [
        "## By address",
        "",
        "One row per address. *HA device* is the device whose configuration",
        "URL or ESPHome config holds the address, or the only device of an",
        "integration whose title names it.",
        "",
    ]
    header = ["Address", "Range", "HA device", "Seen in"]
    if reservations is not None:
        header.append("Reservation")
    rows = []
    for ip in sorted(by_ip, key=ip_sort):
        hs = by_ip[ip]
        row = [f"`{ip}`", ip_kind(ip), "<br>".join(ha_devices(hs)), seen_in(hs)]
        if reservations is not None:
            row.append(reservation(ip, hs))
        rows.append(row)
    lines += table(header, rows)

    lines += [
        "## In automations, scripts, YAML, and dashboards",
        "",
        "Addresses HA itself uses directly. Change these only as a separately",
        "reviewed change, not as part of a network cutover.",
        "",
    ]
    lines += table(
        ["Address", "Port", "Where", "Key"],
        [[f"`{h.ip}`", h.port, f"`{h.file}:{h.line}` {h.what}", f"`{h.key}`"]
         for h in sorted((h for h in hits if h.source == "yaml"),
                         key=lambda h: (h.file, h.line))],
    )

    esphome_device = {
        h.what: device_name(devices[h.device_id])
        for h in hits if h.source == "esphome" and h.device_id in devices
    }
    lines += [
        "## ESPHome nodes",
        "",
        "*static IP* is set on the node (`manual_ip`) and survives DHCP",
        "changes, so moving the node to another network needs a config change",
        "and an OTA update. *use_address* is the address ESPHome uploads to;",
        "the node itself uses DHCP.",
        "",
    ]
    lines += table(
        ["Node", "HA device", "Role", "Address", "File"],
        [[h.what, esphome_device.get(h.what, ""),
          ESPHOME_ROLES.get(h.key, h.key), f"`{h.ip}`", f"`{h.file}:{h.line}`"]
         for h in sorted((h for h in hits if h.source == "esphome"),
                         key=lambda h: (h.what, h.line))],
    )

    lines += [
        "## Device configuration URLs",
        "",
        "Links on each device's page. Integrations usually rewrite them on",
        "reconnect, but a device the integration no longer updates (a UniFi",
        "client that moved, for example) keeps its old address; compare with",
        "the other rows for the same device.",
        "",
    ]
    lines += table(
        ["Device", "Integration", "Address", "Port", "Line"],
        [[h.what, entries.get(devices[h.device_id]["config_entry_id"] or "", {}).get("domain", ""),
          f"`{h.ip}`", h.port, str(h.line)]
         for h in sorted((h for h in hits if h.source == "device"),
                         key=lambda h: (ip_sort(h.ip), h.what))],
    )

    lines += [
        "## Integration titles",
        "",
        "Integrations whose title names an address, which usually means they",
        "were set up by IP. Check the integration's host setting in HA before",
        "an address change.",
        "",
    ]
    lines += table(
        ["Integration", "Address", "Port", "Devices"],
        [[h.what, f"`{h.ip}`", h.port, str(len(entry_devices.get(h.entry_id, [])))]
         for h in sorted((h for h in hits if h.source == "entry"),
                         key=lambda h: ip_sort(h.ip))],
    )

    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    print(f"{len(by_ip)} addresses, {len(hits)} references")
    if reservations is not None:
        print(f"{sum(1 for ip in by_ip if ip in reservations)} addresses reserved")
    print(f"wrote {REPORT.relative_to(snapshot.REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
