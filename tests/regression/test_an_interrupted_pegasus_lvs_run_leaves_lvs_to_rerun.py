import json
from types import SimpleNamespace

import pytest

from hammer.lvs.pegasus import PegasusLVS
from hammer.vlsi import CLIDriver, HammerDriver

COMPARISON = """\
##############################################################################################################
#####
#####                                       Pegasus LVS COMPARISON
#####
#####  Version                       :   23.10-p015
#####  Comparison Report File        :   top.lvs_results.cls
#####  Top Cell                      :   top  <vs>  top
#####
#####  Run Result                    :   MATCH
#####
##############################################################################################################
"""

FAKE_PEGASUS = """\
#!/bin/sh
ctl=""
while [ $# -gt 0 ]; do
  [ "$1" = "-control" ] && ctl="$2"
  shift
done
f=$(sed -n 's/.*lvs_report_file "\\([^"]*\\)".*/\\1/p' "$ctl")
echo "L V S  R E P O R T" > "$f"
cp "{comparison}" "$f.cls"
exit 0
"""


@pytest.fixture(autouse=True)
def _one_rule_deck(tmp_path, monkeypatch):
    deck = tmp_path / "rules.pvl"
    deck.write_text("")
    monkeypatch.setattr(PegasusLVS, "get_lvs_decks", lambda self: [SimpleNamespace(path=str(deck))])
    monkeypatch.delenv("HAMMER_PD_CACHE", raising=False)
    monkeypatch.setenv("HAMMER_DB_CHECKPOINTS", "0")


def _lvs(tmp_path, *flags: str) -> object:
    (tmp_path / "comparison.cls").write_text(COMPARISON)
    pegasus = tmp_path / "pegasus"
    pegasus.write_text(FAKE_PEGASUS.format(comparison=tmp_path / "comparison.cls"))
    pegasus.chmod(0o755)
    for name in ("top.gds", "top.v"):
        (tmp_path / name).write_text("")
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({
        "vlsi.core.technology": "hammer.technology.nop",
        "vlsi.core.lvs_tool": "hammer.lvs.pegasus",
        "lvs.pegasus.pegasus_bin": str(pegasus),
        "lvs.inputs.top_module": "top",
        "lvs.inputs.layout_file": str(tmp_path / "top.gds"),
        "lvs.inputs.schematic_files": [str(tmp_path / "top.v")],
    }))
    with pytest.raises(SystemExit) as cm:
        CLIDriver().main(args=["lvs", *flags, "-p", str(cfg), "-o", str(tmp_path / "output.json"),
                               "--obj_dir", str(tmp_path / "obj"), "--log", str(tmp_path / "log.txt")])
    return cm.value.code


def test_an_interrupted_pegasus_lvs_run_leaves_lvs_to_rerun(tmp_path, monkeypatch, capsys) -> None:
    assert _lvs(tmp_path) == 0
    comparison = tmp_path / "obj" / "lvs-rundir" / "top.lvs_results.cls"
    assert comparison.is_file()

    def interrupted(self, *args, **kwargs):
        raise RuntimeError("interrupted")
    with monkeypatch.context() as m:
        m.setattr(HammerDriver, "run_lvs", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            _lvs(tmp_path, "--force")
    master = json.loads((tmp_path / "obj" / "master_database.json").read_text())
    assert master.get("lvs.needsToRerun") is True

    capsys.readouterr()
    assert _lvs(tmp_path) == 0
    assert "Database unchanged, can skip lvs" not in capsys.readouterr().out
    assert comparison.is_file()
