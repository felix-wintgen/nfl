"""Every injury rate the board quotes, recomputed, each with what a build could have known when.

    pipeline/.venv/bin/python pipeline/replay/injury_rates.py

Population: regulars (half the offensive or defensive snaps over 2+ games that season) on the active
roster, not injured reserve; "sat" means no snap in the team's game. The legend's older rates
(before Dec 2026) were measured on board players with scratch scripts;
their quotes now come from here.

As-of rules (the injury file keeps one row per player and week, no date, so a week's practice
status is its last, which arrives together with the final report):
  monday       last game and last week's practice: known before this week's first report
  end_of_week  this week's last practice: known only with the final report, never while pending
  midweek      Wednesday's or Thursday's practice: from injury_history_{season}.parquet, archived
               per build since 16 Dec 2026; not enough of it yet
"""
from __future__ import annotations

import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import build  # noqa: E402
from matchup import INJURY_NOTE, INJURY_NOTE_WHO  # noqa: E402

DNP, LTD, FULL = "Did Not Participate In Practice", "Limited Participation in Practice", "Full Participation in Practice"
SEASONS = (2022, 2023, 2024, 2025)
RETURN_NOTES = (2024, 2025)  # "has returned to the game" starts in 2024


def files(tag: str, name: str, seasons) -> str:
    return "[" + ",".join(f"'{build.download(tag, name.format(s), False)}'" for s in seasons) + "]"


