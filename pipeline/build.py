"""Build the slim scouting dataset served by the static site.

Downloads nflverse play-by-play, participation and FTN charting files, joins
them per play, derives scouting columns (see derive.py), builds the game-day
board from schedules, rosters, injuries, snap counts and depth charts
(see matchup.py) and writes:

    static/data/plays_{season}.parquet
    static/data/fourth_{season}.parquet   (every 4th down incl. punts/FGs)
    static/data/teams.json
    static/data/games.json
    static/data/matchups.json             (the upcoming week's spotting board)
    static/data/manifest.json
    static/data/build_log_{season}.tsv    (one line per build, this season and last)
    static/data/injury_history_{season}.parquet  (injury and roster changes per build, ditto)

Usage:
    python pipeline/build.py                  # 2022 .. latest available season
    python pipeline/build.py --seasons 2025 2026 --refresh
"""

from __future__ import annotations

import argparse
import email.utils
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import duckdb

from derive import connect
import matchup

RELEASES = "https://github.com/nflverse/nflverse-data/releases/download"
ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "pipeline" / ".cache"
OUT = ROOT / "static" / "data"
FIRST_SEASON = 2022  # first season with FTN charting

# Sanity thresholds; the build fails when a season falls below them.
MIN_PARTICIPATION_MATCH = 0.95
MIN_FTN_MATCH = 0.90
MIN_FULL_SEASON_PLAYS = 30000

# One line per deployed build, per season: when and why it ran, and what nflverse had.
# The site keeps no state, so each build carries the log over from the live site.
# Add columns only at the end, so older rows still line up.
LOG_COLUMNS = ("built_at", "trigger", "schedule", "commit", "run", "week", "injuries_as_of",
               "missing", "no_injury_report", "plays_lagging", "injury_notes_found", "injury_notes_parsed")


