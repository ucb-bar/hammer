import json

import pytest

from tests.utils import sky130_scl_project as scl


@pytest.mark.parametrize("blackbox_srams", [False, True])
def test_turning_off_the_sky130a_primitives_drops_exactly_their_lines_from_pegasus_lvs(tmp_path, capsys, monkeypatch,
                                                                                      blackbox_srams):
    work = scl.project(tmp_path)
    scl.isolate(monkeypatch, work)
    projects = ["-p", str(scl.write(work / "srams.json",
                                    json.dumps({"technology.sky130.lvs_blackbox_srams": blackbox_srams})))]
    build = tmp_path / "build"
    on = scl.lvs_control_file(work, build, capsys, projects)
    off = scl.lvs_control_file(work, build, capsys, projects + scl.kit(work, "false"))
    hook = scl.hook_text(tmp_path)
    assert on.count(hook) == 1
    assert on.replace(hook, "") == off
    assert not [line for line in off.splitlines() if "sky130_fd_pr" in line or "reduction_threshold" in line]
    assert ("lvs_black_box simple_por -gray" in off.splitlines()) == blackbox_srams
