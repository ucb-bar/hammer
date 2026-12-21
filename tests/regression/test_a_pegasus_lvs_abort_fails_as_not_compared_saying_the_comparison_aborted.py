import json
import os
from types import SimpleNamespace

import pytest

from hammer.logging.test import HammerLoggingCaptureContext
from hammer.lvs.pegasus import PegasusLVS
from hammer.vlsi import CLIDriver

MATCH = """\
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
#####  Run Result                    :   MATCH
#####
#####  Run Summary                   :   [INFO]  ERC Results: Empty
#####                                :   [INFO]  Extraction Clean
#####
##############################################################################################################
"""

ABORT = """\
##############################################################################################################
#####
#####                                       Pegasus LVS COMPARISON
#####
#####  Version                       :   23.10-p015
#####  NVN Run Start                 :   Thu Dec  3 03:34:51 2026
#####  ERC Summary File              :   top.erc_results
#####  Extraction Report File        :   top.lvs_results
#####  Comparison Report File        :   top.lvs_results.cls
#####
#####                                :      @     @
#####                                :       @   @
#####                                :        @ @
#####  Run Result                    :     LVS ABORT
#####                                :        @ @
#####                                :       @   @
#####                                :      @     @
#####
#####  Run Summary                   :   [ERROR] Comparison Aborted
#####                                :   [WARN]  Extraction Warnings (refer to Extraction Report File)
#####                                :   [INFO]  ERC Results: Empty
#####
##############################################################################################################


ERROR (NVN-10115): Found supply error. Execution aborted by command: lvs_abort -supply_error yes.
Check the extraction report file for more details.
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
rm -f "$f.cls"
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


def _lvs(tmp_path, comparison: str, *flags: str) -> object:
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
        CLIDriver().main(args=["lvs", *flags, "-p", str(cfg), "-o", str(tmp_path / "output.json"),
                               "--obj_dir", str(tmp_path / "obj"), "--log", str(tmp_path / "log.txt")])
    return cm.value.code


def test_a_pegasus_lvs_abort_fails_as_not_compared_saying_the_comparison_aborted(tmp_path) -> None:
    assert _lvs(tmp_path, MATCH) == 0
    with HammerLoggingCaptureContext() as c:
        assert _lvs(tmp_path, ABORT, "--force") != 0
    comparison = os.path.realpath(tmp_path / "obj" / "lvs-rundir" / "top.lvs_results.cls")
    assert c.log_contains(f"LVS report verdict is NOT COMPARED (Run Result: LVS ABORT in {comparison}): "
                          "the comparison aborted")
    assert not c.log_contains("never ran")
    master = json.loads((tmp_path / "obj" / "master_database.json").read_text())
    assert master.get("lvs.needsToRerun") is True
