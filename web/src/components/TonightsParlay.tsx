import { useEffect, useState } from "react";
import { api } from "@/api/client";
import type { ParlayAbsence, TonightEdges } from "@/api/client";
import { useAuth } from "@/contexts/AuthContext";
import { kalshiOrderUrl } from "@/lib/betEvaluator";
import { comboUrl, gameCode, MIN_PAYOUT_SHARE, minPayout, parlayChance, parlayLegs, passingLines } from "@/lib/parlayBuilder";
import type { ParlayLeg } from "@/lib/parlayBuilder";
import { defaultName, tickerDate } from "@/lib/parlayNames";
import { useRequireLogin } from "@/lib/requireLogin";

const STAT: Record<string, string> = {
  PTS: "Points", REB: "Rebounds", AST: "Assists", "3PT": "Threes", STL: "Steals", BLK: "Blocks", "PTS+REB+AST": "Pts+Reb+Ast",
};
const button = "shrink-0 text-xs font-semibold px-2.5 py-1 rounded border border-primary/40 text-primary hover:bg-primary hover:text-primary-foreground disabled:opacity-40 disabled:pointer-events-none transition-colors";
const field = "h-9 w-24 rounded-md border border-input bg-background px-2 text-sm";
const money = (v: number) => `$${v.toFixed(2)}`;
type Mode = "all" | "points";
/** Points only: the same rule on points lines alone, always from all of tonight's games. */
const MODE_PROPS: Record<Mode, readonly string[] | undefined> = { all: undefined, points: ["PTS"] };
const NONE = { games: [] as string[], players: [] as string[] };

/** "Without him, this hit 2 of 2 this season, 13 of 15 last season." */
function absenceRecord(a: ParlayAbsence): string {
  const parts = ([[a.this_season, "this season"], [a.last_season, "last season"]] as const)
    .filter(([r]) => r.games > 0).map(([r, label]) => `${r.hits} of ${r.games} ${label}`);
  const without = a.teammate ? "Without him" : `Against ${a.team} without him`;
  return parts.length ? `${without}, this hit ${parts.join(", ")}.` : `No games ${a.teammate ? "" : `against ${a.team} `}without him to compare.`;
}

/** The contract a saved bet's Kalshi link opens. */
const savedTicker = (url: string | null) => url?.match(/op_market_ticker=([^&]+)/)?.[1] ?? "";

/** Whether any of the game's Kalshi tickers has a game code that passes `test`. */
const inGame = (g: TonightEdges["games"][number], test: (code: string) => boolean) =>
  g.players.some((p) => Object.values(p.quotes).some((l) => l.some((q) => test(gameCode(q.ticker)))));

