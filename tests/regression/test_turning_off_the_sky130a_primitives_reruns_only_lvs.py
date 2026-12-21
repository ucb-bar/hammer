import json
from pathlib import Path
from typing import Any, Dict

import pytest

from hammer.vlsi import HammerDriver
from tests.utils import sky130_scl_project as scl


@pytest.fixture
def tool_runs(monkeypatch):
    runs = []
    for name in ("run_synthesis", "run_par", "run_drc", "run_lvs"):
        real = getattr(HammerDriver, name)

        def spy(self, *args, _real=real, _name=name, **kwargs):
            runs.append(_name)
            return _real(self, *args, **kwargs)
        monkeypatch.setattr(HammerDriver, name, spy)
    return runs


def _flow(work: Path, capsys, value=None) -> Dict[str, Any]:
    build = work / "build"

    def run(*args):
        return scl.hammer(list(args) + ["--obj_dir", str(build)], work, capsys)

    out: Dict[str, Any] = {"syn": run("-p", str(work / "design.yml"), *scl.kit(work, value), "syn")}
    run("-p", str(build / "syn-rundir" / "syn-output-full.json"), "-o", str(build / "par-input.json"), "syn-to-par")
    out["par"] = run("-p", str(build / "par-input.json"), "par")
    par_output = str(build / "par-rundir" / "par-output-full.json")
    run("-p", par_output, "-o", str(build / "drc-input.json"), "par-to-drc")
    out["drc"] = run("-p", str(build / "drc-input.json"), "drc")
    run("-p", par_output, "-o", str(build / "lvs-input.json"), "par-to-lvs")
    out["lvs"] = run("-p", str(build / "lvs-input.json"), "-p", str(work / "signoff.yml"), "lvs")
    out["ctl"] = (build / "lvs-rundir" / "pegasuslvsctl").read_text()
    master = json.loads((build / "master_database.json").read_text())
    out["fingerprints"] = {k: v for k, v in master.items() if "fingerprint" in k}
    return out


def test_turning_off_the_sky130a_primitives_reruns_only_lvs(tmp_path, tool_runs, capsys, monkeypatch) -> None:
    work = scl.project(tmp_path)
    scl.isolate(monkeypatch, work)
    first = _flow(work, capsys)
    assert tool_runs == ["run_synthesis", "run_par", "run_drc", "run_lvs"]
    added = scl.hook_text(tmp_path)
    assert first["ctl"].count(added) == 1
    assert any(k.startswith("lvs.") for k in first["fingerprints"])
    for value, kept in (("false", False), ("true", True)):
        tool_runs.clear()
        out = _flow(work, capsys, value)
        assert "Database unchanged, can skip syn" in out["syn"]
        assert "Database unchanged, can skip par" in out["par"]
        assert "Database unchanged, can skip drc" in out["drc"]
        assert "Database changed, stages affected are {'lvs'}" in out["lvs"]
        assert tool_runs == ["run_lvs"]
        assert out["ctl"] == (first["ctl"] if kept else first["ctl"].replace(added, ""))
        assert out["fingerprints"] == first["fingerprints"]
