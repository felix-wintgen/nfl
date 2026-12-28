from __future__ import annotations

from datetime import date

import duckdb
import pytest

from matchup import (
    BACK_RULES,
    Availability,
    QB_RULES,
    TARGET_RULES,
    apply_rules,
    defense_out,
    defense_regulars,
    GAME_STATE_AIR_YARDS,
    hurt_last,
    injury_notes,
    implied_scores,
    load_reports,
    offense_out,
    on_the_rise,
    our_starter,
    pick_qb,
    player_stats,
    practice,
    record,
    pending_teams,
    sidelined,
    replay,
    unavailable,
    usage,
    win_prob,
)


def target(**kw):
    s = dict(pos="WR", targets=40, share=0.1, ay_share=0.1, adot=8.0, rz_targets=0, rz_share=0.0,
             third_share=0.1, games=6, last3_share=0.1, early_share=0.1)
    s.update(kw)
    return s


def test_label_is_earned_at_the_enter_bar():
    assert apply_rules(TARGET_RULES, target(share=0.26), []) == ["go_to"]
    assert apply_rules(TARGET_RULES, target(share=0.24), []) == []


def test_held_label_stays_until_clearly_below():
    # 23%: not enough to earn it, enough to keep it.
    assert apply_rules(TARGET_RULES, target(share=0.23), ["go_to"]) == ["go_to"]
    assert apply_rules(TARGET_RULES, target(share=0.20), ["go_to"]) == []


def test_too_few_targets_earn_nothing():
    assert apply_rules(TARGET_RULES, target(targets=10, share=0.5), []) == []


def test_security_blanket_is_for_tight_ends_in_targets_and_backs_in_the_backfield():
    s = dict(share=0.18, adot=5.0, third_share=0.25)
    assert "security_blanket" in apply_rules(TARGET_RULES, target(pos="TE", **s), [])
    assert "security_blanket" not in apply_rules(TARGET_RULES, target(pos="WR", **s), [])
    assert "security_blanket" not in apply_rules(TARGET_RULES, target(pos="RB", **s), [])  # a back's line
    back = dict(carries=0, rb_share=0.0, inside5=0, inside5_share=0.0, targets=40, rb_third_share=0.0, **s)
    assert apply_rules(BACK_RULES, back, []) == ["security_blanket"]


def test_backfield_and_qb_rules():
    back = dict(carries=90, rb_share=0.8, inside5=2, inside5_share=0.3, targets=5, rb_third_share=0.2,
                share=0.0, adot=0.0, third_share=0.0)
    assert apply_rules(BACK_RULES, back, []) == ["workhorse"]
    qb = dict(attempts=200, dropbacks=230, adot=9.5, run_rate=0.03, rush_ypg=5, sack_rate=0.05, int_rate=0.01)
    assert apply_rules(QB_RULES, qb, []) == ["gunslinger", "careful"]


def test_on_the_rise_needs_a_real_jump():
    assert on_the_rise(target(last3_share=0.24, early_share=0.12))
    assert not on_the_rise(target(last3_share=0.24, early_share=0.20))
    assert not on_the_rise(target(last3_share=0.15, early_share=0.02))
    assert not on_the_rise(target(games=3, last3_share=0.3, early_share=0.0))


def test_replay_keeps_labels_and_reports_last_weeks():
    weekly = {4: 0.27, 5: 0.23, 6: 0.22, 7: 0.19}
    stats = {(w, "SEA"): {"targets": {"p1": target(share=s)}, "backs": {}, "qbs": {}} for w, s in weekly.items()}
    held, prev = replay(stats, 6)
    assert held[("SEA", "targets", "p1")] == ["go_to"]  # earned in week 4, held through 6
    assert prev[("SEA", "targets", "p1")] == ["go_to"]
    held, prev = replay(stats, 7)
    assert held[("SEA", "targets", "p1")] == []
    assert prev[("SEA", "targets", "p1")] == ["go_to"]


def test_replay_never_holds_a_label_it_never_earned():
    stats = {(w, "SEA"): {"targets": {"p1": target(share=0.23)}, "backs": {}, "qbs": {}} for w in (4, 5)}
    held, _ = replay(stats, 5)
    assert held[("SEA", "targets", "p1")] == []