/** Builds a 3- or 5-bet parlay from tonight's games with the fixed rule in parlayBuilder.ts. */
export function TonightsParlay() {
  const { session } = useAuth();
  const requireLogin = useRequireLogin();
  const [data, setData] = useState<TonightEdges | null>(null);
  const [builtAt, setBuiltAt] = useState(0);
  const [best, setBest] = useState<ParlayLeg[]>([]);          // up to 5 bets, best first
  const [swapped, setSwapped] = useState(false);
  const [used, setUsed] = useState({ games: new Set<string>(), players: new Set<string>() });   // already in a parlay, or swapped out
  const [saved, setSaved] = useState<Record<string, string[]>>({});   // the user's parlays: name -> tickers
  const [size, setSize] = useState<3 | 5>(3);
  const [mode, setMode] = useState<Mode>("all");
  const [inSaved, setInSaved] = useState(NONE);   // tonight's games and players in the user's saved parlays
  const [stake, setStake] = useState("10");
  const [payout, setPayout] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [absences, setAbsences] = useState<Record<string, ParlayAbsence[]>>({});   // by ticker
  const [absenceError, setAbsenceError] = useState(false);

  /** Picks the bets from `edges`, avoiding `previous` and, for the all-props parlay, `saved` too. */
  function choose(edges: TonightEdges, previous: typeof NONE, saved: typeof NONE, m: Mode, now: number) {
    const avoid = m === "points" ? NONE : saved;
    const taken = { games: new Set([...previous.games, ...avoid.games]), players: new Set([...previous.players, ...avoid.players]) };
    setUsed(taken);
    setBest(edges.status === "ok" ? parlayLegs(edges, taken, now, [], MODE_PROPS[m]) : []);
    setSwapped(false);
    setPayout("");
  }

  /** Switches between all props and points only, from the prices already loaded (no new request). */
  function switchMode(m: Mode) {
    setMode(m);
    setError("");
    if (data) choose(data, NONE, inSaved, m, Date.now());
  }

  /** Fresh prices, avoiding what's in `previous` and in every parlay the user already saved
   *  (unless `reuse`: the first choice again, e.g. to save its other size). */
  async function build(previous = NONE, reuse = false) {
    setLoading(true);
    setError("");
    try {
      const [edges, picks] = await Promise.all([api.getTonightEdges(), session ? api.listPicks() : []]);
      const inParlays = picks.filter((p) => p.parlay);
      const tonight = inParlays.map((p) => ({ game: gameCode(p.kalshi_url ?? ""), player: p.player_name }))
        .filter((p) => edges.games.some((g) => inGame(g, (code) => code === p.game)));
      const saved = { games: tonight.map((p) => p.game), players: tonight.map((p) => p.player) };
      const now = Date.now();
      setInSaved(saved);
      choose(edges, previous, reuse ? NONE : saved, mode, now);
      const parlays: Record<string, string[]> = {};
      for (const p of inParlays) (parlays[p.parlay!] ??= []).push(savedTicker(p.kalshi_url));
      setSaved(parlays);
      setData(edges);
      setBuiltAt(now);
    } catch {
      setError("Couldn't build a parlay. Try again in a few minutes.");
    } finally {
      setLoading(false);
    }
  }

  const legs = best.slice(0, best.length >= size ? size : 3);
  const second = used.games.size > 0;
  const shared = new Set(legs.map((x) => x.gameCode)).size < legs.length;
  const chance = parlayChance(legs);
  const inBoth = (name: string) => legs.filter((x) => saved[name].includes(x.ticker)).length;
  const savedAs = Object.keys(saved).find((n) => saved[n].length === legs.length && inBoth(n) === legs.length);
  const overlaps = savedAs ? [] : Object.keys(saved).filter(inBoth);
  const legKey = legs.map((x) => x.ticker).join(",");
  // Build another leaves out the bets shown, but when they overlap a saved parlay (e.g. the 5-bet
  // version of a saved 3), only the saved ones: the rest weren't placed (2026-12-23)
  const another = overlaps.length ? legs.filter((x) => overlaps.some((n) => saved[n].includes(x.ticker))) : legs;
  // Bets the rule would have picked without the skips of tired underdogs and returning players
  // (shown, and kept in the notes)
  const leftOut = data?.status === "ok" && legs.length
    ? parlayLegs(data, used, builtAt, [], MODE_PROPS[mode], false).slice(0, legs.length).filter((x) => x.tired || x.returning) : [];
  const betText = (x: ParlayLeg) => `${x.playerName} ${x.strike + 0.5}+ ${x.prop}`;
  const leftTired = leftOut.filter((x) => x.tired), leftReturning = leftOut.filter((x) => !x.tired);

  // Record every suggestion (build, refresh, Build another, swap, mode switch) with all the lines
  // passing the rule right then, so the nightly analysis grades what the card showed (2026-12-27)
  useEffect(() => {
    if (!session || data?.status !== "ok" || !best.length) return;
    api.logParlaySuggestion({
      mode, swapped, used_players: [...used.players], used_games: [...used.games], suggested: best.map((x) => x.ticker),
      pool: passingLines(data, Date.now()).map((x) => ({ ...x, pageUrl: undefined })),   // undefined isn't sent
    }).catch(() => {});   // a missed record isn't worth bothering the user about
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [best]);

  // Injured starters on either team, for each bet shown (display only: the rule doesn't use them)
  useEffect(() => {
    if (!legs.length) return;
    let live = true;
    setAbsenceError(false);
    api.getParlayAbsences(legs.map((x) => ({ game_id: x.gameId, player_id: x.playerId, prop: x.prop, strike: x.strike })))
      .then((r) => live && setAbsences(Object.fromEntries(legs.map((x, i) => [x.ticker, r[i] ?? []]))))
      .catch(() => live && setAbsenceError(true));
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [legKey, builtAt]);
  const stakeValue = parseFloat(stake), payoutValue = parseFloat(payout);
  const minimum = stakeValue > 0 ? minPayout(stakeValue, chance) : null;
  const offered = minimum != null && payoutValue > stakeValue;
  const tooLow = offered && payoutValue < minimum;

  /** Replaces one bet with the next best one from another player. The other bets shown stay. */
  function swap(out: ParlayLeg) {
    const taken = { games: used.games, players: new Set([...used.players, out.playerName]) };
    const next = parlayLegs(data!, taken, Date.now(), legs.filter((x) => x !== out), MODE_PROPS[mode]);
    if (next.length < legs.length) {
      setError(`No other pick fits the rule right now, so there's nothing to swap ${out.playerName} for.`);
      return;
    }
    setError("");
    setUsed(taken);
    setBest([...legs.map((x) => (x === out ? next[legs.length - 1] : x)), ...next.slice(legs.length)]);
    setSwapped(true);
    setPayout("");
  }

  /** Saves the parlay shown to the Picks page. True when it was saved. */
  async function save(): Promise<boolean> {
    if (!requireLogin()) return false;
    setSaving(true);
    setError("");
    try {
      // Names can change after the card was built, e.g. a parlay saved in another tab
      const names = (await api.listPicks()).flatMap((p) => (p.parlay ? [p.parlay.toLowerCase()] : []));
      const name = defaultName(names, tickerDate(legs[0].ticker));
      await api.createParlay({
        name,
        picks: legs.map((x) => ({
          game_date:   tickerDate(x.ticker) ?? undefined,
          game_label:  x.gameLabel,
          player_id:   x.playerId,
          player_name: x.playerName,
          prop:        x.prop,
          line:        x.strike,
          pick:        "OVER" as const,
          notes:       `Kalshi YES ${x.prop} ${x.strike + 0.5}+ @ ${Math.round(x.ask * 100)}¢ · $${stakeValue} combo pays ${money(payoutValue)}${mode === "points" ? " · points only" : ""}${swapped ? " · swapped" : ""}${leftTired.length ? ` · tired skip left out ${leftTired.map(betText).join(", ")}` : ""}${leftReturning.length ? ` · returning skip left out ${leftReturning.map(betText).join(", ")}` : ""}`,
          kalshi_url:  x.pageUrl && kalshiOrderUrl(x.pageUrl, { ticker: x.ticker, side: "YES" }),
        })),
      });
      setSaved((all) => ({ ...all, [name]: legs.map((x) => x.ticker) }));
      return true;
    } catch {
      setError("Couldn't save this parlay. Check your Picks page before trying again, in case it was saved.");
      return false;
    } finally {
      setSaving(false);
    }
  }

  // What the next parlay leaves out: the bets shown (or, overlapping a saved parlay, its saved ones)
  const nextUsed = { games: [...used.games, ...another.map((x) => x.gameCode)], players: [...used.players, ...another.map((x) => x.playerName)] };
  // So a placed parlay isn't left unsaved when going on to the next one (2026-12-31)
  async function saveAndBuild() {
    if (await save()) await build(nextUsed);
  }

  const reuseButton = <button onClick={() => build(undefined, true)} className="underline underline-offset-2 hover:text-foreground">Use them again</button>;

  return (
    <div className="w-full max-w-xl mt-6 rounded-xl border border-border overflow-hidden bg-card">
      <div className="px-4 py-2.5 bg-muted/50 border-b flex items-center justify-between gap-2">
        <div className="flex flex-col">
          <span className="text-sm font-semibold">Tonight's Parlay</span>
          <span className="text-xs text-muted-foreground">Low lines these players almost always clear, from different games when possible</span>
        </div>
        {!loading && <button onClick={() => build()} className={button}>{data ? "Refresh" : "Build parlay"}</button>}
      </div>

      {loading && (
        <div className="px-4 py-6 flex items-center gap-3 text-sm text-muted-foreground">
          <span className="h-5 w-5 border-2 border-primary/30 border-t-primary rounded-full animate-spin" />
          Checking every game tonight…
        </div>
      )}
      {!loading && error && <p className="px-4 py-3 text-sm text-red-500">{error}</p>}
      {!loading && data?.status === "unavailable" && (
        <p className="px-4 py-3 text-sm text-yellow-700 dark:text-yellow-300">Kalshi lines unavailable — couldn't reach Kalshi. Try again in a few minutes.</p>
      )}
      {!loading && data?.status === "ok" && (
        <div className="px-4 pt-3">
          <div className="inline-flex rounded-md border border-input overflow-hidden text-xs">
            {([["all", "All props"], ["points", "Points only"]] as const).map(([m, label]) => (
              <button key={m} onClick={() => switchMode(m)} disabled={saving} aria-pressed={mode === m}
                className={`px-3 py-1.5 font-semibold transition-colors disabled:opacity-40 ${mode === m ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-muted"}`}>
                {label}
              </button>
            ))}
          </div>
        </div>
      )}
      {!loading && data?.status === "ok" && best.length < 3 && (
        <p className="px-4 py-3 text-sm text-muted-foreground">
          No parlay right now: it needs 3 {mode === "points" ? "points picks" : "picks"} that pass the rule{second && ", from players you haven't used"}, and there {best.length === 1 ? "is" : "are"} only {best.length}.
          {second && <> {reuseButton}</>}
        </p>
      )}

      {!loading && best.length >= 3 && (
        <>
          <div className="px-4 pt-3 flex items-center justify-between gap-3">
            <div className="flex rounded-md border border-input overflow-hidden text-xs shrink-0">
              {([3, 5] as const).map((n) => (
                <button key={n} onClick={() => { setSize(n); setPayout(""); }} disabled={best.length < n || saving} aria-pressed={legs.length === n}
                  className={`px-3 py-1.5 font-semibold transition-colors disabled:opacity-40 ${legs.length === n ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-muted"}`}>
                  {n} picks
                </button>
              ))}
            </div>
            <span className="text-xs text-right">
              <span className="font-semibold">{Math.round(chance * 100)}% chance</span>
              <span className="text-muted-foreground"> all {legs.length} hit, by Kalshi's prices</span>
            </span>
          </div>
          {best.length < 5 && (
            <p className="px-4 pt-2 text-xs text-muted-foreground">Only {best.length} picks fit the rule right now, so 5 isn't available. More may open up as Kalshi posts lines.</p>
          )}
          {second && (
            <p className="px-4 pt-2 text-xs text-amber-600 dark:text-amber-400">
              Second choice: this leaves out players you've already used, so the picks may be weaker. {reuseButton}
            </p>
          )}
          {shared && (
            <p className="px-4 pt-2 text-xs text-amber-600 dark:text-amber-400">
              Some of these picks share a game. Kalshi may pay less for that, so check the payout below.
            </p>
          )}

          {overlaps.map((n) => (
            <p key={n} className="px-4 pt-2 text-xs text-amber-600 dark:text-amber-400">
              {inBoth(n)} of these picks {inBoth(n) === 1 ? "is" : "are"} also in "{n}". If one misses, both parlays lose.
            </p>
          ))}
          {swapped && (
            <p className="px-4 pt-2 text-xs text-muted-foreground">You swapped a pick, so this isn't the rule's first choice. Refresh to start over.</p>
          )}
          {leftOut.length > 0 && (
            <p className="px-4 pt-2 text-xs text-muted-foreground">
              Left out: {leftOut.map((x) => `${betText(x)} (${x.tired ? `played yesterday, team expected to lose by ${Math.round(-x.margin!)}` : `first game in ${x.daysOff} days, minutes may be limited`})`).join("; ")}.
            </p>
          )}
          {absenceError && (
            <p className="px-4 pt-2 text-xs text-muted-foreground">Couldn't check tonight's injury report for these picks.</p>
          )}

          <div className="divide-y mt-2">
            {legs.map((x) => (
              <div key={x.ticker} className="px-4 py-2.5 flex items-center justify-between gap-3">
                <div className="min-w-0 flex flex-col gap-0.5">
                  <span className="text-sm font-semibold">{x.playerName} <span className="whitespace-nowrap">{x.strike + 0.5}+ {STAT[x.prop]}</span></span>
                  <span className="text-xs text-muted-foreground">
                    {x.gameLabel} · {new Date(x.tipTime).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}
                  </span>
                  <span className="text-xs text-muted-foreground">This season: {x.hits} of {x.games} · Last 10: {x.last10}</span>
                  {(absences[x.ticker] ?? []).map((a) => (
                    <span key={a.name} className="text-xs text-amber-600 dark:text-amber-400">
                      ⚠ {a.teammate ? "Teammate" : "Opposing starter"} {a.name} is {a.status === "Out" ? "out" : `listed ${a.status}`}. {absenceRecord(a)}
                    </span>
                  ))}
                </div>
                <div className="shrink-0 flex flex-col items-stretch gap-1.5 text-center">
                  {comboUrl(x.gameCode) || x.pageUrl ? (
                    // The game's combo page; teams whose combo link isn't known yet open the contract instead
                    <a href={comboUrl(x.gameCode) ?? kalshiOrderUrl(x.pageUrl!, { ticker: x.ticker, side: "YES" })} target="_blank" rel="noopener noreferrer"
                      className="text-xs font-semibold px-2.5 py-1 rounded border border-border text-muted-foreground hover:text-foreground hover:bg-muted transition-colors">
                      Kalshi {Math.round(x.ask * 100)}¢ ↗
                    </a>
                  ) : <span className="text-xs font-semibold">{Math.round(x.ask * 100)}¢</span>}
                  {!savedAs && (
                    <button onClick={() => swap(x)} aria-label={`Swap ${x.playerName}`} title="Replace this pick with the next best one" className={button}>Swap</button>
                  )}
                </div>
              </div>
            ))}
          </div>

          <div className="px-4 py-3 border-t flex flex-col gap-2">
            {savedAs ? (
              <p className="text-sm text-emerald-600 dark:text-emerald-400">Saved to your Picks page as "{savedAs}".</p>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">Build it as one parlay on Kalshi, then check what it pays before you place it.</p>
                <div className="flex flex-wrap items-end gap-3">
                  <label className="flex flex-col gap-1 text-xs text-muted-foreground">
                    Your pick ($)
                    <input className={field} type="number" min="0" step="any" inputMode="decimal" value={stake} onChange={(e) => setStake(e.target.value)} />
                  </label>
                  <label className="flex flex-col gap-1 text-xs text-muted-foreground">
                    Kalshi pays ($)
                    <input className={field} type="number" min="0" step="any" inputMode="decimal" value={payout} onChange={(e) => setPayout(e.target.value)} />
                  </label>
                  {minimum != null && <span className="text-sm pb-2">Must pay at least <span className="font-semibold">{money(minimum)}</span></span>}
                </div>
                {offered && (
                  <p className={`text-sm font-semibold ${tooLow ? "text-amber-600 dark:text-amber-400" : "text-emerald-600 dark:text-emerald-400"}`}>
                    {tooLow ? "Too low, skip it." : "OK to place."}
                    <span className="font-normal text-muted-foreground"> You'd need it to win {Math.round(stakeValue / payoutValue * 100)}% of the time to break even.</span>
                  </p>
                )}
              </>
            )}
            <div className="flex flex-wrap gap-2">
              {!savedAs && <button onClick={save} disabled={!offered || saving} className={button}>{saving ? "Saving…" : "I placed it, save to Picks"}</button>}
              {!savedAs && <button onClick={saveAndBuild} disabled={!offered || saving} className={button}>I placed it, save and build another</button>}
              <button onClick={() => build(nextUsed)} disabled={saving} className={button}>{savedAs ? "Build another" : "Skip, build another"}</button>
            </div>
          </div>
          <p className="px-4 py-2 text-[11px] text-muted-foreground border-t">
            Every pick has to hit. Shown: lines at 81–90¢ hit in 80%+ of the player's games this season and 8+ of the last 10, with steady minutes and no injury listed, leaving out players who played yesterday when their team is expected to lose by 5+.
            Skip it if Kalshi pays less than {Math.round(MIN_PAYOUT_SHARE * 100)}% of what the prices add up to. Experimental — not yet proven against real results.
          </p>
        </>
      )}
    </div>
  );
}
