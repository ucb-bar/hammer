import json
import os
from types import SimpleNamespace

import pytest

from hammer.logging.test import HammerLoggingCaptureContext
from hammer.lvs.pegasus import PegasusLVS
from hammer.vlsi import CLIDriver

HEADER = """\
##############################################################################################################
#####
#####                                       Pegasus LVS COMPARISON
#####
#####  Version                       :   23.10-p015
#####  NVN Run Start                 :   Thu Dec  3 03:31:51 2026
#####  ERC Summary File              :   top.erc_results
#####  Extraction Report File        :   top.lvs_results
#####  Comparison Report File        :   top.lvs_results.cls
#####  Top Cell                      :   top  <vs>  top
#####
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


def _lvs(tmp_path, comparison: str) -> object:
    (tmp_path / "comparison.cls").write_text(comparison)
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
        CLIDriver().main(args=["lvs", "-p", str(cfg), "-o", str(tmp_path / "output.json"),
                               "--obj_dir", str(tmp_path / "obj"), "--log", str(tmp_path / "log.txt")])
    return cm.value.code


@pytest.mark.parametrize("comparison, reason", [
    (HEADER + "#####  Run Result                    :     SOMETHING ELSE\n",
     " (Run Result: SOMETHING ELSE in {cls}): the Run Result is neither MATCH nor MISMATCH"),
    (HEADER, ": {cls} gives no readable Run Result"),
], ids=["unknown-run-result", "no-run-result"])
def test_a_comparison_report_without_a_known_run_result_fails_without_saying_the_comparison_never_ran(
        tmp_path, comparison, reason) -> None:
    with HammerLoggingCaptureContext() as c:
        assert _lvs(tmp_path, comparison) != 0
    cls = os.path.realpath(tmp_path / "obj" / "lvs-rundir" / "top.lvs_results.cls")
    assert c.log_contains("LVS report verdict is NOT COMPARED" + reason.format(cls=cls))
    assert not c.log_contains("never ran")