def usage_for(per_week):
    """Usage tables for one team; per_week maps week -> {player: targets}, 10 team targets a week.
    Stats are as of the week after the last."""
    w = max(per_week) + 1
    weeks = sorted(per_week)
    recent = weeks[-3:]
    per_game, season = [], {}
    for wk, players in per_week.items():
        rows = {**players, "filler": 10 - sum(players.values())}
        for pid, n in rows.items():
            per_game.append(dict(team="LA", week=wk, id=pid, targets=n, ay=8 * n, rz_targets=0,
                                 third_targets=0, carries=0, inside5=0))
            t = season.setdefault(pid, dict(targets=0, t3=0))
            t["targets"] += n
            t["t3"] += n if wk in recent else 0
    target = [dict(w=w, team="LA", id=pid, targets=t["targets"], ay=8 * t["targets"], rz_targets=0,
                   third_targets=0, rec=0, rec_yards=0, rec_td=0, games=len(weeks), t3=t["t3"])
              for pid, t in season.items() if t["targets"]]
    return dict(target=target, rush=[], qb=[], games=[dict(w=w, team="LA", games=len(weeks))],
                per_game=[r for r in per_game if r["targets"]]), w


def test_shares_count_only_games_he_was_active_for():
    # Out in weeks 2 and 3 (injured); 5 of the team's 10 targets in each game he played.
    u, w = usage_for({1: {"p": 5}, 2: {}, 3: {}, 4: {"p": 5}})
    avail = Availability(active={("p", "LA", wk) for wk in (1, 4)}, hurt={("p", 2), ("p", 3)})
    assert player_stats(u, {}, avail)[(w, "LA")]["targets"]["p"]["share"] == pytest.approx(0.5)
    assert player_stats(u, {})[(w, "LA")]["targets"]["p"]["share"] == pytest.approx(0.25)  # every game


def test_no_rise_from_coming_back_from_injury():
    # Same role all season, but out injured in weeks 2 and 3.
    u, w = usage_for({1: {"p": 3}, 2: {}, 3: {}, 4: {"p": 3}, 5: {"p": 3}, 6: {"p": 3}})
    active = {("p", "LA", wk) for wk in (1, 4, 5, 6)}
    hurt = Availability(active, hurt={("p", 2), ("p", 3)})
    assert not on_the_rise(player_stats(u, {}, hurt)[(w, "LA")]["targets"]["p"])
    # A healthy scratch is different: he wasn't in the plan, now he is.
    scratch = Availability(active, hurt=set())
    assert on_the_rise(player_stats(u, {}, scratch)[(w, "LA")]["targets"]["p"])


def test_a_receiving_back_keeps_his_receiving_line_without_carries():
    # Targeted twice, never ran: still a back, with his targets on his backfield line.
    u, w = usage_for({1: {"p": 5}, 2: {"p": 5}})
    back = player_stats(u, {"p": "RB"})[(w, "LA")]["backs"]["p"]
    assert back["carries"] == 0
    assert back["targets"] == 10
    assert back["rec_td"] == 0


SUN, MON = date(2026, 12, 13), date(2026, 12, 14)
WEEK_14 = {"CHI": SUN, "MIA": SUN, "CIN": SUN, "BUF": SUN, "PIT": MON, "JAX": MON}


@pytest.mark.parametrize("with_status, pending", [
    # Friday's report is in: CIN lists nobody, so his day's reports say he's clean.
    ({"CHI", "MIA", "BUF", "PIT"}, set()),
    # Sunday's reports are in, Monday's aren't.
    ({"CHI", "MIA", "BUF"}, {"PIT", "JAX"}),
    # The file lags the report (Week 14 2026, built Saturday 01:56 UTC), or the fetch failed or
    # came back empty: no statuses anywhere is unknown, never healthy, however close the game is.
    (set(), set(WEEK_14)),
])
def test_final_report_is_in_the_data_or_pending(with_status, pending):
    assert pending_teams(WEEK_14, with_status) == pending


