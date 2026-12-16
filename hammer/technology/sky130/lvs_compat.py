"""Explicit compatibility rules validated on the mixed-library Sky130RocketConfig.

Ordinary MOS/poly and real M1-M4 dimensions remain strict. The IO ESD,
annotated SHORT, M5 and PADISO policies are recorded separately; this profile
is not a vendor-qualified geometric signoff deck. Original PDK files stay
unchanged. The diagnostic scripts import these same implementations.
"""

from collections import defaultdict
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from .lvs_netlists import (IO_HIERARCHY_EXPANSIONS, spice_subcircuits, patch_pegasus_pwell,
                          patch_pegasus_generic_poly, patch_pegasus_pw_diode)
from .lvs_translate import instance, logical_lines


SETTING = "technology.sky130.lvs_mixed_library_compatibility"
POLICY = {
    "version": 5,
    "ordinary_mos_poly_and_real_m1_m4_tolerance_percent": 0,
    "esd_mos_width_length_tolerance_percent": [7, 1],
    "m5_width_length_tolerance_percent": 1,
    "padiso_equivalent_length_width_tolerance_percent": [0, 5],
    "annotated_m1_m4_shorts": "Check topology/subtype/count; nominal W/L are not compared",
    "padiso_model": "Parallel strip approximation; not vendor-qualified geometric signoff",
    "requires_physical_drc": True,
}


def compatibility_enabled(tool):
    try:
        enabled = tool.get_setting(SETTING)
    except KeyError:
        return False
    if not isinstance(enabled, bool):
        raise TypeError(f"{SETTING} must be boolean")
    return enabled


def build_compatibility_deck(text):
    """Compose the exact rules used by the passing assembled-chip experiment."""
    text = patch_pegasus_pw_diode(patch_pegasus_generic_poly(patch_pegasus_pwell(text)))
    text = esd_candidate(poly_bend_candidate(metal_candidate(text)))
    text = diffusion_bend_candidate(hv_diffusion_candidate(diffusion_candidate(text)))
    text = reference_candidate(text, ordinary_mos_tolerance=0, poly_tolerance=0,
                               check_metal_dimensions=True)
    text = partition_ring_deck(split_short_marker_candidate(text), width_tolerance=5)
    text = edge_device_candidate(text)
    return diffusion_terminal_candidate(mim2_candidate(text))


def prepare_source_overlays(paths, directory):
    """Restore original SkyWater precision only in the validated custom PoR."""
    originals = {"bd9d0c9fbe08d914c94d111bf739293ac6792424c1a03b80e48f2217d6980b8f": False,
                 "03540694db825b2bef050da1c6bdc8d30a8f249e4fc622d1d1bb13e59e06c307": True}
    result, changes = [], []
    for path in paths:
        path = Path(path)
        if path.name != "simple_por.spice":
            result.append(path)
            continue
        raw = path.read_bytes()
        if CELL not in raw.decode():
            result.append(path)
            continue
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in originals:
            raise ValueError("Custom PoR source revision changed; revalidate the precision repair")
        if originals[digest]:
            result.append(path)
            continue
        overlay = Path(directory) / "source_overlays/simple_por.spice"
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(correct_por_source(raw.decode()))
        result.append(overlay)
        changes.append({"original_path": str(path), "original_sha256": digest,
                        "overlay_path": str(overlay),
                        "overlay_sha256": hashlib.sha256(overlay.read_bytes()).hexdigest(),
                        "correction": "Original SkyWater Schmitt X4 L=1.355 um; other source content unchanged"})
    return result, changes


