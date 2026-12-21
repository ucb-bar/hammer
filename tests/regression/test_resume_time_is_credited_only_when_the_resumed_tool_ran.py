import json
import shutil
from pathlib import Path

import pytest

from hammer.config import HammerJSONEncoder
from hammer.vlsi import CLIDriver, pd_store, rtl_check, substep_resume

PLANS = {
    "synthesis": {"step": "step2", "saved_seconds": 100, "saved_cpu_seconds": None},
    "par": {"step": "get_ilms", "saved_seconds": 100, "saved_cpu_seconds": None},
}


def _fixed_digest(paths, include_dirs=(), defines=(), top_module=None):
    return "0" * 64, []


class Flow:
    """mocksynth and mockpar against a dict-backed PD cache; durable ledger rows land in self.rows."""

    def __init__(self, tmp_path: Path, monkeypatch, **extra) -> None:
        self.tmp = tmp_path
        self.mock = tmp_path / "mock"
        self.obj = tmp_path / "obj"
        self.resuming = set()
        self.rows = []
        blobs = {}
        rtl = tmp_path / "top.v"
        rtl.write_text("module dummy(input a, output b); assign b = a; endmodule\n")
        cfg = {
            "vlsi.core.technology": "hammer.technology.nop",
            "vlsi.core.synthesis_tool": "hammer.synthesis.mocksynth",
            "vlsi.core.par_tool": "hammer.par.mockpar",
            "vlsi.inputs.hierarchical.config_source": "none",
            "vlsi.technology.extra_macro_sizes": [],
            "synthesis.inputs.top_module": "dummy",
            "synthesis.inputs.input_files": [str(rtl)],
            "synthesis.mocksynth.temp_folder": str(self.mock),
        }
        cfg.update(extra)
        (tmp_path / "config.json").write_text(json.dumps(cfg, cls=HammerJSONEncoder, indent=4))
        monkeypatch.setattr(substep_resume, "plan_resume",
                            lambda driver, stage, *a, **k: dict(PLANS[stage]) if stage in self.resuming else None)
        monkeypatch.setattr(pd_store, "load_stage_blob", lambda key: blobs.get(key))
        monkeypatch.setattr(pd_store, "store_stage_blob",
                            lambda stage, key, data, duration_seconds=None, cpu_seconds=None, **k:
                            blobs.__setitem__(key, (stage, data, duration_seconds, cpu_seconds)))
        monkeypatch.setattr(pd_store, "record_cache_event",
                            lambda stage, outcome, saved_seconds=None, **k:
                            self.rows.append((stage, outcome, saved_seconds)))

    def run(self, action: str, *configs: Path) -> int:
        args = [action]
        for config in configs:
            args += ["-p", str(config)]
        with pytest.raises(SystemExit) as cm:
            CLIDriver().main(args=args + ["-o", str(self.tmp / f"{action}-out.json"),
                                          "--obj_dir", str(self.obj), "--log", str(self.tmp / "log.txt")])
        return cm.value.code

    def syn(self) -> int:
        shutil.rmtree(self.mock, ignore_errors=True)
        self.mock.mkdir()
        return self.run("syn", self.tmp / "config.json")

    def par(self) -> int:
        assert self.syn() == 0
        assert self.run("syn-to-par", self.obj / "syn-rundir" / "syn-output-full.json") == 0
        return self.run("par", self.tmp / "config.json", self.tmp / "syn-to-par-out.json")

    def stage(self, stage: str) -> int:
        return self.syn() if stage == "synthesis" else self.par()

    def outcomes(self, stage: str):
        return [(outcome, saved) for tag, outcome, saved in self.rows if tag == stage]

    def tool_steps(self):
        return sorted(p.stem for p in self.mock.glob("step*.txt"))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for name in ("HAMMER_PD_CACHE_LEDGER", "HAMMER_SUBSTEP_RESUME", "HAMMER_AIRFLOW_DESIGN",
                 "HAMMER_AIRFLOW_RUN_ID", "HAMMER_PD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HAMMER_PD_CACHE", "1")
    monkeypatch.setenv("HAMMER_DB_CHECKPOINTS", "0")
    monkeypatch.setattr(rtl_check, "digest_units", _fixed_digest)
    monkeypatch.setattr(rtl_check, "digest_files", _fixed_digest)


@pytest.mark.parametrize("stage", ["synthesis", "par"])
def test_a_cache_hit_credits_no_resume(tmp_path, monkeypatch, stage) -> None:
    flow = Flow(tmp_path, monkeypatch)
    assert flow.stage(stage) == 0
    assert flow.outcomes(stage) == [("MISS_STORE", None)]
    shutil.rmtree(flow.obj)
    flow.rows.clear()
    flow.resuming.add(stage)
    assert flow.stage(stage) == 0
    assert [outcome for outcome, _ in flow.outcomes(stage)] == ["HIT"]
    if stage == "synthesis":
        assert flow.tool_steps() == []


@pytest.mark.parametrize("stage", ["synthesis", "par"])
def test_a_resumed_run_credits_its_skipped_steps_once(tmp_path, monkeypatch, stage) -> None:
    flow = Flow(tmp_path, monkeypatch)
    flow.resuming.add(stage)
    assert flow.stage(stage) == 0
    assert flow.outcomes(stage) == [("MISS_STORE", None), ("RESUME", 100)]
    if stage == "synthesis":
        assert flow.tool_steps() == ["step2", "step3", "step4"]


@pytest.mark.parametrize("stage", ["synthesis", "par"])
def test_a_resumed_run_records_nothing_when_the_ledger_is_off_in_config(tmp_path, monkeypatch, stage) -> None:
    flow = Flow(tmp_path, monkeypatch, **{"vlsi.pd_cache.ledger_enabled": False})
    flow.resuming.add(stage)
    assert flow.stage(stage) == 0
    assert flow.rows == []