def urlopen_retry(url: str, timeout: int, tries: int = 3, wait: float = 10.0):
    """urlopen with retries for what's usually a hiccup (5xx, timeout, reset); a 404 or other
    4xx raises at once. GitHub's downloads time out now and then (a 504, Dec 2026)."""
    for attempt in range(tries):
        try:
            return urllib.request.urlopen(url, timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
        time.sleep(wait * (attempt + 1))


def download(tag: str, name: str, refresh: bool) -> Optional[Path]:
    """Fetch one release asset into the cache; None if it doesn't exist."""
    path = CACHE / tag / name
    if path.exists() and not refresh:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        with urlopen_retry(f"{RELEASES}/{tag}/{name}", timeout=120) as resp:
            tmp.write_bytes(resp.read())
            modified = resp.headers.get("Last-Modified")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    tmp.replace(path)
    if modified:  # the file's age is nflverse's, not the download's: the board shows it
        t = email.utils.parsedate_to_datetime(modified).timestamp()
        os.utime(path, (t, t))
    return path


def latest_season(refresh: bool) -> int:
    year = datetime.now(timezone.utc).year
    for season in (year, year - 1):
        if download("pbp", f"play_by_play_{season}.parquet", refresh):
            return season
    raise SystemExit("no play-by-play file found for the current or previous year")


PLAYS_SQL = """
COPY (
    SELECT
        p.game_id, CAST(p.play_id AS INTEGER) AS play_id,
        p.season, p.week, p.season_type,
        p.posteam, p.defteam, p.posteam = p.home_team AS is_home,
        CAST(p.qtr AS TINYINT) AS qtr,
        CAST(p.down AS TINYINT) AS down,
        CAST(p.ydstogo AS TINYINT) AS ydstogo,
        CAST(p.yardline_100 AS TINYINT) AS yardline_100,
        CAST(p.score_differential AS SMALLINT) AS score_differential,
        dist_bucket(p.ydstogo) AS dist_bucket,
        field_zone(p.yardline_100, p.goal_to_go) AS field_zone,
        score_state(p.score_differential) AS score_state,
        two_min(p.qtr, p.half_seconds_remaining) AS two_min,

        p.pass = 1 AS is_pass,
        p.qb_scramble = 1 AS is_scramble,
        p.sack = 1 AS is_sack,
        p.shotgun = 1 AS is_shotgun,
        coalesce(f.is_no_huddle, p.no_huddle = 1) AS is_no_huddle,
        p.pass_location AS pass_dir,
        CAST(p.air_yards AS SMALLINT) AS air_yards,
        pass_depth(p.air_yards) AS pass_depth,
        p.run_location AS run_dir,
        p.run_gap,
        p.receiver_player_id, p.receiver_player_name,
        p.rusher_player_id, p.rusher_player_name,
        p.passer_player_id, p.passer_player_name,

        CAST(p.yards_gained AS SMALLINT) AS yards_gained,
        CAST(p.epa AS FLOAT) AS epa,
        p.success = 1 AS success,
        is_explosive(p.pass = 1, p.yards_gained) AS is_explosive,
        p.complete_pass = 1 AS is_complete,
        p.interception = 1 AS is_int,
        p.touchdown = 1 AS is_td,
        p.first_down = 1 AS is_first_down,
        p.qb_hit = 1 AS is_qb_hit,
        CAST(p.xpass AS FLOAT) AS xpass,
        CAST(p.wp AS FLOAT) AS wp,

        -- participation (NGS); NULL when the season has no file
        {part_cols}

        -- FTN charting
        f.is_motion, f.is_play_action, f.is_screen_pass AS is_screen, f.is_rpo,
        f.is_qb_out_of_pocket, f.is_drop, f.is_catchable_ball AS is_catchable,
        CAST(f.n_defense_box AS TINYINT) AS ftn_box,
        CAST(f.n_blitzers AS TINYINT) AS n_blitzers,
        CAST(f.n_pass_rushers AS TINYINT) AS ftn_pass_rushers,
        f.n_blitzers > 0 AS is_blitz
    FROM read_parquet('{pbp}') p
    {part_join}
    LEFT JOIN {ftn_src} f
        ON f.nflverse_game_id = p.game_id AND f.nflverse_play_id = p.play_id
    WHERE p.play_type IN ('pass', 'run')
      AND (p.pass = 1 OR p.rush = 1)
      AND coalesce(p.two_point_attempt, 0) = 0
      AND p.posteam IS NOT NULL
      AND p.down IS NOT NULL
    ORDER BY p.game_id, p.play_id
) TO '{out}' (FORMAT parquet, COMPRESSION zstd)
"""

PART_COLS = """
        nullif(r.offense_formation, '') AS formation,
        off_personnel(r.offense_personnel) AS off_personnel,
        def_package(r.defense_personnel) AS def_package,
        CAST(def_dbs(r.defense_personnel) AS TINYINT) AS def_dbs,
        CAST(r.defenders_in_box AS TINYINT) AS box,
        CAST(r.number_of_pass_rushers AS TINYINT) AS pass_rushers,
        r.was_pressure AS is_pressure,
        nullif(r.defense_man_zone_type, '') AS man_zone,
        nullif(r.defense_coverage_type, '') AS coverage,
        nullif(r.route, '') AS route,
        CAST(r.time_to_throw AS FLOAT) AS time_to_throw,
"""

NO_PART_COLS = """
        NULL::VARCHAR AS formation, NULL::VARCHAR AS off_personnel,
        NULL::VARCHAR AS def_package, NULL::TINYINT AS def_dbs,
        NULL::TINYINT AS box, NULL::TINYINT AS pass_rushers,
        NULL::BOOLEAN AS is_pressure, NULL::VARCHAR AS man_zone,
        NULL::VARCHAR AS coverage, NULL::VARCHAR AS route,
        NULL::FLOAT AS time_to_throw,
"""

EMPTY_FTN = """(SELECT NULL::VARCHAR AS nflverse_game_id, NULL::INTEGER AS nflverse_play_id,
    NULL::BOOLEAN AS is_no_huddle, NULL::BOOLEAN AS is_motion, NULL::BOOLEAN AS is_play_action,
    NULL::BOOLEAN AS is_screen_pass, NULL::BOOLEAN AS is_rpo, NULL::BOOLEAN AS is_qb_out_of_pocket,
    NULL::BOOLEAN AS is_drop, NULL::BOOLEAN AS is_catchable_ball, NULL::INTEGER AS n_defense_box,
    NULL::INTEGER AS n_blitzers, NULL::INTEGER AS n_pass_rushers WHERE false)"""

# Go-for-it decisions need punts and field goals, which plays_{season} drops.
FOURTH_SQL = """
COPY (
    SELECT
        p.game_id, CAST(p.play_id AS INTEGER) AS play_id,
        p.season, p.week, p.season_type,
        p.posteam, p.defteam, p.posteam = p.home_team AS is_home,
        CAST(p.qtr AS TINYINT) AS qtr,
        CAST(p.down AS TINYINT) AS down,
        CAST(p.ydstogo AS TINYINT) AS ydstogo,
        CAST(p.yardline_100 AS TINYINT) AS yardline_100,
        CAST(p.score_differential AS SMALLINT) AS score_differential,
        dist_bucket(p.ydstogo) AS dist_bucket,
        field_zone(p.yardline_100, p.goal_to_go) AS field_zone,
        score_state(p.score_differential) AS score_state,
        two_min(p.qtr, p.half_seconds_remaining) AS two_min,
        CAST(p.wp AS FLOAT) AS wp,
        p.play_type,
        p.play_type IN ('pass', 'run') AS went_for_it,
        p.play_type IN ('pass', 'run') AND (p.first_down = 1 OR p.touchdown = 1) AS converted
    FROM read_parquet('{pbp}') p
    WHERE p.down = 4
      AND p.play_type IN ('pass', 'run', 'punt', 'field_goal')
      AND coalesce(p.qb_kneel, 0) = 0
      AND p.posteam IS NOT NULL
    ORDER BY p.game_id, p.play_id
) TO '{out}' (FORMAT parquet, COMPRESSION zstd)
"""


def build_season(con: duckdb.DuckDBPyConnection, season: int, refresh: bool) -> Dict:
    pbp = download("pbp", f"play_by_play_{season}.parquet", refresh)
    if pbp is None:
        raise SystemExit(f"play-by-play for {season} not found")
    part = download("pbp_participation", f"pbp_participation_{season}.parquet", refresh)
    ftn = download("ftn_charting", f"ftn_charting_{season}.parquet", refresh)

    out = OUT / f"plays_{season}.parquet"
    con.execute(PLAYS_SQL.format(
        pbp=pbp,
        part_cols=PART_COLS if part else NO_PART_COLS,
        part_join=(f"LEFT JOIN read_parquet('{part}') r "
                   "ON r.nflverse_game_id = p.game_id AND CAST(r.play_id AS INTEGER) = CAST(p.play_id AS INTEGER)"
                   if part else ""),
        ftn_src=f"read_parquet('{ftn}')" if ftn else EMPTY_FTN,
        out=out,
    ))
    con.execute(FOURTH_SQL.format(pbp=pbp, out=OUT / f"fourth_{season}.parquet"))

    rows, last_week, part_match, ftn_match = con.execute(f"""
        SELECT count(*), max(week),
               avg((off_personnel IS NOT NULL)::INT),
               avg((n_blitzers IS NOT NULL OR is_play_action IS NOT NULL)::INT)
        FROM read_parquet('{out}')
    """).fetchone()
    info = {
        "season": season,
        "rows": rows,
        "last_week": last_week,
        "has_participation": part is not None,
        "has_ftn": ftn is not None,
        "participation_match": round(part_match, 4) if part else None,
        "ftn_match": round(ftn_match, 4) if ftn else None,
        "bytes": out.stat().st_size,
    }
    print(f"  {season}: {rows} plays, through week {last_week}, "
          f"participation {info['participation_match']}, ftn {info['ftn_match']}, "
          f"{info['bytes'] / 1e6:.1f} MB")
    return info


def check(seasons: List[Dict]) -> List[str]:
    problems = []
    for s in seasons:
        if s["has_participation"] and s["participation_match"] < MIN_PARTICIPATION_MATCH:
            problems.append(f"{s['season']}: participation match {s['participation_match']}")
        if s["has_ftn"] and s["ftn_match"] < MIN_FTN_MATCH:
            problems.append(f"{s['season']}: FTN match {s['ftn_match']}")
        if s["last_week"] >= 18 and s["rows"] < MIN_FULL_SEASON_PLAYS:
            problems.append(f"{s['season']}: only {s['rows']} plays for a full season")
    return problems


def write_json(con: duckdb.DuckDBPyConnection, sql: str, name: str) -> None:
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    (OUT / name).write_text(json.dumps(rows, separators=(",", ":"), default=str))


def build_meta(con: duckdb.DuckDBPyConnection, seasons: List[int], refresh: bool) -> None:
    teams = download("teams", "teams_colors_logos.parquet", refresh)
    games = download("schedules", "games.parquet", refresh)
    latest = OUT / f"plays_{max(seasons)}.parquet"
    write_json(con, f"""
        SELECT team_abbr AS abbr, team_name AS name, team_nick AS nick,
               team_conf AS conf, team_division AS division,
               team_color AS color, team_color2 AS color2, team_logo_espn AS logo
        FROM read_parquet('{teams}')
        WHERE team_abbr IN (SELECT DISTINCT posteam FROM read_parquet('{latest}'))
        ORDER BY team_abbr
    """, "teams.json")
    write_json(con, f"""
        SELECT game_id, season, game_type, week, gameday, home_team, away_team,
               home_score, away_score
        FROM read_parquet('{games}')
        WHERE season IN ({",".join(map(str, seasons))})
        ORDER BY season, week, game_id
    """, "games.json")


def build_matchups(con: duckdb.DuckDBPyConnection, season: int, refresh: bool) -> Dict:
    """Spotting-board data for the upcoming week (see matchup.py); skipped after the season.
    Returns the data-health record for the manifest."""
    games = download("schedules", "games.parquet", refresh)
    roster = download("weekly_rosters", f"roster_weekly_{season}.parquet", refresh)
    injuries = download("injuries", f"injuries_{season}.parquet", refresh)
    snaps = download("snap_counts", f"snap_counts_{season}.parquet", refresh)
    prev_snaps = download("snap_counts", f"snap_counts_{season - 1}.parquet", False)  # finished: never changes
    depth = download("depth_charts", f"depth_charts_{season}.parquet", refresh)
    stale = OUT / "matchups.json"
    files = {"roster": roster, "injuries": injuries, "snap_counts": snaps, "depth_charts": depth}
    res = None
    if roster is None:  # positions and jersey numbers come from it; the boards would be empty
        stale.unlink(missing_ok=True)
        print(f"  matchups: skipped, no roster file for {season}")
    else:
        res = matchup.build(con, OUT, season, games, roster, injuries, snaps_file=snaps,
                            prev_snaps_file=prev_snaps, depth_file=depth,
                            pbp_file=download("pbp", f"play_by_play_{season}.parquet", False))
        if res is None:
            stale.unlink(missing_ok=True)
            print("  matchups: no upcoming games")
        else:
            print(f"  matchups: {season} week {res['week']}, {len(res['games'])} games"
                  f"{'' if injuries else ', no injury file'}")
    health = data_health(con, season, games, injuries, files, res,
                         download("pbp", f"play_by_play_{season}.parquet", False))
    print(f"  health: {json.dumps(health)}")
    return health


def data_health(con: duckdb.DuckDBPyConnection, season: int, games: Path, injuries: Optional[Path],
                files: Dict[str, Optional[Path]], res: Optional[Dict], pbp: Optional[Path] = None) -> Dict:
    """Where nflverse was late or incomplete for this build. Logged only: nothing here
    changes the boards, it's the record for deciding whether a gap needs handling."""
    plays = OUT / f"plays_{season}.parquet"
    lagging = [r[0] for r in con.execute(f"""
        SELECT game_id FROM read_parquet('{games}')
        WHERE season = {season} AND home_score IS NOT NULL
          AND game_id NOT IN (SELECT DISTINCT game_id FROM read_parquet('{plays}'))
        ORDER BY game_id""").fetchall()] if plays.exists() else []
    # Regulars whose snap counts don't join to a roster player (PFR id missing): invisible to
    # Who's out. Offensive linemen and long snappers never have the id; they aren't shown anyway.
    unmatched = []
    if files.get("snap_counts") and files.get("roster"):
        unmatched = [f"{r[0]} {r[1]} ({r[2]})" for r in con.execute(f"""
            WITH ids AS (SELECT DISTINCT pfr_id FROM read_parquet('{files["roster"]}') WHERE pfr_id IS NOT NULL)
            SELECT team, player, position FROM read_parquet('{files["snap_counts"]}')
            WHERE season = {season} AND position NOT IN ('T', 'G', 'C', 'OL', 'LS')
              AND (offense_snaps > 0 OR defense_snaps > 0)
              AND pfr_player_id NOT IN (SELECT pfr_id FROM ids)
            GROUP BY ALL
            HAVING avg(greatest(offense_pct, defense_pct)) >= 0.5 AND count(*) >= 2
            ORDER BY team, player""").fetchall()]
    health = {
        "trigger": os.environ.get("GITHUB_EVENT_NAME", "local"),
        "missing": [name for name, path in files.items() if path is None],
        # Games the schedule has as played whose plays aren't in the play-by-play yet.
        "plays_lagging": lagging,
        "regulars_unmatched": unmatched,
    }
    if res:
        teams = sorted({g[s] for g in res["games"] for s in ("away", "home")})
        listed = set()
        if injuries:
            listed = {r[0] for r in con.execute(f"""
                SELECT DISTINCT team FROM read_parquet('{injuries}') WHERE week = {res['week']}""").fetchall()}
        boards = [b for g in res["games"] for b in g["boards"].values()]
        health.update({
            "week": res["week"],
            "injuries_as_of": res.get("injuries_as_of"),
            "no_injury_report": [t for t in teams if t not in listed],
            "qb_listed_only": sum(bool(b["qb"] and b["qb"].get("listed")) for b in boards),
            "qb_two_names": sum(bool(b["qb"] and b["qb"].get("alt")) for b in boards),
            # nflverse's listing and the depth chart outvoted our pick
            "qb_outvoted": sum(bool(b["qb"] and (b["qb"].get("alt") or {}).get("why") == "recent") for b in boards),
            "qb_none": sum(b["qb"] is None for b in boards),
        })
        # "Hurt last game" reads free text: the last played week's notes, found vs parsed.
        played = con.execute(f"SELECT max(week) FROM read_parquet('{pbp}') WHERE season = {season} AND week < {res['week']}"
                             ).fetchone()[0] if pbp else None
        if played:
            health["injury_notes"] = {"week": played, **matchup.injury_notes(con, pbp, season, played)}
    return health


def fetch_bytes(url: str) -> Optional[bytes]:
    """A file from the live site; None if it has none yet. Any other failure raises: the build
    stops and the live file stays, rather than deploying one with its history lost."""
    try:
        with urlopen_retry(url, timeout=30) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def fetch_log(url: str) -> Optional[str]:
    """A build log from the live site; None if it has none yet (see fetch_bytes)."""
    data = fetch_bytes(url)
    return data.decode() if data is not None else None


def carried(name: str, env: Dict[str, str]) -> Tuple[str, Optional[bytes]]:
    """Where a carried-over file lives and its last deployed bytes: the live site in Actions,
    static/data locally. The query string gets past Pages' cache."""
    repo = env.get("GITHUB_REPOSITORY", "")
    if repo:
        owner, site = repo.split("/")
        url = f"https://{owner}.github.io/{site}/data/{name}"
        return url, fetch_bytes(f"{url}?run={env.get('GITHUB_RUN_ID', '')}")
    path = OUT / name
    return str(path), path.read_bytes() if path.exists() else None


# What a build knew about each player for the board's week, stored only when it changes: the
# injury file has one row per player and week with no date, so midweek practice is otherwise
# lost by the weekend. Roster status too, for how long an injured-reserve move takes to show.
HISTORY_KEY = ("team", "roster_status", "practice_status", "report_status", "injury")


def append_history(con: duckdb.DuckDBPyConnection, previous: Optional[Path], out: Path, season: int,
                   week: int, injuries: Path, roster: Path, seen_at: str, as_of: Optional[str]) -> int:
    """Write previous plus this build's changes to out; returns how many rows were added."""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE cur AS
        WITH r AS (SELECT gsis_id, team, full_name, position, status FROM read_parquet('{roster}')
                   WHERE gsis_id IS NOT NULL
                     AND week = (SELECT max(week) FROM read_parquet('{roster}') WHERE week <= {week})),
             i AS (SELECT gsis_id, team, full_name, position, practice_status, report_status,
                          coalesce(report_primary_injury, practice_primary_injury) AS injury
                   FROM read_parquet('{injuries}') WHERE week = {week} AND gsis_id IS NOT NULL)
        SELECT '{seen_at}'::VARCHAR AS seen_at, {f"'{as_of}'" if as_of else "NULL"}::VARCHAR AS injuries_as_of,
               {season}::INTEGER AS season, {week}::INTEGER AS week, gsis_id,
               coalesce(i.team, r.team) AS team, coalesce(i.full_name, r.full_name) AS full_name,
               coalesce(i.position, r.position) AS position, r.status AS roster_status,
               i.practice_status, i.report_status, i.injury
        FROM r FULL JOIN i USING (gsis_id)""")
    same = " AND ".join(f"l.{k} IS NOT DISTINCT FROM c.{k}" for k in HISTORY_KEY)
    prev = f"read_parquet('{previous}')" if previous else "(SELECT * FROM cur WHERE false)"
    con.execute(f"""CREATE OR REPLACE TEMP TABLE new AS SELECT c.* FROM cur c WHERE NOT EXISTS (
        SELECT 1 FROM (SELECT * FROM {prev} WHERE season = {season} AND week = {week}
                       QUALIFY row_number() OVER (PARTITION BY gsis_id ORDER BY seen_at DESC) = 1) l
        WHERE l.gsis_id = c.gsis_id AND {same})""")
    con.execute(f"COPY (SELECT * FROM {prev} UNION ALL BY NAME SELECT * FROM new ORDER BY ALL) TO '{out}' (FORMAT parquet)")
    return con.execute("SELECT count(*) FROM new").fetchone()[0]


def write_history(con: duckdb.DuckDBPyConnection, season: int, health: Dict, built_at: str,
                  env: Dict[str, str]) -> None:
    """Carry this season's and last season's injury history over and add this build's changes.
    Without an injury file or roster, nothing is added: a missing file isn't everyone healthy."""
    for f in OUT.glob("injury_history_*.parquet"):
        if f.stem[len("injury_history_"):] not in (str(season), str(season - 1)):
            f.unlink()
    injuries = CACHE / "injuries" / f"injuries_{season}.parquet"
    roster = CACHE / "weekly_rosters" / f"roster_weekly_{season}.parquet"
    for s in (season - 1, season):
        name = f"injury_history_{s}.parquet"
        url, data = carried(name, env)
        tmp = OUT / f".{name}.previous"
        if data:
            tmp.write_bytes(data)
        if s == season and health.get("week") and injuries.exists() and roster.exists() \
                and "injuries" not in health.get("missing", []) and "roster" not in health.get("missing", []):
            added = append_history(con, tmp if data else None, OUT / name, season, health["week"],
                                   injuries, roster, built_at, health.get("injuries_as_of"))
            print(f"  injury history: {url}, {added} changes")
        elif data:
            (OUT / name).write_bytes(data)
        tmp.unlink(missing_ok=True)


def log_row(health: Dict, built_at: str, env: Dict[str, str]) -> List[str]:
    """This build's log line, in LOG_COLUMNS order."""
    schedule = ""
    if env.get("GITHUB_EVENT_NAME") == "schedule" and env.get("GITHUB_EVENT_PATH"):
        schedule = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text()).get("schedule", "")
    values = {
        "built_at": built_at,
        "trigger": health.get("trigger", "local"),
        "schedule": schedule,  # the cron line, one per slot: which slot this run was
        "commit": env.get("GITHUB_SHA", "")[:7],
        "run": env.get("GITHUB_RUN_ID", ""),
        "week": health.get("week", ""),
        "injuries_as_of": health.get("injuries_as_of") or "",
        "missing": ",".join(health.get("missing", [])),
        "no_injury_report": len(health.get("no_injury_report", [])),
        "plays_lagging": len(health.get("plays_lagging", [])),
        "injury_notes_found": (health.get("injury_notes") or {}).get("found", ""),
        "injury_notes_parsed": (health.get("injury_notes") or {}).get("parsed", ""),
    }
    return [str(values[c]).replace("\t", " ") for c in LOG_COLUMNS]


