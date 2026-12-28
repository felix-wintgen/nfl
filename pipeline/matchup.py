"""Game-day "spotting board" data for the upcoming week.

For every game of the next unfinished week: the line, both offenses' QB,
top targets and backfield with role labels, and each team's missing players,
offense and defense. Writes
static/data/matchups.json; the matchup page turns labels into broadcast lines.

Labels rest on usage (targets, air yards, carries), which carries over from
game to game; efficiency per touch barely does. Shares count only the games a
player was active for: a missed game is missing data, not a game with zero targets. They are sticky: the season
is replayed week by week, and a label, once earned, stays until the player
falls clearly below the bar, so a player hovering at a threshold doesn't
flicker between weeks.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Set, Tuple

import duckdb

Stats = Dict[str, float]
Rule = Tuple[str, Callable[[Stats], bool], Callable[[Stats], bool]]


class Availability(NamedTuple):
    """Who could play when. A player is active for a game if the weekly roster has
    him active for that team or he touched the ball in it."""
    active: Set[Tuple[str, str, int]]  # (id, team, week) on the active roster
    hurt: Set[Tuple[str, int]]         # (id, week) on the injury report or injured reserve

# The checkdown bar, for a tight end (in the Targets) or a back (in the Backfield).
SECURITY_ENTER = lambda s: s["share"] >= 0.15 and s["adot"] <= 7 and s["third_share"] >= 0.18
SECURITY_STAY = lambda s: s["share"] >= 0.12 and s["adot"] <= 8

# (label, enter, stay). Earlier labels win when a player qualifies for several.
# Targets are receivers and tight ends only: a back's receiving work is on his backfield line.
TARGET_RULES: List[Rule] = [
    ("go_to",
     lambda s: s["targets"] >= 15 and s["share"] >= 0.25,
     lambda s: s["share"] >= 0.21),
    ("deep_threat",
     lambda s: s["targets"] >= 12 and s["adot"] >= 13 and s["ay_share"] >= 0.15,
     lambda s: s["adot"] >= 11.5 and s["ay_share"] >= 0.12),
    ("red_zone",
     lambda s: s["rz_targets"] >= 5 and s["rz_share"] >= 0.30,
     lambda s: s["rz_targets"] >= 4 and s["rz_share"] >= 0.25),
    ("security_blanket",
     lambda s: s["pos"] == "TE" and SECURITY_ENTER(s),
     lambda s: s["pos"] == "TE" and SECURITY_STAY(s)),
]

BACK_RULES: List[Rule] = [
    ("workhorse",
     lambda s: s["carries"] >= 40 and s["rb_share"] >= 0.76,
     lambda s: s["rb_share"] >= 0.70),
    ("passing_down",
     lambda s: s["targets"] >= 15 and s["rb_third_share"] >= 0.6,
     lambda s: s["targets"] >= 12 and s["rb_third_share"] >= 0.5),
    ("goal_line",
     lambda s: s["inside5"] >= 5 and s["inside5_share"] >= 0.6,
     lambda s: s["inside5"] >= 4 and s["inside5_share"] >= 0.5),
    ("security_blanket", SECURITY_ENTER, SECURITY_STAY),
]

QB_RULES: List[Rule] = [
    ("gunslinger",
     lambda s: s["attempts"] >= 60 and s["adot"] >= 8.8,
     lambda s: s["adot"] >= 8.3),
    ("quick_game",
     lambda s: s["attempts"] >= 60 and s["adot"] <= 6.3,
     lambda s: s["adot"] <= 6.8),
    ("dual_threat",
     lambda s: s["dropbacks"] >= 60 and (s["run_rate"] >= 0.12 or s["rush_ypg"] >= 30),
     lambda s: s["run_rate"] >= 0.10 or s["rush_ypg"] >= 25),
    ("under_siege",
     lambda s: s["dropbacks"] >= 60 and s["sack_rate"] >= 0.09,
     lambda s: s["sack_rate"] >= 0.08),
    ("turnover_watch",
     lambda s: s["attempts"] >= 80 and s["int_rate"] >= 0.03,
     lambda s: s["int_rate"] >= 0.026),
    ("careful",
     lambda s: s["attempts"] >= 120 and s["int_rate"] <= 0.012,
     lambda s: s["int_rate"] <= 0.015),
]


def apply_rules(rules: List[Rule], s: Stats, held: List[str]) -> List[str]:
    """Labels for this week: newly earned ones, plus held ones the player still keeps."""
    return [name for name, enter, stay in rules if enter(s) or (name in held and stay(s))]


def on_the_rise(s: Stats) -> bool:
    """Not sticky: it is news by definition."""
    return s["games"] >= 5 and s["last3_share"] >= max(0.18, s["early_share"] + 0.08)


def implied_scores(spread: Optional[float], total: Optional[float]) -> Optional[Tuple[float, float]]:
    """(home, away) points implied by the line; nflverse spread_line > 0 means the home team is favored."""
    if spread is None or total is None:
        return None
    return round((total + spread) / 2, 1), round((total - spread) / 2, 1)


def win_prob(home_ml: Optional[float], away_ml: Optional[float]) -> Optional[float]:
    """Home win probability from American moneylines, with the bookmaker's margin removed."""
    if not home_ml or not away_ml:
        return None

    def p(ml: float) -> float:
        return -ml / (-ml + 100) if ml < 0 else 100 / (ml + 100)

    h, a = p(home_ml), p(away_ml)
    return round(h / (h + a), 3)


def record(results: List[Tuple[int, int]]) -> str:
    """'W-L' or 'W-L-T' from (points for, points against) pairs."""
    w = sum(f > a for f, a in results)
    l = sum(f < a for f, a in results)
    t = len(results) - w - l
    return f"{w}-{l}" + (f"-{t}" if t else "")


# ---------------------------------------------------------------------------
# Season-to-date usage, per week, for the replay.

# A QB's depth is adjusted for game state: each throw minus what its win probability adds
# league-wide, by tenth (0-10% ... 90-100%). Teams chasing a game throw deeper, teams ahead
# shorter; adjusted, it's his style, not his team's record. Completed seasons 2022-2025.
GAME_STATE_AIR_YARDS = (0.77, 0.91, 0.01, 0.22, -0.11, -0.40, -0.51, -0.34, -0.39, -0.49)