def test_opponents_are_pending_together():
    """The page shows one injury note per game: that holds only while both teams of a game are
    always pending together, which deciding by game day guarantees."""
    from itertools import combinations
    games = [("CHI", "MIA"), ("CIN", "BUF"), ("PIT", "JAX")]
    for n in range(len(WEEK_14) + 1):
        for with_status in combinations(WEEK_14, n):
            pending = pending_teams(WEEK_14, set(with_status))
            assert all((a in pending) == (b in pending) for a, b in games), with_status


def injury_file(tmp_path, rows):
    cols = "season, week, team, gsis_id, position, full_name, report_status, report_primary_injury, practice_status"
    con = duckdb.connect()
    con.execute(f"CREATE TABLE inj AS SELECT * FROM (VALUES {', '.join(map(str, rows))}) t({cols})"
                if rows else f"CREATE TABLE inj ({', '.join(c + (' INTEGER' if c in ('season', 'week') else ' VARCHAR') for c in cols.split(', '))})")
    path = tmp_path / "injuries.parquet"
    con.execute(f"COPY inj TO '{path}' (FORMAT parquet)")
    return con, path


def test_out_but_not_on_injured_reserve_is_out(tmp_path):
    """Colston Loveland, Week 14 2026: ruled out with a sprained MCL, still ACT on the roster
    and TE1 on the depth chart. The game status decides."""
    con, inj = injury_file(tmp_path, [
        (2026, 14, "CHI", "te1", "TE", "Tight End", "Out", "Knee", "Did Not Participate In Practice"),
        (2026, 14, "CHI", "rb1", "RB", "Running Back", "Questionable", "Ankle", "Limited Participation in Practice"),
        (2026, 13, "CHI", "te1", "TE", "Tight End", "Out", "Knee", "Did Not Participate In Practice"),
    ])
    roster = {p: {"team": "CHI", "status": "ACT"} for p in ("te1", "rb1", "wr1")}
    reports = load_reports(con, inj, None, 14, {})
    assert {p: r["report_status"] for p, r in reports.injuries.items()} == {"te1": "Out", "rb1": "Questionable"}
    assert pending_teams({"CHI": SUN, "MIA": SUN}, {r["team"] for r in reports.injuries.values()}) == set()
    # Off the board's targets and backs; a questionable back and a healthy starter stay.
    assert [p for p in roster if unavailable(roster[p], reports.injuries.get(p), "CHI")] == ["te1"]
    s = {"targets": {"te1": {"share": 0.2}, "wr1": {"share": 0.25}}, "backs": {"rb1": {"rb_share": 0.6}}, "qbs": {}}
    out = offense_out("CHI", set(reports.injuries), roster, reports.injuries, s, {}, {}, 13, {}, [], [], person)
    assert [(o["id"], o["status"]) for o in out] == [("te1", "Out"), ("rb1", "Questionable")]
    # Injured reserve still reads from the roster.
    assert unavailable({"team": "CHI", "status": "RES"}, None, "CHI")


@pytest.mark.parametrize("fetch", ["failed", "empty"])
def test_no_injury_data_is_never_healthy(tmp_path, fetch):
    con, inj = injury_file(tmp_path, [])
    reports = load_reports(con, None if fetch == "failed" else inj, None, 14, {})
    assert reports.injuries == {} and reports.def_report == {}
    # Every team stays pending: the board shows last game and practice, and says the report is missing.
    assert pending_teams(WEEK_14, {r["team"] for r in reports.injuries.values()}) == set(WEEK_14)


def test_practice_status():
    assert practice("Did Not Participate In Practice") == "dnp"
    assert practice("Limited Participation in Practice") == "limited"
    assert practice("Full Participation in Practice") is None
    assert practice(None) is None


@pytest.mark.parametrize("spread, total, expected", [
    (3.0, 46.5, (24.8, 21.8)),
    (-7.0, 44.0, (18.5, 25.5)),
    (None, 44.0, None),
])
def test_implied_scores(spread, total, expected):
    assert implied_scores(spread, total) == expected


def test_win_prob_removes_the_margin():
    assert win_prob(-150, 130) == pytest.approx(0.58, abs=0.01)
    assert win_prob(-110, -110) == 0.5
    assert win_prob(None, 120) is None


def test_record():
    assert record([(24, 17), (10, 13), (20, 20)]) == "1-1-1"
    assert record([(24, 17)]) == "1-0"
    assert record([]) == "0-0"