def prepare_compatibility_sources(output, manifest, primary, physical_only, *, schematic_files=()):
    """Apply source subtype policies and return complete-circuit hierarchy expansions."""
    missing = {"FILL_DECAP8", "FILL_DECAP16"} - set(physical_only)
    if missing:
        raise ValueError(f"Mixed-library profile requires source physical-only decap exclusions: {sorted(missing)}")
    source, shorts = classify_source_shorts(Path(output).read_text())
    source, rings = classify_padiso_rings(source)
    # IO imports may be absent in a core-only flow or contain just a subset
    # of the library. The classifiers still validate every applicable cell
    # and annotation they encounter; do not require unrelated definitions.
    Path(output).write_text(source)
    padiso_roots = padiso_wrapper_roots(source)
    padiso_wrappers = sorted(padiso_roots)
    expansions = [*IO_HIERARCHY_EXPANSIONS,
                  "sky130_ef_io__gpiov2_pad_wrapped", "sky130_fd_io__top_xres4v2",
                  "sky130_fd_io__top_power_lvc_wpad", "sky130_fd_io__top_ground_lvc_wpad",
                  *padiso_wrappers]
    aggregates = [Path(e["path"]) for e in manifest["sources"] if Path(e["path"]).name == "sram22.spice"]
    if len(aggregates) > 1:
        raise ValueError("Expected at most one SRAM22 source bundle")
    if aggregates:
        library = aggregates[0]
        audit = audit_sram_namespace(library, primary, schematic_files)
        scl = {name.casefold() for name, origin in manifest["cell_sources"].items() if "sky130_scl" in origin}
        if scl.intersection(audit["excluded_internal_hcells"]):
            raise ValueError("SRAM hierarchy expansion would affect Cadence standard cells")
        expansions.extend(audit["excluded_internal_hcells"])
        manifest["sram_namespace_audit"] = audit
    available = {name.casefold() for name in manifest["cell_sources"]}
    expansions = sorted({name for name in expansions if name.casefold() in available and name.casefold() != primary.casefold()})
    manifest.update({"mixed_library_compatibility": POLICY,
                     "annotated_io_short_model_changes": shorts, "padiso_model_changes": rings,
                     "padiso_wrapper_expansions": padiso_wrappers,
                     "padiso_wrapper_roots": padiso_roots,
                     "imported_padiso_cells": sorted(rings),
                     "hierarchy_expansions": expansions})
    manifest["deck_limitations"] = [text for text in manifest["deck_limitations"]
                                     if not text.startswith(("metal resistors:", "cap_mim_m3_2:"))]
    return expansions


def compatibility_control(expansions):
    statements = ["// Explicit mixed Cadence/openPDKs compatibility profile; see source/deck manifests.",
                  "lvs_report_max -all;",
                  "lvs_filter_option RC RB -device R (res_generic_m1) -source_layout;",
                  "lvs_filter_option RC RB -device R (res_io_short_m1) -source_layout;"]
    if expansions:
        statements.append("lvs_exclude_hcell " + " ".join(expansions) + ";")
    for cell in ("FILL_DECAP8", "FILL_DECAP16"):
        statements.extend([f"lvs_black_box {cell} -layout;", f"lvs_filter_device {cell} -open -layout;"])
    return "\n".join(statements) + "\n"

def metal_candidate(text):
    """Reproduce the earlier incomplete marker/property experiment exactly."""
    marker = re.compile(r"^(layer_map\s+(6[89]|7[012])\s+-datatype\s+13\s+(\d+))[ \t]*$", re.M)
    text, count = marker.subn(
        lambda m: m[0] + f"\nlayer_map {m[2]} -datatype 15 {m[3]}", text)
    if count != 5:
        raise ValueError("Expected five metal datatype-13 mappings")
    device = re.compile(
        r"^(device R \(res_generic_m([1-5])\) met\2_res met\2 \(P\) met\2 \(N\))[ \t]*$", re.M)
    text, count = device.subn(
        lambda m: m[1] + f" cmacro RES_PROPERTIES met{m[2]}_res met{m[2]}", text)
    if count != 5:
        raise ValueError("Expected five stock metal resistor devices")
    return text


def split_short_marker_candidate(text):
    """Keep M1-M4 datatype-15 SHORTs distinct from datatype-13 resistors.

    Apply after reference_candidate so the real resistor W/L checks remain
    intact. SHORT dimensions are recorded but not compared; their subtype,
    instance counts and terminals still participate in LVS. M5 is unchanged.
    """
    for metal in range(1, 5):
        mapping = re.compile(rf"^layer_map {67 + metal} -datatype 15 \d+\n", re.M)
        text, count = mapping.subn("", text)
        if count != 1:
            raise ValueError(f"Expected one candidate M{metal} SHORT/resistor combined mapping")
        old = f"not met{metal}_all met{metal}_res -outputlayer met{metal}"
        if text.count(old) != 1:
            raise ValueError(f"Expected one M{metal} conductor derivation")
        text = text.replace(old,
            f"not met{metal}_all (or met{metal}_res met{metal}_short) -outputlayer met{metal}")
        text += (f"\n// Datatype-15 SHORT: topology checked; nominal source W/L are not geometry.\n"
                 f"device R (res_io_short_m{metal}) met{metal}_short met{metal} (P) met{metal} (N)"
                 f" cmacro RES_PROPERTIES met{metal}_short met{metal}\n")
    return text


