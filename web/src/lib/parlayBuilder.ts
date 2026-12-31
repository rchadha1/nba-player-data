import type { SeasonGame, TonightEdges } from "@/api/client";

// The parlay rule, fixed 2026-12-01 before any results and tracked with real bets since: low
// lines the player almost always clears, one bet per game while there are enough games. Don't tune
// it without a new replay.
const MIN_GAMES = 10;
const MIN_SEASON_RATE = 0.8;
const MIN_LAST_10 = 8;
const MIN_MINUTES = 0.9;        // last 3 games' minutes vs the season average
const ASK_MIN = 81, ASK_MAX = 90, MAX_GAP = 3;   // cents
const PROPS = ["PTS", "REB", "AST", "3PT", "STL", "BLK", "PTS+REB+AST"];
/** Players who played yesterday and whose team is expected to lose by this many points or more are
 *  left out (added 2026-12-22 after Dec 21 lost on LaVine, Zion and Randle: tired teams expected to
 *  lose had 23% of these bets under 80% of usual minutes, vs 5% otherwise. Replay since Dec 2: never
 *  fewer parlays won, about one more; not proven, tracked on new nights). */
const TIRED_MARGIN = 5;
/** Players whose last game was this many days or more before tonight are left out: the first game
 *  back from an absence often comes with a minutes limit (added 2026-12-30 after CJ McCollum, out 44
 *  days, played 18 minutes and missed; first games back after 10+ days were under 80% of usual
 *  minutes 39% of the time vs 9% otherwise; judgment call, not proven, tracked on new nights). */
const RETURNING_DAYS = 10;
/** Kalshi prices a parlay below what its bets' prices multiply to; under this share, skip it. */
export const MIN_PAYOUT_SHARE = 0.95;

export interface ParlayLeg {
  team: string;
  gameId: string;      // ESPN's game id
  gameCode: string;    // the game in Kalshi's tickers, e.g. 26DEC12ATLPOR
  gameLabel: string;
  tipTime: string;
  playerId: string;
  playerName: string;
  prop: string;
  strike: number;      // 1.5 = "2+"
  hits: number;
  games: number;
  last10: number;
  bid: number;
  ask: number;
  ticker: string;
  pageUrl?: string;    // the game and stat's page on kalshi.com
  margin: number | null;   // points his team is expected to win by (negative: lose by)
  tired: boolean;      // played yesterday and his team is expected to lose by TIRED_MARGIN+
  daysOff: number | null;   // days from his last game to tonight (US Eastern)
  returning: boolean;  // daysOff is RETURNING_DAYS or more
}

/** "2026-12-20" for a tip on Dec 21, US Eastern. */
function dayBefore(tipTime: string): string {
  const day = new Date(tipTime).toLocaleDateString("en-CA", { timeZone: "America/New_York" });
  return new Date(Date.parse(`${day}T12:00:00Z`) - 86_400_000).toISOString().slice(0, 10);
}

/** Days from `lastGame` (YYYY-MM-DD) to the tip's day, US Eastern. */
function daysSince(lastGame: string, tipTime: string): number {
  const day = new Date(tipTime).toLocaleDateString("en-CA", { timeZone: "America/New_York" });
  return Math.round((Date.parse(`${day}T12:00:00Z`) - Date.parse(`${lastGame}T12:00:00Z`)) / 86_400_000);
}

/** "26DEC12ATLPOR" from KXNBAREB-26DEC12ATLPOR-… (or a saved bet's link containing it). */
export function gameCode(tickerOrUrl: string): string {
  return tickerOrUrl.match(/KXNBA[A-Z0-9]+-(\d{2}[A-Z]{3}\d{2}[A-Z]+)/)?.[1] ?? "";
}

// kalshi.com's names for teams in its combo page links, by ticker code. Only ones copied from real
// links: Kalshi's names don't follow the tickers (NYK is "ny-knicks"), so don't guess the others.
const COMBO_TEAMS: Record<string, string> = {
  ATL: "atl-hawks", BKN: "bkn-nets", BOS: "bos-celtics", CHA: "cha-hornets", CHI: "chi-bulls",
  CLE: "cle-cavaliers", DAL: "dal-mavericks", DEN: "den-nuggets", DET: "det-pistons", GSW: "gs-warriors",
  HOU: "hou-rockets", IND: "ind-pacers", LAC: "la-clippers", LAL: "la-lakers", MEM: "mem-grizzlies",
  MIA: "mia-heat", MIL: "mil-bucks", MIN: "min-timberwolves", NOP: "nop-pelicans", NYK: "ny-knicks",
  OKC: "okc-thunder", ORL: "orl-magic", PHI: "phi-76ers", PHX: "phx-suns", POR: "por-trail-blazers",
  SAC: "sac-kings", SAS: "sa-spurs", TOR: "tor-raptors", UTA: "uta-jazz", WAS: "was-wizards",
};

/** kalshi.com's combo page for the game's player props, from a game code like 26DEC18NYKWAS
 *  (away team first); undefined when either team's name isn't known yet. */
export function comboUrl(code: string): string | undefined {
  const away = COMBO_TEAMS[code.slice(7, 10)], home = COMBO_TEAMS[code.slice(10, 13)];
  return away && home ? `https://kalshi.com/combos/games/${away}-at-${home}/props` : undefined;
}

