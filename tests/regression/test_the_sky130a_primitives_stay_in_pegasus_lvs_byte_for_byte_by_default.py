import json

from tests.utils import sky130_scl_project as scl


def test_the_sky130a_primitives_stay_in_pegasus_lvs_byte_for_byte_by_default(tmp_path, capsys, monkeypatch):
    work = scl.project(tmp_path)
    scl.isolate(monkeypatch, work)
    build = tmp_path / "build"
    default = scl.lvs_control_file(work, build, capsys, [])
    assert json.loads((build / "master_database.json").read_text()).get(scl.KEY) is True
    assert scl.lvs_control_file(work, build, capsys, scl.kit(work, "true") + ["--force"]) == default
    generated = scl.lvs_control_file(work, build, capsys, scl.kit(work, "false"))
    assert default == generated + scl.hook_text(tmp_path)