def test_defense_regulars_count_snaps_for_the_team_only(tmp_path):
    import duckdb
    con = duckdb.connect()
    roster, now, before = tmp_path / "roster.parquet", tmp_path / "now.parquet", tmp_path / "before.parquet"
    con.execute(f"""COPY (SELECT * FROM (VALUES ('pa', 'A'), ('pb', 'B'), ('pc', 'C'), ('pd', 'D'), ('pe', 'E'), ('pf', 'F'))
                    t(pfr_id, gsis_id)) TO '{roster}' (FORMAT parquet)""")
    snaps = """SELECT * FROM (VALUES {}) t(season, game_type, week, game_id, pfr_player_id, team, defense_snaps, defense_pct)"""
    rows = []
    for w in (1, 2, 3):
        rows += [f"(2026, 'REG', {w}, 'g{w}', 'pa', 'DET', 60, 0.9)", f"(2026, 'REG', {w}, 'g{w}', 'pb', 'DET', 20, 0.3)",
                 f"(2026, 'REG', {w}, 'j{w}', 'zz', 'JAX', 60, 0.9)"]  # Jacksonville has played three games
    rows += ["(2026, 'REG', 1, 'g1', 'pe', 'ATL', 60, 0.9)", "(2026, 'REG', 2, 'g2', 'pe', 'ATL', 60, 0.9)",
             "(2026, 'REG', 3, 'g3', 'pe', 'JAX', 60, 0.9)",  # traded: one game for Jacksonville
             "(2026, 'REG', 3, 'g3', 'pf', 'DET', 60, 0.9)"]  # one game: not yet a regular
    con.execute(f"COPY ({snaps.format(', '.join(rows))}) TO '{now}' (FORMAT parquet)")
    prev = ", ".join([f"(2025, 'REG', {w}, 'x{w}', 'pb', 'DET', 60, 0.9)" for w in range(1, 7)]
                     + [f"(2025, 'REG', {w}, 'x{w}', 'pc', 'GB', 50, 0.8)" for w in range(1, 7)]
                     + [f"(2025, 'REG', {w}, 'x{w}', 'pd', 'GB', 50, 0.8)" for w in range(1, 3)])
    con.execute(f"COPY ({snaps.format(prev)}) TO '{before}' (FORMAT parquet)")
    regs = defense_regulars(con, now, before, roster, 2026, 4)
    # A: a starter. B: part-time this season, last season doesn't count. C: out since last season.
    # D: too few games last season. E: a regular for Atlanta, not yet for Jacksonville. F: one game.
    assert set(regs) == {("A", "DET"), ("C", "GB"), ("E", "ATL")}
    assert regs[("C", "GB")]["season"] == 2025


@pytest.mark.parametrize("ours, listed, depth, report_out, first, second", [
    # After the final report: two of three agree.
    ("A", "B", "B", True, "B", ("A", "recent")),   # the listing and the depth chart outvote us
    ("A", "A", "B", True, "A", ("B", "depth")),
    ("A", "A", "A", True, "A", None),
    ("A", "B", "C", True, "C", ("A", "recent")),   # no two agree: the depth chart's
    ("A", None, "B", True, "B", ("A", "recent")),
    (None, None, "C", True, "C", None),            # fills a blank (a QB without dropbacks)
    # Before the report: ours, with the listing as the second name; the depth chart only fills blanks.
    ("A", "B", "C", False, "A", ("B", "listed")),
    ("A", None, "C", False, "A", None),
    (None, "B", "C", False, "B", None),
    (None, None, "C", False, "C", None),
    (None, None, None, True, None, None),
])
def test_pick_qb(ours, listed, depth, report_out, first, second):
    assert pick_qb(ours, listed, depth, report_out) == (first, second)


def person(pid):
    return {"id": pid, "name": pid}


