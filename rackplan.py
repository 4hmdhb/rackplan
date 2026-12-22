"""rackplan: rack elevations, BOM, cable map and checks from a cluster spec.

Usage: python rackplan.py two_rack_gpu_pod.yaml -o output
"""
from __future__ import annotations

import argparse
import csv
import html
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill


@dataclass
class Device:
    name: str
    part: str
    rack: str
    u_bottom: int          # lowest U the device occupies (1 = bottom of rack)
    height_u: int
    power_w: float
    ports: dict[str, int]
    used: Counter = field(default_factory=Counter)   # ports used, by type

    @property
    def u_top(self) -> int:
        return self.u_bottom + self.height_u - 1

    def take_port(self, ptype: str) -> str | None:
        """Reserve the next free port of a type; returns its label or None if full."""
        if self.used[ptype] >= self.ports.get(ptype, 0):
            return None
        self.used[ptype] += 1
        return f"{ptype}{self.used[ptype]}"


@dataclass
class Cable:
    cable_id: str
    a_device: str
    a_port: str
    b_device: str
    b_port: str
    kind: str
    length_m: int


@dataclass
class Issue:
    level: str        # ERROR or WARN
    where: str
    message: str


@dataclass
class Plan:
    site: str
    rack_height: dict[str, int]
    rack_budget_w: dict[str, float]
    devices: list[Device]
    cables: list[Cable]
    issues: list[Issue]
    catalog: dict

    def devices_in(self, rack: str) -> list[Device]:
        return [d for d in self.devices if d.rack == rack]

    def rack_power(self, rack: str) -> float:
        return sum(d.power_w for d in self.devices_in(rack))


def build_plan(spec: dict) -> Plan:
    catalog = spec["catalog"]
    defaults = spec.get("rack_defaults", {})
    issues: list[Issue] = []
    devices: list[Device] = []
    rack_height, rack_budget, rack_pos = {}, {}, {}

    # 1. Place devices bottom to top in each rack.
    for rack in spec["racks"]:
        rname = rack["name"]
        height = rack.get("height_u", defaults.get("height_u", 42))
        budget_kw = rack.get("power_budget_kw", defaults.get("power_budget_kw"))
        derate = rack.get("power_derate", defaults.get("power_derate", 1.0))
        rack_height[rname] = height
        rack_budget[rname] = budget_kw * 1000 * derate if budget_kw else math.inf
        rack_pos[rname] = tuple(rack.get("position", (0, 0)))

        next_u = 1
        for d in rack["devices"]:
            part = d["part"]
            if part not in catalog:
                issues.append(Issue("ERROR", d["name"], f"part '{part}' is not in the catalog"))
                continue
            c = catalog[part]
            dev = Device(d["name"], part, rname, d.get("u", next_u), c["height_u"],
                         c.get("power_w", 0), dict(c.get("ports", {})))
            devices.append(dev)
            next_u = dev.u_top + 1

    # 2. Generate cables from the network rules.
    by_rack = defaultdict(list)
    for d in devices:
        by_rack[d.rack].append(d)
    has = lambda d, p: d.ports.get(p, 0) > 0
    net = spec.get("network", {})
    cab = spec.get("cabling", {})
    cables: list[Cable] = []

    def length(a: Device, b: Device) -> int:
        (r1, c1), (r2, c2) = rack_pos[a.rack], rack_pos[b.rack]
        dist = cab.get("in_rack_m", 2) + cab.get("slack_m", 1)
        if a.rack != b.rack:
            dist += (abs(r1 - r2) + abs(c1 - c2)) * cab.get("rack_pitch_m", 0.6) + 2  # +2 m up and down the tray
        for std in cab.get("standard_lengths_m", [1, 2, 3, 5, 10, 15, 20, 30]):
            if std >= dist:
                return std
        issues.append(Issue("ERROR", f"{a.name}->{b.name}", f"needs {dist:.1f} m, longer than any standard cable"))
        return math.ceil(dist)

    def connect(a: Device, ap: str, b: Device, bp: str, kind: str) -> bool:
        pa, pb = a.take_port(ap), b.take_port(bp)
        if pa is None or pb is None:
            full = b.name if pb is None else a.name
            issues.append(Issue("ERROR", full, f"out of free '{bp if pb is None else ap}' ports for {kind}"))
            return False
        cables.append(Cable(f"C{len(cables) + 1:04d}", a.name, pa, b.name, pb, kind, length(a, b)))
        return True

    if r := net.get("server_to_leaf"):
        for rname, devs in by_rack.items():
            leaves = [d for d in devs if has(d, r["to_port"]) and has(d, "uplink")]
            servers = [d for d in devs if has(d, r["from_port"])]
            if servers and not leaves:
                issues.append(Issue("ERROR", rname, "servers in rack but no leaf switch"))
                continue
            for s in servers:
                for i in range(s.ports[r["from_port"]]):
                    connect(s, r["from_port"], leaves[i % len(leaves)], r["to_port"], "data")

    if r := net.get("leaf_to_spine"):
        leaves = [d for d in devices if has(d, r["from_port"])]
        spines = [d for d in devices if has(d, r["to_port"]) and not has(d, "uplink")]
        if leaves and not spines:
            issues.append(Issue("ERROR", "network", "leaf switches but no spine"))
        for leaf in leaves if spines else []:
            for i in range(leaf.ports[r["from_port"]]):
                connect(leaf, r["from_port"], spines[i % len(spines)], r["to_port"], "uplink")

    if r := net.get("mgmt"):
        for rname, devs in by_rack.items():
            switches = [d for d in devs if has(d, r["to_port"])]
            for d in devs:
                if has(d, r["from_port"]):
                    if not switches:
                        issues.append(Issue("ERROR", d.name, "no management switch in rack"))
                        break
                    connect(d, r["from_port"], switches[0], r["to_port"], "mgmt")

    plan = Plan(spec.get("site", ""), rack_height, rack_budget, devices, cables, issues, catalog)
    issues.extend(check(plan))
    return plan


