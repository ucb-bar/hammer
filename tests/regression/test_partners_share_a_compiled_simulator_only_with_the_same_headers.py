import json
import os
from pathlib import Path

import pytest

from hammer.config import HammerJSONEncoder
from hammer.sim.mocksim import MockSim
from hammer.vlsi import CLIDriver, pd_cache, pd_store


def _compile_like_vcs(self) -> bool:
    """Bake the header into simv as VCS does, finding it through the +incdir+ from the run dir VCS runs in."""
    incdir = next(o[len("+incdir+"):] for o in self.get_setting("sim.inputs.options") if o.startswith("+incdir+"))
    verdict = "PASSED" if "GOOD" in Path(self.run_dir, incdir, "const.vh").read_text() else "FAILED"
    Path(self.simulator_executable_path).write_text(f'#!/bin/sh\necho "*** {verdict} ***" >&2\n')
    os.chmod(self.simulator_executable_path, 0o755)
    return True


@pytest.fixture
def compiles(monkeypatch):
    monkeypatch.setenv("HAMMER_PD_CACHE", "1")
    monkeypatch.setenv("HAMMER_DB_CHECKPOINTS", "0")
    monkeypatch.delenv("HAMMER_AIRFLOW_DESIGN", raising=False)
    blobs, count = {}, []
    monkeypatch.setattr(pd_store, "load_stage_blob", blobs.get)
    monkeypatch.setattr(pd_store, "store_stage_blob",
                        lambda stage, key, data, **kw: blobs.__setitem__(key, (stage, data, 1.0, 1.0)))
    monkeypatch.setattr(pd_cache, "_record_cache_event", lambda *a, **k: None)
    monkeypatch.setattr(pd_cache, "_stamp_project_from_config", lambda *a, **k: None)

    def counted(self) -> bool:
        count.append(1)
        return _compile_like_vcs(self)

    monkeypatch.setattr(MockSim, "step1", counted)
    return count


def _project(proj: Path, header: str) -> None:
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "const.vh").write_text(f"`define {header}\n")
    (proj / "src" / "riscv_top.v").write_text('`include "const.vh"\nmodule riscv_top; endmodule\n')
    (proj / "sim-rtl.json").write_text(json.dumps({
        "vlsi.core.technology": "hammer.technology.nop",
        "vlsi.core.sim_tool": "hammer.sim.mocksim",
        "vlsi.inputs.hierarchical.config_source": "none",
        "sim.inputs.top_module": "riscv_top",
        "sim.inputs.input_files": ["src/riscv_top.v"],
        "sim.inputs.level": "rtl",
        "sim.inputs.options": ["+incdir+../../src"],
        "sim.inputs.execute_sim": False,
        "sim.submit.command": "local",
        "sim.tests.suites": [{"name": "asm", "tests": ["addi"], "pass_regex": "PASSED"}],
    }, cls=HammerJSONEncoder))


def _sim(proj: Path, monkeypatch) -> int:
    monkeypatch.chdir(proj)
    with pytest.raises(SystemExit) as cm:
        CLIDriver().main(args=["sim", "--sim_tests", "asm", "-p", "sim-rtl.json", "-o", "output.json",
                               "--obj_dir", str(proj / "build"), "--log", "log.txt",
                               "--sim_rundir", str(proj / "build" / "sim-rtl-rundir")])
    return cm.value.code


def test_a_partner_at_another_depth_restores_the_same_design(tmp_path, compiles, monkeypatch) -> None:
    alice, bob = tmp_path / "home" / "alice" / "proj", tmp_path / "home" / "bob" / "eecs151" / "proj"
    _project(alice, "GOOD")
    _project(bob, "GOOD")
    assert _sim(alice, monkeypatch) == 0
    assert _sim(bob, monkeypatch) == 0
    assert len(compiles) == 1


def test_a_partner_with_another_header_compiles_their_own(tmp_path, compiles, monkeypatch) -> None:
    alice, bob = tmp_path / "home" / "alice" / "proj", tmp_path / "home" / "bob" / "proj"
    _project(alice, "GOOD")
    _project(bob, "BAD")
    assert _sim(alice, monkeypatch) == 0
    assert _sim(bob, monkeypatch) == 1
    assert len(compiles) == 2
