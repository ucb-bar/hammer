import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]


def test_the_rtl_check_and_pegasus_tests_leave_the_working_directory_empty(tmp_path) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                             "--basetemp", str(tmp_path / "basetemp"),
                             str(TESTS / "test_rtl_check.py"), str(TESTS / "test_pegasus.py")],
                            cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert os.listdir(cwd) == []