def classify_source_shorts(text):
    """Retype only IO metal calls with matching original '* R A B short' annotations."""
    changes, pieces, previous = {}, [], 0
    for block in spice_subcircuits(text):
        body = text[block.start:block.end]
        annotations = {}
        for match in re.finditer(r"^\*\s+(R\S+)\s+(\S+)\s+(\S+)\s+short(?:\s|$)", body, re.M | re.I):
            key = match[1].casefold()
            nodes = (match[2].casefold(), match[3].casefold())
            if key in annotations and annotations[key] != nodes:
                raise ValueError(f"Conflicting SHORT annotation in {block.name}: {match[1]}")
            annotations[key] = nodes

        def replace(match):
            name, a, b, metal = match.groups()
            if name.casefold() not in annotations:
                return match[0]
            if not re.match(r"sky130_(?:fd|ef)_io__", block.name):
                raise ValueError(f"SHORT annotation outside IO: {block.name}")
            if annotations[name.casefold()] != (a.casefold(), b.casefold()):
                raise ValueError(f"SHORT annotation terminals differ: {block.name}/{name}")
            changes.setdefault(block.name, {})[name] = f"res_io_short_m{metal}"
            return re.sub(r"res_generic_m[1-4]$", f"res_io_short_m{metal}", match[0], flags=re.I)

        body = re.sub(r"^(R\S+)\s+(\S+)\s+(\S+)\s+res_generic_m([1-4])\b",
                      replace, body, flags=re.M | re.I)
        pieces.extend([text[previous:block.start], body])
        previous = block.end
    pieces.append(text[previous:])
    return "".join(pieces), changes


def diffusion_candidate(text):
    """Diagnostic properties for the stock diffusion resistors' missing W/L."""
    device = re.compile(
        r"^(device R \(RES_GENERIC_([NP])D\) diff_res ([np]p_term) \(P\) \3 \(N\))[ \t]*$",
        re.M)
    text, count = device.subn(
        lambda match: match[1] + f" cmacro RES_PROPERTIES diff_res {match[3]}", text)
    if count != 2:
        raise ValueError("Expected the two stock diffusion resistor device statements")
    return text


def hv_diffusion_candidate(text):
    """Prevent the HV conductor from bypassing marked diffusion resistors."""
    original = "not HV_Diff HV_poly -outputlayer HV_source_drain"
    if text.count(original) != 1:
        raise ValueError("Expected one stock HV source/drain conductor derivation")
    return text.replace(original,
        "// Diagnostic: retain the electrical gap at HV diffusion resistor bodies.\n"
        "not HV_Diff (or HV_poly diff_res) -outputlayer HV_source_drain")


def diffusion_bend_candidate(text):
    """Test the same inside-bend convention on the XRES diffusion meander."""
    for terminal in ["np_term", "pp_term"]:
        old = f"cmacro RES_PROPERTIES diff_res {terminal}"
        if text.count(old) != 1:
            raise ValueError("Expected one property macro per diffusion resistor type")
        # poly_bend_candidate supplies a generic shape/terminal macro despite
        # its historical name; the two original poly/resistor calls stay put.
        text = text.replace(old, f"cmacro SKY130_IO_POLY_BENDS diff_res {terminal}")
    return text


def poly_bend_candidate(text):
    """Test the inside-bend length convention suggested by the U resistor."""
    original = "cmacro RES_PROPERTIES generic_poly_resistor poly"
    if text.count(original) != 1:
        raise ValueError("Expected one generic-poly property macro call")
    return text.replace(original, "cmacro SKY130_IO_POLY_BENDS generic_poly_resistor poly") + '''

// Diagnostic only: com_res_weak's U body has A/W=50.8 um, two bends,
// and W=0.8 um, against nominal L=50 um. Check other bent resistors too.
dmacro SKY130_IO_POLY_BENDS dev_shape term_shape {
    [
    PROPERTY l, w
    w = PERIMETER_COINCIDE(dev_shape, term_shape) / 2
    l = AREA(dev_shape) / w - BENDS(dev_shape) * w / 2
    ]
}
'''


