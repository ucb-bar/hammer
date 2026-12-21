import json
import os
import shutil
import socket
import subprocess
import sys

import pytest

from tests.utils import fake_postgres

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None, reason="needs bash")

# Runs the launcher with Airflow's database check stubbed by a connect that, like SQLAlchemy's, sets no connect_timeout.
DRIVER = """
import json, os, runpy, socket, sys, time, types
from urllib.parse import urlsplit

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    class OperationalError(Exception):
        pass

    def connect(**kwargs):
        timeout = kwargs["connect_timeout"] if "connect_timeout" in kwargs else os.environ.get("PGCONNECT_TIMEOUT")
        try:
            with socket.create_connection((kwargs["host"], kwargs["port"])) as server:
                server.settimeout(int(timeout or 0) or None)
                server.sendall(b"startup")
                server.recv(1)
        except socket.timeout:
            raise OperationalError("timeout expired")
        except OSError:
            raise OperationalError("connection refused")
        raise OperationalError("server closed the connection unexpectedly")

    psycopg2 = types.ModuleType("psycopg2")
    psycopg2.connect = connect
    psycopg2.Error = psycopg2.OperationalError = OperationalError
    psycopg2.extras = types.ModuleType("psycopg2.extras")
    psycopg2.extras.Json = object
    sys.modules["psycopg2"] = psycopg2
    sys.modules["psycopg2.extras"] = psycopg2.extras


def database_check(where):
    url = urlsplit(os.environ["AIRFLOW__DATABASE__SQL_ALCHEMY_CONN"])
    call = {"timeout": os.environ.get("PGCONNECT_TIMEOUT"), "error": None}
    start = time.monotonic()
    try:
        psycopg2.connect(host=url.hostname, port=url.port, user=url.username, password=url.password,
                         dbname=url.path.lstrip("/")).close()
    except psycopg2.OperationalError as e:
        call["error"] = str(e)
    call["seconds"] = time.monotonic() - start
    with open(os.environ["CALLS"], "a") as f:
        f.write(json.dumps(call) + "\\n")
    print(f"[stub] {where} ran")


for name in ("airflow", "airflow.cli", "airflow.cli.commands", "airflow.cli.commands.standalone_command",
             "airflow.executors", "airflow.executors.executor_loader", "airflow.executors.executor_constants",
             "airflow.utils", "airflow.utils.db"):
    sys.modules[name] = types.ModuleType(name)


class StandaloneCommand:
    def run(self):
        database_check("standalone")


class ExecutorLoader:
    @staticmethod
    def import_default_executor_cls():
        return types.SimpleNamespace(is_local=True), None


sys.modules["airflow.cli.commands.standalone_command"].StandaloneCommand = StandaloneCommand
sys.modules["airflow.executors.executor_loader"].ExecutorLoader = ExecutorLoader
sys.modules["airflow.executors"].executor_constants = sys.modules["airflow.executors.executor_constants"]
sys.modules["airflow.utils"].db = sys.modules["airflow.utils.db"]
sys.modules["airflow.utils.db"].initdb = lambda: database_check("initdb")
runpy.run_path(sys.argv[1], run_name="__main__")
"""
SUPERVISOR = '#!/usr/bin/env bash\necho "[stub] supervisor PGCONNECT_TIMEOUT=${PGCONNECT_TIMEOUT-unset}"\n'