def test_defense_out_statuses_new_and_order():
    regs = {(p, "DET"): {"share": sh, "season": 2026, "week": wk, "team": "DET"}
            for p, sh, wk in [("out", 0.9, 8), ("hurt_last", 0.8, 10), ("ir", 0.95, 2), ("missed", 0.7, 9), ("fine", 0.9, 10)]}
    regs[("traded", "ATL")] = {"share": 0.9, "season": 2026, "week": 9, "team": "ATL"}
    defense = {p: {"team": "DET", "status": "ACT", "position": "DB"} for p in ("out", "hurt_last", "missed", "fine")}
    defense["ir"] = {"team": "DET", "status": "RES", "position": "LB", "depth_chart_position": "MLB"}
    defense["traded"] = {"team": "DET", "status": "ACT", "position": "DB"}
    report = {"out": {"report_status": "Out", "report_primary_injury": "Hip"},
              "hurt_last": {"report_status": "Doubtful", "report_primary_injury": "Knee"}}
    missed = {("missed", 10), ("traded", 10)}
    kw = dict(team="DET", season=2026, regulars=regs, defense=defense, report=report, missed=missed,
              last_wk=10, person=person)
    pending = defense_out(pending=True, **kw)
    assert [(o["id"], o["status"], o["new"]) for o in pending] == [
        ("ir", "Injured reserve", False), ("out", "Out", False),
        ("hurt_last", "Doubtful", True), ("missed", "Missed last game", False)]
    assert pending[0]["pos"] == "MLB"  # depth-chart position, finer than the roster's
    # After the report, "missed last game" no longer stands in for a status; a traded-in
    # defender is never Detroit's regular on Atlanta's snaps.
    assert [o["id"] for o in defense_out(pending=False, **kw)] == ["ir", "out", "hurt_last"]


DNP, LTD, FULL = "Did Not Participate In Practice", "Limited Participation in Practice", "Full Participation in Practice"


@pytest.mark.parametrize("missed, reported, now, last, off", [
    # Loveland, Monday: missed the last game, sat out practice at the end of last week, no report yet.
    (True, False, None, DNP, True),
    # His team's report is in: this week decides.
    (True, True, DNP, DNP, True),
    (True, True, LTD, DNP, False),   # back, with the "Limited in practice" tag
    (True, True, FULL, DNP, False),
    (True, True, None, DNP, False),  # not listed on a report that's in: he practiced
    # Data gaps never take a player off: no practice known, last week or this.
    (True, False, None, None, False),
    (True, False, None, LTD, False),
    # Didn't miss the last game: practice alone doesn't take him off.
    (False, True, DNP, DNP, False),
])
def test_sidelined_weights_toward_last_week_until_this_weeks_practice(missed, reported, now, last, off):
    assert sidelined(missed, reported, now, last) is off


def test_hurt_last_game_until_the_final_report():
    """Bush (Chicago, Dec 2026): hurt in the last game, then on injured reserve, but the roster still
    had him active and IR players have no report row. Before the final report he shows; once the
    team's report is in, the tag goes with it, row or no row."""
    regs = {("bush", "CHI"): {"share": 0.9, "season": 2026, "week": 14, "team": "CHI"}}
    defense = {"bush": {"team": "CHI", "status": "ACT", "position": "LB"}}
    kw = dict(team="CHI", season=2026, regulars=regs, defense=defense, report={}, missed=set(),
              last_wk=14, person=person, hurt={("bush", 14)})
    assert [(o["id"], o["status"]) for o in defense_out(pending=True, **kw)] == [("bush", "Hurt last game")]
    assert defense_out(pending=False, **kw) == []
    # Once the roster catches up, injured reserve takes over, report or not.
    defense["bush"]["status"] = "RES"
    assert [o["status"] for o in defense_out(pending=False, **kw)] == ["Injured reserve"]
    # Hurt in an earlier game doesn't count.
    defense["bush"]["status"] = "ACT"
    assert defense_out(pending=True, **{**kw, "hurt": {("bush", 13)}}) == []

    s = {"targets": {"wr": {"share": 0.2}}, "backs": {}, "qbs": {}}
    roster = {"wr": {"team": "CHI", "status": "ACT"}}
    args = ("CHI", {"wr"}, roster, {}, s, {}, {}, 14, {}, [], [], person, {})
    assert [o["status"] for o in offense_out(*args, pending=True, hurt={("wr", 14)})] == ["Hurt last game"]
    assert offense_out(*args, pending=False, hurt={("wr", 14)}) == []
    # Missed the last game says more than hurt in it (he can't be both, but the order is the rule).
    assert [o["status"] for o in offense_out(*args, pending=True, missed={("wr", 14)}, hurt={("wr", 14)})] \
        == ["Missed last game"]