def esd_candidate(text):
    """Split the physical areaid.ed devices from ordinary HV device subtypes."""
    device = re.compile(
        r"^(device (MN|MP) \((nfet|pfet)_g5v0d10v5\) )(HV_[np]gate_5v10v)([^\n]*)$", re.M)

    def replace(match):
        model = match[3] + "_g5v0d10v5"
        special, regular = "IO_ESD_" + model, "IO_REGULAR_" + model
        return (f"and {match[4]} areaid.ed -outputlayer {special}\n"
                f"not {match[4]} {special} -outputlayer {regular}\n"
                f"{match[1]}{regular}{match[5]}\n"
                f"device {match[2]} ({model}_esd) {special}{match[5]}")
    text, count = device.subn(replace, text)
    if count != 2:
        raise ValueError("Expected the two ordinary HV MOS extraction statements")
    return text


def reference_candidate(text, *, ordinary_mos_tolerance=1, poly_tolerance=1,
                        check_metal_dimensions=False):
    """Explicit subtype policy for the opt-in compatibility profile and diagnostics.

    A root-only cell list conflicts with automatic expansion of unbalanced
    children. Use explicit subtype rules throughout this isolated IO suite,
    with no cell lists and no overlapping general/subtype property rules.
    """
    check = re.compile(
        r"^lvs_check_property[ \t]+(?:MN|MP|R)(?:[ \t]+\([^\n)]+\))?"
        r"[ \t]+[WLwl][ \t]+[WLwl][^\n]*$", re.M)
    text, count = check.subn("", text)
    if count != 12:
        raise ValueError(f"Expected twelve stock MOS/R dimension rules, found {count}")
    devices = sorted(set(re.findall(r"^device (MN|MP|R) \(([^)]+)\)", text, re.M)))
    text += ("\n// Diagnostic dimension policy. Never use for chip signoff.\n"
             "// Fractions in openPDKs Netgen become percentages in Pegasus.\n")
    text += ("// M1-M4 W/L checked at 0% for geometry diagnosis.\n" if check_metal_dimensions else
             "// M1-M4 topology is checked, but their dimensions are omitted.\n")
    for kind, model in devices:
        if (not check_metal_dimensions and kind == "R"
                and model in {f"res_generic_m{i}" for i in range(1, 5)}):
            continue
        for prop in ["W", "L"]:
            if kind in ["MN", "MP"]:
                tolerance = ((7 if prop == "W" else 1) if model.endswith("_esd")
                             else ordinary_mos_tolerance)
                layout_prop = prop.lower()
            else:
                tolerance = (poly_tolerance if model == "res_generic_po" else
                             1 if model == "res_generic_m5" else 0)
                layout_prop = prop
            text += f"lvs_check_property {kind} ({model}) {prop} {layout_prop} -tolerance {tolerance};\n"
    return text


PADISO_CELLS = frozenset("sky130_fd_io__" + name for name in (
    "top_ground_hvc_wpad", "top_power_hvc_wpadv2",
    "top_ground_lvc_wpad", "top_power_lvc_wpad",
))


def io_clamp_cells(text):
    """Discover imported EF clamp variants, including numbered clamped variants."""
    return sorted(block.name.casefold() for block in spice_subcircuits(text)
                  if re.fullmatch(r"sky130_ef_io__\w+_clamped\d*_pad", block.name, re.I))


