# NFL Scout: design notes

Why the app works the way it does; how to run it is in the [README](README.md). Game day is a snapshot of the coming week, with no past-week boards; the DC and OC helpers query every season since 2022.

## Data

All data comes from the `nflverse/nflverse-data` GitHub releases:

| Source                                         | Gives us                                                                                                         |
| ---------------------------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `pbp/play_by_play_{season}`                    | down, distance, yardline, score, pass/run, air yards, run gap, receiver, EPA, success, win probability           |
| `pbp_participation/pbp_participation_{season}` | personnel, formation, box, pass rushers, pressure, coverage and man/zone (2023+), routes; no current-season file |
| `ftn_charting/ftn_charting_{season}`           | box, blitzers, rushers, play action, screen, RPO, motion; a game or so behind                                    |
| `schedules`                                    | games, lines and listed starting QBs                                                                             |
| `teams`                                        | names, logos and colors                                                                                          |
| `weekly_rosters`                               | jersey numbers, positions and roster status (active, injured reserve)                                            |
| `injuries`                                     | injury reports: game status and practice participation                                                           |
| `snap_counts` (this and last season)           | offensive and defensive snap shares: who's a regular, who's out by snaps                                         |
| `depth_charts`                                 | daily depth charts: the third opinion on the starting QB                                                         |