const cents = (price: number) => Math.round(price * 100);
const stat = (g: SeasonGame, prop: string) => prop.split("+").reduce((sum, k) => sum + (g[k] ?? 0), 0);
const average = (v: number[]) => v.reduce((a, b) => a + b, 0) / v.length;

/** Up to 5 bets, best first: one from each unused game, then from games in an earlier parlay, then
 *  a second bet from a game, on the other team (2026-12-13 replay: sharing a game didn't matter,
 *  but teammates hit together slightly less often). Players in an earlier parlay are left out.
 *  Bets in `keep` stay first, and the rest are filled in around them. `props` limits the stats, e.g.
 *  ["PTS"] for the points-only parlay (2026-12-21: points lines passing the rule beat their price).
 *  `skipTired` false keeps tired underdogs and returning players in, to show what the skips left out. */
export function parlayLegs(data: TonightEdges, used: { games: Set<string>; players: Set<string> }, now: number, keep: ParlayLeg[] = [],
  props: readonly string[] = PROPS, skipTired = true): ParlayLeg[] {
  const all = passingLines(data, now, props).filter((x) => !used.players.has(x.playerName) && !((x.tired || x.returning) && skipTired));
  const legs = [...keep];
  const sameGame = (x: ParlayLeg) => legs.filter((y) => y.gameCode === x.gameCode);
  const rounds = [
    (x: ParlayLeg) => !sameGame(x).length && !used.games.has(x.gameCode),
    (x: ParlayLeg) => !sameGame(x).length,
    (x: ParlayLeg) => sameGame(x).length === 1 && sameGame(x)[0].team !== x.team,
  ];
  for (const fits of rounds) for (const x of all) if (legs.length < 5 && fits(x)) legs.push(x);
  return legs;
}

/** Every line passing the rule for games not yet started, best first, tired underdogs and returning
 *  players included (flagged `tired` / `returning`). Also recorded with each parlay the card builds, for the nightly analysis. */
export function passingLines(data: TonightEdges, now: number, props: readonly string[] = PROPS): ParlayLeg[] {
  const all: ParlayLeg[] = [];
  for (const g of data.games) {
    if (Date.parse(g.tip_time) <= now) continue;
    for (const p of g.players) {
      const games = p.season_games;
      if (p.status !== "Active" || games.length < MIN_GAMES) continue;
      const home = p.team_abbr === g.home_abbr, away = p.team_abbr === g.away_abbr;
      const margin = g.home_margin == null || (!home && !away) ? null : home ? g.home_margin : -g.home_margin;
      const tired = margin != null && margin <= -TIRED_MARGIN && p.last_game === dayBefore(g.tip_time);
      const daysOff = p.last_game ? daysSince(p.last_game, g.tip_time) : null;
      const minutes = games.map((x) => x.MIN);
      if (average(minutes.slice(-3)) < MIN_MINUTES * average(minutes)) continue;
      for (const prop of props) for (const q of p.quotes[prop] ?? []) {
        const gap = cents(q.yes_ask) - cents(q.yes_bid);
        if (q.yes_bid <= 0 || cents(q.yes_ask) < ASK_MIN || cents(q.yes_ask) > ASK_MAX || gap < 0 || gap > MAX_GAP) continue;
        const hit = games.map((x) => stat(x, prop) > q.strike);
        const hits = hit.filter(Boolean).length, last10 = hit.slice(-10).filter(Boolean).length;
        if (hits / games.length < MIN_SEASON_RATE || last10 < MIN_LAST_10) continue;
        all.push({
          team: p.team_abbr, gameId: g.id, gameCode: gameCode(q.ticker), gameLabel: `${g.away_short} at ${g.home_short}`, tipTime: g.tip_time,
          playerId: p.id, playerName: p.name, prop, strike: q.strike, hits, games: games.length, last10,
          bid: q.yes_bid, ask: q.yes_ask, ticker: q.ticker, pageUrl: p.urls?.[prop], margin, tired,
          daysOff, returning: daysOff != null && daysOff >= RETURNING_DAYS,
        });
      }
    }
  }
  const text = (x: ParlayLeg) => `${x.playerName} ${x.strike + 0.5}+ ${x.prop}`;
  // Best season record, then last 10, then the smallest bid-ask gap in whole cents, then most games
  all.sort((a, b) => b.hits / b.games - a.hits / a.games || b.last10 - a.last10
    || (cents(a.ask) - cents(a.bid)) - (cents(b.ask) - cents(b.bid)) || b.games - a.games
    || (text(a) < text(b) ? -1 : 1));
  return all;
}

/** Chance every bet hits by Kalshi's own prices (bid-ask midpoints multiplied). */
export function parlayChance(legs: ParlayLeg[]): number {
  return legs.reduce((p, x) => p * (x.bid + x.ask) / 2, 1);
}

/** The least a `stake`-dollar parlay should pay back to be worth placing. */
export function minPayout(stake: number, chance: number): number {
  return Math.ceil(MIN_PAYOUT_SHARE * stake / chance * 100 - 1e-6) / 100;
}