def padiso_wrapper_roots(text):
    """Map every applicable EF wrapper to its qualified FD PADISO descendants.

    Ring partitioning can promote devices out of any enclosing EF wrapper.
    Discover these wrappers from the source call graph instead of enumerating
    the clamp variants used by one padframe. All devices remain compared.
    Unknown clamp topologies require qualification instead of silently keeping
    the old comparison boundary.
    """
    children = {}
    for block in spice_subcircuits(text):
        calls = []
        for line in logical_lines(text[block.start:block.end]):
            if line.lstrip().lower().startswith("x"):
                positional, _ = instance(line)
                calls.append(positional[-1].casefold())
        children[block.name.casefold()] = calls
    visiting = set()

    @lru_cache(None)
    def roots(name):
        if name in PADISO_CELLS:
            return frozenset([name])
        if name in visiting:
            raise ValueError(f"Recursive IO wrapper hierarchy: {name}")
        visiting.add(name)
        result = frozenset(root for child in children.get(name, []) for root in roots(child))
        visiting.remove(name)
        return result

    wrappers = {name: sorted(roots(name)) for name in sorted(children)
                if name.startswith("sky130_ef_io__") and roots(name)}
    unqualified = set(io_clamp_cells(text)) - wrappers.keys()
    if unqualified:
        raise ValueError(f"Unqualified IO clamp topology (no qualified PADISO descendant): {sorted(unqualified)}")
    return wrappers


def padiso_wrapper_expansions(text):
    """Return source-discovered EF boundaries whose complete circuits expand."""
    return sorted(padiso_wrapper_roots(text))


def classify_padiso_rings(text):
    """Distinguish the four qualified pads' RIL/RIR models, preserving dimensions."""
    pieces, changes, previous = [], {}, 0
    for block in spice_subcircuits(text):
        body = text[block.start:block.end]
        if block.name in PADISO_CELLS:
            def replace(match):
                name, core, padiso = match.groups()
                if padiso != {"RIL": "PADISOL", "RIR": "PADISOR"}[name]:
                    raise ValueError(f"Unexpected ring terminal in {block.name}/{name}")
                changes.setdefault(block.name, []).append(name)
                return f"{name} {core} {padiso} res_io_padiso_m3"
            body = re.sub(r"^(RIL|RIR) ([PG]_CORE) (PADISO[LR]) res_generic_m3\b",
                          replace, body, flags=re.M)
            if sorted(changes.get(block.name, [])) != ["RIL", "RIR"]:
                raise ValueError(f"Expected the two qualified PADISO resistors in {block.name}")
        pieces.extend([text[previous:block.start], body])
        previous = block.end
    pieces.append(text[previous:])
    return "".join(pieces), changes


def partition_ring_deck(deck, *, width_tolerance=0):
    if width_tolerance not in (0, 5):
        raise ValueError("PADISO width policy must be strict 0% or candidate 5%")
    prefix = "device R (res_generic_m3) met3_res met3 (P) met3 (N) cmacro "
    originals = [prefix + macro + " met3_res met3" for macro in ("IO_M3_RING_PROBE", "RES_PROPERTIES")]
    if sum(deck.count(original) for original in originals) != 1:
        raise ValueError("Expected one probed M3 device statement")
    original = next(original for original in originals if original in deck)
    # The 100 um projection exceeds the width of the qualified 75 um pad.
    # Isolated R0 pads are tested. Full-chip use is an explicit experiment
    # to check projection interactions and rotated/assembled contexts.
    replacement = """// Candidate: partition the actual marked conductor, not marker area outside metal.
and met3_res met3_all -outputlayer IO_M3_BODY
holes IO_M3_BODY -inner -empty IO_M3_HOLES
rect_chk IO_M3_HOLES -orthogonal_only IO_M3_RECT_HOLES
select -interact IO_M3_BODY (size IO_M3_RECT_HOLES -by 0.001) -outputlayer IO_M3_RINGS
not IO_M3_BODY IO_M3_RINGS -outputlayer IO_M3_OTHER
grow IO_M3_RECT_HOLES -right 100 -left 100 -top 0 -bottom 0 IO_M3_HOLE_BAND
and IO_M3_RINGS IO_M3_HOLE_BAND -outputlayer IO_M3_VERTICAL
not IO_M3_RINGS IO_M3_VERTICAL -outputlayer IO_M3_HORIZONTAL
device R (res_generic_m3) IO_M3_OTHER met3 (P) met3 (N) cmacro RES_PROPERTIES IO_M3_OTHER met3
device R (res_io_padiso_m3) IO_M3_VERTICAL met3 (P) met3 (N) cmacro IO_M3_PARALLEL_SEGMENT IO_M3_VERTICAL met3
device R (res_io_padiso_m3) IO_M3_HORIZONTAL met3 (P) met3 (N) cmacro IO_M3_PARALLEL_SEGMENT IO_M3_HORIZONTAL met3"""
    deck = deck.replace(original, replacement)
    deck += """
// Normalize each segment to the source's 0.01 um reference length.
// This preserves L/W (sheet-resistance squares), not literal strip dimensions.
// Parallel reduction sums the normalized widths; PADISO policy is explicit below.
dmacro IO_M3_PARALLEL_SEGMENT dev_shape term_shape {
    [
    PROPERTY l, w
    contact_width = PERIMETER_COINCIDE(dev_shape, term_shape) / 2
    strip_length = AREA(dev_shape) / contact_width
    l = 1e-8
    w = l * contact_width / strip_length
    ]
}
lvs_reduce_device R (res_io_padiso_m3) -parallel yes;
lvs_check_property R (res_io_padiso_m3) L l -tolerance 0;
lvs_check_property R (res_io_padiso_m3) W w -tolerance 0;
"""
    if width_tolerance:
        deck = deck.replace("lvs_check_property R (res_io_padiso_m3) W w -tolerance 0;",
                            f"lvs_check_property R (res_io_padiso_m3) W w -tolerance {width_tolerance};")
    return deck