def test_hurt_last_reads_the_play_by_play(tmp_path):
    con = duckdb.connect()
    plays = [  # week, game, play, desc
        (14, "g14", 10, "(Shotgun) 14-K.McCord pass short left ... CHI-12-D.Bush was injured during the play."),
        (14, "g14", 20, "30-K.Allen up the middle (21-C.Lewis). CHI-21-C.Lewis was injured during the play."),
        (14, "g14", 30, "5-J.Wright left guard ** Injury Update: CHI-21-C.Lewis has returned to the game."),
        (14, "g14", 40, "Pass incomplete. CHI-21-C.Lewis was injured during the play."),  # hurt again, not back
        (14, "g14", 50, "Run for 3 (48-D.Jackson). CHI-48-D.Jackson was injured during the play."),
        (14, "g14", 60, "** Injury Update: CHI-48-D.Jackson has returned to the game."),
        (14, "g14", 70, "Pass deep left. MIA-89-W.Kacmarek was injured during the play."),
        (14, "g14", 80, "Pass to 14-A.St. Brown for 9 yards. DET-14-A.St. Brown was injured during the play."),
        (13, "g13", 10, "Run. CHI-55-X.Old was injured during the play."),
    ]
    con.execute("CREATE TABLE p (season INTEGER, week INTEGER, game_id VARCHAR, play_id INTEGER, \"desc\" VARCHAR)")
    con.executemany("INSERT INTO p VALUES (2026, ?, ?, ?, ?)", plays)
    con.execute(f"COPY p TO '{tmp_path}/pbp.parquet' (FORMAT parquet)")
    con.execute("""CREATE TABLE r AS SELECT * FROM (VALUES
        (14, 'CHI', 12.0, 'bush'), (14, 'CHI', 21.0, 'lewis'), (14, 'CHI', 48.0, 'jackson'),
        (14, 'MIA', 89.0, 'kacmarek'), (14, 'DET', 14.0, 'stbrown'), (13, 'CHI', 55.0, 'old')) t(week, team, jersey_number, gsis_id)""")
    con.execute(f"COPY r TO '{tmp_path}/roster.parquet' (FORMAT parquet)")
    got = hurt_last(con, tmp_path / "pbp.parquet", tmp_path / "roster.parquet", 2026, {"CHI": 14, "MIA": 14, "DET": 14})
    # Bush: no return. Lewis: returned, then hurt again. Jackson: returned. Old: week 13 isn't Chicago's last game.
    # St. Brown: a name with a space.
    assert got == {("bush", 14), ("lewis", 14), ("kacmarek", 14), ("stbrown", 14)}
    # Every note found is parsed: the health record would show a gap.
    assert injury_notes(con, tmp_path / "pbp.parquet", 2026, 14) == {"found": 6, "parsed": 6}
    assert hurt_last(con, None, tmp_path / "roster.parquet", 2026, {"CHI": 14}) == set()


def test_offense_out_who_matters_and_order():
    s = {"targets": {"wr1": {"share": 0.27}, "te2": {"share": 0.05}, "wr5": {"share": 0.03}},
         "backs": {}, "qbs": {"qb": {"dropbacks": 300}}}
    roster = {p: {"team": "CHI", "status": "ACT"} for p in ("wr1", "te2", "wr5", "qb")}
    roster["te2"]["status"] = "RES"
    injuries = {"wr1": {"team": "CHI", "report_status": "Out"}, "wr5": {"team": "CHI", "report_status": "Out"},
                "qb": {"team": "CHI", "report_status": "Questionable"}}
    snaps = {"wr1": 0.9, "te2": 0.6, "wr5": 0.2, "qb": 0.5}
    held = {("CHI", "targets", "wr1"): ["go_to"]}
    targets = [{"name": "Odunze", "stats": {"share": 0.18}}]
    out = offense_out("CHI", {"wr1", "te2", "wr5", "qb"}, roster, injuries, s, snaps, {"wr1": 10}, 10,
                      held, targets, [], person)
    # wr5 doesn't matter (3% of the targets, 20% of the snaps); the questionable QB leads; te2 by snaps.
    assert [(o["id"], o["status"]) for o in out] == [("qb", "Questionable"), ("wr1", "Out"), ("te2", "Injured reserve")]
    wr1, te2 = out[1], out[2]
    assert wr1["new"] and wr1["next"] == {"name": "Odunze", "share": 0.18}
    assert te2["by_snaps"] and not te2["new"]