def main() -> None:
    con = duckdb.connect()
    con.execute(f"""CREATE TABLE sn AS SELECT season, week, team, pfr_player_id AS pfr,
        greatest(coalesce(offense_pct, 0), coalesce(defense_pct, 0)) AS sh,
        coalesce(offense_snaps, 0) + coalesce(defense_snaps, 0) + coalesce(st_snaps, 0) AS n
        FROM read_parquet({files("snap_counts", "snap_counts_{}.parquet", SEASONS)}, union_by_name = true) WHERE game_type = 'REG'""")
    con.execute(f"""CREATE TABLE ro AS SELECT DISTINCT season, week, team, gsis_id, pfr_id, status,
        TRY_CAST(jersey_number AS INTEGER) AS jersey
        FROM read_parquet({files("weekly_rosters", "roster_weekly_{}.parquet", SEASONS)}, union_by_name = true) WHERE game_type = 'REG'""")
    con.execute(f"""CREATE TABLE inj AS SELECT season, week, gsis_id, any_value(practice_status) AS ps
        FROM read_parquet({files("injuries", "injuries_{}.parquet", SEASONS)}, union_by_name = true) WHERE game_type = 'REG' GROUP BY ALL""")
    con.execute(f"""CREATE TABLE pbp AS SELECT season, week, game_id, play_id, "desc" AS d
        FROM read_parquet({files("pbp", "play_by_play_{}.parquet", RETURN_NOTES)}, union_by_name = true) WHERE season_type = 'REG'""")
    # Every regular's team games in order: played or not, the game before, his practice then and now.
    con.execute("""CREATE TABLE g AS
        WITH tw AS (SELECT season, team, week, row_number() OVER (PARTITION BY season, team ORDER BY week) AS gi
                    FROM (SELECT DISTINCT season, team, week FROM sn)),
        reg AS (SELECT season, team, pfr FROM sn WHERE n > 0 GROUP BY ALL HAVING avg(sh) >= 0.5 AND count(*) >= 2),
        x AS (SELECT tw.*, reg.pfr, EXISTS (SELECT 1 FROM sn WHERE sn.season = tw.season AND sn.week = tw.week
                                            AND sn.pfr = reg.pfr AND sn.n > 0) AS played
              FROM tw JOIN reg USING (season, team)),
        y AS (SELECT *, lag(played) OVER w AS played_last, lag(week) OVER w AS last_week,
                     min(gi) FILTER (WHERE played) OVER (PARTITION BY season, team, pfr) AS first_gi
              FROM x WINDOW w AS (PARTITION BY season, team, pfr ORDER BY gi))
        SELECT y.*, ro.gsis_id, ro.jersey, ro.status, i.ps AS ps_now, i1.ps AS ps_last FROM y
        JOIN ro ON ro.season = y.season AND ro.week = y.week AND ro.pfr_id = y.pfr AND ro.team = y.team
        LEFT JOIN inj i ON i.season = y.season AND i.week = y.week AND i.gsis_id = ro.gsis_id
        LEFT JOIN inj i1 ON i1.season = y.season AND i1.week = y.last_week AND i1.gsis_id = ro.gsis_id
        WHERE y.gi > y.first_gi""")

    def rate(label: str, quoted: str, as_of: str, where: str, seasons=SEASONS, ir: bool = False) -> None:
        """ir: also count players on injured reserve by the end of that week (the roster file's
        week row is its last state, so a midweek board may still have them active)."""
        active = "" if ir else " AND status IN ('ACT', 'INA')"
        n, sat = con.execute(f"""SELECT count(*), avg((NOT played)::INT) FROM g
                                 WHERE season IN ({",".join(map(str, seasons))}) AND {where}{active}""").fetchone()
        print(f"  {label:58} {as_of:12} n={n:5}  sat {sat:.0%}  (quoted {quoted})")

    print("Missed the last game (regulars):")
    rate("all", "50%", "monday", "NOT played_last")
    rate("+ last week's practice: did not participate", "57%", "monday", f"NOT played_last AND ps_last = '{DNP}'")
    rate("+ this week's last practice: did not participate", "97%", "end_of_week", f"NOT played_last AND ps_now = '{DNP}'")
    rate("+ this week's last practice: limited", "46%", "end_of_week", f"NOT played_last AND ps_now = '{LTD}'")
    rate("+ this week's last practice: full", "6%", "end_of_week", f"NOT played_last AND ps_now = '{FULL}'")
    print("Any regular, by this week's last practice:")
    rate("did not participate", "68%", "end_of_week", f"ps_now = '{DNP}'")
    rate("limited", "23%", "end_of_week", f"ps_now = '{LTD}'")

    # Hurt last game: an injury note with no later return note, in the team's previous game.
    con.execute(f"""CREATE TABLE hurt AS
        WITH h AS (SELECT season, week, game_id, play_id, unnest(regexp_extract_all(d, '{INJURY_NOTE_WHO} {INJURY_NOTE}', 1)) AS who FROM pbp),
        b AS (SELECT game_id, play_id, unnest(regexp_extract_all(d, '{INJURY_NOTE_WHO} has returned to the game', 1)) AS who FROM pbp),
        l AS (SELECT season, week, game_id, who, max(play_id) AS play_id FROM h GROUP BY ALL)
        SELECT season, week, split_part(who, '-', 1) AS team, split_part(who, '-', 2)::INT AS jersey,
               EXISTS (SELECT 1 FROM b WHERE b.game_id = l.game_id AND b.who = l.who AND b.play_id > l.play_id) AS returned
        FROM l""")
    con.execute("""CREATE TABLE gh AS SELECT g.*, h.returned FROM g
        LEFT JOIN ro r1 ON r1.season = g.season AND r1.week = g.last_week AND r1.gsis_id = g.gsis_id
        LEFT JOIN hurt h ON h.season = g.season AND h.week = g.last_week AND h.team = r1.team AND h.jersey = r1.jersey""")
    con.execute("CREATE OR REPLACE TABLE g AS SELECT * FROM gh")
    print("Hurt in the last game (regulars who played it; return notes from 2024):")
    rate("hurt, no return note", "-", "monday", "played_last AND returned = false", RETURN_NOTES)
    rate("hurt, no return note, incl. moved to injured reserve", "64%", "monday", "played_last AND returned = false", RETURN_NOTES, ir=True)
    rate("hurt, returned", "10%", "monday", "played_last AND returned", RETURN_NOTES)
    rate("not hurt", "4%", "monday", "played_last AND returned IS NULL", RETURN_NOTES)

    print("Share of regulars who sat that a tag caught:")
    for label, quoted, as_of, tag, seasons in [
        ("missed last, did not practice or limited", "89%", "end_of_week",
         f"NOT played_last OR ps_now IN ('{DNP}', '{LTD}')", SEASONS),
        # Hurt can only catch a new absence: he played the last game.
        ("hurt last game, of those who played the last game", "about a sixth", "monday",
         "returned = false", RETURN_NOTES)]:
        new = " AND played_last" if "returned" in tag else ""
        n, got = con.execute(f"""SELECT count(*), avg(coalesce({tag}, false)::INT) FROM g WHERE NOT played{new}
            AND status IN ('ACT', 'INA') AND season IN ({",".join(map(str, seasons))})""").fetchone()
        print(f"  {label:58} {as_of:12} n={n:5}  caught {got:.0%}  (quoted {quoted})")

    hist = sorted(build.OUT.glob("injury_history_*.parquet"))
    snaps = con.execute(f"SELECT count(DISTINCT seen_at) FROM read_parquet({[str(h) for h in hist]})").fetchone()[0] if hist else 0
    print(f"Midweek practice: {snaps} archived builds in static/data so far; too few to measure.")


if __name__ == "__main__":
    main()
