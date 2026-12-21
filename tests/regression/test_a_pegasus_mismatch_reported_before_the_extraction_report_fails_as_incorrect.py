import json
import os
import sys
from types import SimpleNamespace

import pytest

from hammer.logging.test import HammerLoggingCaptureContext
from hammer.lvs.pegasus import PegasusLVS
from hammer.vlsi import CLIDriver

COMPARISON = {
    "25.10": """\
##############################################################################################################
#####
#####                                       Pegasus LVS COMPARISON
#####
#####  Version                       :   25.10-p014
#####  NVN Run Start                 :   Thu Dec  3 03:25:01 2026
#####  Comparison Report File        :   top.lvs_results.cls
#####  Top Cell                      :   top  <vs>  top
#####
#####                                :      @     @
#####                                :       @   @
#####                                :        @ @
#####  Run Result                    :     MISMATCH
#####                                :        @ @
#####                                :       @   @
#####                                :      @     @
#####
#####  Run Summary                   :   [ERROR] Connectivity Mismatches
#####
##############################################################################################################
""",
    "23.10": """\
##############################################################################################################
#####
#####                                       Pegasus LVS COMPARISON
#####
#####  Version                       :   23.10-p015
#####  NVN Run Start                 :   Thu Dec  3 03:32:24 2026
#####  ERC Summary File              :   top.erc_results
#####  Extraction Report File        :   top.lvs_results
#####  Comparison Report File        :   top.lvs_results.cls
#####  Top Cell                      :   top  <vs>  top
#####
#####                                :      @     @
#####                                :       @   @
#####                                :        @ @
#####  Run Result                    :     MISMATCH
#####                                :        @ @
#####                                :       @   @
#####                                :      @     @
#####
#####  Run Summary                   :   [ERROR] Connectivity Mismatches
#####                                :   [INFO]  ERC Results: Empty
#####                                :   [INFO]  Extraction Clean
#####
##############################################################################################################
""",
}

EXTRACTION = """\
                     *****************************************************
                     **                L V S  R E P O R T               **
                     *****************************************************
LVS Comparison Report    : top.lvs_results.cls
Pegasus version          : 25.10-p014

Warnings and errors of connectivity for cell "top"
---------------------------------------------------------------------

[WARN] Different labels for net 16, it is assigned to "VGND":
    [1] Label "VGND" on layer 1116(met1_label) at (0.230, 0.000)
    [2] Label "VPWR" on layer 1116(met1_label) at (0.230, 0.000)

[ERROR] Top level port name "VPWR" on net 16 at (0.230, 0.000) already used on net 14, ignored.
"""

FAKE_PEGASUS = """\
#!/bin/sh
ctl=""
while [ $# -gt 0 ]; do
  [ "$1" = "-control" ] && ctl="$2"
  shift
done
f=$(sed -n 's/.*lvs_report_file "\\([^"]*\\)".*/\\1/p' "$ctl")
cp "{comparison}" "$f.cls"
cp "{extraction}" "$f"
"{python}" -c 'import os, sys; t = os.stat(sys.argv[1]).st_mtime - 5; os.utime(sys.argv[2], (t, t))' "$f" "$f.cls"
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
    (tmp_path / "extraction.txt").write_text(EXTRACTION)
    pegasus = tmp_path / "pegasus"
    pegasus.write_text(FAKE_PEGASUS.format(comparison=tmp_path / "comparison.cls",
                                           extraction=tmp_path / "extraction.txt", python=sys.executable))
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


@pytest.mark.parametrize("version", ["25.10", "23.10"])
def test_a_pegasus_mismatch_reported_before_the_extraction_report_fails_as_incorrect(tmp_path, version) -> None:
    run_dir = tmp_path / "obj" / "lvs-rundir"
    with HammerLoggingCaptureContext() as c:
        assert _lvs(tmp_path, COMPARISON[version]) != 0
    comparison = run_dir / "top.lvs_results.cls"
    assert comparison.stat().st_mtime < (run_dir / "top.lvs_results").stat().st_mtime
    assert c.log_contains(f"LVS report verdict is INCORRECT (Run Result: MISMATCH in {os.path.realpath(comparison)}): "
                          "layout and schematic do not match")
    assert not c.log_contains("never ran")
    master = json.loads((tmp_path / "obj" / "master_database.json").read_text())
    assert master.get("lvs.needsToRerun") is True