- **We mirror it.** GitHub release downloads have no CORS headers, so the browser can't read them; the pipeline writes slim parquet and JSON files into the site.
- **When nflverse updates.** Play-by-play after each game window (the last at 00:30 Eastern, after the night game) and daily at 05:00 Eastern in season. Injury reports, rosters and depth charts daily at 07:00 UTC, sometimes again in the afternoon; Friday's final report (afternoon Eastern) reaches the file the next morning. The injury file keeps one row per player and week, no date: each practice status overwrites the last. Next week's lines go briefly blank after Monday night (Tuesday 03:30–06:45 UTC in 2025). nflverse is a volunteer project with no SLA.
- **Gaps we've seen.** The schedule's starting-QB columns stay the pre-game listing after the game (57 games 2022–2026 list a QB who didn't start). The depth chart is slow on injuries: a hurt starter stays QB1 for days (Maye, Nov 2026). Weather and referee are filled in only after a game. A new playoff round's rows arrive over about 12 hours. The roster has no Pro Football Reference id for offensive linemen and long snappers, so their snap counts don't join to them. Participation (personnel, formation, coverage, routes, pressure) comes only after the season; coverage and targeted route exist only on dropbacks (~99% from 2023, ~89% in 2022).

## Architecture

```
GitHub Action (every push, every 6 hours)
  └─ pipeline/build.py (Python + DuckDB)
       plays:     join pbp ⟷ participation ⟷ FTN per play, derive columns
                  → plays_{season}.parquet, fourth_{season}.parquet
       Game day:  matchup.py, from this season's plays plus schedules, rosters,
                  injuries, snap counts and depth charts → matchups.json
       also:      teams.json, games.json, manifest.json (with the data-health record),
                  build_log_{season}.tsv
       sanity checks (join rates, play counts) → fail the build if off
  └─ vite build → GitHub Pages

Browser
  ├─ Game day: reads the precomputed matchups.json, no DuckDB
  └─ DC/OC helpers: DuckDB-WASM queries the parquet files; filters live in the URL
```

- **No server.** Queries run in the visitor's browser, so the build costs the same for one user or many. Finished seasons' play files (play-by-play, participation, FTN) are cached between builds.
- **Derived columns** (personnel grouping, defensive package, distance bucket, field zone, score state …) are DuckDB macros in `pipeline/derive.py`, computed once so the frontend SQL stays simple.
- **Build timing.** Four cron slots (02:50, 08:50, 14:50, 20:50 UTC, one line each so the build log names the slot), because GitHub starts scheduled runs hours late, often before nflverse's 07:00 UTC injury update, and a Thursday game can then show its report pending until kickoff. So far GitHub has run one of the four a day, at an unpredictable time. A manual run starts at once; an external trigger would be on time, at the cost of a token stored with a third party. Pushes rebuild too; the corner of every page shows when the data was built. A failed sanity check stops the deploy and the last good site stays up.
- **Data-health record.** Each build logs, also into `manifest.json`: what triggered it, missing files, played games whose plays aren't in yet, regulars whose snap counts don't join (outside the line, normally none), teams without an injury report, the last played week's injury notes found vs parsed ("Hurt last game" reads free text: none found means the wording changed), and how the QB was picked (two names, no dropbacks yet, none, outvoted by the listing and the depth chart). It changes nothing on the board; it's the record for deciding which nflverse gap needs handling.
- **Build log.** `data/build_log_{season}.tsv` on the site: one line per deployed build, with its trigger and cron line, commit, run, week, the injury file's time and the health counts, to trace build timing over weeks. The site keeps no state and builds never commit, so each build carries the log over from the live site (no loop: only pushes trigger builds), and only this season's and last season's are kept: under 1 MB, nothing to clean up. Downloads and this fetch retry a server error or timeout twice; a fetch that still fails for any reason but a missing file stops the build instead of deploying a log with its history lost. The trade-offs, accepted as Pages' quirks: the history is only as durable as the site (switch Pages off and it starts over), and a build right after another may read the log before Pages serves the new one and drop that line. GitHub's run history is the complete record (every run, failed ones too, and when GitHub created it, which measures cron delay); the log adds what nflverse had at each build.
- **Injury history.** `data/injury_history_{season}.parquet`, carried over the same way: for the board's week, each player's practice status, game status, injury and roster status, a row only when one of them changes, stamped with the build time and the injury file's time. nflverse keeps only a week's last practice status, so without it midweek practice can't be measured; it also shows how long injured-reserve moves take to reach the roster. Without an injury file or roster a build adds nothing.

## Game day

A spotting board: **someone who tunes in with seconds to spare knows who matters and what the broadcast will say about them.** Players, not team metrics; plain broadcast wording; what you'll hear, not what will happen. Rules live in `pipeline/matchup.py`, wording in `src/lib/broadcast.ts`. Numbers below are measured on past seasons; the injury rates come from `pipeline/replay/injury_rates.py`, which prints each with what a build knew when. The injury rates use the week's last practice status, which the live board only gets together with the final report; how well midweek practice predicts isn't measured yet.

### Principles

- **Usage, not efficiency.** Shares of targets, air yards and carries carry over to the next game (r = 0.56–0.82); EPA per touch doesn't (r ≈ 0.08). Labels rest on usage.
- **Active games only.** Shares count only games a player was active for: a missed game is missing data, not zero targets. "On the rise" counts healthy scratches as zero but skips injuries, so a comeback isn't a rise. Labels fire more often for players who missed games (go-to guy 74% of team-weeks, was 59%); the bars stayed put rather than take labels from healthy players.
- **QB depth is adjusted for the game**, our thumb on the scale: each throw minus what its win probability adds league-wide (about +0.8 air yards losing badly, −0.4 ahead; 2022–2025), so a QB chasing games isn't a gunslinger for it (McCord, Miami 2026). The board calls it "adjusted air yards" and explains it in the legend. Out of sample (table from 2022–2024, tested on 2025–2026) it predicts the next game better, r 0.227 → 0.251; for the other labels' stats the adjustment gained nothing.
- **Sticky labels.** Earned at one bar, kept until clearly below a lower one, so a player at the threshold doesn't flicker. The bars are in the tag legend below the boards (`ABOUT` in `broadcast.ts`), the user-facing reference; it also explains terms the lines use.

### The starting QB

Three opinions, each skipped if its QB is unavailable:

1. **Ours:** last game's QB (most dropbacks), unless a former starter is back: 60+ dropbacks this season, ruled out in the last three weeks, and he started the last game he played (Fields, who lost the job to Wilson in 2024, doesn't get it back). The exception waits for the final report (right 28% midweek, 48% after). In the playoffs, a Week 18 game where the starter rested ("Not injury related - resting player") doesn't count as last game (Wild Card 71% → 96%).
2. **nflverse's listed starter**, filled about two days before kickoff.
3. **QB1 on nflverse's daily depth chart.** It catches trades first (Cousins to Minnesota, 2026).