def edge_device_candidate(deck):
    """Size rectangular active-edge gates from their single full SD edge.

    A normal rectangular gate has two SD edges and two edges on active's
    boundary. These clipped gates have one SD edge and three active-boundary
    edges. The latter guard excludes partial contacts and arbitrary shapes.
    The recognition partition is disjoint/exhaustive; models and pins stay
    unchanged, and all other gates retain Pegasus's built-in properties.
    """
    if "dmacro SRAM_EDGE_PROPERTIES" in deck:
        raise ValueError("SRAM edge-device candidate already applied")
    for element, model, gate, conductor, sd, active, bulk, tag in (
        ("MN", "nfet_01v8", "nfet_01v8_rec", "nfet", "nSourceDrain", "ndiff", "pwell_all", "N"),
        ("MP", "pfet_01v8_hvt", "hvtpfet_01v8_rec", "hvtpfet", "pSourceDrain", "pdiff", "nwell", "P"),
    ):
        pins = f"{conductor} (G) {sd} (S) {sd} (D) {bulk} (B)"
        original = f"device {element} ({model}) {gate} {pins}"
        if deck.count(original) != 1:
            raise ValueError(f"Expected one unmodified {model} device statement")
        prefix = f"SRAM_EDGE_{tag}"
        replacement = f"""// Candidate: one full SD contact edge, three active-boundary edges.
rect_chk {gate} -orthogonal_only {prefix}_RECT
edge_select -outside {prefix}_RECT {sd} {prefix}_SD_EDGES
select -with_edge {prefix}_RECT {prefix}_SD_EDGES -eq 1 {prefix}_ONE_SD
edge_select -inside {prefix}_ONE_SD {active} {prefix}_ACTIVE_EDGES
select -with_edge {prefix}_ONE_SD {prefix}_ACTIVE_EDGES -eq 3 {prefix}_GATES
not {gate} {prefix}_GATES {prefix}_ORDINARY
device {element} ({model}) {prefix}_ORDINARY {pins}
device {element} ({model}) {prefix}_GATES {pins} cmacro SRAM_EDGE_PROPERTIES {prefix}_GATES {sd}"""
        deck = deck.replace(original, replacement)
    return deck + """
// Only the selected rectangular one-sided gates reach this property macro.
// Full contact width and gate area give literal dimensions, with no scale fit.
dmacro SRAM_EDGE_PROPERTIES dev_shape sd_shape {
    [
    PROPERTY l, w
    w = PERIMETER_COINCIDE(dev_shape, sd_shape)
    l = AREA(dev_shape) / w
    ]
}
"""


