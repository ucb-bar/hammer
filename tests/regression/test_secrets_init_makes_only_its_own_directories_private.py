import os
import shutil
import stat
import subprocess
import sys

import pytest

from tests.utils import fake_postgres

pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("bash") is None,
                                reason="the gpg stand-in needs a POSIX shell")

CFG = """[core]
fernet_key = fern3tKey=
[database]
sql_alchemy_conn = postgresql+psycopg2://alice:s3cret@localhost:5544/airflow_alice
"""


@pytest.fixture(scope="module")
def tools(tmp_path_factory):
    return fake_postgres.system_tools(tmp_path_factory.mktemp("tools"))


@pytest.fixture
def init(tmp_path, tools):
    checkout = fake_postgres.checkout(tmp_path / "checkout", "sledge-secrets-init.py")
    (checkout / "hammer").symlink_to(fake_postgres.REPO / "hammer", target_is_directory=True)
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o755)
    cfg = tmp_path / "airflow.cfg"
    cfg.write_text(CFG)
    gpg = fake_postgres.executable(tmp_path / "gpgbin" / "gpg", fake_postgres.GPG)

    def run(secrets=None):
        env = {"HOME": str(home), "AIRFLOW_CONFIG": str(cfg), "PATH": os.pathsep.join((str(gpg.parent), tools))}
        if secrets is not None:
            env["SLEDGE_SECRETS_FILE"] = str(secrets)
        return subprocess.run([sys.executable, str(checkout / "scripts" / "sledge-secrets-init.py")], input="",
                              text=True, capture_output=True, timeout=120, env=env)
    return run


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _dir_modes(root) -> dict:
    return {os.path.relpath(d, root): _mode(d) for d, _, _ in os.walk(root)}


@pytest.mark.parametrize("name", ["home", "shared"])
def test_an_existing_directory_you_chose_keeps_its_mode(tmp_path, init, name) -> None:
    directory = tmp_path / name
    directory.mkdir(exist_ok=True)
    directory.chmod(0o755)
    before = _dir_modes(tmp_path)
    res = init("~/airflow-secrets.env.gpg" if name == "home" else directory / "airflow-secrets.env.gpg")
    assert res.returncode == 0, res.stderr
    assert (directory / "airflow-secrets.env.gpg").is_file()
    assert _dir_modes(tmp_path) == before


def test_a_new_directory_is_made_private(tmp_path, init) -> None:
    before = _dir_modes(tmp_path)
    secrets = tmp_path / "elsewhere" / "nested" / "airflow-secrets.env.gpg"
    res = init(secrets)
    assert res.returncode == 0, res.stderr
    assert _mode(secrets.parent) == 0o700
    assert _mode(secrets) == 0o600
    after = _dir_modes(tmp_path)
    assert {k: v for k, v in after.items() if k.split(os.sep)[0] != "elsewhere"} == before


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_the_checkout_secrets_directory_is_made_private(tmp_path, init, existing, named) -> None:
    default = tmp_path / "checkout" / ".sledgehammer"
    if existing:
        default.mkdir()
        default.chmod(0o755)
    secrets = None
    if named:
        (tmp_path / "link").symlink_to(tmp_path / "checkout", target_is_directory=True)
        secrets = tmp_path / "link" / ".sledgehammer" / "airflow-secrets.env.gpg"
    before = _dir_modes(tmp_path)
    res = init(secrets)
    assert res.returncode == 0, res.stderr
    assert (default / "airflow-secrets.env.gpg").is_file()
    assert _mode(default) == 0o700
    after = _dir_modes(tmp_path)
    assert {k: v for k, v in after.items() if k != os.path.join("checkout", ".sledgehammer")} == \
        {k: v for k, v in before.items() if k != os.path.join("checkout", ".sledgehammer")}