def test_offense_out_falls_back_to_last_season():
    s = {"targets": {}, "backs": {}, "qbs": {}}
    roster = {"rb": {"team": "ARI", "status": "RES"}, "wr": {"team": "ARI", "status": "RES"}}
    # rb: a regular for Arizona last season, no snap this season. wr: same, but for another team.
    last = {("rb", "ARI"): 0.5, ("wr", "HOU"): 0.6}
    out = offense_out("ARI", {"rb", "wr"}, roster, {}, s, {}, {}, 10, {}, [], [], person, last)
    assert [(o["id"], o["status"], o["snap_share"], o["last_season"]) for o in out] == [("rb", "Injured reserve", 0.5, True)]
    # A snap this season means this season decides: no fallback.
    assert offense_out("ARI", {"rb"}, roster, {}, s, {"rb": 0.1}, {}, 10, {}, [], [], person, last) == []


def test_offense_out_lists_missed_last_game_before_the_report():
    s = {"targets": {}, "backs": {"rb2": {"rb_share": 0.45}}, "qbs": {}}
    roster = {"rb2": {"team": "CHI", "status": "ACT"}}
    args = ("CHI", {"rb2"}, roster, {}, s, {}, {}, 9, {}, [], [], person, {})
    # Before the final report, a back who missed the last game is "in doubt", as on defense.
    out = offense_out(*args, pending=True, missed={("rb2", 9)})
    assert [(o["id"], o["status"], o["new"]) for o in out] == [("rb2", "Missed last game", False)]
    # After it, his game status (or none) decides.
    assert offense_out(*args, pending=False, missed={("rb2", 9)}) == []


def test_our_starter():
    qbs = {"vet": {"dropbacks": 300}, "backup": {"dropbacks": 80}, "rookie": {"dropbacks": 20}}
    out = set()
    pick = lambda last, recently=(), report_out=True, starter=("vet",): our_starter(
        qbs, last, lambda p: p in out, set(recently), report_out, lambda p: p in starter)
    assert pick("backup") == "backup"                       # last game's QB
    assert pick("backup", recently={"vet"}) == "vet"        # the starter is back from being ruled out
    assert pick("backup", recently={"vet"}, report_out=False) == "backup"  # but only after the final report
    assert pick("backup", recently={"vet"}, starter=()) == "backup"        # lost the job: not his again
    out.add("backup")
    assert pick("backup") == "vet"                          # last game's QB is out: the most-used available
    out.update({"vet", "rookie"})
    assert pick("backup") is None


def test_qb_depth_is_adjusted_for_game_state(tmp_path):
    """A throw while losing badly counts shallower, one while well ahead deeper: style, not score."""
    cols = ("season, week, game_id, posteam, wp, is_pass, is_sack, is_scramble, is_complete, is_int, is_td, "
            "air_yards, passer_player_id, receiver_player_id, rusher_player_id, yards_gained, epa, down, "
            "yardline_100, field_zone")
    row = "(2026, {wk}, 'g{wk}', 'MIA', {wp}, true, false, false, true, false, false, 10.0, 'qb', 'wr', NULL::VARCHAR, 10, 0.1, 1, 50, 'midfield')"
    plays = [row.format(wk=1, wp=0.05)] * 2 + [row.format(wk=2, wp=0.95)] * 2
    path = tmp_path / "plays.parquet"
    con = duckdb.connect()
    con.execute(f"COPY (SELECT * FROM (VALUES {', '.join(plays)}) t({cols})) TO '{path}' (FORMAT parquet)")
    adot = {r["w"]: r["adot"] for r in usage(con, [str(path)], 2026, 3)["qb"]}
    losing, ahead = 10 - GAME_STATE_AIR_YARDS[0], 10 - GAME_STATE_AIR_YARDS[9]
    assert adot[2] == pytest.approx(losing)            # 9.23: chasing the game made it look deeper
    assert adot[3] == pytest.approx((losing + ahead) / 2)
