import json
from pathlib import Path
from typing import Dict, List

import pytest

from hammer.vlsi import CLIDriver, HammerDriver

TOOLS = {"syn": "synthesis", "par": "par", "drc": "drc", "lvs": "lvs",
         "sim": "sim", "power": "power", "formal": "formal", "timing": "timing"}


def _project(tmp_path: Path) -> str:
    rtl = tmp_path / "top.v"
    rtl.write_text("module top; endmodule\n")
    path = tmp_path / "project.json"
    path.write_text(json.dumps({
        "vlsi.core.technology": "hammer.technology.nop",
        "vlsi.core.sim_tool": "hammer.sim.mocksim",
        "sim.inputs.top_module": "top",
        "sim.inputs.input_files": [str(rtl)],
        "sim.inputs.options": [],
        "sim.inputs.level": "rtl",
        "sim.submit.command": "local",
        "sim.mocksim.temp_folder": str(tmp_path),
        "vlsi.inputs.hierarchical.top_module": "top",
        "vlsi.inputs.hierarchical.flat": "hierarchical",
        "vlsi.inputs.hierarchical.config_source": "manual",
        "vlsi.inputs.hierarchical.manual_modules": [{"top": ["mod1"]}],
        "vlsi.inputs.hierarchical.manual_placement_constraints": [],
        "vlsi.inputs.hierarchical.constraints": [],
    }))
    return str(path)


def _run(tmp_path: Path, action: str, *flags: str) -> int:
    with pytest.raises(SystemExit) as done:
        CLIDriver().main([action, "-p", _project(tmp_path), "--obj_dir", str(tmp_path / "obj"),
                          "--log", str(tmp_path / "log.txt"), "--output", str(tmp_path / "output.json"), *flags])
    return done.value.code  # type: ignore


@pytest.fixture()
def rundirs(monkeypatch) -> Dict[str, List[str]]:
    """The rundir each tool is loaded with. Loading then fails, so no tool runs."""
    seen: Dict[str, List[str]] = {tool: [] for tool in TOOLS.values()}
    for tool in seen:
        def load(self, run_dir="", tool=tool):
            seen[tool].append(run_dir)
            return False
        monkeypatch.setattr(HammerDriver, f"load_{tool}_tool", load)
    return seen


@pytest.mark.parametrize("stage", TOOLS)
def test_each_module_gets_its_own_rundir(tmp_path, monkeypatch, rundirs, stage) -> None:
    monkeypatch.chdir(tmp_path)
    for module in ("mod1", "top"):
        _run(tmp_path, f"{stage}-{module}")
    obj = tmp_path / "obj"
    assert [Path(d) for d in rundirs[TOOLS[stage]]] == [obj / f"{stage}-mod1", obj / f"{stage}-top"]


@pytest.mark.parametrize("stage", ["sim", "power", "formal", "timing"])
def test_the_rundir_flag_still_wins(tmp_path, monkeypatch, rundirs, stage) -> None:
    """The generated Makefile and DAG name these rundirs themselves, such as sim-syn-mod1."""
    monkeypatch.chdir(tmp_path)
    given = str(tmp_path / "obj" / f"{stage}-syn-mod1")
    _run(tmp_path, f"{stage}-mod1", f"--{stage}_rundir", given)
    assert rundirs[TOOLS[stage]] == [given]


def test_one_modules_sim_leaves_the_others_results_alone(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(tmp_path, "sim-mod1") == 0
    first = tmp_path / "obj" / "sim-mod1" / "sim-output.json"
    first.write_text("mod1's results")
    assert _run(tmp_path, "sim-top") == 0
    assert first.read_text() == "mod1's results"
    for module in ("mod1", "top"):
        assert {"sim-output.json", "full_config.json", "module_config.json"} <= {
            p.name for p in (tmp_path / "obj" / f"sim-{module}").iterdir()}
    assert not (tmp_path / "full_config.json").exists()
    assert not (tmp_path / "obj" / "sim-rundir").exists()
