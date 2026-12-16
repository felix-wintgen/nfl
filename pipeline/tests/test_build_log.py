from __future__ import annotations

import io
import json
import urllib.error

import pytest

import build
from build import LOG_COLUMNS, append_log, fetch_log, log_row, write_logs

HEALTH = {"trigger": "schedule", "week": 15, "injuries_as_of": "2026-12-17T07:04",
          "missing": [], "no_injury_report": ["SF", "LAC"], "plays_lagging": [],
          "injury_notes": {"week": 14, "found": 41, "parsed": 41}}


def test_a_scheduled_run_logs_its_cron_line(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"schedule": "50 14 * * *"}))
    env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": str(event),
           "GITHUB_SHA": "1ab9863deadbeef", "GITHUB_RUN_ID": "42"}
    row = dict(zip(LOG_COLUMNS, log_row(HEALTH, "2026-12-17T14:02:11+00:00", env)))
    assert row == {"built_at": "2026-12-17T14:02:11+00:00", "trigger": "schedule",
                   "schedule": "50 14 * * *", "commit": "1ab9863", "run": "42", "week": "15",
                   "injuries_as_of": "2026-12-17T07:04", "missing": "", "no_injury_report": "2",
                   "plays_lagging": "0", "injury_notes_found": "41", "injury_notes_parsed": "41"}


def test_a_new_log_starts_with_the_header_and_an_old_one_keeps_its_lines():
    row = ["x"] * len(LOG_COLUMNS)
    first = append_log(None, row)
    assert first.splitlines() == ["\t".join(LOG_COLUMNS), "\t".join(row)]
    assert append_log(first, row).splitlines()[1:] == ["\t".join(row)] * 2


def test_only_this_season_and_last_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "OUT", tmp_path)
    for s in (2024, 2025):
        (tmp_path / f"build_log_{s}.tsv").write_text("old\n")
    write_logs(2026, HEALTH, "2026-12-17T14:02:11+00:00", {})
    assert sorted(f.name for f in tmp_path.glob("*.tsv")) == ["build_log_2025.tsv", "build_log_2026.tsv"]
    assert (tmp_path / "build_log_2025.tsv").read_text() == "old\n"
    assert (tmp_path / "build_log_2026.tsv").read_text().splitlines()[0] == "\t".join(LOG_COLUMNS)


def test_a_log_with_an_older_header_gets_the_new_one():
    old = "built_at\ttrigger\n2026-12-12T23:41:29+00:00\tpush\n"
    lines = append_log(old, ["x"] * len(LOG_COLUMNS)).splitlines()
    assert lines[0] == "\t".join(LOG_COLUMNS) and lines[1] == "2026-12-12T23:41:29+00:00\tpush" and len(lines) == 3


def failing(code, times=99):
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        if len(calls) <= times:
            raise urllib.error.HTTPError(url, code, "", {}, None)
        return io.BytesIO(b"log")
    urlopen.calls = calls
    return urlopen


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(build.time, "sleep", lambda s: None)


def test_a_hiccup_is_retried(monkeypatch):
    fake = failing(504, times=2)
    monkeypatch.setattr(build.urllib.request, "urlopen", fake)
    assert fetch_log("https://example.test/data/build_log_2026.tsv") == "log"
    assert len(fake.calls) == 3


def test_a_missing_file_is_not_retried(monkeypatch):
    fake = failing(404)
    monkeypatch.setattr(build.urllib.request, "urlopen", fake)
    assert fetch_log("https://example.test/data/build_log_2026.tsv") is None
    assert len(fake.calls) == 1


def test_a_log_the_site_has_never_had_starts_fresh(monkeypatch):
    monkeypatch.setattr(build.urllib.request, "urlopen", failing(404))
    assert fetch_log("https://example.test/data/build_log_2026.tsv") is None


def test_an_unreachable_log_stops_the_build_rather_than_losing_history(monkeypatch):
    monkeypatch.setattr(build.urllib.request, "urlopen", failing(503))
    with pytest.raises(urllib.error.HTTPError):
        fetch_log("https://example.test/data/build_log_2026.tsv")