PLAYER_SQL = """
WITH p AS (
    SELECT * FROM read_parquet({files}, union_by_name = true)
    WHERE season = {season} AND week < {week}
),
weeks AS (SELECT DISTINCT week AS w FROM p UNION SELECT {week}),
games AS (  -- team game number, for "last 3 games"
    SELECT posteam AS team, game_id, week,
           row_number() OVER (PARTITION BY posteam ORDER BY week DESC) AS back
    FROM (SELECT DISTINCT posteam, game_id, week FROM p)
),
tg AS (
    SELECT w.w, p.posteam AS team, p.receiver_player_id AS id,
           count(*) AS targets, sum(p.air_yards) AS ay,
           count(*) FILTER (WHERE p.field_zone IN ('red zone', 'goal to go')) AS rz_targets,
           count(*) FILTER (WHERE p.down = 3) AS third_targets,
           count(*) FILTER (WHERE p.is_complete) AS rec,
           coalesce(sum(p.yards_gained) FILTER (WHERE p.is_complete), 0) AS rec_yards,
           count(*) FILTER (WHERE p.is_td AND p.is_complete) AS rec_td,
           count(DISTINCT p.game_id) AS games
    FROM weeks w JOIN p ON p.week < w.w
    WHERE p.is_pass AND p.receiver_player_id IS NOT NULL
    GROUP BY ALL
),
ru AS (
    SELECT w.w, p.posteam AS team, p.rusher_player_id AS id,
           count(*) AS carries, sum(p.yards_gained) AS rush_yards,
           count(*) FILTER (WHERE p.yardline_100 <= 5) AS inside5,
           count(*) FILTER (WHERE p.is_td) AS rush_td
    FROM weeks w JOIN p ON p.week < w.w
    WHERE NOT p.is_pass AND p.rusher_player_id IS NOT NULL
    GROUP BY ALL
),
qb AS (  -- dropbacks: passes, sacks and scrambles
    SELECT w.w, p.posteam AS team,
           coalesce(p.passer_player_id, p.rusher_player_id) AS id,
           count(*) AS dropbacks,
           count(*) FILTER (WHERE NOT p.is_sack AND NOT p.is_scramble) AS attempts,
           count(*) FILTER (WHERE p.is_complete) AS completions,
           coalesce(sum(p.yards_gained) FILTER (WHERE NOT p.is_sack AND NOT p.is_scramble), 0) AS pass_yards,
           count(*) FILTER (WHERE p.is_td AND NOT p.is_scramble AND NOT p.is_sack) AS pass_td,
           count(*) FILTER (WHERE p.is_int) AS ints,
           count(*) FILTER (WHERE p.is_sack) AS sacks,
           count(*) FILTER (WHERE p.is_scramble) AS scrambles,
           coalesce(sum(p.yards_gained) FILTER (WHERE p.is_scramble), 0) AS scramble_yards,
           avg(p.air_yards - coalesce(list_extract({gs}, least(floor(p.wp * 10), 9)::INT + 1), 0)) AS adot,
           avg((p.air_yards >= 20)::INT) FILTER (WHERE p.air_yards IS NOT NULL) AS deep_rate,
           avg(p.epa) AS epa,
           count(DISTINCT p.game_id) AS games
    FROM weeks w JOIN p ON p.week < w.w
    WHERE p.is_pass AND coalesce(p.passer_player_id, p.rusher_player_id) IS NOT NULL
    GROUP BY ALL
),
recent AS (  -- targets in the team's last 3 games before week w
    SELECT w.w, p.posteam AS team, p.receiver_player_id AS id, count(*) AS t3
    FROM weeks w JOIN p ON p.week < w.w
    JOIN (SELECT w2.w, g.team, g.game_id
          FROM weeks w2 JOIN games g ON g.week < w2.w
          QUALIFY row_number() OVER (PARTITION BY w2.w, g.team ORDER BY g.week DESC) <= 3) l
      ON l.w = w.w AND l.team = p.posteam AND l.game_id = p.game_id
    WHERE p.is_pass AND p.receiver_player_id IS NOT NULL
    GROUP BY ALL
),
per_game AS (  -- each player's usage per game: team totals for the weeks he was active
    SELECT posteam AS team, week, id, count(*) FILTER (WHERE kind = 'tg') AS targets,
           sum(ay) AS ay, sum(rz) AS rz_targets, sum(third) AS third_targets,
           count(*) FILTER (WHERE kind = 'ru') AS carries, sum(i5) AS inside5
    FROM (
        SELECT posteam, week, receiver_player_id AS id, 'tg' AS kind, air_yards AS ay,
               (field_zone IN ('red zone', 'goal to go'))::INT AS rz, (down = 3)::INT AS third, 0 AS i5
        FROM p WHERE is_pass AND receiver_player_id IS NOT NULL
        UNION ALL
        SELECT posteam, week, rusher_player_id, 'ru', 0, 0, 0, (yardline_100 <= 5)::INT
        FROM p WHERE NOT is_pass AND rusher_player_id IS NOT NULL
    )
    GROUP BY ALL
)
"""


def _rows(con: duckdb.DuckDBPyConnection, sql: str) -> List[Dict]:
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def usage(con: duckdb.DuckDBPyConnection, files: List[str], season: int, week: int) -> Dict[str, List[Dict]]:
    """Per-week season-to-date usage tables: target, rush, qb, team games, and per-game usage."""
    head = PLAYER_SQL.format(files=files, season=season, week=week, gs=list(GAME_STATE_AIR_YARDS))
    out = {
        "target": _rows(con, head + "SELECT tg.*, coalesce(recent.t3, 0) AS t3 FROM tg LEFT JOIN recent USING (w, team, id)"),
        "rush": _rows(con, head + "SELECT * FROM ru"),
        "qb": _rows(con, head + "SELECT * FROM qb"),
        "games": _rows(con, head + """
            SELECT w.w, p.posteam AS team, count(DISTINCT p.game_id) AS games
            FROM weeks w JOIN p ON p.week < w.w GROUP BY ALL"""),
        "per_game": _rows(con, head + "SELECT * FROM per_game"),
    }
    return out


def availability(con: duckdb.DuckDBPyConnection, roster_file: Path, injuries_file: Optional[Path]) -> Availability:
    """Season-long availability from the weekly rosters and injury reports."""
    active = {(r["gsis_id"], r["team"], r["week"]) for r in _rows(con, f"""
        SELECT gsis_id, team, week FROM read_parquet('{roster_file}') WHERE status = 'ACT'""")}
    # Any injury listing counts: a "Questionable" player ruled inactive on game day is still hurt.
    hurt = {(r["gsis_id"], r["week"]) for r in _rows(con, f"""
        SELECT gsis_id, week FROM read_parquet('{roster_file}') WHERE status = 'RES'""")}
    if injuries_file:
        hurt |= {(r["gsis_id"], r["week"]) for r in _rows(con, f"""
            SELECT gsis_id, week FROM read_parquet('{injuries_file}') WHERE report_status IS NOT NULL""")}
    return Availability(active, hurt)


def _by(rows: List[Dict], *keys: str) -> Dict:
    out: Dict = {}
    for r in rows:
        out.setdefault(tuple(r[k] for k in keys), []).append(r)
    return out