def check(plan: Plan) -> list[Issue]:
    """Physical checks: space, overlaps, power, and port headroom."""
    out = []
    for rack, height in plan.rack_height.items():
        devs = sorted(plan.devices_in(rack), key=lambda d: d.u_bottom)
        for d in devs:
            if d.u_top > height:
                out.append(Issue("ERROR", d.name, f"ends at U{d.u_top}, rack is only {height}U"))
        for a, b in zip(devs, devs[1:]):
            if b.u_bottom <= a.u_top:
                out.append(Issue("ERROR", rack, f"{a.name} and {b.name} overlap at U{b.u_bottom}"))
        used = sum(d.height_u for d in devs)
        power, budget = plan.rack_power(rack), plan.rack_budget_w[rack]
        if power > budget:
            out.append(Issue("ERROR", rack, f"power {power/1000:.1f} kW is over the planned {budget/1000:.1f} kW"))
        elif budget != math.inf and power > 0.9 * budget:
            out.append(Issue("WARN", rack, f"power {power/1000:.1f} kW is within 10% of the {budget/1000:.1f} kW plan"))
        if used > 0.9 * height:
            out.append(Issue("WARN", rack, f"{used}/{height}U used, little room left"))
    for d in plan.devices:
        for ptype, n in d.ports.items():
            if n and d.used[ptype] == n and ptype in ("downlink", "access"):
                out.append(Issue("WARN", d.name, f"all {n} '{ptype}' ports used, no spares"))
    return out


def load(path: str) -> Plan:
    with open(path) as f:
        return build_plan(yaml.safe_load(f))


# ---------- outputs ----------

COLORS = {"GPU": "#7aa6d8", "SRV": "#a8c98a", "LEAF": "#e6b85c", "SPINE": "#d9875c",
          "MGMT": "#c9a0dc", "PATCH": "#bbbbbb"}


def bom_rows(plan: Plan) -> list[list]:
    rows = []
    for part, qty in sorted(Counter(d.part for d in plan.devices).items()):
        c = plan.catalog[part]
        rows.append(["equipment", part, c.get("description", ""), qty, c.get("power_w", 0) * qty])
    for (kind, length), qty in sorted(Counter((c.kind, c.length_m) for c in plan.cables).items()):
        rows.append(["cable", f"{kind.upper()}-{length}M", f"{kind} cable, {length} m", qty, 0])
    return rows


