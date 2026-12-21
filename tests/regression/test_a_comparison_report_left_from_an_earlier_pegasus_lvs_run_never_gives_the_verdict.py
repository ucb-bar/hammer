import builtins
import errno
import json
import os
import time
from types import SimpleNamespace

import pytest

from hammer.logging.test import HammerLoggingCaptureContext
from hammer.lvs.pegasus import PegasusLVS
from hammer.vlsi import CLIDriver, submit_command

COMPARISON = """\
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
#####  Run Result                    :     {result}
#####
#####  Run Summary                   :   [INFO]  ERC Results: Empty
#####                                :   [INFO]  Extraction Clean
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
{comparison}
exit 0
"""


@pytest.fixture(autouse=True)
def _one_rule_deck(tmp_path, monkeypatch):
    deck = tmp_path / "rules.pvl"
    deck.write_text("")
    monkeypatch.setattr(PegasusLVS, "get_lvs_decks", lambda self: [SimpleNamespace(path=str(deck))])
    monkeypatch.delenv("HAMMER_PD_CACHE", raising=False)
    monkeypatch.setenv("HAMMER_DB_CHECKPOINTS", "0")
    monkeypatch.setattr(submit_command, "OUTPUT_WAIT_SECONDS", 1.0, raising=False)
    monkeypatch.setattr(submit_command, "OUTPUT_POLL_SECONDS", 0.25, raising=False)


def _cached_as_missing_until_listed(monkeypatch, path: str) -> list:
    """Lookups of path report it missing until its directory is listed with it in, like an NFS client's stale entry."""
    real_stat, real_open, real_listdir = os.stat, builtins.open, os.listdir
    real_remove, real_unlink = os.remove, os.unlink
    name, target = os.path.basename(path), os.path.realpath(path)
    listed = []

    def hidden(p) -> bool:
        return (not listed and isinstance(p, (str, os.PathLike)) and os.path.basename(os.fspath(p)) == name
                and os.path.realpath(os.fspath(p)) == target)

    def missing(real):
        def lookup(p, *args, **kwargs):
            if hidden(p):
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", os.fspath(p))
            return real(p, *args, **kwargs)
        return lookup

    def listdir(p="."):
        entries = real_listdir(p)
        if (name in entries and isinstance(p, (str, os.PathLike))
                and os.path.realpath(os.fspath(p)) == os.path.dirname(target)):
            listed.append(p)
        return entries

    monkeypatch.setattr(os, "stat", missing(real_stat))
    monkeypatch.setattr(builtins, "open", missing(real_open))
    monkeypatch.setattr(os, "remove", missing(real_remove))
    monkeypatch.setattr(os, "unlink", missing(real_unlink))
    monkeypatch.setattr(os, "listdir", listdir)
    return listed


def _lvs(tmp_path, result, *flags: str) -> object:
    pegasus = tmp_path / "pegasus"
    if result:
        (tmp_path / "comparison.cls").write_text(COMPARISON.format(result=result))
        pegasus.write_text(FAKE_PEGASUS.format(comparison=f'cp "{tmp_path / "comparison.cls"}" "$f.cls"'))
    else:
        pegasus.write_text(FAKE_PEGASUS.format(comparison=""))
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


@pytest.mark.parametrize("result, age, cached_as_missing", [
    ("MATCH", -3600, False), ("MATCH", 3600, False), ("MATCH", 3600, True), ("MISMATCH", 3600, False),
], ids=["match-older", "match-newer", "match-newer-cached-as-missing", "mismatch-newer"])
def test_a_comparison_report_left_from_an_earlier_run_never_gives_the_verdict(
        tmp_path, monkeypatch, result, age, cached_as_missing) -> None:
    assert (_lvs(tmp_path, result) == 0) == (result == "MATCH")
    stale = tmp_path / "obj" / "lvs-rundir" / "top.lvs_results.cls"
    when = time.time() + age
    os.utime(stale, (when, when))
    if cached_as_missing:
        _cached_as_missing_until_listed(monkeypatch, str(stale))
    with HammerLoggingCaptureContext() as c:
        assert _lvs(tmp_path, None, "--force") != 0
    assert c.log_contains("LVS report verdict is NOT COMPARED: the comparison never ran")
    assert not c.log_contains("verdict is INCORRECT") and not c.log_contains("verdict: CORRECT")
    master = json.loads((tmp_path / "obj" / "master_database.json").read_text())
    assert master.get("lvs.needsToRerun") is True
