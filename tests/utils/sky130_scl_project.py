"""A sky130_scl design on a stand-in PDK whose Pegasus reports a MATCH, run by the CLI driver."""
import gzip
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from hammer.vlsi import CLIDriver, rtl_check

KEY = "lvs.pegasus.add_130a_primitives"
PRIMITIVES = [
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__pfet_01v8.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__nfet_01v8.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__pfet_01v8_hvt.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__special_nfet_latch.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__special_nfet_pass.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__nfet_01v8_lvt.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__nfet_g5v0d10v5.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__pfet_g5v0d10v5.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__nfet_05v0_nvt.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__esd_nfet_g5v0d10v5.pm3.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__cap_mim_m3_1.model.spice",
    "sky130A/libs.ref/sky130_fd_pr/spice/sky130_fd_pr__cap_mim_m3_2.model.spice",
    "misc/OPEN-PDKS-Modifications/sky130_fd_pr/sky130_fd_pr__special_pfet_pass.pm3.spice",
    "misc/OPEN-PDKS-Modifications/sky130_fd_pr/sky130_fd_pr__res_xhigh_po.model.spice",
    "misc/OPEN-PDKS-Modifications/sky130_fd_pr/sky130_fd_pr__model__parasitic__res_po.model.spice",
    "sky130A/libs.tech/ngspice/sky130_fd_pr__model__r+c.model.spice",
    "sky130A/libs.ref/sky130_fd_sc_hvl/spice/sky130_fd_sc_hvl.spice",
]


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def hook_lines(tmp_path: Path) -> List[str]:
    """The lines pegasus_lvs_add_130a_primitives appends for the stand-in PDK under tmp_path, in order."""
    return [f'schematic_path "{tmp_path / "pdk" / p}" spice;' for p in PRIMITIVES] + \
        ["lvs_inconsistent_reduction_threshold -none;"]


def hook_text(tmp_path: Path) -> str:
    """The exact text pegasus_lvs_add_130a_primitives appends to the control file."""
    return "".join("\n" + line for line in hook_lines(tmp_path))


def _tlef() -> str:
    out = ["VERSION 5.8 ;", "UNITS", "  DATABASE MICRONS 1000 ;", "END UNITS", "MANUFACTURINGGRID 0.005 ;"]
    for name in ("nwell", "pwell", "poly"):
        out += [f"LAYER {name}", "  TYPE MASTERSLICE ;", f"END {name}"]
    for i, name in enumerate(("li1", "met1", "met2", "met3", "met4", "met5")):
        out += [f"LAYER {name}", "  TYPE ROUTING ;", f"  DIRECTION {('VERTICAL', 'HORIZONTAL')[i % 2]} ;",
                "  PITCH 0.46 ;", "  OFFSET 0.23 ;", "  WIDTH 0.17 ;", "  SPACINGTABLE",
                "    PARALLELRUNLENGTH 0.0000", "    WIDTH 0.0000 0.17 ;", f"END {name}"]
    return "\n".join(out + ["END LIBRARY", ""])


def _pdk(pdk: Path) -> Dict[str, object]:
    scl = pdk / "sky130_scl"
    cells = scl / "sky130_scl_9T"
    for corner in ("ff_1.98_0", "ss_1.62_125", "tt_1.8_25"):
        lib = cells / "lib" / f"sky130_{corner}_nldm.lib.gz"
        lib.parent.mkdir(parents=True, exist_ok=True)
        lib.write_bytes(gzip.compress(f"library (sky130_{corner}) {{ }}\n".encode()))
    write(cells / "verilog" / "sky130_scl_9T.v", "// cells\n")
    write(cells / "lef" / "sky130_scl_9T.lef", "VERSION 5.8 ;\nEND LIBRARY\n")
    write(cells / "gds" / "sky130_scl_9T.gds", "gds\n")
    write(cells / "cdl" / "sky130_scl_9T.cdl", "* cells\n")
    write(scl / "sky130_scl_9T_tech" / "lef" / "sky130_scl_9T.tlef", _tlef())
    write(scl / "sky130_scl_9T_tech" / "lef" / "sky130_scl_9T_phyCells.lef", "VERSION 5.8 ;\nEND LIBRARY\n")
    write(scl / "sky130_scl_9T_tech" / "gds" / "sky130_scl_9T_tech.gds", "gds\n")
    cds = pdk / "sky130_cds"
    write(cds / "Sky130_DRC" / "sky130_rev_0.0_2.12.drc.pvl", "// deck\n")
    write(cds / "Sky130_LVS" / "sky130.lvs.v0.0_1.1.pvl", "// deck\n")
    misc = pdk / "misc"
    write(misc / "OPEN-PDKS-Modifications" / "sky130_fd_sc_hvl__lsbufhv2lv_1_m1_access"
          / "sky130_fd_sc_hvl__lsbufhv2lv_1.lef",
          "MACRO sky130_fd_sc_hvl__lsbufhv2lv_1\n  CLASS CORE ;\n  SITE unithv ;\nEND sky130_fd_sc_hvl__lsbufhv2lv_1\n")
    return {
        "technology.sky130.sky130A": str(pdk / "sky130A"),
        "technology.sky130.sky130_cds": str(cds),
        "technology.sky130.sky130_scl": str(scl),
        "technology.sky130.misc_tapeout_collateral": str(misc),
        "technology.sky130.stdcell_library": "sky130_scl",
        "technology.sky130.lvs_deck_sources": [],
    }


