"""Spreadsheet-friendly IO planning; no YAML or CAD dependencies."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import json
from pathlib import Path
import re


COLUMNS = (
    "name", "kind", "category", "side", "slot", "io_cell", "direction", "instance",
    "offset_um", "width_um", "anchor", "placement", "spacing_um", "orientation",
    "assigned_count", "total_count", "needs_attention", "remarks",
    "order", "layout",
)
TEMPLATE_COLUMNS = (
    "name", "kind", "category", "side", "order", "slot", "layout", "io_cell",
    "direction", "instance", "anchor", "placement", "orientation",
    "assigned_count", "total_count", "needs_attention", "remarks",
)
# Technology-owned relationships shared with the PoR placement hook. These are
# library/routing integration details, not spreadsheet measurements.
POR_RIGHT_INSET = Decimal("56.580")
POR_SUPPLY_FILLER_INSET = Decimal("17.640")
SIDES = {"N": "top", "E": "right", "S": "bottom", "W": "left"}
ORIENTATIONS = {"N": "R0", "E": "R270", "S": "R180", "W": "R90",
                "NW": "R90", "NE": "R0", "SE": "R270", "SW": "R180"}
CORNERS = {"NW": "topleft", "NE": "topright", "SE": "bottomright", "SW": "bottomleft"}
CATEGORIES = {"system", "power_core", "power_io", "power_analog", "physical"}
DIRECTIONS = {"input", "output", "inout", "power", "ground", "unused", ""}


def numeric(value: str, label: str) -> Decimal:
    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{label}: expected a number, got {value!r}") from error
    if not result.is_finite():
        raise ValueError(f"{label}: number must be finite")
    return result


def number(value: Decimal) -> str:
    return format(value.normalize(), "f") if value else "0"


def signal_instance(name: str) -> str:
    if re.fullmatch(r"nc_\d+", name):
        return f"{name}/iocell"
    if name in {"reset", "reset_io"}:
        return "iocell_reset/iocell"
    bit = re.fullmatch(r"(.+)\[(\d+)\]", name)
    if bit:
        base, index = bit[1], int(bit[2])
        return f"iocell_{base}{'_' + str(index) if index else ''}/iocell"
    return f"iocell_{name}/iocell"


@dataclass
class PlanningContext:
    width: Decimal
    height: Decimal
    core_right: Decimal
    sizes: dict[str, tuple[Decimal, Decimal]]
    lef_files: tuple[Path, ...] = ()
    grid: Decimal = Decimal("0.005")

    def __post_init__(self):
        if min(self.width, self.height, self.grid) <= 0 or not 0 < self.core_right <= self.width:
            raise ValueError("Invalid die dimensions, grid or core-right boundary")

    @classmethod
    def from_config(cls, config: dict, lef_files=None):
        top_name = config.get("vlsi.inputs.top_module", "ChipTop")
        top = next((c for c in config.get("vlsi.inputs.placement_constraints", [])
                    if c.get("type") == "toplevel" and c.get("path") == top_name), None)
        if top is None:
            raise ValueError("IO planning needs the top-level floorplan dimensions")
        if lef_files is None:
            pdk_path = config.get("technology.sky130.sky130A")
            if not pdk_path:
                raise ValueError("Floorplan JSON needs technology.sky130.sky130A, or supply --lef files")
            pdk = Path(pdk_path)
            lef_files = [pdk / f"libs.ref/sky130_fd_io/lef/sky130_{family}_io.lef"
                         for family in ("fd", "ef")]
        sizes = read_lef_sizes(lef_files)
        width, height = (numeric(str(top[key]), key) for key in ("width", "height"))
        right = numeric(str(top.get("margins", {}).get("right", 0)), "right margin")
        return cls(width, height, width - right, sizes, tuple(Path(p).resolve() for p in lef_files))


def read_lef_sizes(paths):
    """Read physical dimensions without interpreting pin geometry or timing."""
    sizes = {}
    for path in paths:
        current = None
        with Path(path).open() as stream:
            for line in stream:
                macro = re.match(r"\s*MACRO\s+(\S+)\s*$", line)
                if macro:
                    current = macro[1]
                size = re.match(r"\s*SIZE\s+(\S+)\s+BY\s+(\S+)\s*;", line)
                if current and size:
                    dimensions = (numeric(size[1], current), numeric(size[2], current))
                    if min(dimensions) <= 0:
                        raise ValueError(f"{path}: nonpositive LEF SIZE for {current}")
                    if current in sizes and sizes[current] != dimensions:
                        raise ValueError(f"Conflicting LEF sizes for {current}")
                    sizes[current] = dimensions
                    current = None
    return sizes


def along_edge(entry, context):
    try:
        width, height = context.sizes[entry.data["io_cell"]]
    except KeyError as error:
        raise ValueError(f"row {entry.line}: no LEF SIZE for {entry.data['io_cell']}") from error
    orient = entry.data["orientation"] or ORIENTATIONS[entry.side]
    swapped = orient in {"R90", "R270", "MX90", "MY90"}
    horizontal = entry.side in {"N", "S", "NW", "NE", "SE", "SW"}
    return height if swapped == horizontal else width


@dataclass
class Entry:
    data: dict[str, str]
    line: int
    offset: Decimal | None = None

    @property
    def name(self):
        return self.data["name"]

    @property
    def kind(self):
        return self.data["kind"]

    @property
    def side(self):
        return self.data["side"]

    @property
    def width(self):
        return numeric(self.data["width_um"] or "0", f"row {self.line} width_um")

    @property
    def instance(self):
        if self.data["instance"]:
            return self.data["instance"]
        return signal_instance(self.name) if self.data["category"] == "system" else self.name


@dataclass
class IOPlan:
    entries: list[Entry]
    source: Path

    def signal_nets(self) -> list[str]:
        return [e.name for e in self.entries if e.kind == "pad"
                and e.data["category"] == "system" and e.data["direction"] != "unused"
                and not re.fullmatch(r"nc_\d+", e.name)]

    def validate_design(self, design_info: list[dict]) -> None:
        if not isinstance(design_info, list) or any(
                not isinstance(e, dict) or not isinstance(e.get("name"), str) for e in design_info):
            raise ValueError("Design info must be a JSON list of objects with string names")
        expected = {e.instance for e in self.entries
                    if e.kind == "pad" and e.data["category"] == "system"}
        actual = {e["name"] if e["name"].endswith("/iocell") else e["name"] + "/iocell"
                  for e in design_info}
        if expected != actual:
            raise ValueError(f"Design/CSV instance mismatch: missing in CSV={sorted(actual - expected)}, "
                             f"absent from design={sorted(expected - actual)}")

    def render(self) -> str:
        lines = ['(global', '  version = 3', '  io_order = "default"', ')', '(row_margin']
        for side in SIDES.values():
            lines.append(f"  ({side} (io_row ring_number = 1 margin = 0))")
        lines.extend([')', '(iopad'])
        for side in ("NW", "N", "NE", "E", "SE", "S", "SW", "W"):
            section = SIDES.get(side, CORNERS.get(side))
            lines.extend([f"  ({section}", "    (locals ring_number = 1)"])
            entries = sorted((e for e in self.entries if e.side == side and e.kind != "anchor"),
                             key=lambda e: (e.offset or Decimal(0), e.name))
            for entry in entries:
                attrs = [f"name = {json.dumps(entry.instance)}",
                         f"orientation = {entry.data['orientation'] or ORIENTATIONS[side]}",
                         f"cell = {json.dumps(entry.data['io_cell'])}"]
                if entry.offset is not None:
                    attrs.append(f"offset = {number(entry.offset)}")
                lines.append("    (inst " + " ".join(attrs) + ")")
            lines.append("  )")
        lines.append(")")
        return "\n".join(lines) + "\n"


def edge_limits(entries, side, context):
    ends = {"N": ("NW", "NE"), "E": ("SE", "NE"),
            "S": ("SW", "SE"), "W": ("SW", "NW")}
    sizes = []
    for corner in ends[side]:
        e = next(e for e in entries if e.kind == "corner" and e.side == corner)
        w, h = context.sizes[e.data["io_cell"]]
        swapped = (e.data["orientation"] or ORIENTATIONS[corner]) in {"R90", "R270", "MX90", "MY90"}
        sizes.append((h if swapped else w) if side in {"N", "S"} else (w if swapped else h))
    length = context.width if side in {"N", "S"} else context.height
    return sizes[0], length - sizes[1]


def automatic_positions(entries, aliases, context, path):
    automatic = [e for e in entries if e.kind == "pad" and not e.data["offset_um"] and not e.data["anchor"]]
    if not automatic:
        return
    if context is None:
        raise ValueError(f"{path}: automatic layout requires floorplan dimensions and LEF files")
    preset = {}
    if any(e.data["layout"] == "caravel" for e in automatic):
        if (context.width, context.height) != (Decimal("3588"), Decimal("5188")):
            raise ValueError("Caravel preset requires its fixed 3588 x 5188 floorplan; use spread for another die")
        with Path(__file__).with_name("extra").joinpath("caravel-io-sites.csv").open(newline="") as stream:
            preset = {r["slot"]: numeric(r["offset_um"], r["slot"]) for r in csv.DictReader(stream)}
    for e in automatic:
        if e.data["layout"] == "caravel":
            if e.data["slot"] not in preset:
                raise ValueError(f"{path}:{e.line}: unknown Caravel slot {e.data['slot']}")
            e.offset = preset[e.data["slot"]]

    def root_pad(e, visiting=()):
        if e.name in visiting:
            raise ValueError(f"{path}: cyclic anchor reference involving {e.name}")
        if e.kind == "pad":
            return e
        if e.data["offset_um"] or e.data["anchor"] not in aliases:
            return None
        return root_pad(aliases[e.data["anchor"]], visiting + (e.name,))

    def relative(e, root=None, visiting=()):
        if e is root:
            return Decimal(0)
        if e.name in visiting:
            raise ValueError(f"{path}: cyclic anchor reference involving {e.name}")
        d = e.data
        if e.offset is not None:
            return e.offset
        if d["offset_um"]:
            return numeric(d["offset_um"], e.name)
        if d["anchor"] == "por" and d["placement"] == "below" and e.side == "S" and e.kind == "filler":
            return context.core_right - POR_RIGHT_INSET - POR_SUPPLY_FILLER_INSET
        if d["anchor"] not in aliases:
            raise ValueError(f"{path}:{e.line}: unknown anchor {d['anchor']!r}")
        target = aliases[d["anchor"]]
        if target.side != e.side or target.kind == "corner":
            raise ValueError(f"{path}:{e.line}: anchor must be on the same edge")
        a = relative(target, root, visiting + (e.name,))
        g = numeric(d["spacing_um"] or "0", e.name)
        if d["placement"] in {"before", "after"} and g < 0:
            raise ValueError(f"{path}:{e.line}: before/after spacing must be nonnegative")
        positions = {"before": a - e.width - g, "after": a + target.width + g,
                     "align_start": a + g, "align_end": a + target.width - e.width + g}
        if d["placement"] not in positions:
            raise ValueError(f"{path}:{e.line}: invalid relative placement")
        return positions[d["placement"]]

    for side in SIDES:
        pads = [e for e in automatic if e.side == side and e.data["layout"] == "spread"]
        if not pads:
            continue
        orders = [e.data["order"] for e in pads]
        if not all(orders) or len(set(orders)) != len(orders):
            raise ValueError(f"{path}: spread pads on {side} require unique positive order values")
        pads.sort(key=lambda e: int(e.data["order"]))
        blocks, fixed = [], []
        for pad in pads:
            members = [e for e in entries if e.side == side and e.kind == "filler" and root_pad(e) is pad]
            intervals = [(Decimal(0), pad.width)]
            intervals.extend((relative(e, pad), relative(e, pad) + e.width) for e in members)
            lo, hi = min(a for a, b in intervals), max(b for a, b in intervals)
            blocks.append((pad, lo, hi - lo))
        for e in entries:
            if e.side != side or e.kind not in {"pad", "filler"}:
                continue
            root = root_pad(e)
            if any(root is pad for pad in pads):
                continue
            start = relative(e)
            fixed.append((start, start + e.width))
        fixed.sort()
        lo, hi = edge_limits(entries, side, context)
        free = hi - lo - sum(b - a for a, b in fixed) - sum(w for _, _, w in blocks)
        if free < 0:
            raise ValueError(f"{path}: {side} edge cannot fit its pads/fillers; reduce count or enlarge the die")

        def pack(gap):
            cursor, positions = lo + gap, []
            for pad, shift, width in blocks:
                for a, b in fixed:
                    if cursor < b and cursor + width > a:
                        cursor = b
                if cursor + width > hi:
                    return None
                positions.append(cursor - shift)
                cursor += width + gap
            return positions if cursor <= hi else None

        if pack(Decimal(0)) is None:
            raise ValueError(f"{path}: {side} edge cannot fit around reserved fillers")
        lower, upper = 0, int((free / (len(blocks) + 1) / context.grid).to_integral_value(rounding=ROUND_FLOOR))
        while lower < upper:
            middle = (lower + upper + 1) // 2
            if pack(middle * context.grid) is None:
                upper = middle - 1
            else:
                lower = middle
        for (pad, _, _), offset in zip(blocks, pack(lower * context.grid)):
            pad.offset = offset


def load_plan(path: Path | str, *, anchors: dict[str, str | Decimal] | None = None,
              ignore_unused_anchors: bool = False, context: PlanningContext | None = None) -> IOPlan:
    """Resolve explicit/relative offsets and validate before producing any output.

    Intent plans derive dimensions from context, then use the Caravel preset or
    ordered distribution. Numeric fields/anchor overrides remain available for
    resolved reports and older advanced plans. Offsets increase left-to-right on
    N/S and bottom-to-top on E/W, independent of slot IDs.
    """
    path = Path(path)
    entries = []
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"{path}: missing or duplicate CSV headers")
        required = {"name", "kind", "category", "side", "io_cell"}
        if not required <= set(reader.fieldnames) or set(reader.fieldnames) - set(COLUMNS):
            raise ValueError(f"{path}: missing columns={sorted(required - set(reader.fieldnames))}; "
                             f"unknown columns={sorted(set(reader.fieldnames) - set(COLUMNS))}")
        for raw in reader:
            if None in raw or any(value is None for value in raw.values()):
                raise ValueError(f"{path}:{reader.line_num}: wrong number of CSV fields")
            data = {key: (raw.get(key) or "").strip() for key in COLUMNS}
            if not any(data.values()):
                continue
            for field in ("kind", "category", "direction", "placement", "layout"):
                data[field] = data[field].lower()
            data["side"] = data["side"].upper()
            data["orientation"] = data["orientation"].upper()
            entries.append(Entry(data, reader.line_num))
    if not entries:
        raise ValueError(f"{path}: empty plan; fill in the template before generation")
    aliases, instances, slots = {}, set(), set()
    names = set()
    for entry in entries:
        d, label = entry.data, f"{path}:{entry.line} ({entry.name})"
        if not entry.name or entry.name in names:
            raise ValueError(f"{label}: missing or duplicate name")
        names.add(entry.name)
        if entry.kind not in {"pad", "filler", "corner", "anchor"}:
            raise ValueError(f"{label}: kind must be pad, filler, corner or anchor")
        if d["category"] not in CATEGORIES:
            raise ValueError(f"{label}: unknown category {d['category']!r}")
        if (entry.kind != "pad") != (d["category"] == "physical"):
            raise ValueError(f"{label}: non-pad rows use physical; pads use system or a power category")
        if d["category"] == "system" and not re.fullmatch(r"[\w.\[\]$-]+", entry.name):
            raise ValueError(f"{label}: unsupported signal name")
        allowed_sides = CORNERS if entry.kind == "corner" else SIDES
        if entry.side not in allowed_sides:
            raise ValueError(f"{label}: invalid side {entry.side!r}")
        if d["orientation"] and d["orientation"] not in {"R0", "R90", "R180", "R270", "MX", "MY", "MX90", "MY90"}:
            raise ValueError(f"{label}: invalid orientation")
        d["direction"] = {"input&output": "inout"}.get(d["direction"], d["direction"])
        if d["direction"] not in DIRECTIONS:
            raise ValueError(f"{label}: invalid direction")
        if d["needs_attention"].lower() not in {"", "yes", "no", "true", "false", "1", "0"}:
            raise ValueError(f"{label}: needs_attention must be yes/no or true/false")
        for field in ("assigned_count", "total_count"):
            if d[field] and not re.fullmatch(r"\d+", d[field]):
                raise ValueError(f"{label}: {field} must be a nonnegative integer")
        if d["assigned_count"] and d["total_count"] and int(d["assigned_count"]) > int(d["total_count"]):
            raise ValueError(f"{label}: assigned_count exceeds total_count")
        if entry.kind != "anchor" and not re.fullmatch(r"[A-Za-z_][\w.$]*", d["io_cell"]):
            raise ValueError(f"{label}: io_cell must be an explicit master name")
        if not d["width_um"] and entry.kind in {"pad", "filler", "corner"}:
            if context is None:
                raise ValueError(f"{label}: use a floorplan/LEF context to derive cell dimensions")
            d["width_um"] = number(along_edge(entry, context))
        if entry.kind in {"pad", "filler"} and entry.width <= 0:
            raise ValueError(f"{label}: positive width_um is required for physical rows")
        if entry.width < 0:
            raise ValueError(f"{label}: width_um must be nonnegative")
        if d["slot"]:
            if entry.kind != "pad" or not re.fullmatch(entry.side + r"[1-9]\d*", d["slot"]):
                raise ValueError(f"{label}: slot must match its pad's side")
            if d["slot"] in slots:
                raise ValueError(f"{label}: duplicate slot {d['slot']}")
            slots.add(d["slot"])
        if entry.kind != "anchor":
            if not re.fullmatch(r"[\w./\[\]$-]+", entry.instance):
                raise ValueError(f"{label}: unsupported instance name")
            if entry.instance in instances:
                raise ValueError(f"{label}: duplicate instance {entry.instance}")
            instances.add(entry.instance)
        if entry.kind == "corner":
            if any(d[k] for k in ("offset_um", "anchor", "placement", "spacing_um")):
                raise ValueError(f"{label}: corner placement is determined by its side")
        else:
            if entry.kind == "pad" and not d["layout"]:
                d["layout"] = "spread"
            automatic = entry.kind == "pad" and d["layout"] in {"caravel", "spread"}
            if d["layout"] and d["layout"] not in {"caravel", "spread"}:
                raise ValueError(f"{label}: layout must be caravel or spread")
            if d["order"] and not re.fullmatch(r"[1-9]\d*", d["order"]):
                raise ValueError(f"{label}: order must be a positive integer")
            if bool(d["offset_um"]) == bool(d["anchor"]) and not (automatic and not d["offset_um"]):
                raise ValueError(f"{label}: specify exactly one of offset_um or anchor")
            if d["anchor"]:
                if d["placement"] not in {"before", "after", "align_start", "align_end", "below"}:
                    raise ValueError(f"{label}: relative placement must be before/after/align_start/align_end")
            elif d["placement"] or d["spacing_um"]:
                raise ValueError(f"{label}: placement/spacing_um requires an anchor")
        for alias in {entry.name, d["slot"], entry.instance if entry.kind != "anchor" else ""} - {""}:
            if alias in aliases and aliases[alias] is not entry:
                raise ValueError(f"{label}: ambiguous anchor alias {alias}")
            aliases[alias] = entry
    for side in CORNERS:
        if sum(e.kind == "corner" and e.side == side for e in entries) != 1:
            raise ValueError(f"{path}: exactly one {side} corner is required")
    overrides = anchors or {}
    if ignore_unused_anchors:
        overrides = {key: value for key, value in overrides.items() if key in names}
    for name in overrides:
        if name not in names or aliases[name].kind != "anchor":
            raise ValueError(f"{path}: override {name!r} must name a CSV anchor row")
        offset = numeric(str(overrides[name]), name)
        if offset < 0:
            raise ValueError(f"{path}: negative anchor offset for {name}")
        aliases[name].offset = offset
    automatic_positions(entries, aliases, context, path)

    def resolve(entry, visiting):
        if entry.offset is not None or entry.kind == "corner":
            return
        if entry.name in visiting:
            raise ValueError(f"{path}: cyclic anchor reference involving {entry.name}")
        d = entry.data
        if entry.name in overrides:
            entry.offset = numeric(str(overrides[entry.name]), entry.name)
        elif d["offset_um"]:
            entry.offset = numeric(d["offset_um"], f"row {entry.line} offset_um")
        elif d["anchor"] == "por" and d["placement"] == "below":
            if context is None or entry.kind != "filler" or entry.side != "S":
                raise ValueError("below PoR requires a south filler and floorplan context")
            entry.offset = context.core_right - POR_RIGHT_INSET - POR_SUPPLY_FILLER_INSET
        else:
            if d["anchor"] not in aliases:
                raise ValueError(f"{path}:{entry.line}: unknown anchor {d['anchor']!r}")
            target = aliases[d["anchor"]]
            if target.side != entry.side or target.kind == "corner":
                raise ValueError(f"{path}:{entry.line}: anchor must be on the same edge")
            resolve(target, visiting | {entry.name})
            spacing = numeric(d["spacing_um"] or "0", f"row {entry.line} spacing_um")
            if d["placement"] in {"before", "after"} and spacing < 0:
                raise ValueError(f"{path}:{entry.line}: before/after spacing must be nonnegative")
            entry.offset = {
                "before": target.offset - entry.width - spacing,
                "after": target.offset + target.width + spacing,
                "align_start": target.offset + spacing,
                "align_end": target.offset + target.width - entry.width + spacing,
            }[d["placement"]]
        if entry.offset < 0:
            raise ValueError(f"{path}:{entry.line}: negative resolved offset")

    for entry in entries:
        resolve(entry, set())
    for side in SIDES:
        physical = sorted((e for e in entries if e.side == side and e.kind in {"pad", "filler"}),
                          key=lambda e: e.offset)
        for left, right in zip(physical, physical[1:]):
            if left.offset + left.width > right.offset:
                raise ValueError(f"{path}: overlapping {side} rows {left.name} and {right.name}")
        if context and physical:
            lo, hi = edge_limits(entries, side, context)
            if physical[0].offset < lo or physical[-1].offset + physical[-1].width > hi:
                raise ValueError(f"{path}: {side} placement extends into a corner or outside the die")
    return IOPlan(entries, path.resolve())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="IO plan CSV exported from a spreadsheet")
    parser.add_argument("--output", "-o", type=Path)
    parser.add_argument("--design-info", "-d", type=Path, help="optional sky130io JSON for instance validation")
    parser.add_argument("--anchor", action="append", default=[], metavar="NAME=OFFSET_UM")
    parser.add_argument("--resolved", type=Path, help="write CSV with calculated absolute offsets")
    parser.add_argument("--floorplan-json", type=Path, help="Hammer input/output JSON supplying the floorplan and PDK path")
    parser.add_argument("--lef", type=Path, action="append", help="override IO LEF files (repeatable)")
    args = parser.parse_args()
    try:
        if args.lef and not args.floorplan_json:
            raise ValueError("--lef requires --floorplan-json for the die dimensions")
        overrides = dict(value.split("=", 1) for value in args.anchor)
        context = PlanningContext.from_config(json.loads(args.floorplan_json.read_text()), args.lef) if args.floorplan_json else None
        plan = load_plan(args.config, anchors=overrides, context=context)
        if args.design_info:
            plan.validate_design(json.loads(args.design_info.read_text()))
        output = args.output or args.config.with_suffix(".io")
        output.write_text(plan.render())
        if args.resolved:
            with args.resolved.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=COLUMNS)
                writer.writeheader()
                for entry in plan.entries:
                    row = dict(entry.data)
                    if entry.offset is not None:
                        row.update(offset_um=number(entry.offset), anchor="", placement="", spacing_um="")
                    writer.writerow(row)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    counts = {kind: sum(e.kind == kind for e in plan.entries) for kind in ("pad", "filler", "corner")}
    print(f"Generated {output}: " + ", ".join(f"{value} {kind}s" for kind, value in counts.items()))


if __name__ == "__main__":
    main()