def circuit_fingerprints(text):
    """Compare hierarchy independently of subcircuit/master names.

    Instance names, terminal order, nodes and parameters remain significant.
    This is a sufficient identity check, not a general circuit-isomorphism test.
    """
    definitions = {}
    for block in spice_subcircuits(text):
        key = block.name.casefold()
        lines = [line.strip() for line in logical_lines(text[block.start:block.end])
                 if line.strip() and not line.lstrip().startswith("*")]
        if key in definitions and definitions[key] != lines:
            raise ValueError(f"Conflicting subcircuit definitions: {block.name}")
        definitions[key] = lines

    visiting = set()

    @lru_cache(None)
    def fingerprint(name):
        if name in visiting:
            raise ValueError(f"Recursive SRAM hierarchy: {name}")
        visiting.add(name)
        rows = []
        for line in definitions[name]:
            if line.lower().startswith(".ends"):
                continue
            positional, parameters = instance(line)
            if positional[0].lower() == ".subckt":
                positional = [".subckt", *positional[2:]]
            elif positional[0][0].lower() == "x" and positional[-1].lower() in definitions:
                positional[-1] = "CELL:" + fingerprint(positional[-1].lower())
            rows.append([" ".join(positional).lower(),
                         sorted((key, value.lower()) for key, value in parameters.items())])
        visiting.remove(name)
        return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()

    return {name: fingerprint(name) for name in definitions}


def audit_sram_namespace(library, primary, schematic_files=()):
    """Audit the SRAM22 roots instantiated by the current schematic, not a design preset."""
    library = Path(library)
    text = library.read_text()
    roots = {block.name.casefold(): block.name for block in spice_subcircuits(text)
             if re.fullmatch(r"sram22_\d+x\d+m\d+w\d+", block.name, re.I)}
    selected = {primary.casefold()} & roots.keys()
    paths = [Path(path) for path in schematic_files]
    # Stream the mapped Verilog: a large design need not be loaded into memory.
    # Match complete master tokens, including escaped Verilog identifiers, and
    # ignore comments so mentioning an unused macro does not select it.
    token = re.compile(r"[A-Za-z_$][\w$]*")
    for path in paths:
        in_comment = False
        with path.open() as stream:
            for line in stream:
                fragments = []
                while line:
                    if in_comment:
                        end = line.find("*/")
                        if end < 0:
                            break
                        line, in_comment = line[end + 2:], False
                    else:
                        start, inline = line.find("/*"), line.find("//")
                        if inline >= 0 and (start < 0 or inline < start):
                            fragments.append(line[:inline])
                            break
                        if start < 0:
                            fragments.append(line)
                            break
                        fragments.append(line[:start])
                        line, in_comment = line[start + 2:], True
                selected.update(word.casefold() for word in token.findall(" ".join(fragments))
                                if word.casefold() in roots)
    # Isolated library diagnostics may have no top-level Verilog. Audit every
    # imported root in that case rather than silently falling back to a preset.
    if not paths and not selected:
        selected = set(roots)
    aggregate = circuit_fingerprints(text)
    individual = {}
    provenance = []
    for key in sorted(selected):
        name = roots[key]
        source = library.parent / name / (name + ".spice")
        content = source.read_bytes()  # Missing selected collateral is an error.
        individual[key] = circuit_fingerprints(content.decode())
        provenance.append({"macro": name, "path": str(source),
                           "sha256": hashlib.sha256(content).hexdigest()})
    audit = namespace_audit(aggregate, individual)
    if set(audit["excluded_internal_hcells"]) & roots.keys():
        raise ValueError("Internal namespace expansion would include an SRAM macro boundary")
    audit.update({"available_macro_roots": sorted(roots),
                  "selection": "schematic" if paths or primary.casefold() in roots else "all imported roots",
                  "schematic_files": [str(path) for path in paths],
                  "individual_sources": provenance})
    return audit


def namespace_audit(aggregate, individuals):
    """Find ambiguous internal names and their aggregate equivalents."""
    index = defaultdict(list)
    for name, signature in aggregate.items():
        index[signature].append(name)
    variants = defaultdict(dict)
    for macro, definitions in individuals.items():
        if aggregate.get(macro) != definitions.get(macro) or macro not in definitions:
            raise ValueError(f"Aggregate differs from individual macro circuit: {macro}")
        for name, signature in definitions.items():
            if name not in individuals:
                variants[name][macro] = signature
    collisions, excluded = {}, set()
    for name, by_macro in variants.items():
        if (len(set(by_macro.values())) < 2
                and all(aggregate.get(name) == signature for signature in by_macro.values())):
            continue
        equivalents = {macro: sorted(index[signature]) for macro, signature in by_macro.items()}
        if any(not names for names in equivalents.values()):
            raise ValueError(f"Cannot find aggregate equivalent for {name}")
        collisions[name] = equivalents
        excluded.add(name)
        for names in equivalents.values():
            excluded.update(names)
    if excluded.intersection(individuals):
        raise ValueError("Internal namespace expansion would include a macro boundary")
    return {"macro_circuits_match_individual_sources": sorted(individuals),
            "ambiguous_internal_names": collisions, "excluded_internal_hcells": sorted(excluded)}