def _pegasus(path: Path) -> Path:
    write(path, f"""#!{sys.executable}
import re, sys
ctl = sys.argv[sys.argv.index("-control") + 1]
text = open(ctl).read()
lvs = re.search(r'lvs_report_file "([^"]+)"', text)
if lvs:
    open(lvs.group(1), "w").write("LVS REPORT\\n")
    open(lvs.group(1) + ".cls", "w").write("#####  Run Result                    :   MATCH\\n")
else:
    open(re.search(r'report_summary -drc "([^"]+)"', text).group(1), "w").write("summary\\n")
""")
    os.chmod(path, 0o755)
    return path


def project(tmp_path: Path) -> Path:
    """The design's dir, holding design.yml for syn through drc and signoff.yml for the LVS layout and netlist."""
    pegasus = _pegasus(tmp_path / "bin" / "pegasus")
    work = tmp_path / "project"
    write(work / "src" / "chip_top.v", "module chip_top(input clk, input a, output b); assign b = a; endmodule\n")
    (work / "mock").mkdir()
    design = _pdk(tmp_path / "pdk")
    design.update({
        "vlsi.core.technology": "hammer.technology.sky130",
        "vlsi.technology.placement_site": "CoreSite",
        "vlsi.core.synthesis_tool": "hammer.synthesis.mocksynth",
        "synthesis.mocksynth.temp_folder": str(work / "mock"),
        "vlsi.core.par_tool": "hammer.par.nop",
        "vlsi.core.drc_tool": "hammer.drc.pegasus",
        "drc.pegasus.pegasus_bin": str(pegasus),
        "vlsi.core.lvs_tool": "hammer.lvs.pegasus",
        "lvs.pegasus.pegasus_bin": str(pegasus),
        "vlsi.inputs.hierarchical.config_source": "none",
        "vlsi.inputs.clocks": [{"name": "clk", "period": "20ns"}],
        "vlsi.inputs.supplies.power": [{"name": "VDD", "pins": ["VDD"]}],
        "vlsi.inputs.supplies.ground": [{"name": "VSS", "pins": ["VSS"]}],
        "synthesis.inputs.top_module": "chip_top",
        "synthesis.inputs.input_files": ["src/chip_top.v"],
    })
    write(work / "design.yml", json.dumps(design, indent=4))
    write(work / "signoff.yml", json.dumps({
        "lvs.inputs.top_module": "chip_top",
        "lvs.inputs.layout_file": str(write(work / "chip_top.gds", "gds\n")),
        "lvs.inputs.schematic_files": [str(write(work / "chip_top.lvs.v", "module chip_top(); endmodule\n"))],
    }, indent=4))
    return work


def _digest(paths, include_dirs=(), defines=(), top_module=None):
    return hashlib.sha256(b"".join(Path(p).read_bytes() for p in sorted(paths))).hexdigest(), []


def isolate(monkeypatch, work: Path) -> None:
    """Run in work with byte digests of the RTL and without the PD cache, database checkpoints or Airflow."""
    monkeypatch.setattr(rtl_check, "digest_units", _digest)
    monkeypatch.setattr(rtl_check, "digest_files", _digest)
    for name in ("HAMMER_PD_CACHE", "HAMMER_AIRFLOW_DESIGN", "HAMMER_SUBSTEP_RESUME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HAMMER_DB_CHECKPOINTS", "0")
    monkeypatch.chdir(work)


def kit(work: Path, value: Optional[str]) -> List[str]:
    """The -p arguments for a kit file that sets the switch to value, none when value is None."""
    if value is None:
        return []
    return ["-p", str(write(work / f"kit-{value}.yml", f"{KEY}: {value}\n"))]


def hammer(args: List[str], work: Path, capsys) -> str:
    capsys.readouterr()
    with pytest.raises(SystemExit) as cm:
        CLIDriver().main(args=args + ["--log", str(work / "log.txt")])
    out = capsys.readouterr().out
    assert cm.value.code == 0, out
    return out


def lvs_control_file(work: Path, build: Path, capsys, projects: List[str]) -> str:
    """The Pegasus LVS control file an lvs action writes for the design, signoff and extra configs."""
    hammer(["-p", str(work / "design.yml"), "-p", str(work / "signoff.yml")] + projects
           + ["--obj_dir", str(build), "lvs"], work, capsys)
    return (build / "lvs-rundir" / "pegasuslvsctl").read_text()