def player_stats(u: Dict[str, List[Dict]], positions: Dict[str, str],
                 avail: Optional[Availability] = None) -> Dict[Tuple[int, str], Dict[str, Dict]]:
    """{(week, team): {"targets": {id: stats}, "backs": {id: stats}, "qbs": {id: stats}}}.

    Shares divide by the team's totals in the games the player was active for
    (without `avail`: every game). "On the rise" compares windows without the
    games he missed injured; a healthy scratch still counts as a game with no targets.
    """
    out: Dict[Tuple[int, str], Dict[str, Dict]] = {}
    games = {(r["w"], r["team"]): r["games"] for r in u["games"]}

    totals: Dict[Tuple[str, int], Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    touched = set()
    for r in u["per_game"]:
        t = totals[(r["team"], r["week"])]
        touched.add((r["id"], r["team"], r["week"]))
        t["targets"] += r["targets"]
        t["ay"] += r["ay"] or 0
        t["rz"] += r["rz_targets"]
        t["third"] += r["third_targets"]
        if positions.get(r["id"]) in ("RB", "FB"):
            t["rb_carries"] += r["carries"]
            t["rb_inside5"] += r["inside5"]
            t["rb_third"] += r["third_targets"]
    team_weeks: Dict[str, List[int]] = defaultdict(list)
    for team, wk in sorted(totals):
        team_weeks[team].append(wk)

    def active(pid: str, team: str, wk: int) -> bool:
        return avail is None or (pid, team, wk) in avail.active or (pid, team, wk) in touched

    def total(team: str, weeks: List[int], key: str) -> float:
        return sum(totals[(team, wk)][key] for wk in weeks)

    def share(part: float, team: str, weeks: List[int], key: str) -> float:
        n = total(team, weeks, key)
        return (part or 0) / n if n > 0 else 0.0

    for (w, team), rows in _by(u["target"], "w", "team").items():
        weeks = [wk for wk in team_weeks[team] if wk < w]
        recent = weeks[-3:]
        d = out.setdefault((w, team), {"targets": {}, "backs": {}, "qbs": {}})
        for r in rows:
            pid = r["id"]
            on = [wk for wk in weeks if active(pid, team, wk)]
            healthy = [wk for wk in weeks if active(pid, team, wk) or avail is None or (pid, wk) not in avail.hurt]
            last3 = [wk for wk in healthy if wk in recent]
            early = [wk for wk in healthy if wk not in recent]
            last3_share = share(r["t3"], team, last3, "targets")
            d["targets"][pid] = {
                "pos": positions.get(pid, ""),
                "targets": r["targets"], "share": share(r["targets"], team, on, "targets"),
                "ay_share": share(r["ay"], team, on, "ay"),
                "adot": (r["ay"] or 0) / r["targets"],
                "rz_targets": r["rz_targets"], "rz_share": share(r["rz_targets"], team, on, "rz"),
                "third_share": share(r["third_targets"], team, on, "third"),
                "third_targets": r["third_targets"],
                "rec": r["rec"], "rec_yards": r["rec_yards"], "rec_td": r["rec_td"],
                "games": games.get((w, team), 0), "active_games": len(on),
                "last3_share": last3_share,
                # No earlier games to compare with (all missed injured): no rise either.
                "early_share": share(r["targets"] - r["t3"], team, early, "targets") if early else last3_share,
            }

    # A back's line: carries, plus his receiving work (the target stats, zero when he wasn't targeted).
    no_targets = {"targets": 0, "share": 0.0, "ay_share": 0.0, "adot": 0.0, "rz_targets": 0,
                  "rz_share": 0.0, "third_share": 0.0, "third_targets": 0, "rec": 0, "rec_yards": 0,
                  "rec_td": 0, "active_games": 0, "last3_share": 0.0, "early_share": 0.0}

    def back(w: int, team: str, pid: str, r: Optional[Dict]) -> Dict:
        weeks = [wk for wk in team_weeks[team] if wk < w]
        on = [wk for wk in weeks if active(pid, team, wk)]
        t = out[(w, team)]["targets"].get(pid, {})
        r = r or {"carries": 0, "rush_yards": 0, "rush_td": 0, "inside5": 0}
        return {
            "carries": r["carries"], "rush_yards": r["rush_yards"], "rush_td": r["rush_td"],
            "rb_share": share(r["carries"], team, on, "rb_carries"),
            "inside5": r["inside5"], "inside5_share": share(r["inside5"], team, on, "rb_inside5"),
            **{k: t.get(k, zero) for k, zero in no_targets.items()},
            "rb_third_share": share(t.get("third_targets", 0), team, on, "rb_third"),
            "games": games.get((w, team), 0),
        }

    for (w, team), rows in _by(u["rush"], "w", "team").items():
        d = out.setdefault((w, team), {"targets": {}, "backs": {}, "qbs": {}})
        for r in rows:
            if positions.get(r["id"]) in ("RB", "FB"):
                d["backs"][r["id"]] = back(w, team, r["id"], r)
    # A back who was targeted but hasn't carried yet still gets a line.
    for (w, team), d in out.items():
        for pid in d["targets"]:
            if positions.get(pid) in ("RB", "FB") and pid not in d["backs"]:
                d["backs"][pid] = back(w, team, pid, None)

    rush_by = {(r["w"], r["team"], r["id"]): r for r in u["rush"]}
    for r in u["qb"]:
        if positions.get(r["id"]) != "QB":
            continue
        d = out.setdefault((r["w"], r["team"]), {"targets": {}, "backs": {}, "qbs": {}})
        ru = rush_by.get((r["w"], r["team"], r["id"]), {"carries": 0, "rush_yards": 0, "rush_td": 0})
        runs = ru["carries"] + r["scrambles"]
        d["qbs"][r["id"]] = {
            "dropbacks": r["dropbacks"], "attempts": r["attempts"], "completions": r["completions"],
            "pass_yards": r["pass_yards"], "pass_td": r["pass_td"], "ints": r["ints"], "sacks": r["sacks"],
            "adot": r["adot"] or 0.0, "deep_rate": r["deep_rate"] or 0.0, "epa": r["epa"],
            "sack_rate": r["sacks"] / r["dropbacks"],
            "int_rate": r["ints"] / r["attempts"] if r["attempts"] else 0.0,
            "run_rate": runs / (r["dropbacks"] + ru["carries"]),
            "rush_yards": (ru["rush_yards"] or 0) + r["scramble_yards"],
            "rush_ypg": ((ru["rush_yards"] or 0) + r["scramble_yards"]) / max(r["games"], 1),
            "rush_td": ru["rush_td"], "games": r["games"],
        }
    return out


def replay(stats: Dict[Tuple[int, str], Dict[str, Dict]], week: int) -> Tuple[Dict, Dict]:
    """Sticky labels as of `week` and as of the week before (for "new this week")."""
    held: Dict[Tuple[str, str, str], List[str]] = {}  # (team, group, id) -> labels
    prev: Dict[Tuple[str, str, str], List[str]] = {}
    rules = {"targets": TARGET_RULES, "backs": BACK_RULES, "qbs": QB_RULES}
    for w in sorted({w for w, _ in stats}):
        if w > week:
            break
        if w == week:
            prev = dict(held)
        for (sw, team), groups in stats.items():
            if sw != w:
                continue
            for group, players in groups.items():
                for pid, s in players.items():
                    key = (team, group, pid)
                    held[key] = apply_rules(rules[group], s, held.get(key, []))
    return held, prev


def pending_teams(gameday: Dict[str, date], with_status: Set[str]) -> Set[str]:
    """Teams whose final injury report isn't in the data: none of their players has a game status,
    and no team playing the same day has one either (those reports come out together, so a team
    with nobody listed beside them has a clean report). The calendar alone never says it's out:
    nflverse's file lags the report, and a failed or empty fetch has no statuses at all (Week 14
    2026: built 01:56 UTC Saturday, no Sunday team had its Friday statuses yet)."""
    reported_days = {d for t, d in gameday.items() if t in with_status}
    return {t for t, d in gameday.items() if t not in with_status and d not in reported_days}


def unavailable(r: Optional[Dict], inj: Optional[Dict], team: str) -> bool:
    """Ruled out for this week's game, or not on the team's active roster any more (cut, traded,
    injured reserve). The game status comes first: a player ruled out but not on injured reserve
    is still "ACT" on the roster and first on the depth chart."""
    if inj is not None and inj["report_status"] == "Out":
        return True
    return r is None or r.get("status") != "ACT" or r.get("team") != team


def practice(status: Optional[str]) -> Optional[str]:
    """'dnp' / 'limited' from the injury report's practice status; None for full or no practice listed."""
    if not status:
        return None
    return "dnp" if status.startswith("Did Not") else "limited" if status.startswith("Limited") else None


def sidelined(missed_last: bool, team_reported: bool, practice_now: Optional[str],
              practice_last: Optional[str]) -> bool:
    """Before the final report: off the targets and backs (still in Who's out) if he missed the last
    game and didn't practice. This week's practice decides once his team's report is in the data
    (not listed counts as practicing); until then last week's carries over, so a player stays off
    from one week into the next instead of flickering back for the days before practice.
    The rates behind this (replay/injury_rates.py, see the README) split by last week's and this
    week's practice. The live board never sees that end-of-week status before the report; on
    Wednesday's or Thursday's it's unmeasured.
    Early-week precision is traded for stability; the final report decides 24 hours out."""
    if not missed_last:
        return False
    return practice(practice_now if team_reported else practice_last) == "dnp"


def load_practice(con: duckdb.DuckDBPyConnection, injuries_file: Optional[Path], week: int,
                  last_weeks: Set[int]) -> Tuple[Set[str], Dict[Tuple[str, int], str]]:
    """Teams with this week's report in the data, and practice status by (id, week) for the weeks given."""
    if not injuries_file:
        return set(), {}
    teams = {r["team"] for r in _rows(con, f"SELECT DISTINCT team FROM read_parquet('{injuries_file}') WHERE week = {week}")}
    last = {} if not last_weeks else {(r["gsis_id"], r["week"]): r["practice_status"] for r in _rows(con, f"""
        SELECT gsis_id, week, practice_status FROM read_parquet('{injuries_file}')
        WHERE week IN ({",".join(map(str, sorted(last_weeks)))}) AND practice_status IS NOT NULL""")}
    return teams, last


# ---------------------------------------------------------------------------

OUT_STATUSES = ("Out", "Doubtful")
# A QB named only by nflverse's listing or the depth chart: no dropbacks this season yet.
NO_QB_STATS = {k: 0 for k in ("dropbacks", "attempts", "completions", "pass_yards", "pass_td", "ints", "sacks",
                              "adot", "deep_rate", "sack_rate", "int_rate", "run_rate", "rush_yards", "rush_ypg",
                              "rush_td", "games")}
SAMPLE_GAMES, SAMPLE_TARGETS = 2, 8  # before ranking a receiver by share
# Week 18 rest shows up on the report as "Not injury related - resting player".
NOT_RESTING = "coalesce(report_primary_injury, '') NOT ILIKE '%resting%'"
POSITIONS = ("QB", "RB", "FB", "WR", "TE")
# Who's out lists a player who mattered: a real share of the targets or carries,
# or (for blocking tight ends, fullbacks and depth receivers, whose job barely
# shows in touches) a big share of the offensive snaps.
OUT_TOUCH_BAR = 0.08
OUT_SNAP_BAR = 0.40
# A regular has half his unit's snaps in the games he played: this season, or last season
# for the same team if he hasn't played this season (a star out since last year is still news).
DEF_POSITIONS = ("DL", "LB", "DB")
REGULAR_BAR = 0.50
LAST_SEASON_GAMES = 4
# Out for sure: what the team's count counts, and what can be "new".
MISSING = ("Out", "Injured reserve", "Doubtful")
OUT_ORDER = {"Out": 0, "Injured reserve": 1, "Doubtful": 2, "Questionable": 3, "Missed last game": 4,
             "Hurt last game": 5}


def snap_shares(con: duckdb.DuckDBPyConnection, snaps_file: Path, roster_file: Path,
                season: int, week: int) -> Tuple[Dict[str, float], Dict[str, int], Dict[str, int]]:
    """Season-to-date share of the offensive snaps, averaged over the games a player
    appeared in, the last week he played on offense, and how many games, by gsis id.
    PFR snap counts join through the roster's pfr_id."""
    rows = _rows(con, f"""
        WITH ids AS (SELECT DISTINCT pfr_id, gsis_id FROM read_parquet('{roster_file}')
                     WHERE pfr_id IS NOT NULL AND gsis_id IS NOT NULL)
        SELECT ids.gsis_id AS id, avg(s.offense_pct) AS share, count(*) AS games,
               max(s.week) FILTER (WHERE s.offense_snaps > 0) AS last
        FROM read_parquet('{snaps_file}') s JOIN ids ON ids.pfr_id = s.pfr_player_id
        WHERE s.season = {season} AND s.week < {week}
        GROUP BY 1""")
    return ({r["id"]: r["share"] for r in rows}, {r["id"]: r["last"] for r in rows if r["last"] is not None},
            {r["id"]: r["games"] for r in rows})


def defense_regulars(con: duckdb.DuckDBPyConnection, snaps_file: Path, prev_snaps_file: Optional[Path],
                     roster_file: Path, season: int, week: int) -> Dict[Tuple[str, str], Dict]:
    """Defensive regulars by (gsis id, team): share of the defensive snaps in the games he
    played for that team, how many, and the last week. Only snaps for the team count, so a
    player traded in isn't a regular before he's played for them; and it takes two games
    (one if the team has played only one). Last season's snaps count only for a player
    without a defensive snap this season."""
    ids = f"""(SELECT DISTINCT pfr_id, gsis_id FROM read_parquet('{roster_file}')
               WHERE pfr_id IS NOT NULL AND gsis_id IS NOT NULL)"""

    def per_team(file: Path, yr: int, extra: str = "") -> List[Dict]:
        return _rows(con, f"""
            SELECT ids.gsis_id AS id, s.team, avg(s.defense_pct) AS share, count(*) AS games, max(s.week) AS week
            FROM read_parquet('{file}') s JOIN {ids} ids ON ids.pfr_id = s.pfr_player_id
            WHERE s.season = {yr} AND s.defense_snaps > 0 {extra}
            GROUP BY ALL""")

    team_games = {r["team"]: r["n"] for r in _rows(con, f"""
        SELECT team, count(DISTINCT game_id) AS n FROM read_parquet('{snaps_file}')
        WHERE season = {season} AND week < {week} GROUP BY 1""")}
    now = per_team(snaps_file, season, f"AND s.week < {week}")
    played_now = {r["id"] for r in now}
    regulars = {(r["id"], r["team"]): {**r, "season": season} for r in now
                if r["share"] >= REGULAR_BAR and r["games"] >= min(2, team_games.get(r["team"], 0))}
    if prev_snaps_file:
        regulars.update({(r["id"], r["team"]): {**r, "season": season - 1}
                         for r in per_team(prev_snaps_file, season - 1, "AND s.game_type = 'REG'")
                         if r["id"] not in played_now and r["share"] >= REGULAR_BAR
                         and r["games"] >= LAST_SEASON_GAMES})
    return regulars


def pick_qb(ours: Optional[str], listed: Optional[str], depth: Optional[str],
            report_out: bool) -> Tuple[Optional[str], Optional[Tuple[str, str]]]:
    """The board's QB and a dissenting second name with its source ("recent", "listed", "depth").
    Three opinions, each already None if unavailable: our rule, nflverse's listed starter, QB1 on
    the depth chart. After the final report: the one two agree on, else the depth chart's (replayed
    2025/2026: 99.1%/98.7% right, ours alone 96.7%/96.0%). Before it, ours: the listing and the
    depth chart lag behind injuries (a hurt starter stays QB1)."""
    if report_out:
        votes = [v for v in (ours, listed, depth) if v]
        first = next((v for v in votes if votes.count(v) >= 2), None) or depth or ours or listed
        others = [(ours, "recent"), (listed, "listed"), (depth, "depth")]
    else:
        first = ours or listed or depth
        others = [(listed, "listed")]
    second = next(((pid, why) for pid, why in others if pid and pid != first), None)
    return first, second


def offense_last_season(con: duckdb.DuckDBPyConnection, snaps_file: Path, prev_snaps_file: Optional[Path],
                        roster_file: Path, season: int, week: int) -> Dict[Tuple[str, str], float]:
    """Offensive regulars of last season, by (gsis id, team), who haven't played on offense this
    season: their share of the offensive snaps for that team (James Conner, Arizona 2026)."""
    if not prev_snaps_file:
        return {}
    ids = f"""(SELECT DISTINCT pfr_id, gsis_id FROM read_parquet('{roster_file}')
               WHERE pfr_id IS NOT NULL AND gsis_id IS NOT NULL)"""
    return {(r["id"], r["team"]): r["share"] for r in _rows(con, f"""
        SELECT ids.gsis_id AS id, s.team, avg(s.offense_pct) AS share, count(*) AS games
        FROM read_parquet('{prev_snaps_file}') s JOIN {ids} ids ON ids.pfr_id = s.pfr_player_id
        WHERE s.season = {season - 1} AND s.game_type = 'REG' AND s.offense_snaps > 0
          AND ids.gsis_id NOT IN (
              SELECT ids.gsis_id FROM read_parquet('{snaps_file}') s JOIN {ids} ids ON ids.pfr_id = s.pfr_player_id
              WHERE s.season = {season} AND s.week < {week} AND s.offense_snaps > 0)
        GROUP BY ALL
        HAVING avg(s.offense_pct) >= {REGULAR_BAR} AND count(*) >= {LAST_SEASON_GAMES}""")}


def offense_out(team: str, candidates: Set[str], roster: Dict[str, Dict], injuries: Dict[str, Dict],
                s: Dict, snaps: Dict[str, float], last_played: Dict[str, int], last_wk: Optional[int],
                held: Dict, targets: List[Dict], backs: List[Dict], person: Callable[[str], Dict],
                last_season: Optional[Dict[Tuple[str, str], float]] = None, pending: bool = False,
                missed: Optional[Set[Tuple[str, int]]] = None,
                hurt: Optional[Set[Tuple[str, int]]] = None) -> List[Dict]:
    """The offense's players who are out and mattered: a real share of the targets or carries,
    a QB's dropbacks, a big share of the snaps (blockers), or, without a snap this season, a
    regular for this team last season. On the report, on injured reserve, or before the report
    missed or got hurt in the last game, as on defense. By impact: the QB first, then usual snap share.
    "New": he played the last game."""
    out = []
    for pid in candidates:
        r = roster.get(pid) or {}
        inj = injuries.get(pid)
        if (inj and inj["team"] != team) or (not inj and r.get("team") != team):
            continue
        if inj:
            status = inj["report_status"]
        elif r.get("status") == "RES":
            status = "Injured reserve"
        elif pending and (pid, last_wk) in (missed or set()):
            status = "Missed last game"
        elif pending and (pid, last_wk) in (hurt or set()):
            status = "Hurt last game"
        else:
            continue
        t, b, q = s["targets"].get(pid), s["backs"].get(pid), s["qbs"].get(pid)
        share = max(t["share"] if t else 0, b["rb_share"] if b else 0)
        snap = snaps.get(pid, 0.0)
        qb_role = bool(q and q["dropbacks"] >= 30)
        by_snaps = not qb_role and share < OUT_TOUCH_BAR and snap >= OUT_SNAP_BAR
        before = (last_season or {}).get((pid, team)) if pid not in snaps else None
        if not qb_role and share < OUT_TOUCH_BAR and not by_snaps and before is None:
            continue
        item = {**person(pid), "status": status,
                "target_share": t["share"] if t else None, "carry_share": b["rb_share"] if b else None,
                "dropbacks": q["dropbacks"] if q else None,
                "snap_share": snap or before or None, "by_snaps": by_snaps, "last_season": before is not None,
                "new": last_played.get(pid) == last_wk and status in MISSING,
                "labels": [l for g in ("qbs", "targets", "backs") for l in held.get((team, g, pid), [])]}
        # Who's next in line for an absent go-to guy or workhorse.
        if item["status"] in ("Out", "Injured reserve"):
            if t and "go_to" in item["labels"] and targets:
                item["next"] = {"name": targets[0]["name"], "share": targets[0]["stats"]["share"]}
            elif b and "workhorse" in item["labels"] and backs:
                item["next"] = {"name": backs[0]["name"], "share": backs[0]["stats"]["rb_share"]}
        out.append(item)
    out.sort(key=lambda i: ((i["dropbacks"] or 0) < 30, -(i["snap_share"] or 0), OUT_ORDER.get(i["status"], 9), i["id"]))
    return out


def defense_out(team: str, season: int, regulars: Dict[Tuple[str, str], Dict], defense: Dict[str, Dict],
                report: Dict[str, Dict], pending: bool, missed: Set[Tuple[str, int]], last_wk: Optional[int],
                person: Callable[[str], Dict], hurt: Optional[Set[Tuple[str, int]]] = None) -> List[Dict]:
    """The defense's regulars who are out (on the report, on injured reserve, or before the report
    missed or got hurt in the last game), by usual snap share. "New": he played the last game."""
    out = []
    for (pid, reg_team), reg in regulars.items():
        r = defense.get(pid)
        if reg_team != team or not r or r.get("team") != team:
            continue
        rep = report.get(pid)
        if rep:
            status = rep["report_status"]
        elif r.get("status") == "RES":
            status = "Injured reserve"
        elif pending and (pid, last_wk) in missed:
            status = "Missed last game"
        elif pending and (pid, last_wk) in (hurt or set()):
            status = "Hurt last game"
        else:
            continue
        played_last = reg["season"] == season and reg["week"] == last_wk
        out.append({**person(pid), "pos": r.get("depth_chart_position") or r.get("position"),  # CB, not DB
                    "status": status, "injury": (rep or {}).get("report_primary_injury"),
                    "snap_share": reg["share"], "last_played": {"season": reg["season"], "week": reg["week"]},
                    "new": played_last and status in MISSING})
    out.sort(key=lambda i: (-i["snap_share"], OUT_ORDER.get(i["status"], 9), i["id"]))
    return out


# "CHI-12-D.Bush", "DET-14-A.St. Brown": team-jersey, then a name of one or two words.
INJURY_NOTE_WHO = r"([A-Z]{2,3}-[0-9]+)-\S+(?: \S+)?"
INJURY_NOTE = "was injured during the play"


def injury_notes(con: duckdb.DuckDBPyConnection, pbp_file: Optional[Path], season: int, week: int) -> Dict[str, int]:
    """Injury notes in a week's play-by-play: found by the phrase, and parsed by hurt_last's pattern.
    None found in a played week means nflverse changed the text; fewer parsed, that names are missed."""
    if not pbp_file:
        return {"found": 0, "parsed": 0}
    r = con.execute(f"""
        SELECT coalesce(sum(len(string_split("desc", '{INJURY_NOTE}')) - 1), 0),
               coalesce(sum(len(regexp_extract_all("desc", '{INJURY_NOTE_WHO} {INJURY_NOTE}', 1))), 0)
        FROM read_parquet('{pbp_file}') WHERE season = {season} AND week = {week}""").fetchone()
    return {"found": int(r[0]), "parsed": int(r[1])}


def hurt_last(con: duckdb.DuckDBPyConnection, pbp_file: Optional[Path], roster_file: Optional[Path],
              season: int, last_week: Dict[str, Optional[int]]) -> Set[Tuple[str, int]]:
    """(id, week): hurt in his team's last game and not back. The play-by-play says "CHI-12-D.Bush was
    injured during the play" and, if he returned, "has returned to the game" (written from 2024 on).
    The rates behind this (replay/injury_rates.py, see the README) are 2024-2025 regulars; the ones
    moved to injured reserve count too, which the roster can show days late. Known from Monday,
    days before the first practice report."""
    weeks = sorted({w for w in last_week.values() if w is not None})
    if not pbp_file or not roster_file or not weeks:
        return set()
    who = INJURY_NOTE_WHO
    rows = _rows(con, f"""
        WITH p AS (SELECT week, game_id, play_id, "desc" AS d FROM read_parquet('{pbp_file}')
                   WHERE season = {season} AND week IN ({",".join(map(str, weeks))})),
        hurt AS (SELECT week, game_id, play_id, unnest(regexp_extract_all(d, '{who} {INJURY_NOTE}', 1)) AS who FROM p),
        back AS (SELECT game_id, play_id, unnest(regexp_extract_all(d, '{who} has returned to the game', 1)) AS who FROM p),
        last_hurt AS (SELECT week, game_id, who, max(play_id) AS play_id FROM hurt GROUP BY ALL)
        SELECT DISTINCT h.week, r.team, r.gsis_id FROM last_hurt h
        JOIN read_parquet('{roster_file}') r ON r.week = h.week AND r.team = split_part(h.who, '-', 1)
             AND TRY_CAST(r.jersey_number AS INTEGER) = split_part(h.who, '-', 2)::INTEGER
        WHERE NOT EXISTS (SELECT 1 FROM back b WHERE b.game_id = h.game_id AND b.who = h.who AND b.play_id > h.play_id)""")
    return {(r["gsis_id"], r["week"]) for r in rows if last_week.get(r["team"]) == r["week"]}


def load_roster(con: duckdb.DuckDBPyConnection, roster_file: Optional[Path],
                week: int) -> Tuple[Dict[str, Dict], Dict[str, Dict]]:
    """This week's roster (latest weekly roster up to it): offense, and defenders kept apart so
    the offense's groups and rules never see them."""
    if not roster_file:
        return {}, {}
    latest = f"""SELECT * FROM read_parquet('{roster_file}')
        WHERE week = (SELECT max(week) FROM read_parquet('{roster_file}') WHERE week <= {week})"""
    offense = {r["gsis_id"]: r for r in _rows(con, f"{latest} AND position IN {POSITIONS}")}
    defense = {r["gsis_id"]: r for r in _rows(con, f"{latest} AND position IN {DEF_POSITIONS}")}
    return offense, defense


class Reports(NamedTuple):
    injuries: Dict[str, Dict]          # offense, this week's game statuses
    def_report: Dict[str, Dict]        # the same, for defenders
    listed: Dict[str, Dict]            # offense, everyone on this week's report, with or without one
    missed: Set[Tuple[str, int]]       # (id, week): ruled out, or inactive on game day
    reported: Set[Tuple[str, int]]     # (id, week): on that week's report (resting players aside)
    recently_out: Set[str]             # ruled out in one of the last three weeks
    ruled_out: Set[Tuple[str, int]]    # (id, week) listed out; a rested starter is often "doubtful"


def load_reports(con: duckdb.DuckDBPyConnection, injuries_file: Optional[Path], roster_file: Optional[Path],
                 week: int, defense: Dict[str, Dict]) -> Reports:
    """The injury report, as the board uses it. Week 18 rest ("Not injury related - resting
    player") isn't an injury: left out of missed, reported and ruled out."""
    injuries: Dict[str, Dict] = {}
    listed: Dict[str, Dict] = {}
    missed: Set[Tuple[str, int]] = set()
    def_report: Dict[str, Dict] = {}
    reported: Set[Tuple[str, int]] = set()
    recently_out: Set[str] = set()
    ruled_out: Set[Tuple[str, int]] = set()
    if injuries_file:
        for r in _rows(con, f"""
            SELECT * FROM read_parquet('{injuries_file}')
            WHERE week = {week} AND position IN {POSITIONS}"""):
            listed[r["gsis_id"]] = r
            if r["report_status"] is not None:
                injuries[r["gsis_id"]] = r
        missed = {(r["gsis_id"], r["week"]) for r in _rows(con, f"""
            SELECT gsis_id, week FROM read_parquet('{injuries_file}')
            WHERE report_status IN {OUT_STATUSES} AND {NOT_RESTING}""")}
        # The report's defensive positions are finer (CB, S, DE …): match by roster instead.
        def_report = {r["gsis_id"]: r for r in _rows(con, f"""
            SELECT * FROM read_parquet('{injuries_file}')
            WHERE week = {week} AND report_status IS NOT NULL""") if r["gsis_id"] in defense}
        reported = {(r["gsis_id"], r["week"]) for r in _rows(con, f"""
            SELECT DISTINCT gsis_id, week FROM read_parquet('{injuries_file}') WHERE {NOT_RESTING}""")}
        recently_out = {r["gsis_id"] for r in _rows(con, f"""
            SELECT DISTINCT gsis_id FROM read_parquet('{injuries_file}')
            WHERE week BETWEEN {week - 3} AND {week - 1} AND report_status = 'Out'""")}
        ruled_out = {(r["gsis_id"], r["week"]) for r in _rows(con, f"""
            SELECT gsis_id, week FROM read_parquet('{injuries_file}') WHERE report_status = 'Out' AND {NOT_RESTING}""")}
    if roster_file:
        missed |= {(r["gsis_id"], r["week"]) for r in _rows(con, f"""
            SELECT gsis_id, week FROM read_parquet('{roster_file}') WHERE status = 'INA'""")}
    return Reports(injuries, def_report, listed, missed, reported, recently_out, ruled_out)


def load_depth_qbs(con: duckdb.DuckDBPyConnection, depth_file: Optional[Path], today: date) -> Dict[str, List[str]]:
    """Depth-chart QBs per team, in order, from the latest daily snapshot up to today."""
    depth_qbs: Dict[str, List[str]] = defaultdict(list)
    if depth_file:
        for r in _rows(con, f"""
            SELECT team, gsis_id FROM read_parquet('{depth_file}')
            WHERE pos_abb = 'QB' AND gsis_id IS NOT NULL AND left(dt, 10) <= '{today}'
            QUALIFY dt = max(dt) OVER (PARTITION BY team)
            ORDER BY team, pos_rank"""):
            if r["gsis_id"] not in depth_qbs[r["team"]]:
                depth_qbs[r["team"]].append(r["gsis_id"])
    return depth_qbs


def game_qbs(con: duckdb.DuckDBPyConnection, files: List[str], season: int, week: int):
    """Each game's QBs before this week: (team, week) -> the one with the most dropbacks, and
    the one who started it; (team, id) -> the weeks he dropped back."""
    most: Dict[Tuple[str, int], Tuple[int, str]] = {}   # (team, week) -> (dropbacks, id)
    first: Dict[Tuple[str, int], Tuple[int, str]] = {}  # (team, week) -> (first play, id)
    played_qb: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    for r in _rows(con, f"""
        SELECT posteam AS team, week, coalesce(passer_player_id, rusher_player_id) AS id,
               count(*) AS n, min(play_id) AS first
        FROM read_parquet({files}) WHERE season = {season} AND week < {week} AND is_pass
          AND coalesce(passer_player_id, rusher_player_id) IS NOT NULL
        GROUP BY ALL"""):
        key = (r["team"], r["week"])
        most[key] = max(most.get(key, (-1, "")), (r["n"], r["id"]))
        first[key] = min(first.get(key, (r["first"] + 1, "")), (r["first"], r["id"]))
        played_qb[(r["team"], r["id"])].append(r["week"])
    return {k: pid for k, (_, pid) in most.items()}, {k: pid for k, (_, pid) in first.items()}, played_qb


def team_context(con: duckdb.DuckDBPyConnection, files: List[str], season: int, week: int) -> Dict[str, Dict]:
    """EPA and early-down pass rate per offense, with ranks. Regular season only: playoff teams
    would pile up extra games."""
    return {r["team"]: r for r in _rows(con, f"""
        WITH p AS (SELECT * FROM read_parquet({files}) WHERE season = {season} AND week < {week} AND season_type = 'REG'),
        t AS (SELECT posteam AS team, avg(epa) AS epa,
                     avg(is_pass::INT) FILTER (WHERE down <= 2 AND wp BETWEEN 0.2 AND 0.8) AS early_pass
              FROM p GROUP BY posteam)
        SELECT *, rank() OVER (ORDER BY epa DESC) AS epa_rank,
                  rank() OVER (ORDER BY early_pass DESC) AS early_pass_rank,
                  count(*) OVER () AS teams
        FROM t""")}


def our_starter(qbs: Dict[str, Dict], last: Optional[str], unavailable: Callable[[str], bool],
                recently_out: Set[str], report_out: bool, was_starter: Callable[[str], bool]) -> Optional[str]:
    """Our rule: last game's QB, unless a former starter is back from being ruled out; if last
    game's QB is unavailable, the most-used available one. "Back" needs 60+ dropbacks, a game
    ruled out in the last three weeks, the start in the last game he played (so a starter who
    lost the job doesn't get it back), and the final report: before it, not ruled out only means
    no status yet (2022-2026, the exception was right 28% of the time midweek, 48% after)."""
    cands = [pid for pid in sorted(qbs, key=lambda p: (-qbs[p]["dropbacks"], p)) if not unavailable(pid)]
    back = [pid for pid in cands if pid in recently_out and pid != last and qbs[pid]["dropbacks"] >= 60
            and report_out and was_starter(pid)]
    if back:
        return back[0]
    if last in qbs and not unavailable(last):
        return last
    return cands[0] if cands else None


def build(con: duckdb.DuckDBPyConnection, out_dir: Path, season: int,
          games_file: Path, roster_file: Optional[Path], injuries_file: Optional[Path],
          today: Optional[date] = None, snaps_file: Optional[Path] = None,
          prev_snaps_file: Optional[Path] = None, depth_file: Optional[Path] = None,
          pbp_file: Optional[Path] = None) -> Optional[Dict]:
    today = today or datetime.now(timezone.utc).date()
    sched = _rows(con, f"SELECT * FROM read_parquet('{games_file}') WHERE season = {season}")
    open_weeks = [g["week"] for g in sched if g["result"] is None and g["home_score"] is None]
    if not open_weeks:
        return None
    week = min(open_weeks)
    games = sorted((g for g in sched if g["week"] == week), key=lambda g: (str(g["gameday"]), g["gametime"] or "", g["game_id"]))

    files = [str(p) for p in sorted(out_dir.glob(f"plays_{season}.parquet"))]
    if not files:
        return None

    roster, defense = load_roster(con, roster_file, week)
    positions = {pid: r["position"] for pid, r in roster.items()}
    # Players no longer on a roster keep their pbp position guess: none, so they drop out of groups.

    reports = load_reports(con, injuries_file, roster_file, week, defense)
    injuries, def_report, listed, missed = reports.injuries, reports.def_report, reports.listed, reports.missed
    reported, recently_out, ruled_out = reports.reported, reports.recently_out, reports.ruled_out
    # Until a team's final report is in the data, the board shows last game (missed or hurt) and practice instead.
    with_status = {r["team"] for r in [*injuries.values(), *def_report.values()]}
    gameday = {t: date.fromisoformat(str(g["gameday"])) for g in games for t in (g["home_team"], g["away_team"])}
    pending = pending_teams(gameday, with_status)
    last_week = {t: max((g["week"] for g in sched if g["week"] < week and t in (g["home_team"], g["away_team"])), default=None)
                 for t in gameday}
    # Once a game is played, "questionable" and "doubtful" are answered: keep only who was ruled out.
    done = {t for g in games if g["home_score"] is not None for t in (g["home_team"], g["away_team"])}
    injuries = {pid: r for pid, r in injuries.items() if r["team"] not in done or r["report_status"] == "Out"}
    def_report = {pid: r for pid, r in def_report.items() if r["team"] not in done or r["report_status"] == "Out"}

    snaps, last_played, snap_games = snap_shares(con, snaps_file, roster_file, season, week) \
        if snaps_file and roster_file else ({}, {}, {})
    depth_qbs = load_depth_qbs(con, depth_file, today)
    regulars = defense_regulars(con, snaps_file, prev_snaps_file, roster_file, season, week) \
        if snaps_file and roster_file else {}
    off_last_season = offense_last_season(con, snaps_file, prev_snaps_file, roster_file, season, week) \
        if snaps_file and roster_file else {}

    u = usage(con, files, season, week)
    stats = player_stats(u, positions, availability(con, roster_file, injuries_file) if roster_file else None)
    held, prev = replay(stats, week)

    game_qb, started, played_qb = game_qbs(con, files, season, week)

    # Week 18 rest: a playoff team that sat its starter (the season's dropback leader
    # didn't play, or only a series, and wasn't listed out) is judged by the game before,
    # for the QB and for "missed last game".
    if games[0]["game_type"] != "REG":
        last_reg = max(g["week"] for g in sched if g["game_type"] == "REG")
        for t, wk in list(last_week.items()):
            qbs = stats.get((week, t), {}).get("qbs", {})
            lead = max(qbs, key=lambda p: (qbs[p]["dropbacks"], p), default=None)
            if wk == last_reg and lead and game_qb.get((t, wk)) != lead and (lead, wk) not in ruled_out:
                last_week[t] = max((g["week"] for g in sched if g["week"] < wk and t in (g["home_team"], g["away_team"])),
                                   default=None)
    last_qb = {t: game_qb.get((t, wk)) for t, wk in last_week.items()}
    hurt = hurt_last(con, pbp_file, roster_file, season, last_week)
    practiced, last_practice = load_practice(con, injuries_file, week, {w for w in last_week.values() if w})

    def off_board(pid: str, team: str) -> bool:
        """Out, or sidelined before the final report (see sidelined)."""
        lw = last_week.get(team)
        return out_for(pid, team) or (team in pending and sidelined(
            (pid, lw) in missed, team in practiced, (listed.get(pid) or {}).get("practice_status"),
            last_practice.get((pid, lw))))

    def was_starter(pid: str, team: str) -> bool:
        """He started the last game he played in, so the job was his before he got hurt."""
        weeks = played_qb.get((team, pid))
        return bool(weeks) and started.get((team, max(weeks))) == pid

    team_ctx = team_context(con, files, season, week)

    played = [g for g in sched if g["week"] < week and g["home_score"] is not None and g["game_type"] == "REG"]

    def team_record(team: str) -> Tuple[str, float]:
        res = [(g["home_score"], g["away_score"]) if g["home_team"] == team else (g["away_score"], g["home_score"])
               for g in played if team in (g["home_team"], g["away_team"])]
        return record(res), (sum(f for f, _ in res) / len(res) if res else 0.0)

    ppg = {t: team_record(t)[1] for t in team_ctx}
    ppg_rank = {t: 1 + sum(v > ppg[t] for v in ppg.values()) for t in ppg}

    def person(pid: str, short: Optional[str] = None) -> Dict:
        r = roster.get(pid) or defense.get(pid, {})
        inj = injuries.get(pid)
        rep = listed.get(pid) or {}
        team = r.get("team")
        early = team in pending
        first = r.get("football_name") or r.get("first_name") or ""
        return {
            "id": pid,
            "name": f"{first} {r.get('last_name', '')}".strip() or short or pid,
            "last": r.get("last_name") or (short.split(".")[-1] if short else pid),
            "jersey": r.get("jersey_number"),
            "pos": r.get("position"),
            "rookie": r.get("rookie_year") == season,
            "status": inj["report_status"] if inj else None,
            "injury": rep.get("report_primary_injury") or rep.get("practice_primary_injury"),
            # Until the final report is in the data: what the board knows instead of a game status.
            "practice": practice(rep.get("practice_status")) if early and rep.get("team") == team else None,
            "missed_last": early and (pid, last_week.get(team)) in missed,
            "hurt_last": early and (pid, last_week.get(team)) in hurt,
        }

    def out_for(pid: str, team: str) -> bool:
        return unavailable(roster.get(pid), injuries.get(pid), team)

    def labels(team: str, group: str, pid: str) -> Tuple[List[str], List[str]]:
        now = held.get((team, group, pid), [])
        before = prev.get((team, group, pid), [])
        return now, [l for l in now if l not in before]

    # Every sort below ends on the player id: DuckDB returns rows in no fixed order, so exact ties
    # would otherwise reshuffle the board between rebuilds with the same data.
    def by_share(st: Dict) -> Tuple[float, float]:
        """Sort key for targets: share over the games he was active for, once there's a sample;
        raw count otherwise. A receiver back from injury or newly traded isn't buried under season totals."""
        sampled = st["active_games"] >= SAMPLE_GAMES and st["targets"] >= SAMPLE_TARGETS
        return -(st["share"] if sampled else 0.0), -st["targets"]

    def board(team: str, listed: Optional[str]) -> Dict:
        s = stats.get((week, team), {"targets": {}, "backs": {}, "qbs": {}})
        rec, pts = team_record(team)
        ctx = team_ctx.get(team, {})

        qbs = s["qbs"]
        last = last_qb.get(team)
        starter = our_starter(qbs, last, lambda p: out_for(p, team), recently_out, team not in pending,
                              lambda p: was_starter(p, team))
        # Two more opinions, then the vote (see pick_qb).
        if listed and out_for(listed, team):
            listed = None
        depth = next((pid for pid in depth_qbs.get(team, []) if not out_for(pid, team)), None)
        starter, pick = pick_qb(starter, listed, depth, team not in pending)
        qb = None
        if starter:
            now, new = labels(team, "qbs", starter)
            alt = {**person(pick[0]), "why": pick[1]} if pick else None
            qb = {**person(starter), "stats": qbs.get(starter, NO_QB_STATS), "labels": now, "new": new,
                  "changed": last is not None and starter != last,
                  "returning": last is not None and starter != last and starter in recently_out,
                  "listed": starter not in qbs,
                  "alt": {k: alt[k] for k in ("id", "name", "jersey", "why")} if alt else None}

        targets = []
        for pid in sorted(s["targets"], key=lambda p: (*by_share(s["targets"][p]), p)):
            st = s["targets"][pid]
            if off_board(pid, team) or positions.get(pid) not in ("WR", "TE"):
                continue
            now, new = labels(team, "targets", pid)
            extra = ["on_the_rise"] if on_the_rise(st) and "go_to" not in now else []
            targets.append({**person(pid), "stats": st, "labels": now + extra, "new": new + extra})
            if len(targets) == 4:
                break
        # One go-to guy per team: a second one with the label steps down for the leading one.
        for t in targets[1:]:
            if "go_to" in t["labels"] and "go_to" in targets[0]["labels"]:
                t["labels"] = [l for l in t["labels"] if l != "go_to"]
                t["new"] = [l for l in t["new"] if l != "go_to"]

        backs = []
        for pid in sorted(s["backs"], key=lambda p: (-s["backs"][p]["carries"], p)):
            if off_board(pid, team):
                continue
            now, new = labels(team, "backs", pid)
            backs.append({**person(pid), "stats": s["backs"][pid], "labels": now, "new": new})
        top_share = max((b["stats"]["rb_share"] for b in backs), default=0)
        backs = [b for i, b in enumerate(backs) if i < 2 or b["labels"]][:3]
        backfield = "workhorse" if backs and "workhorse" in backs[0]["labels"] else "committee" if top_share < 0.5 else "lead"

        # Who's out, offense and defense (shown per team, below the boards).
        n_games = len([g for g in played if team in (g["home_team"], g["away_team"])])

        def regular(pid: str) -> bool:
            return (snaps.get(pid, 0) >= REGULAR_BAR and snap_games.get(pid, 0) >= min(2, n_games)) \
                or (pid, team) in off_last_season

        lw = last_week.get(team)
        # Who's out lists an offensive player who missed the last game if he was on that game's
        # injury report or is a regular: inactive without either is a backup not dressed. (The
        # defense's list holds only regulars anyway.)
        missed_off = {(p, w) for p, w in missed if w == lw and ((p, w) in reported or regular(p))}
        # Hurt in the last game: regulars only, like the replay behind the rate.
        hurt_off = {(p, w) for p, w in hurt if w == lw and regular(p)}
        candidates = set(injuries) | {p for p, r in roster.items() if r.get("status") == "RES"} \
            | {p for p, _ in missed_off} | {p for p, _ in hurt_off}
        out = offense_out(team, candidates, roster, injuries, s, snaps, last_played, last_week.get(team),
                          held, targets, backs, person, off_last_season, team in pending, missed_off, hurt_off)
        def_out = defense_out(team, season, regulars, defense, def_report, team in pending, missed,
                              last_week.get(team), person, hurt)

        return {
            "team": team, "record": rec, "ppg": round(pts, 1), "ppg_rank": ppg_rank.get(team),
            "epa_rank": ctx.get("epa_rank"), "early_pass": ctx.get("early_pass"),
            "early_pass_rank": ctx.get("early_pass_rank"), "teams": ctx.get("teams"),
            "games": len([g for g in played if team in (g["home_team"], g["away_team"])]),
            "qb": qb, "targets": targets, "backs": backs, "backfield": backfield, "out": out, "def_out": def_out,
            "report_pending": team in pending,
        }

    # When nflverse last updated the injury file: the board shows it while a report is missing.
    as_of = datetime.fromtimestamp(injuries_file.stat().st_mtime, timezone.utc).isoformat(timespec="minutes") \
        if injuries_file else None
    result = {"season": season, "week": week, "injuries_as_of": as_of, "games": []}
    for g in games:
        imp = implied_scores(g["spread_line"], g["total_line"])
        result["games"].append({
            "game_id": g["game_id"], "game_type": g["game_type"], "gameday": str(g["gameday"]),
            "weekday": g["weekday"], "gametime": g["gametime"],
            "away": g["away_team"], "home": g["home_team"], "neutral": g["location"] == "Neutral",
            "away_score": g["away_score"], "home_score": g["home_score"],
            "spread": g["spread_line"], "total": g["total_line"],
            "implied": {"home": imp[0], "away": imp[1]} if imp else None,
            "home_win_prob": win_prob(g["home_moneyline"], g["away_moneyline"]),
            "div_game": bool(g["div_game"]), "roof": g["roof"], "temp": g["temp"], "wind": g["wind"],
            "stadium": g["stadium"], "away_coach": g["away_coach"], "home_coach": g["home_coach"],
            "away_rest": g["away_rest"], "home_rest": g["home_rest"],
            "boards": {"away": board(g["away_team"], g.get("away_qb_id")),
                       "home": board(g["home_team"], g.get("home_qb_id"))},
        })
    (out_dir / "matchups.json").write_text(json.dumps(result, separators=(",", ":"), default=_num))
    return result


def _num(v):
    """JSON fallback: numpy-free DuckDB values (Decimal, dates)."""
    try:
        return float(v)
    except (TypeError, ValueError):
        return str(v)