def mim2_candidate(deck):
    """Mirror the existing M3 MIM extraction for the mapped M4 MIM marker.

    Vias inside cap2m contact its upper plate, rather than shorting the
    lower metal4 plate to metal5. Keep the existing M3 MIM rules unchanged.
    """
    if "POR_MIM2" in deck:
        raise ValueError("MIM2 candidate already applied")
    deck, count = re.subn(r"^(layer_def\s+)via4(\s+1037\s*)$", r"\1via4_in\2", deck, flags=re.M)
    if count != 1:
        raise ValueError("Expected one original via4 input layer")
    pairs = [
        ("not via3_in capm -outputlayer via3", "\nnot via4_in cap2m -outputlayer via4"),
        ("select -cut -not capm via3_in -outputlayer dummy_capacitor", """

// Candidate M4 MIM: distinct plate connectivity across the dielectric.
and cap2m met4 -outputlayer POR_MIM2_BOTTOM
copy cap2m -outputlayer POR_MIM2_TOP
and cap2m via4_in -outputlayer POR_MIM2_CONTACT
select -enclose cap2m via4_in -gt 0 -outputlayer POR_MIM2_BODY"""),
        ("connect met4 top_plate", "\nconnect met4 POR_MIM2_BOTTOM\nconnect met5 POR_MIM2_TOP -by POR_MIM2_CONTACT"),
        ("device C (cap_mim_m3__base) capacitor top_plate (PLUS) bottom_plate (MINUS) < cap_width > < cap_length > -element \"C\" cmacro CAP_PROPERTIES capacitor cap_width cap_length", """

angle POR_MIM2_BODY -eq 0 -outputlayer POR_MIM2_WIDTH
angle POR_MIM2_BODY -eq 90 -outputlayer POR_MIM2_LENGTH
device C (cap_mim_m3_2) POR_MIM2_BODY POR_MIM2_TOP (PLUS) POR_MIM2_BOTTOM (MINUS) < POR_MIM2_WIDTH > < POR_MIM2_LENGTH > -element "C" cmacro CAP_PROPERTIES POR_MIM2_BODY POR_MIM2_WIDTH POR_MIM2_LENGTH"""),
    ]
    for original, addition in pairs:
        if deck.count(original) != 1:
            raise ValueError(f"Expected one MIM anchor: {original}")
        deck = deck.replace(original, original + addition)
    return deck


def diffusion_terminal_candidate(deck):
    """Keep resistor terminals from bridging transistor gates in shared active."""
    for active, sd, term in (("ndiff", "nSourceDrain", "np_term"),
                             ("pdiff", "pSourceDrain", "pp_term")):
        original = f"select -touch {active} diff_res -outputlayer {term}"
        if deck.count(original) != 1:
            raise ValueError(f"Expected one original {term} derivation")
        deck = deck.replace(original, f"select -touch {sd} diff_res -outputlayer {term}")
    return deck


CELL = "BC_sky130_fd_sc_hvl__schmittbuf_1"


def correct_por_source(text):
    blocks = [b for b in spice_subcircuits(text) if b.name == CELL]
    if len(blocks) != 1:
        raise ValueError("Expected one custom PoR Schmitt definition")
    block = blocks[0]
    before = text[block.start:block.end]
    old = "X4 a_78_463# VGND VNB sky130_fd_pr__res_generic_nd__hv w=0.29 l=1.36"
    after, count = re.subn(r"^" + re.escape(old) + r"$", old[:-4] + "1.355", before, flags=re.M)
    if count != 1:
        raise ValueError("Expected the original PoR X4 nodes/model/W/L")
    return text[:block.start] + after + text[block.end:]