The numbers rebuild each source as an 08:50 UTC build would have seen it: the listing from nflverse's git history (`nfldata`, a commit about every 10 minutes), the depth chart from its daily snapshots, which start in August 2025, hence 2025 and 2026 only.

**After the final report, the board names the one two of them agree on**, else the depth chart's: right 99.1% (2025) and 98.7% (2026), against 96.7% and 96.0% for ours alone. **Before the report, ours comes first** (95.0% and 94.4%): the others lag behind injuries, and a hurt starter stays QB1 on the depth chart. A dissenting name is shown second, with its source; either name is right 99–100% after the report. The depth chart can't overrule ours and the listing when they agree (that would lose 12 to 8); it breaks their ties, fills blanks, and goes first only when all three differ.

### Targets and backfield

- **Four targets**, receivers and tight ends only, by share of the targets in the games they were active for, once they have 2 games and 8 targets; by count before that. The game's target leader is on the board (Targets or backfield) 90.7% of the time in 2025 and 88.6% in 2026, after the final report.
- **Backs** by carries (sorting by share gained 0.4 points). Two show, a third only with a label. A back appears once, in the backfield, with his receiving line too (targets, catches, receiving TD), so a back who catches passes is never also in Targets. The backfield is a workhorse, a lead back, or a committee when the top back has under half the carries.
- **Security blanket:** a tight end in Targets, or a back in the backfield, who takes 15%+ of the targets, mostly short and 18%+ on third down.
- **Sidelined before the report:** a player who missed the last game and didn't practice leaves the targets and backs (not the QB) and shows only in Who's out. This week's practice decides once his team's report is in the data (limited or full brings him back with the tag); until then last week's carries over. On last week's practice they sat 57% (2022–2025), still not practicing at the end of this week 97%, midweek unmeasured: we trade early-week precision for a board that doesn't flicker, since what matters is the day before the game. A missing report never takes anyone off.
- **One go-to guy per team:** a second receiver with the label steps down for the bigger share.
- **"New:"** (golden fill) marks a label earned since last week; "New starter" and "Back from injury" mark a QB change.

### Who's out

**Per team, below both boards**, defense and offense together under the team's color: viewers think in teams, not possessions. Defense first: it shows nowhere else, while the offense's absences partly show on the boards. Offensive linemen aren't covered, and the page says so: their snap counts don't join (see Data), and an honest gap beats a fragile name match.

- **Offense:** players with 8%+ of the targets or carries, or 40%+ of the offensive snaps (blocking tight ends barely show in touches). Without a snap this season, a regular for this team last season (half the snaps, four games) still shows, as on defense.
- **Defense:** regulars, at half the defensive snaps in the games they played for this team, over two games (one if the team has played only one). Without a snap this season, last season's share with the same team counts, so a star out since last year (Parsons) still shows; a defender traded in isn't a regular until he's played for his new team.
- **Ordered by impact:** the QB first, then usual snap share. Snap share underrates part-time stars (a lead back, an edge rusher), but position weights would be our guess.
- **Statuses:** out, injured reserve, doubtful, questionable; before the final report, "Missed last game", on offense only for a player who was on that game's injury report or is a regular (an inactive backup isn't news; an unreported starter is); and "Hurt last game" for a regular the play-by-play has hurt ("was injured during the play") with no later "has returned to the game". Such regulars sat the next game 64% of the time (2024–2025, counting those moved to injured reserve), hurt and returned 10%, not hurt 4%; return notes start in 2024. It's known from Monday, days before the first practice report, but catches only about a sixth of the regulars who miss a game after playing the last; a player on the boards gets it as a tag too. The defense's list holds only regulars anyway. "New" marks a player who played the last game. The count line counts out, injured reserve and doubtful; the rest are "in doubt".
- **Next in line** is named only for an absent go-to guy or workhorse: for anyone else, the teammate next in snaps took over only 37% of the time (chance: 33%).
- **Known gap:** a player hurt in the last game without a play-by-play note shows up only once he's on the report or injured reserve, and nflverse's roster can lag an injured-reserve move by days ("Hurt last game" covers him only until the final report). The page says so below Who's out.

