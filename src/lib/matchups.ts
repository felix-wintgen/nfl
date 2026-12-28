// The upcoming week's spotting boards, written by pipeline/matchup.py.
import { asset } from '$app/paths';

export interface Person {
	id: string;
	name: string;
	last: string;
	jersey: number | null;
	pos: string | null;
	rookie: boolean;
	/** Injury report status this week ("Questionable", "Doubtful" …), if listed. */
	status: string | null;
	injury: string | null;
	/** Until the team's final injury report is in the data: this week's practice and whether he missed last game. */
	practice: 'dnp' | 'limited' | null;
	missed_last: boolean;
	/** Until the final report is in the data: hurt in the last game, no return note. */
	hurt_last?: boolean;
}

export interface QbStats {
	dropbacks: number;
	attempts: number;
	completions: number;
	pass_yards: number;
	pass_td: number;
	ints: number;
	sacks: number;
	/** Adjusted for game state: each throw minus what its win probability adds league-wide. */
	adot: number;
	deep_rate: number;
	sack_rate: number;
	int_rate: number;
	run_rate: number;
	rush_yards: number;
	rush_ypg: number;
	rush_td: number;
	games: number;
}

export interface TargetStats {
	targets: number;
	share: number;
	ay_share: number;
	adot: number;
	rz_targets: number;
	rz_share: number;
	third_share: number;
	rec: number;
	rec_yards: number;
	rec_td: number;
	games: number;
	last3_share: number;
	early_share: number;
}

/** A back's carries, plus his receiving work (the same fields as a target's). */
export interface BackStats extends TargetStats {
	carries: number;
	rush_yards: number;
	rush_td: number;
	rb_share: number;
	inside5: number;
	inside5_share: number;
	rb_third_share: number;
}

export interface Player<S> extends Person {
	stats: S;
	labels: string[];
	/** Labels earned since last week's board. */
	new: string[];
}

export interface OutPlayer extends Person {
	status: string;
	target_share: number | null;
	carry_share: number | null;
	dropbacks: number | null;
	/** Share of the offensive snaps in the games he played. */
	snap_share?: number | null;
	/** Listed for his snaps alone (a blocker), not for targets or carries. */
	by_snaps?: boolean;
	/** No snap this season: listed as a regular for this team last season (snap_share is last season's). */
	last_season?: boolean;
	labels: string[];
	next?: { name: string; share: number };
	/** He played the last game: this just happened. */
	new?: boolean;
}

/** A regular on this team's defense who is out. */
export interface DefOutPlayer extends Person {
	status: string;
	/** Share of the defensive snaps in the games he played (last season's if none this season). */
	snap_share: number;
	last_played: { season: number; week: number };
	/** He played the last game: this just happened. */
	new: boolean;
}

export interface Board {
	team: string;
	record: string;
	ppg: number;
	ppg_rank: number | null;
	epa_rank: number | null;
	early_pass: number | null;
	early_pass_rank: number | null;
	teams: number | null;
	games: number;
	/** changed: someone else played QB last game; returning: he's back from an injury.
	 * listed: no dropbacks this season yet (named by nflverse's listing or depth chart; zero stats);
	 * alt: another opinion names someone else; why: "listed" (nflverse's listed starter),
	 * "depth" (QB1 on the depth chart) or "recent" (our pick from recent games, outvoted). */
	qb:
		| (Player<QbStats> & {
				changed: boolean;
				returning: boolean;
				listed?: boolean;
				alt?: {
					id: string;
					name: string;
					jersey: number | null;
					why?: 'listed' | 'depth' | 'recent';
				} | null;
		  })
		| null;
	targets: Player<TargetStats>[];
	backs: Player<BackStats>[];
	backfield: 'workhorse' | 'lead' | 'committee';
	out: OutPlayer[];
	/** This team's defense: regulars who are out, by usual snap share. */
	def_out?: DefOutPlayer[];
	/** The team's final injury report (game statuses) isn't in the data yet: see reportNote. */
	report_pending: boolean;
}

export interface Game {
	game_id: string;
	game_type: string;
	gameday: string;
	weekday: string;
	/** Kickoff, Eastern time ("20:15"). */
	gametime: string | null;
	away: string;
	home: string;
	/** Neutral site (Super Bowl, international games): "vs.", not "at". */
	neutral?: boolean;
	away_score: number | null;
	home_score: number | null;
	/** Points the home team is favored by (negative: the away team is). */
	spread: number | null;
	total: number | null;
	implied: { home: number; away: number } | null;
	home_win_prob: number | null;
	div_game: boolean;
	roof: string | null;
	temp: number | null;
	wind: number | null;
	stadium: string | null;
	away_coach: string | null;
	home_coach: string | null;
	away_rest: number | null;
	home_rest: number | null;
	boards: { away: Board; home: Board };
}

export interface Matchups {
	season: number;
	week: number;
	/** When nflverse last updated the injury file; null: no injury file in this build. */
	injuries_as_of?: string | null;
	games: Game[];
}

/** For a game whose final injury report isn't in the data: missing, never healthy. Shown once per game. */
export function reportNote(asOf: string | null | undefined): string {
	if (!asOf) return 'No injury data in this build: game statuses unknown.';
	const when = new Date(asOf).toLocaleString(undefined, {
		weekday: 'short',
		day: 'numeric',
		month: 'short',
		hour: 'numeric',
		minute: '2-digit'
	});
	return `Final injury report not in the data yet (injury data as of ${when}): instead of game statuses, tags show last game, this week's practice and who got hurt.`;
}

let cached: Promise<Matchups | null> | null = null;

/** null when there's no upcoming week (offseason) or the file is missing. */
export function loadMatchups(): Promise<Matchups | null> {
	cached ??= fetch(asset('data/matchups.json'))
		.then((r) => (r.ok ? (r.json() as Promise<Matchups>) : null))
		.catch(() => null);
	return cached;
}

/** Kickoff as a Date; gametime is Eastern time, with or without daylight saving. */
export function kickoff(g: Pick<Game, 'gameday' | 'gametime'>): Date {
	const [y, mo, d] = g.gameday.split('-').map(Number);
	const [h, mi] = (g.gametime ?? '13:00').split(':').map(Number);
	// Guess EST, then correct by the actual New York offset at that instant.
	const guess = new Date(Date.UTC(y, mo - 1, d, h + 5, mi));
	const ny = new Date(guess.toLocaleString('en-US', { timeZone: 'America/New_York' }));
	const utc = new Date(guess.toLocaleString('en-US', { timeZone: 'UTC' }));
	const offsetH = (utc.getTime() - ny.getTime()) / 3_600_000;
	return new Date(Date.UTC(y, mo - 1, d, h + offsetH, mi));
}

export const finished = (g: Game) => g.home_score !== null && g.away_score !== null;

/** The game to open by default: the next one not yet finished (in play counts), else the first. */
export function nextGame(games: Game[], now = new Date()): Game | undefined {
	const live = 4 * 3_600_000;
	return (
		games.find((g) => !finished(g) && kickoff(g).getTime() + live > now.getTime()) ??
		games.find((g) => !finished(g)) ??
		games[0]
	);
}

/** "Seattle by 3" / "pick'em", from the home team's point of view of nflverse spread_line. */
export function favorite(g: Game): { team: string; by: number } | null {
	if (g.spread === null) return null;
	if (g.spread === 0) return { team: '', by: 0 };
	return g.spread > 0 ? { team: g.home, by: g.spread } : { team: g.away, by: -g.spread };
}

export function gameFor(m: Matchups | null, team: string): Game | undefined {
	return m?.games.find((g) => g.home === team || g.away === team);
}
