"""Generate a geometric Pegasus CDL view of mixed Sky130 cell libraries.

This translates device *calls*, not the BSIM/behavioral simulation models. Cell
hierarchy and pin order are retained. The manifest records every mapping and
devices for which the supplied Cadence deck has no extraction statement.
"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from typing import Dict, Iterable, List, Tuple

from .lvs_netlists import spice_subcircuits


PREFIX = "sky130_fd_pr__"
# Empty IO schematic views have no extractable circuit. Keep this explicit:
# arbitrary empty macros may intentionally be black boxes and must not vanish.
SOURCE_ONLY_IO_PLACEHOLDERS = frozenset({
    "sky130_fd_io__condiode", "sky130_fd_io__com_pad",
})
MOS = {name: name for name in (
    "nfet_01v8", "nfet_01v8_lvt", "pfet_01v8", "pfet_01v8_lvt",
    "pfet_01v8_hvt", "nfet_03v3_nvt", "nfet_05v0_nvt",
    "nfet_g5v0d10v5", "pfet_g5v0d10v5", "nfet_20v0", "nfet_20v0_zvt",
    "pfet_20v0",
)}
MOS.update({
    "special_nfet_01v8": "nfet_01v8",
    "special_nfet_latch": "nfet_01v8",
    "special_nfet_pass": "nfet_01v8",
    "special_nfet_pass_lvt": "nfet_01v8_lvt",
    "special_pfet_pass": "pfet_01v8_hvt",
    "special_pfet_latch": "pfet_01v8_hvt",
    "special_pfet_01v8_hvt": "pfet_01v8_hvt",
    "esd_nfet_g5v0d10v5": "nfet_g5v0d10v5",
    "esd_pfet_g5v0d10v5": "pfet_g5v0d10v5",
})
DIODES = {"diode_" + name for name in (
    "pd2nw_05v5", "pd2nw_05v5_hvt", "pd2nw_05v5_lvt", "pd2nw_11v0",
    "pw2nd_05v5", "pw2nd_05v5_lvt", "pw2nd_05v5_nvt", "pw2nd_11v0",
)}
GENERIC_RESISTORS = {
    "res_generic_nd": "RES_GENERIC_ND", "res_generic_nd__hv": "RES_GENERIC_ND",
    "res_generic_pd": "RES_GENERIC_PD", "res_generic_pd__hv": "RES_GENERIC_PD",
    "res_generic_po": "res_generic_po",
    **{f"res_generic_m{i}": f"res_generic_m{i}" for i in range(1, 6)},
}
NUMBER = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpf])?$", re.I)
SUFFIXES = {"": 1., "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3,
            "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
ASSIGNMENT = re.compile(
    r"([\w.$]+)\s*=\s*('[^']*'|\"[^\"]*\"|\{[^}]*\}|[^\s]+)"
)


def unquote(value: str) -> str:
    if len(value) >= 2 and (value[0], value[-1]) in (("'", "'"), ('"', '"'), ("{", "}")):
        return value[1:-1]
    return value


def number(value: str) -> float:
    match = NUMBER.fullmatch(unquote(value).strip())
    if not match:
        raise ValueError(f"Expected a constant SPICE number, got {value!r}")
    return float(match[1]) * SUFFIXES[(match[2] or "").lower()]


def product(*values: str, scale: float = 1.) -> str:
    """Fold literal arithmetic, or retain a quoted expression in its cell scope."""
    try:
        result = scale
        for value in values:
            result *= number(value)
        return f"{result:.12g}"
    except ValueError:
        factors = [f"({unquote(value)})" for value in values]
        if scale != 1.:
            factors.append(f"{scale:.12g}")
        return "'" + "*".join(factors) + "'"


def logical_lines(text: str) -> List[str]:
    result: List[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("+"):
            # SPICE permits comments between a statement and its continuation.
            previous = len(result) - 1
            while previous >= 0 and (not result[previous].strip() or result[previous].lstrip().startswith("*")):
                previous -= 1
            if previous < 0:
                raise ValueError("SPICE continuation without a preceding statement")
            result[previous] += " " + line.lstrip()[1:].strip()
        else:
            result.append(line)
    return result


def instance(line: str) -> Tuple[List[str], Dict[str, str]]:
    first = ASSIGNMENT.search(line)
    positional = (line[:first.start()] if first else line).split()
    params = {key.lower(): value for key, value in ASSIGNMENT.findall(line)}
    return positional, params


class Translator:
    def __init__(self, preserve_esd_subtypes: bool = False) -> None:
        self.mos_models = dict(MOS)
        if preserve_esd_subtypes:
            for model in ("esd_nfet_g5v0d10v5", "esd_pfet_g5v0d10v5"):
                # Pegasus CDL infers MN/MP from the model's first letter.
                # An esd_* model becomes ME, regardless of its M instance.
                self.mos_models[model] = model.removeprefix("esd_") + "_esd"
        self.counts: Counter = Counter()
        self.limitations = set()
        self.sources: List[dict] = []
        self.definitions: Dict[str, str] = {}
        self.cell_sources: Dict[str, str] = {}
        self.source_only_placeholders = set()
        self.visited = set()

    def device(self, line: str) -> str:
        if not line.strip() or line.lstrip()[0].lower() not in "xmdrc" or PREFIX not in line.lower():
            return line
        tokens, params = instance(line)
        if not tokens or tokens[0][0].lower() not in "xmdrc":
            return line
        # CDL comment-coded parameters may follow a model and are not terminals.
        model_index = next((i for i in range(1, len(tokens)) if tokens[i].lower().startswith(PREFIX)), None)
        if model_index is None:
            return line
        model = tokens[model_index].lower()[len(PREFIX):]
        model = re.sub(r"__model(?:\.\d+)?$", "", model)
        nodes = tokens[1:model_index]
        name = "__sky130_" + tokens[0]
        self.counts[PREFIX + model] += 1
        # In these Sky130 wrappers, mult adjusts mismatch statistics; it is
        # not passed to the internal device as electrical multiplicity.
        # openPDKs' LVS setup explicitly deletes it when comparing devices.
        multiple = product(params.get("m", "1"))

        # Native SPICE devices already carry SPICE/SI dimensions, unlike the
        # numeric-micron parameters of openPDKs X wrappers. Rename their model
        # without applying the wrapper's unit conversion a second time.
        if tokens[0][0].lower() != "x":
            target = self.mos_models.get(model) or (model if model in DIODES else GENERIC_RESISTORS.get(model))
            if target is None:
                raise ValueError(f"Unsupported native Sky130 device syntax: {line}")
            converted = re.sub(r"(?<!\S)" + re.escape(tokens[model_index]) + r"(?!\S)", target, line, count=1)
            if tokens[0][0].lower() == "r" and model in GENERIC_RESISTORS:
                # The supplied IO CDL-style resistors specify numeric-micron
                # L/W, including suffix expressions: 100000u means 0.1 micron.
                # Evaluate the suffix before converting microns to meters,
                # just as for the openPDKs X wrappers above.
                def native_dimension(match: re.Match) -> str:
                    return f"{match[1]}={product(match[2], scale=1e-6)}"
                converted = re.sub(r"\b([WL])\s*=\s*([^\s]+)", native_dimension, converted, flags=re.I)
                if re.fullmatch(r"res_generic_m[1-5]", model):
                    self.limitations.add("metal resistors: supplied PVL defines no L/W extraction properties")
            return converted

        def dimension(key: str) -> str:
            if key not in params:
                raise ValueError(f"Missing {key} on primitive call: {line}")
            # The primitive wrapper's parameters are numeric microns. SPICE
            # suffixes apply *before* the wrapper's micron-to-meter conversion:
            # e.g. w=290000u means 0.29 microns, not 0.29 meters.
            return product(params[key], scale=1e-6)

        if model in self.mos_models:
            if len(nodes) != 4:
                raise ValueError(f"Expected D/G/S/B on {line}")
            # SRAM22 W is per finger: its nf=2/4 sense-amp geometry contains
            # two/four parallel devices of that W. Verified against extracted GDS.
            multiple = product(params.get("m", "1"), params.get("nf", "1"))
            return f"M{name} {' '.join(nodes)} {self.mos_models[model]} L={dimension('l')} W={dimension('w')} M={multiple}"
        if model in DIODES:
            if len(nodes) != 2:
                raise ValueError(f"Expected two diode terminals on {line}")
            # Match this PVL's DIO_PARAMS convention, not the BSIM simulator's
            # SI convention. Its macro multiplies geometric area/perimeter by
            # 1e12/1e6. These attributes compare against AREA/PJ in the CDL reader;
            # the IO/HVL wrappers already multiply their parameters by 1e12/1e6.
            # Undo the wrapper factors, leaving the deck's property convention.
            area = product(params.get("area", "1e12"), scale=1e-12)
            perimeter = product(params.get("perim", "1e6"), scale=1e-6)
            return f"D{name} {' '.join(nodes)} {model} AREA={area} PJ={perimeter} M={multiple}"
        if model in ("cap_mim_m3_1", "cap_mim_m3_2"):
            if len(nodes) != 2:
                raise ValueError(f"Expected two MIM terminals on {line}")
            target = "cap_mim_m3__base" if model.endswith("_1") else "cap_mim_m3_2"
            if model.endswith("_2"):
                self.limitations.add("cap_mim_m3_2: supplied PVL maps cap2m but defines no extraction device for it")
            # The MIM model uses mf only in its statistical mismatch term,
            # not as a multiplier on geometric capacitance.
            multiple = product(params.get("m", "1"))
            return f"C{name} {' '.join(nodes)} {target} L={dimension('l')} W={dimension('w')} M={multiple}"
        if model in GENERIC_RESISTORS or model in ("res_high_po", "res_xhigh_po"):
            if len(nodes) not in (2, 3):
                raise ValueError(f"Expected two/three resistor terminals on {line}")
            bulk = ""
            if model in ("res_high_po", "res_xhigh_po"):
                if len(nodes) != 3:
                    raise ValueError(f"Precision resistor requires a bulk terminal: {line}")
                width = number(params["w"])
                choices = [w for w in (.35, .69, 1.41, 2.85, 5.73) if abs(width - w) < 1e-8]
                if len(choices) != 1:
                    raise ValueError(f"Unsupported precision-resistor width {width}: {line}")
                target = model + "_" + f"{choices[0]:.2f}".replace(".", "p")
                bulk = f" $SUB={nodes[2]}"
            else:
                target = GENERIC_RESISTORS[model]
                if len(nodes) == 3:
                    self.limitations.add("generic diffusion resistors: PVL has two-terminal R devices; simulation junction networks are not expanded")
            return f"R{name} {' '.join(nodes[:2])} {target} M={multiple} $W={dimension('w')} $L={dimension('l')}{bulk}"
        raise ValueError(f"Unmapped Sky130 primitive {PREFIX + model}: {line}")

    def read(self, path: Path, stack: Tuple[Path, ...] = ()) -> str:
        path = path.resolve()
        if path in stack:
            raise ValueError(f"Recursive SPICE include: {stack + (path,)}")
        if path in self.visited:
            return ""
        self.visited.add(path)
        text = path.read_text()
        # The simulation-only primitive libraries are replaced by device calls.
        simulation = path.name.startswith(PREFIX) and (
            ".pm3." in path.name or ".model." in path.name
        )
        self.sources.append({"path": str(path), "sha256": hashlib.sha256(text.encode()).hexdigest(),
                             "simulation_models_replaced": simulation})
        if simulation:
            return ""
        blocks = list(spice_subcircuits(text))
        micron_scale = bool(re.search(r"^\s*\*\.SCALE\s+MICRON\s*$", text, re.I | re.M))
        emitted = []
        last = 0
        for block in blocks:
            emitted.append(self.outside(text[last:block.start], path, stack))
            last = block.end
            if block.name.lower().startswith(PREFIX):
                continue
            source = text[block.start:block.end]
            key = block.name.casefold()
            if key in SOURCE_ONLY_IO_PLACEHOLDERS:
                statements = [line.strip() for line in logical_lines(source)
                              if line.strip() and not line.lstrip().startswith("*")]
                # The installed IO library defines exactly an empty, two-pin
                # placeholder. Never filter a future definition with circuitry
                # or a different interface under the same cell name.
                if (len(statements) == 2 and len(statements[0].split()) == 4
                        and statements[1].lower().startswith(".ends")):
                    self.source_only_placeholders.add(key)
            if key in self.definitions:
                if self.definitions[key] != source:
                    raise ValueError(f"Conflicting SPICE definitions of {block.name} in {path}")
                continue
            self.definitions[key] = source
            self.cell_sources[block.name] = str(path)
            # Existing Cadence CDL uses explicit SI dimensions. Preserve it;
            # handle the openPDKs cached CDL's per-file micron scale separately.
            lines = []
            for line in logical_lines(source):
                converted = self.device(line)
                native_io_resistor = re.match(r"\s*R\S*\s", line, re.I) and PREFIX in line.lower()
                if micron_scale and not native_io_resistor and re.match(r"\s*[MRC]\S*\s", line, re.I):
                    converted = re.sub(r"\b([WL])\s*=\s*([^\s]+)",
                                       lambda m: f"{m[1]}={product(m[2], scale=1e-6)}", converted, flags=re.I)
                lines.append(re.sub(r"\{([^{}]*)\}", r"'\1'", converted))
            emitted.append("\n".join(lines) + "\n")
        emitted.append(self.outside(text[last:], path, stack))
        return f"\n* LVS source: {path}\n" + "".join(emitted)

    def outside(self, text: str, path: Path, stack: Tuple[Path, ...]) -> str:
        result = []
        for line in logical_lines(text):
            include = re.match(r"\s*\.inc(?:lude)?\s+(.+?)\s*$", line, re.I)
            if include:
                result.append(self.read(path.parent / unquote(include[1]), stack + (path,)))
            elif not re.match(r"\s*(?:\*\.SCALE\b|\.end\s*$)", line, re.I):
                result.append(line + "\n")
        return "".join(result)


def translate_libraries(paths: Iterable[Path], output: Path, *, preserve_esd_subtypes: bool = False) -> dict:
    translator = Translator(preserve_esd_subtypes=preserve_esd_subtypes)
    text = ("* Generated Sky130 Pegasus LVS view. MOS/R/C dimensions are explicit SI.\n"
            "* Diode AREA/PJ follow the supplied PVL DIO_PARAMS property convention.\n")
    for path in paths:
        text += translator.read(Path(path))
    manifest = {
        "sources": translator.sources,
        "converted_calls": dict(sorted(translator.counts.items())),
        "cell_count": len(translator.definitions),
        "cell_sources": dict(sorted(translator.cell_sources.items())),
        "source_only_placeholders": sorted(translator.source_only_placeholders),
        "preserve_esd_subtypes": preserve_esd_subtypes,
        "deck_limitations": sorted(translator.limitations),
        "required_deck_repairs": ["isolated pwell bulk", "generic marked-poly resistor extraction"],
        "nf_policy": "SRAM22 per-finger W; nf contributes to parallel MOS multiplicity",
        "statistical_multipliers": "mult and mf affect mismatch statistics, not electrical multiplicity",
        "diode_properties": "AREA=wrapper area/1e12; PJ=wrapper perim/1e6, matching PVL DIO_PARAMS",
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text)
    output.with_suffix(".json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest
