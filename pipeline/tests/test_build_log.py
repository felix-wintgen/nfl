from __future__ import annotations

import json
import urllib.error

import pytest

import build
from build import LOG_COLUMNS, append_log, fetch_log, log_row, write_logs

HEALTH = {"trigger": "schedule", "week": 15, "injuries_as_of": "2026-12-17T07:04",
          "missing": [], "no_injury_report": ["SF", "LAC"], "plays_lagging": []}


def test_a_scheduled_run_logs_its_cron_line(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"schedule": "50 2,8,14,20 * * *"}))
    env = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": str(event),
           "GITHUB_SHA": "1ab9863deadbeef", "GITHUB_RUN_ID": "42"}
    row = dict(zip(LOG_COLUMNS, log_row(HEALTH, "2026-12-17T14:02:11+00:00", env)))
    assert row == {"built_at": "2026-12-17T14:02:11+00:00", "trigger": "schedule",
                   "schedule": "50 2,8,14,20 * * *", "commit": "1ab9863", "run": "42", "week": "15",
                   "injuries_as_of": "2026-12-17T07:04", "missing": "", "no_injury_report": "2",
                   "plays_lagging": "0"}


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


def failing(code):
    def urlopen(url, timeout):
        raise urllib.error.HTTPError(url, code, "", {}, None)
    return urlopen


def test_a_log_the_site_has_never_had_starts_fresh(monkeypatch):
    monkeypatch.setattr(build.urllib.request, "urlopen", failing(404))
    assert fetch_log("https://example.test/data/build_log_2026.tsv") is None


def test_an_unreachable_log_stops_the_build_rather_than_losing_history(monkeypatch):
    monkeypatch.setattr(build.urllib.request, "urlopen", failing(503))
    with pytest.raises(urllib.error.HTTPError):
        fetch_log("https://example.test/data/build_log_2026.tsv")