def write_all(plan: Plan, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    bom = bom_rows(plan)
    cables = [[c.cable_id, c.a_device, c.a_port, c.b_device, c.b_port, c.kind, c.length_m] for c in plan.cables]
    issues = [[i.level, i.where, i.message] for i in plan.issues]
    placement = [[d.rack, f"U{d.u_bottom}-U{d.u_top}", d.name, d.part, d.power_w] for d in plan.devices]

    sheets = {
        "BOM": (["type", "part", "description", "qty", "total_power_w"], bom),
        "Cable Map": (["cable_id", "a_device", "a_port", "b_device", "b_port", "kind", "length_m"], cables),
        "Rack Placement": (["rack", "units", "device", "part", "power_w"], placement),
        "Checks": (["level", "where", "message"], issues or [["OK", "-", "no issues found"]]),
    }
    wb = Workbook()
    wb.remove(wb.active)
    for name, (head, rows) in sheets.items():
        with open(out / f"{name.lower().replace(' ', '_')}.csv", "w", newline="") as f:
            csv.writer(f).writerows([head, *rows])
        ws = wb.create_sheet(name)
        ws.append(head)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in rows:
            ws.append(r)
            if name == "Checks" and r[0] in ("ERROR", "WARN"):
                color = "F8CBAD" if r[0] == "ERROR" else "FFE699"
                for c in ws[ws.max_row]:
                    c.fill = PatternFill("solid", fgColor=color)
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(45, max(len(str(c.value)) for c in col) + 2)
    wb.save(out / "rack_plan.xlsx")
    (out / "elevations.html").write_text(elevations_html(plan))


def elevations_html(plan: Plan) -> str:
    u_px, w = 14, 260
    svgs = []
    for rack, height in plan.rack_height.items():
        h = height * u_px
        parts = [f'<rect x="30" y="0" width="{w}" height="{h}" fill="#f4f4f4" stroke="#333"/>']
        for u in range(1, height + 1):
            y = h - u * u_px
            parts.append(f'<text x="24" y="{y + 11}" font-size="9" text-anchor="end" fill="#888">{u}</text>')
        for d in plan.devices_in(rack):
            y = h - d.u_top * u_px
            color = next((v for k, v in COLORS.items() if k in d.part), "#dddddd")
            parts.append(f'<rect x="31" y="{y + 1}" width="{w - 2}" height="{d.height_u * u_px - 2}" '
                         f'fill="{color}" stroke="#555" rx="2"/>')
            parts.append(f'<text x="{30 + w / 2}" y="{y + d.height_u * u_px / 2 + 4}" font-size="11" '
                         f'text-anchor="middle">{html.escape(d.name)} ({d.part})</text>')
        kw, budget = plan.rack_power(rack) / 1000, plan.rack_budget_w[rack] / 1000
        title = f"{rack}: {sum(d.height_u for d in plan.devices_in(rack))}/{height}U, {kw:.1f} / {budget:.1f} kW"
        svgs.append(f'<figure><figcaption>{html.escape(title)}</figcaption>'
                    f'<svg width="{w + 40}" height="{h + 2}">{"".join(parts)}</svg></figure>')
    issues = "".join(f"<li><b>{i.level}</b> {html.escape(i.where)}: {html.escape(i.message)}</li>"
                     for i in plan.issues) or "<li>No issues found.</li>"
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Rack elevations</title>
<style>body{{font-family:sans-serif;margin:24px}} .racks{{display:flex;gap:32px;flex-wrap:wrap}}
figcaption{{font-weight:bold;margin-bottom:6px}}</style></head><body>
<h1>Rack elevations: {html.escape(plan.site)}</h1><div class="racks">{"".join(svgs)}</div>
<h2>Checks</h2><ul>{issues}</ul></body></html>"""


# ---------- command line ----------


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate rack elevations, BOM, cable map and checks from a cluster spec.")
    ap.add_argument("spec")
    ap.add_argument("-o", "--out", default="output")
    args = ap.parse_args()

    plan = load(args.spec)
    write_all(plan, Path(args.out))
    errors = [i for i in plan.issues if i.level == "ERROR"]
    print(f"{len(plan.devices)} devices, {len(plan.cables)} cables, "
          f"{len(errors)} errors, {len(plan.issues) - len(errors)} warnings -> {args.out}/")
    for i in plan.issues:
        print(f"  {i.level:5} {i.where}: {i.message}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
