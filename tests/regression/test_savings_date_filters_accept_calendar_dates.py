import importlib.util
import json
import time
from datetime import datetime
from pathlib import Path

import pytest

from hammer.vlsi import pd_store, time_tracking

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "report_per_module.py"


def _epoch(*args):
    return time.mktime(datetime(*args).timetuple())


EARLY = {"ts": _epoch(2026, 5, 31, 12), "outcome": "HIT", "saved_seconds": 600.0, "stage_tag": "syn",
         "module": "early_mod", "run_id": "r_early", "dag_id": "d"}
LATE = {"ts": _epoch(2026, 6, 2, 12), "outcome": "HIT", "saved_seconds": 1200.0, "stage_tag": "syn",
        "module": "late_mod", "run_id": "r_late", "dag_id": "d"}


@pytest.fixture(autouse=True)
def airflow_home(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRFLOW_HOME", str(tmp_path))
    monkeypatch.setattr(time_tracking, "_airflow_task_windows", lambda run_ids: {})
    return tmp_path


@pytest.fixture
def jsonl(airflow_home):
    d = airflow_home / "cache_events"
    d.mkdir()
    (d / "r1.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (EARLY, LATE)))


class _Cursor:
    def __init__(self, calls):
        self.calls = calls
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.calls.append(list(params))
        bounds = iter(params)
        lo = next(bounds) if "ts >= to_timestamp(%s)" in sql else None
        hi = next(bounds) if "ts <= to_timestamp(%s)" in sql else None
        for ev in (EARLY, LATE):
            if (lo is None or ev["ts"] >= lo) and (hi is None or ev["ts"] <= hi):
                row = dict(ev, stage=ev["stage_tag"], dag_run_id=ev["run_id"])
                self.rows.append(tuple(row.get(c) for c in pd_store._CACHE_EVENT_COLS))

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, calls):
        self.calls = calls

    def cursor(self):
        return _Cursor(self.calls)

    def close(self):
        pass


@pytest.fixture
def ledger(monkeypatch):
    calls = []
    monkeypatch.setattr(pd_store, "_connect", lambda: _Conn(calls))
    monkeypatch.setattr(pd_store, "_ensure_schema", lambda conn, quiet=False: None)
    return calls


@pytest.fixture
def ledger_down(monkeypatch):
    def down():
        raise pd_store.DatabaseUnavailable("down")

    monkeypatch.setattr(pd_store, "_connect", down)


def _modules(events):
    return sorted(e["module"] for e in events)


@pytest.mark.parametrize("source, stores", [
    ("jsonl", ["jsonl"]),
    ("db", ["ledger"]),
    ("auto", ["ledger"]),
    ("auto", ["jsonl", "ledger_down"]),
])
def test_since_and_until_take_calendar_dates(request, source, stores) -> None:
    for name in stores:
        request.getfixturevalue(name)
    collect = time_tracking.collect_savings_events
    assert _modules(collect(source=source, since="2026-06-01")[0]) == ["late_mod"]
    assert _modules(collect(source=source, until="2026-06-01")[0]) == ["early_mod"]
    assert _modules(collect(source=source, since="2026-05-31 11:59", until="2026-06-02 12:00:00")[0]) \
        == ["early_mod", "late_mod"]
    assert _modules(collect(source=source, since=str(LATE["ts"]))[0]) == ["late_mod"]


def test_ledger_receives_epoch_seconds(ledger) -> None:
    time_tracking.collect_savings_events(source="db", since="2026-06-01", until="2026-06-02 08:30")
    time_tracking.collect_savings_events(source="db", until="2026-06-02")
    assert ledger == [[_epoch(2026, 6, 1), _epoch(2026, 6, 2, 8, 30)], [_epoch(2026, 6, 2)]]


@pytest.mark.parametrize("source, store", [("jsonl", "jsonl"), ("db", "ledger")])
def test_time_saved_summary_takes_calendar_dates(request, source, store) -> None:
    request.getfixturevalue(store)
    summary = time_tracking.time_saved_summary(source=source, since="2026-06-01")
    assert summary["events"] == 1
    assert summary["caching_wall_s"] == 1200.0


def test_parse_when_forms() -> None:
    assert time_tracking.parse_when(None) is None
    assert time_tracking.parse_when("") is None
    assert time_tracking.parse_when(0.0) == 0.0
    assert time_tracking.parse_when(1780000000) == 1780000000.0
    assert time_tracking.parse_when("1780000000") == 1780000000.0
    assert time_tracking.parse_when("2026-06-01") == _epoch(2026, 6, 1)
    assert time_tracking.parse_when("2026-06-01 12:30") == _epoch(2026, 6, 1, 12, 30)
    assert time_tracking.parse_when("2026-06-01 12:30:15") == _epoch(2026, 6, 1, 12, 30, 15)


@pytest.fixture
def los_angeles():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", "PST8PDT,M3.2.0,M11.1.0")
        time.tzset()
        yield
    time.tzset()


def test_dates_are_local_time(los_angeles) -> None:
    assert time_tracking.parse_when("2026-06-01") == 1780297200.0
    assert time_tracking.parse_when("2026-06-01 12:30") == 1780342200.0


@pytest.mark.parametrize("value", ["nan", "NaN"])
def test_nan_is_a_bad_date(jsonl, value) -> None:
    with pytest.raises(ValueError, match=rf"^could not parse date/time '{value}'"):
        time_tracking.collect_savings_events(source="jsonl", since=value)


@pytest.mark.parametrize("source", ["auto", "db", "jsonl", "both"])
def test_a_bad_date_fails_before_any_read(jsonl, ledger, source) -> None:
    with pytest.raises(ValueError, match=r"^could not parse date/time '2026/06/01'"):
        time_tracking.collect_savings_events(source=source, since="2026/06/01")
    with pytest.raises(ValueError, match=r"^could not parse date/time 'yesterday'"):
        time_tracking.collect_savings_events(source=source, until="yesterday")
    assert ledger == []


def _report_per_module():
    spec = importlib.util.spec_from_file_location("report_per_module", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.main


def test_report_per_module_filters_by_calendar_date(jsonl, capsys) -> None:
    main = _report_per_module()
    assert main(["--source", "jsonl", "--since", "2026-06-01"]) == 0
    out = capsys.readouterr().out
    assert "Per-module savings" in out and "late_mod" in out and "early_mod" not in out
    assert main(["--source", "jsonl", "--until", "2026-06-01"]) == 0
    out = capsys.readouterr().out
    assert "early_mod" in out and "late_mod" not in out


@pytest.mark.parametrize("flag", ["--since", "--until"])
def test_report_per_module_names_a_bad_date(jsonl, ledger, flag) -> None:
    with pytest.raises(SystemExit) as exc:
        _report_per_module()(["--source", "auto", flag, "2026/06/01"])
    assert str(exc.value.code).startswith("could not parse date/time '2026/06/01'")
    assert ledger == []
