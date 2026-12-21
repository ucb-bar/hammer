import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

from hammer.vlsi import CLIDriver, HammerDriver


def _write(path: Path, cfg: Dict[str, Any]) -> str:
    path.write_text(json.dumps(cfg))
    return str(path)


def _project(tmp_path: Path, **extra: Any) -> Dict[str, Any]:
    rtl = tmp_path / "top.v"
    rtl.write_text("module top; endmodule\n")
    return {
        "vlsi.core.technology": "hammer.technology.nop",
        "vlsi.core.synthesis_tool": "hammer.synthesis.mocksynth",
        "vlsi.core.par_tool": "hammer.par.nop",
        "synthesis.inputs.top_module": "top",
        "synthesis.inputs.input_files": [str(rtl)],
        "synthesis.mocksynth.temp_folder": str(tmp_path),
        **extra,
    }


def _driver(tmp_path: Path, env: Dict[str, Any], *projects: Dict[str, Any]) -> HammerDriver:
    configs = [_project(tmp_path), *projects]
    return HammerDriver(HammerDriver.get_default_driver_options()._replace(
        environment_configs=[_write(tmp_path / "env.json", env)],
        project_configs=[_write(tmp_path / f"p{i}.json", c) for i, c in enumerate(configs)],
        obj_dir=str(tmp_path / "obj"), log_file=str(tmp_path / "log.txt")))


def _run(args: List[str]) -> int:
    with pytest.raises(SystemExit) as done:
        CLIDriver().main(args)
    return done.value.code  # type: ignore


def test_syn_and_its_bridge_finish_when_a_project_setting_refers_to_the_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    env = _write(tmp_path / "env.json", {"mytools.home": "/opt/tools"})
    project = _write(tmp_path / "project.json", _project(
        tmp_path, **{"my.path": "${mytools.home}/bin", "my.path_meta": "lazysubst"}))
    common = ["-e", env, "--obj_dir", str(tmp_path / "obj"), "--log", str(tmp_path / "log.txt")]
    assert _run(["syn", "-p", project, *common, "--output", str(tmp_path / "syn.json")]) == 0

    saved = tmp_path / "obj" / "syn-rundir" / "syn-output-full.json"
    full = json.loads(saved.read_text())
    assert full["my.path"] == "/opt/tools/bin"
    assert "mytools.home" not in full
    assert not [k for k in full if k.endswith("_meta")]

    par_in = tmp_path / "par-input.json"
    assert _run(["syn-to-par", "-p", str(saved), *common, "--output", str(par_in)]) == 0
    assert json.loads(par_in.read_text())["my.path"] == "/opt/tools/bin"


@pytest.mark.parametrize("env, project, expected", [
    ({"home": "/opt"}, {"a": "${home}/x", "a_meta": "subst"}, {"a": "/opt/x"}),
    ({"home": "/opt"}, {"a": "home", "a_meta": "crossref"}, {"a": "/opt"}),
    ({"home": "/opt"}, {"a": "home", "a_meta": "lazycrossref"}, {"a": "/opt"}),
    ({"home": "/opt"}, {"a": [{"p": "${home}/x"}], "a_meta": "lazydeepsubst"}, {"a": [{"p": "/opt/x"}]}),
    # A setting only the defaults give.
    ({}, {"a": "${vlsi.inputs.power_spec_mode}", "a_meta": "lazysubst"}, {"a": "empty"}),
    ({"libs": ["site"]}, {"libs": ["mine"], "libs_meta": "append"}, {"libs": ["site", "mine"]}),
    ({"root": "/opt"}, {"root": "${root}/x", "root_meta": "subst"}, {"root": "/opt/x"}),
    # The environment's own reference follows the project's override of what it refers to.
    ({"n": "1", "ref": "v${n}", "ref_meta": "lazysubst"}, {"n": "2", "a": "${ref}", "a_meta": "lazysubst"},
     {"n": "2", "a": "v2"}),
])
def test_saved_settings_match_the_run_and_leave_the_environment_out(tmp_path, env, project, expected) -> None:
    driver = _driver(tmp_path, env, project)
    saved = driver.project_config
    for key, value in expected.items():
        assert saved[key] == value
        assert driver.database.get_config()[key] == value
    assert not (set(env) - set(project)) & set(saved)
    assert "vlsi.inputs.power_spec_mode" not in saved


@pytest.mark.parametrize("env, project, saved", [
    # The next stage loads the environment's directive again, so it must find the name here, not the value.
    ({"small": 1, "big": 2, "size": "small", "size_meta": "lazycrossref"}, {"size": "big"}, {"size": "big"}),
    # What the project's other settings make of it is saved resolved.
    ({"small": "1", "big": "2", "size": "small", "size_meta": "lazycrossref"},
     {"size": "big", "name": "x${size}", "name_meta": "lazysubst"}, {"size": "big", "name": "x2"}),
    ({"dir": "${home}/a", "dir_meta": "lazysubst"},
     {"home": "/me", "dir": "${dir}/b", "dir_meta": "subst", "bin": "${dir}/bin", "bin_meta": "lazysubst"},
     {"home": "/me", "bin": "/me/a/b/bin"}),
])
def test_the_next_stage_sees_what_the_run_saw(tmp_path, env, project, saved) -> None:
    driver = _driver(tmp_path, env, project)
    run = driver.database.get_config()
    config = driver.project_config
    for key, value in saved.items():
        assert config[key] == value
    later = _driver(tmp_path, env, config).database.get_config()
    keys = {key for key in [*env, *project] if not key.endswith("_meta")}
    assert {key: later[key] for key in keys} == {key: run[key] for key in keys}


def test_runtime_settings_stay_out_of_the_saved_config(tmp_path) -> None:
    driver = _driver(tmp_path, {}, {"a": "project"})
    driver.database.set_setting("a", "runtime")
    driver.database.set_setting("b", "runtime")
    assert driver.project_config["a"] == "project"
    assert "b" not in driver.project_config
