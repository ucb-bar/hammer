import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from hammer.common.cadence import CadenceTool
from hammer.config import HammerJSONEncoder
from hammer.sim.vcs import VCS
from hammer.vlsi import HammerDriver


def _driver(work: Path, cfg: Dict[str, Any]) -> HammerDriver:
    work.mkdir(parents=True, exist_ok=True)
    cfg_path = work / "project.json"
    cfg_path.write_text(json.dumps({"vlsi.core.technology": "hammer.technology.nop", **cfg}, cls=HammerJSONEncoder))
    return HammerDriver(HammerDriver.get_default_driver_options()._replace(
        project_configs=[str(cfg_path)], obj_dir=str(work / "obj"), log_file=str(work / "log.txt")))


def _processed(work: Path, raw: List[str]) -> Path:
    """find_regs_paths.json after Genus's post-processing of the raw register pins."""
    driver = _driver(work, {
        "vlsi.core.synthesis_tool": "hammer.synthesis.genus",
        "synthesis.inputs.top_module": "top",
        "synthesis.inputs.input_files": ["/dev/null"],
    })
    assert driver.load_synthesis_tool(run_dir=str(work / "syn-rundir"))
    tool = driver.syn_tool
    assert isinstance(tool, CadenceTool)
    path = work / "find_regs_paths.json"
    path.write_text(json.dumps(raw))
    assert tool.process_reg_paths(str(path))
    return path


@pytest.mark.parametrize("raw, path", [
    ("dut/count_reg/q", "dut/count_reg"),
    ("dut/counter_reg[1]/q", "dut/\\counter_reg[1]"),
    ("dut/counter_reg[0]7/q", "dut/\\counter_reg[0]7"),
    ("counter_reg[0]7/q", "\\counter_reg[0]7"),
    # Names with a "." are escaped once, by the generate-block rule.
    ("dut/gen.u_reg/q", "dut/\\gen.u_reg\\"),
    ("dut/gen.u_reg[2]/q", "dut/\\gen.u_reg[2]\\"),
    ("dut/gen.u_reg[0]7/q", "dut/\\gen.u_reg[0]7\\"),
])
def test_bus_register_names_are_escaped_once(tmp_path, raw, path) -> None:
    assert json.loads(_processed(tmp_path, [raw]).read_text()) == [{"path": path, "pin": "q"}]


def test_vcs_forces_every_bus_register_by_its_escaped_name(tmp_path) -> None:
    all_regs = _processed(tmp_path / "syn", ["dut/counter_reg[1]/q", "dut/counter_reg[0]7/q"])
    seq_cells = tmp_path / "find_regs_cells.json"
    seq_cells.write_text(json.dumps(["DFF"]))
    driver = _driver(tmp_path / "sim", {
        "vlsi.core.sim_tool": "hammer.sim.vcs",
        "sim.inputs.top_module": "top",
        "sim.inputs.input_files": ["/dev/null"],
        "sim.inputs.level": "syn",
        "sim.inputs.tb_dut": "tb.top",
        "sim.inputs.gl_register_force_value": 0,
        "sim.inputs.all_regs": str(all_regs),
        "sim.inputs.seq_cells": str(seq_cells),
    })
    run_dir = tmp_path / "sim-rundir"
    run_dir.mkdir()
    assert driver.load_sim_tool(run_dir=str(run_dir))
    tool = driver.sim_tool
    assert isinstance(tool, VCS)
    assert tool.write_gl_files()
    assert Path(tool.force_regs_file_path).read_text().splitlines() == [
        "force -deposit {tb.top.dut.\\counter_reg[1] .q} 0",
        "force -deposit {tb.top.dut.\\counter_reg[0]7 .q} 0",
    ]
