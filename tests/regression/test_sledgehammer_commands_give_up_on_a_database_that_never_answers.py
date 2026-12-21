import json
import os
import shlex
import signal
import socket
import subprocess
import sys

import pytest

from hammer.shell import sledgehammer_cli

# Stands in for the airflow CLI: one database connect that, like SQLAlchemy's, sets no connect_timeout.
FAKE_AIRFLOW = """
import json, os, socket, sys, time
from urllib.parse import urlsplit

url = urlsplit(os.environ["AIRFLOW__DATABASE__SQL_ALCHEMY_CONN"])
call = {"argv": sys.argv[1:], "timeout": os.environ.get("PGCONNECT_TIMEOUT"), "error": None}
start = time.monotonic()
try:
    import psycopg2
except ImportError:
    psycopg2 = None
try:
    if psycopg2:
        psycopg2.connect(host=url.hostname, port=url.port, user=url.username, password=url.password,
                         dbname=url.path.lstrip("/")).close()
    else:
        with socket.create_connection((url.hostname, url.port)) as server:
            server.settimeout(int(call["timeout"] or 0) or None)
            server.sendall(b"startup")
            server.recv(1)
except socket.timeout:
    call["error"] = "timeout expired"
except Exception as e:
    call["error"] = str(e)
call["seconds"] = time.monotonic() - start
with open(os.environ["CALLS"], "a") as f:
    f.write(json.dumps(call) + "\\n")
sys.exit(1 if call["error"] else 0)
"""

DRIVER = """
import sys
from hammer.shell import sledgehammer_cli
airflow, sys.argv = sys.argv[1], ["sledgehammer"] + sys.argv[2:]
sledgehammer_cli._venv_bin = lambda name: airflow
sys.exit(sledgehammer_cli.main())
"""