### Timing

- **Which week:** the lowest week with a game not yet played. Played games show their score; the board moves on once all are final, usually Tuesday morning. The page opens on the next game, counting one as live for four hours after kickoff.
- **Before the final report** (Friday for Sunday games, Wednesday for Thursday ones), nobody has a game status, so players show "Missed last game", "Hurt last game", "Did not practice" or "Limited in practice". On the week's last practice, without the hurt tag, these catch 89% of the regulars who end up inactive; missed last game alone is a coin flip (50%). The report counts as out once any player on the team has a status, or, for a team that lists nobody, once a team playing the same day has one. Never by the calendar: nflverse's file lags the report and our build runs late (see Data and Architecture), and a failed or empty fetch has no statuses at all. Until then the page says, once per game below Who's out, that the report isn't in the data, with the injury file's time. Once a game is played, only "Out" is kept.
- **Records, points and ranks** are the regular season's, so a playoff team isn't 13-5. Neutral sites read "vs.", not "at".
- **Early season** (weeks 1–3): little usage yet, so few labels, and the board says so. Falling back to last season's usage was left out: too big for what it buys.

## DC and OC helpers

The dig-down behind Game day: the DC helper scouts an offense (situational tendencies, personnel and formation, run game, pass game, tells), the OC helper a defense (packages against your personnel, coverage, pressure, what works against them).

- **Against the rest of the league, under the same filters.** Every number sits next to the other 31 teams' in the same situation (play-weighted), and is ranked among all 32. Counting the team in its own benchmark would pull the benchmark toward it, most where it runs a big share of the plays: its signature looks. The filters (seasons, regular season or playoffs, down, distance, field zone, score, two-minute, home/away, last 4 or 8 games) apply to the league too; "last 4 games" is each team's own last four. Filters live in the URL, so every view is a shareable link.
- **Two seasons by default**, so last season's participation data fills personnel, formation and coverage while the current season has none, and the section says so. Pistol is split from shotgun only when every selected season has formation data.
- **Colors** take the point of view the section serves: tendencies above or below the league in orange and blue, the pressure profile from the defense's side, "What works against them" from your offense's (green: it works).

**Tells** are situation combinations where an offense's run/pass mix departs from the other teams':

- Combinations of personnel, alignment, down, distance and field zone, in the pairs and triples a coordinator would call out.
- A team's rate is pulled toward the other teams' by 90 plays' worth of their rate. Fitted by `pipeline/tells_backtest.py` (picked from weeks 1–9, checked on weeks 10–18): unpulled tells kept 32–45% of their gap, pulled ones 81–101% (2023–2025).
- A tell needs 12 plays and a 5-point gap after pulling; they're ranked by that gap, up to eight show, and the same tell said twice ("1st down" and "1st & 7–10", same direction) shows once.
- That's half a season predicting the next half. The default view mixes last season with this one, so **earlier seasons count half**: habits drift and coaches change. Predicting the next four weeks (2023–2025, from Weeks 5, 8 and 11), tells then kept their direction 77% of the time with a slope of 0.99, against 74% and 0.84 at full weight; better in 8 of 9 windows, and any weight from ¼ to ½ beat full. Fitting the pull on earlier seasons only changes nothing. In 2026, with no participation data yet, personnel tells come from 2025 alone.
- Rerun the backtest once a season is complete (`npm run data:backtest`).
