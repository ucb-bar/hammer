"""SPICE library edits for Sky130 LVS; simulation sources stay untouched."""

import re
from dataclasses import dataclass
from typing import Iterator, Set


@dataclass(frozen=True)
class SpiceSubcircuit:
    name: str
    header: str
    start: int
    end: int


def spice_subcircuits(text: str) -> Iterator[SpiceSubcircuit]:
    """Find complete subcircuits, retaining continuation lines in their headers."""
    header = re.compile(
        r"^[ \t]*\.subckt[ \t]+(\S+)[^\n]*(?:\n[ \t]*\+[^\n]*)*",
        re.IGNORECASE | re.MULTILINE,
    )
    ending = re.compile(
        r"^[ \t]*\.ends\b[^\n]*(?:\n|$)", re.IGNORECASE | re.MULTILINE
    )
    previous_end = 0
    for match in header.finditer(text):
        if match.start() < previous_end:
            raise ValueError(f"Nested SPICE subcircuit: {match.group(1)}")
        end = ending.search(text, match.end())
        if end is None:
            raise ValueError(f"Missing .ENDS for SPICE subcircuit {match.group(1)}")
        previous_end = end.end()
        yield SpiceSubcircuit(match.group(1), match.group(0), match.start(), end.end())


def without_subcircuits(text: str, names: Set[str]) -> str:
    """Remove only the named definitions, leaving other definitions intact."""
    excluded = {name.casefold() for name in names}
    blocks = list(spice_subcircuits(text))
    for block in reversed(blocks):
        if block.name.casefold() in excluded:
            text = text[:block.start] + text[block.end:]
    return text


def blackbox_subcircuits(text: str, names: Set[str]) -> str:
    """Keep macro port declarations, including ordered bus pins, without bodies."""
    selected = {name.casefold() for name in names}
    blocks = [block for block in spice_subcircuits(text) if block.name.casefold() in selected]
    if not blocks:
        raise ValueError("No SRAM macro declarations found in the SPICE library")
    return "* SRAM pin declarations for Pegasus gray-box LVS.\n\n" + "\n".join(
        f"{block.header}\n.ENDS {block.name}\n" for block in blocks
    )


# Match complete SPICE/CDL include statements, not Verilog input or path substrings.
SCHEMATIC_PATH = re.compile(
    r'^[ \t]*schematic_path[ \t]+"([^"\n]+)"[ \t]+(spice|cdl)\b[^;\n]*;[ \t]*(?:\n|$)',
    re.IGNORECASE | re.MULTILINE,
)


# These IO boundaries do not contain a closed extracted circuit: devices climb
# into the pad wrapper, and ESD resistor/tap shapes overlap neighboring cells.
# Expand their source hierarchy so all devices are checked in that parent.
IO_HIERARCHY_EXPANSIONS = (
    "sky130_fd_io__gpiov2_amux_drvr_ls",
    "sky130_fd_io__gpiov2_amux_ctl_ls",
    "sky130_fd_io__gpiov2_amux",
    "sky130_ef_io__gpiov2_pad",
    "sky130_fd_io__signal_5_sym_hv_local_5term",
)


def patch_pegasus_pwell(text: str) -> str:
    """Restore isolated-well bulk, retaining the deep-nwell guard-ring gap."""
    original = re.compile(
        r"^not pwell_all_1 ptub -outputlayer pwell_all_2\s*\n"
        r"OR pwell_in pwell_all_2 pwell_all[ \t]*$", re.MULTILINE | re.IGNORECASE
    )
    replacement = (
        "// Hammer: include isolated pwell bulk without joining it to global substrate.\n"
        "not pwell_all_1 (or ptub nwell_cut_dnw) -outputlayer pwell_all_2\n"
        "or pwell_in pwell_all_2 ptub -outputlayer pwell_all"
    )
    if original.search(text):
        patched, count = original.subn(lambda _: replacement, text)
        if count != 1:
            raise ValueError("Expected one Pegasus isolated-pwell calculation")
        return patched
    if replacement.split("\n", 1)[1] in text:
        return text
    raise ValueError(
        "Unrecognized Pegasus pwell calculation; refusing to apply the Sky130 "
        "isolated-well repair to a different deck revision"
    )


def patch_pegasus_generic_poly(text: str) -> str:
    """Extract generic marked-poly resistors separately from RPM/URPM devices.

    The stock deck removes all marked poly from the conductor, but defines
    devices only for precision poly. Keep the precision selection intact and
    use only the generic marker intersection as the two-terminal resistor body.
    Metal SHORT markers and annular metal geometry need a separate repair.
    """
    original = re.compile(
        r"^select -interact poly_in poly_res -outputlayer prec_resistor_poly\s*\n"
        r"not poly_in prec_resistor_poly -outputlayer poly[ \t]*$",
        re.MULTILINE | re.IGNORECASE,
    )
    replacement = (
        "// Hammer: extract generic poly without changing precision resistor bodies.\n"
        "select -interact poly_in poly_res -outputlayer marked_poly_resistor\n"
        "select -interact marked_poly_resistor (or rpm urpm) -outputlayer prec_resistor_poly\n"
        "not (and poly_in poly_res) (or rpm urpm) -outputlayer generic_poly_resistor\n"
        "not poly_in (or prec_resistor_poly generic_poly_resistor) -outputlayer poly\n"
        "device R (res_generic_po) generic_poly_resistor poly (P) poly (N)\n"
        '    -element "R" cmacro RES_PROPERTIES generic_poly_resistor poly'
    )
    if original.search(text):
        if re.search(r"device\s+R\s*\(res_generic_po\)", text, re.IGNORECASE):
            raise ValueError("Pegasus deck already defines a different generic-poly resistor")
        patched, count = original.subn(lambda _: replacement, text)
        if count != 1:
            raise ValueError("Expected one Pegasus marked-poly calculation")
        return patched
    if replacement in text:
        return text
    raise ValueError(
        "Unrecognized Pegasus marked-poly calculation; refusing to apply the "
        "Sky130 generic-poly repair to a different deck revision"
    )


def patch_pegasus_pw_diode(text: str) -> str:
    """Reject marker-only PW diode regions lacking their required n+ body.

    A valid PW diode already requires PW_SD = pw_dio AND nsdm AND diff.
    Selecting the full marker polygon preserves its geometry whenever that
    terminal exists. It avoids inventing a diode in the empty marker border
    outside the IO clamp's nwell; NW diodes and connectivity stay unchanged.
    """
    original = re.compile(
        r"^NOT areaid\.de nwell -outputlayer pw_dio[ \t]*$", re.MULTILINE | re.IGNORECASE
    )
    replacement = (
        "// Hammer: require the PW diode's n+ diffusion body in its marker.\n"
        "not areaid.de nwell -outputlayer SKY130_IO_PW_MARKER\n"
        "select -interact SKY130_IO_PW_MARKER (and nsdm diff) -outputlayer pw_dio"
    )
    if original.search(text):
        if "SKY130_IO_PW_MARKER" in text:
            raise ValueError("Pegasus deck already defines a different PW marker repair")
        patched, count = original.subn(lambda _: replacement, text)
        if count != 1:
            raise ValueError("Expected one Pegasus PW diode marker calculation")
        return patched
    if replacement in text:
        return text
    raise ValueError(
        "Unrecognized Pegasus PW diode marker calculation; refusing to apply "
        "the Sky130 PW diode repair to a different deck revision"
    )
