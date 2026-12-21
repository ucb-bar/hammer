import json
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from hammer.config import HammerJSONEncoder
from hammer.lvs.icv import ICVLVS
from hammer.tech import LVSDeck
from hammer.vlsi import HammerDriver


def _run_lvs(tmp_path: Path, **extra: Any) -> Tuple[str, str]:
    """Run ICV LVS with stand-in executables; return its args file and the commands it ran."""
    calls = tmp_path / "calls.txt"
    bins: Dict[str, str] = {}
    for name in ("icv", "icv_nettran"):
        exe = tmp_path / name
        exe.write_text(f'#!/bin/sh\necho "{name} $@" >> "{calls}"\n')
        exe.chmod(0o755)
        bins[name] = str(exe)
    netlist = tmp_path / "top.v"
    netlist.write_text("module top; endmodule\n")
    deck = tmp_path / "deck.rs"
    deck.write_text("// deck\n")
    cfg = {
        "vlsi.core.technology": "hammer.technology.nop",
        "vlsi.core.lvs_tool": "hammer.lvs.icv",
        "vlsi.core.max_threads": 1,
        "synopsys.synopsys_home": str(tmp_path),
        "synopsys.layerprops": None,
        "lvs.submit.command": "local",
        "lvs.inputs.top_module": "top",
        "lvs.inputs.layout_file": "/dev/null",
        "lvs.inputs.schematic_files": [str(netlist)],
        "lvs.inputs.hcells_list": [],
        "lvs.icv.icv_lvs_bin": bins["icv"],
        "lvs.icv.icv_nettran_bin": bins["icv_nettran"],
    }
    cfg.update(extra)
    cfg_path = tmp_path / "project.json"
    cfg_path.write_text(json.dumps(cfg, cls=HammerJSONEncoder))
    driver = HammerDriver(HammerDriver.get_default_driver_options()._replace(
        project_configs=[str(cfg_path)], obj_dir=str(tmp_path / "obj"), log_file=str(tmp_path / "log.txt")))
    assert driver.tech is not None
    driver.tech.config.lvs_decks = [LVSDeck(tool_name="icv", deck_name="deck", path=str(deck))]
    assert driver.load_lvs_tool(run_dir=str(tmp_path / "lvs-rundir"))
    tool = driver.lvs_tool
    assert isinstance(tool, ICVLVS)
    success, _ = driver.run_lvs()
    assert success
    return Path(tool.lvs_args_file).read_text(), calls.read_text()


@pytest.mark.parametrize("extra", [{}, {"lvs.icv.equiv_files": None}], ids=["unset", "null"])
def test_no_equivalence_file_runs_icv_without_e(tmp_path, extra) -> None:
    args, calls = _run_lvs(tmp_path, **extra)
    assert " -e " not in args
    assert "icv -64" in calls


def test_an_equivalence_file_is_passed_with_e(tmp_path) -> None:
    args, calls = _run_lvs(tmp_path, **{"lvs.icv.equiv_files": "/decks/equiv.rs"})
    assert args.endswith(" -e /decks/equiv.rs")
    assert "icv -64" in calls