def append_log(previous: Optional[str], row: List[str]) -> str:
    """The log with this build's line added; a new log starts with the header. New columns go at
    the end, so a log with an older header gets the current one and its old rows just end early."""
    header = "\t".join(LOG_COLUMNS)
    lines = previous.rstrip("\n").split("\n") if previous else [header]
    return "\n".join([header, *lines[1:], "\t".join(row)]) + "\n"


def write_logs(season: int, health: Dict, built_at: str, env: Dict[str, str]) -> None:
    """Append to this season's log and carry last season's over; older seasons drop off, so
    the site holds two logs at most. In Actions they come from the live site, locally from
    static/data."""
    repo = env.get("GITHUB_REPOSITORY", "")
    for f in OUT.glob("build_log_*.tsv"):
        if f.stem[len("build_log_"):] not in (str(season), str(season - 1)):
            f.unlink()
    row = log_row(health, built_at, env)
    for s in (season - 1, season):
        name = f"build_log_{s}.tsv"
        if repo:
            owner, site = repo.split("/")
            url = f"https://{owner}.github.io/{site}/data/{name}"
            # The query string gets past Pages' cache: the log must be the last deploy's.
            previous = fetch_log(f"{url}?run={env.get('GITHUB_RUN_ID', '')}")
        else:
            url = str(OUT / name)
            previous = (OUT / name).read_text() if (OUT / name).exists() else None
        text = append_log(previous, row) if s == season else previous
        if text:
            (OUT / name).write_text(text)
        if s == season:
            print(f"  build log: {url}" + (" (once deployed)" if repo else ""))
            print("    " + "  ".join(f"{c}={v}" for c, v in zip(LOG_COLUMNS, row) if v))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seasons", type=int, nargs="*", help="seasons to build (default: 2022..latest)")
    ap.add_argument("--refresh", action="store_true", help="re-download cached files")
    args = ap.parse_args(argv)

    seasons = args.seasons or list(range(FIRST_SEASON, latest_season(args.refresh) + 1))
    OUT.mkdir(parents=True, exist_ok=True)
    con = connect()
    print(f"building seasons {seasons}")
    infos = [build_season(con, s, args.refresh) for s in seasons]
    build_meta(con, seasons, args.refresh)
    health = build_matchups(con, max(seasons), args.refresh)

    built_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    manifest = {
        "built_at": built_at,
        "seasons": infos,
        "health": health,
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2))
    write_logs(max(seasons), health, built_at, dict(os.environ))
    write_history(con, max(seasons), health, built_at, dict(os.environ))

    problems = check(infos)
    for p in problems:
        print(f"SANITY CHECK FAILED: {p}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