def launch(tmp_path, port, lite, launch_env="", **env):
    repo = fake_postgres.checkout(tmp_path / "checkout", "airflow-standalone-ldap.py")
    fake_postgres.executable(repo / "scripts" / "sledge-lite-supervisor.sh", SUPERVISOR)
    (repo / ".sledgehammer").mkdir()
    (repo / ".sledgehammer" / "launch.env").write_text(launch_env)
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    calls = tmp_path / "calls.jsonl"
    home = tmp_path / "home"
    home.mkdir()
    try:
        res = subprocess.run([sys.executable, str(driver), str(repo / "scripts" / "airflow-standalone-ldap.py")],
                             capture_output=True, text=True, timeout=30, cwd=str(home),
                             env={"HOME": str(home), "USER": "alice", "PATH": os.environ.get("PATH", ""),
                                  "PYTHONPATH": str(fake_postgres.REPO), "CALLS": str(calls),
                                  "SLEDGE_NO_PGADMIN": "1", "SLEDGE_LITE": "1" if lite else "0",
                                  "SLEDGE_PORT": str(fake_postgres.free_port()),
                                  "AIRFLOW__API_AUTH__JWT_SECRET": "jwt", "AIRFLOW__API__SECRET_KEY": "key",
                                  "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN":
                                      f"postgresql+psycopg2://alice:pw@127.0.0.1:{port}/airflow_alice", **env})
    except subprocess.TimeoutExpired:
        pytest.fail("Airflow's database check still waits on a server that never answers")
    end = "[stub] supervisor" if lite else "[stub] standalone ran"
    assert res.returncode == 0 and end in res.stdout, res.stdout + res.stderr
    return [json.loads(line) for line in calls.read_text().splitlines()], res.stdout


@pytest.mark.parametrize("lite", [True, False])
def test_airflow_and_what_it_starts_get_the_cache_connect_timeout(tmp_path, lite) -> None:
    calls, out = launch(tmp_path, fake_postgres.free_port(), lite)
    assert [call["timeout"] for call in calls] == ["10"]
    assert ("[stub] supervisor PGCONNECT_TIMEOUT=10" in out) == lite


@pytest.mark.parametrize("setting, seconds", [("3", "3"), ("2.5", "3"), ("0", "0")])
def test_the_timeout_follows_hammer_pg_connect_timeout(tmp_path, setting, seconds) -> None:
    calls, out = launch(tmp_path, fake_postgres.free_port(), True, HAMMER_PG_CONNECT_TIMEOUT=setting)
    assert [call["timeout"] for call in calls] == [seconds]
    assert f"[stub] supervisor PGCONNECT_TIMEOUT={seconds}" in out


@pytest.mark.parametrize("lite", [True, False])
def test_an_exported_pgconnect_timeout_wins(tmp_path, lite) -> None:
    calls, out = launch(tmp_path, fake_postgres.free_port(), lite, PGCONNECT_TIMEOUT="25",
                        HAMMER_PG_CONNECT_TIMEOUT="3")
    assert [call["timeout"] for call in calls] == ["25"]
    assert ("[stub] supervisor PGCONNECT_TIMEOUT=25" in out) == lite


@pytest.mark.parametrize("lite", [True, False])
def test_an_exported_empty_pgconnect_timeout_counts_as_unset(tmp_path, lite) -> None:
    calls, out = launch(tmp_path, fake_postgres.free_port(), lite, PGCONNECT_TIMEOUT="",
                        HAMMER_PG_CONNECT_TIMEOUT="3")
    assert [call["timeout"] for call in calls] == ["3"]
    assert ("[stub] supervisor PGCONNECT_TIMEOUT=3" in out) == lite


@pytest.mark.parametrize("setting, seconds", [("HAMMER_PG_CONNECT_TIMEOUT=4\n", "4"),
                                              ("PGCONNECT_TIMEOUT=7\nHAMMER_PG_CONNECT_TIMEOUT=4\n", "7")])
def test_the_timeout_follows_the_checkout_launch_env(tmp_path, setting, seconds) -> None:
    calls, out = launch(tmp_path, fake_postgres.free_port(), True, launch_env=setting)
    assert [call["timeout"] for call in calls] == [seconds]
    assert f"[stub] supervisor PGCONNECT_TIMEOUT={seconds}" in out


@pytest.mark.parametrize("lite", [True, False])
def test_airflow_gives_up_on_a_server_that_never_answers(tmp_path, lite) -> None:
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(16)
        calls, _ = launch(tmp_path, server.getsockname()[1], lite, HAMMER_PG_CONNECT_TIMEOUT="2")
    assert len(calls) == 1 and "timeout expired" in calls[0]["error"], calls
    assert 1.5 < calls[0]["seconds"] < 5, calls
