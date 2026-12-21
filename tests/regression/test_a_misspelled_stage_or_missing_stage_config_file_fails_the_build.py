import json
from pathlib import Path

import pytest

from hammer.shell import pd_store_cli
from hammer.vlsi import CLIDriver

KEY = "vlsi.core.stage_configs"
CASES = [("sim-rtl", "sim-rtl.yml", "no such stage"), ("sim_rtl", "sim-rtll.yml", "no such file")]


def _build(tmp_path: Path, build_system: str, stage: str, file: str) -> int:
    (tmp_path / "top.v").write_text("module Top; endmodule\n")
    (tmp_path / "sim-rtl.yml").write_text('sim.inputs.level: "rtl"\n')
    (tmp_path / "config.json").write_text(json.dumps({
        "vlsi.core.technology": "hammer.technology.nop",
        "vlsi.core.build_system": build_system,
        "vlsi.core.airflow_dags_folder": str(tmp_path / "dags"),
        "vlsi.inputs.hierarchical.config_source": "none",
        "synthesis.inputs.top_module": "Top",
        "synthesis.inputs.input_files": [str(tmp_path / "top.v")],
        f"{KEY}.{stage}": [str(tmp_path / file)],
    }))
    with pytest.raises(SystemExit) as cm:
        CLIDriver().main(args=["build", "-p", str(tmp_path / "config.json"), "--obj_dir", str(tmp_path / "obj"),
                               "--log", str(tmp_path / "log.txt"), "-o", str(tmp_path / "build.json")])
    return cm.value.code


def _make_dag(tmp_path: Path, stage: str, file: str) -> int:
    e2e = tmp_path / "repo" / "e2e"
    for d in ("configs-env", "configs-pdk", "configs-tool"):
        (e2e / d).mkdir(parents=True)
    (e2e / "configs-env" / "t-env.yml").write_text("{}\n")
    (e2e / "configs-pdk" / "nop.yml").write_text("vlsi.core.technology: hammer.technology.nop\n")
    (e2e / "configs-tool" / "mock.yml").write_text("vlsi.core.synthesis_tool: hammer.synthesis.mocksynth\n")
    (e2e / "example-driver").write_text("#!/usr/bin/env python3\n")
    design = tmp_path / "design"
    design.mkdir()
    (design / "sim-rtl.yml").write_text('sim.inputs.level: "rtl"\n')
    (design / "common.yml").write_text("vlsi.inputs.hierarchical.config_source: none\n"
                                       "synthesis.inputs.top_module: dummy\n"
                                       f"{KEY}.{stage}: [{design / file}]\n")
    return pd_store_cli.main(["make-dag", "--design", "dummy", "--design-dir", str(design),
                              "--repo-root", str(tmp_path / "repo"), "--obj-dir", str(tmp_path / "obj"),
                              "--dags-folder", str(tmp_path / "dags"), "--pdk", "nop", "--tools", "mock",
                              "--env", "t", "--skip-augment"])


def _nothing_written(tmp_path: Path) -> bool:
    written = [tmp_path / "obj" / "hammer.d", tmp_path / "obj" / "hammer_dag.py", tmp_path / "build.json"]
    return not any(path.exists() for path in written) and not list((tmp_path / "dags").glob("*"))


@pytest.mark.parametrize("build_system", ["make", "sledgehammer"])
@pytest.mark.parametrize("stage, file, message", CASES)
def test_the_build_fails_and_writes_nothing(tmp_path, capsys, build_system, stage, file, message) -> None:
    assert _build(tmp_path, build_system, stage, file) == 1
    assert message in capsys.readouterr().err
    assert _nothing_written(tmp_path)


@pytest.mark.parametrize("stage, file, message", CASES)
def test_make_dag_fails_and_writes_nothing(tmp_path, capsys, stage, file, message) -> None:
    assert _make_dag(tmp_path, stage, file) == 1
    assert message in capsys.readouterr().err
    assert _nothing_written(tmp_path)