@pytest.fixture
def environ(monkeypatch):
    for var in ("PGCONNECT_TIMEOUT", "HAMMER_PG_CONNECT_TIMEOUT"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_airflow_commands_get_the_cache_connect_timeout(environ) -> None:
    assert sledgehammer_cli._airflow_env()["PGCONNECT_TIMEOUT"] == "10"
    assert "PGCONNECT_TIMEOUT" not in os.environ


@pytest.mark.parametrize("setting, seconds", [("3", "3"), ("2.5", "3"), ("0", "0")])
def test_the_timeout_follows_hammer_pg_connect_timeout(environ, setting, seconds) -> None:
    environ.setenv("HAMMER_PG_CONNECT_TIMEOUT", setting)
    assert sledgehammer_cli._airflow_env()["PGCONNECT_TIMEOUT"] == seconds


def test_an_exported_pgconnect_timeout_wins(environ) -> None:
    environ.setenv("PGCONNECT_TIMEOUT", "25")
    environ.setenv("HAMMER_PG_CONNECT_TIMEOUT", "3")
    assert sledgehammer_cli._airflow_env()["PGCONNECT_TIMEOUT"] == "25"


def test_an_empty_pgconnect_timeout_counts_as_unset(environ) -> None:
    environ.setenv("PGCONNECT_TIMEOUT", "")
    environ.setenv("HAMMER_PG_CONNECT_TIMEOUT", "4")
    assert sledgehammer_cli._airflow_env()["PGCONNECT_TIMEOUT"] == "4"


@pytest.mark.parametrize("setting", ["", "10", "2.5", "0", "-1", "abc", "nan", "inf", "-inf", "1e12", "0.1",
                                     " 7 ", "2147483647", "2147483648"])
def test_the_cli_reads_hammer_pg_connect_timeout_as_the_cache_does(environ, setting) -> None:
    from hammer.vlsi import pd_store
    environ.setenv("HAMMER_PG_CONNECT_TIMEOUT", setting)
    assert sledgehammer_cli._connect_timeout() == pd_store._connect_timeout()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
def test_buildfile_runs_make_with_the_connect_timeout(environ, tmp_path) -> None:
    bin_dir, dags, saw = tmp_path / "bin", tmp_path / "dags", tmp_path / "saw"
    bin_dir.mkdir()
    dags.mkdir()
    (bin_dir / "make").write_text(f'#!/bin/sh\nprintf %s "$PGCONNECT_TIMEOUT" > {shlex.quote(str(saw))}\n')
    (bin_dir / "make").chmod(0o755)
    (tmp_path / "Makefile").write_text("buildfile:\n")
    environ.chdir(tmp_path)
    environ.delenv("SLEDGE_DRYRUN", raising=False)
    environ.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    environ.setenv("HAMMER_DAGS_FOLDER", str(dags))
    environ.setenv("HAMMER_PG_CONNECT_TIMEOUT", "2.5")
    assert sledgehammer_cli._cmd_buildfile([]) == 0
    assert saw.read_text() == "3"


def sledgehammer(tmp_path, port, *args, **env):
    home, dags, obj_dir = tmp_path / "home", tmp_path / "dags", tmp_path / "build" / "Top"
    for d in (home, dags, obj_dir):
        d.mkdir(parents=True)
    (dags / "sledgehammer_Top_alice.py").write_text(f'OBJ_DIR = "{obj_dir}"\n')
    (tmp_path / "fake_airflow.py").write_text(FAKE_AIRFLOW)
    airflow = tmp_path / "airflow"
    airflow.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} '
                       f'{shlex.quote(str(tmp_path / "fake_airflow.py"))} "$@"\n')
    airflow.chmod(0o755)
    (tmp_path / "driver.py").write_text(DRIVER)
    calls = tmp_path / "calls.jsonl"
    proc = subprocess.Popen(
        [sys.executable, str(tmp_path / "driver.py"), str(airflow), *args], cwd=str(home),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        env={"HOME": str(home), "USER": "alice", "PATH": os.environ.get("PATH", ""),
             "PYTHONPATH": sledgehammer_cli.REPO, "SLEDGE_DELEGATED": "1", "CALLS": str(calls),
             "HAMMER_DAGS_FOLDER": str(dags), "HAMMER_PG_HOST": "127.0.0.1",
             "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN": f"postgresql+psycopg2://alice:pw@127.0.0.1:{port}/airflow_alice",
             **env})
    try:
        out, err = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        pytest.fail(f"sledgehammer {' '.join(args)} still waits on a database server that never answers")
    lines = calls.read_text().splitlines() if calls.exists() else []
    return proc.returncode, out + err, [json.loads(line) for line in lines]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
@pytest.mark.parametrize("args, asked", [
    (["run", "syn", "-t", "Top", "--no-wait"], [["dags", "unpause"], ["dags", "trigger"]]),
    (["status", "--design", "Top"], [["dags", "list-runs"]]),
    (["dags", "unpause", "sledgehammer_Top_alice"], [["dags", "unpause"]]),
], ids=["run", "status", "passthrough"])
def test_airflow_commands_give_up_on_a_server_that_never_answers(tmp_path, args, asked) -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        rc, out, calls = sledgehammer(tmp_path, server.getsockname()[1], *args, HAMMER_PG_CONNECT_TIMEOUT="2")
    assert [call["argv"][:2] for call in calls] == asked, out
    for call in calls:
        assert call["timeout"] == "2" and "timeout expired" in call["error"], calls
        assert 1.5 < call["seconds"] < 5, calls
    if args[0] == "run":
        assert rc != 0 and "trigger failed" in out, out


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
def test_the_airflow_passthrough_leaves_nothing_in_tmpdir(tmp_path) -> None:
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    rc, out, calls = sledgehammer(tmp_path, port, "dags", "list", TMPDIR=str(tmp))
    assert list(tmp.iterdir()) == [], out
    assert [call["timeout"] for call in calls] == ["10"], out
