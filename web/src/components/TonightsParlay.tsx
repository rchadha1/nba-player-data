import { useState } from "react";
import { api } from "@/api/client";
import type { TonightEdges } from "@/api/client";
import { useAuth } from "@/contexts/AuthContext";
import { kalshiOrderUrl } from "@/lib/betEvaluator";
import { gameCode, MIN_PAYOUT_SHARE, minPayout, parlayChance, parlayLegs } from "@/lib/parlayBuilder";
import { defaultName, tickerDate } from "@/lib/parlayNames";
import { useRequireLogin } from "@/lib/requireLogin";

const STAT: Record<string, string> = {
  PTS: "Points", REB: "Rebounds", AST: "Assists", "3PT": "Threes", STL: "Steals", BLK: "Blocks", "PTS+REB+AST": "Pts+Reb+Ast",
};
const button = "shrink-0 text-xs font-semibold px-2.5 py-1 rounded border border-primary/40 text-primary hover:bg-primary hover:text-primary-foreground disabled:opacity-40 disabled:pointer-events-none transition-colors";
const field = "h-9 w-24 rounded-md border border-input bg-background px-2 text-sm";
const money = (v: number) => `$${v.toFixed(2)}`;

/** Builds a 3- or 5-bet parlay from tonight's games with the fixed rule in parlayBuilder.ts. */
export function TonightsParlay() {
  const { session } = useAuth();
  const requireLogin = useRequireLogin();
  const [data, setData] = useState<TonightEdges | null>(null);
  const [builtAt, setBuiltAt] = useState(0);
  const [skip, setSkip] = useState<Set<string>>(new Set());   // games already in a parlay
  const [names, setNames] = useState<string[]>([]);           // the user's parlay names, lowercase
  const [size, setSize] = useState<3 | 5>(3);
  const [stake, setStake] = useState("10");
  const [payout, setPayout] = useState("");
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedAs, setSavedAs] = useState("");
  const [error, setError] = useState("");

  /** Fresh prices, leaving out `alsoSkip` and every game in a parlay the user already saved. */
  async function build(alsoSkip: string[] = []) {
    setLoading(true);
    setError("");
    try {
      const [edges, picks] = await Promise.all([api.getTonightEdges(), session ? api.listPicks() : []]);
      const inParlays = picks.filter((p) => p.parlay);
      setSkip(new Set([...alsoSkip, ...inParlays.map((p) => gameCode(p.kalshi_url ?? ""))].filter(Boolean)));
      setNames(inParlays.map((p) => p.parlay!.toLowerCase()));
      setData(edges);
      setBuiltAt(Date.now());
      setPayout("");
      setSavedAs("");
    } catch {
      setError("Couldn't build a parlay. Try again in a few minutes.");
    } finally {
      setLoading(false);
    }
  }

  const best = data?.status === "ok" ? parlayLegs(data, skip, builtAt) : [];
  const legs = best.slice(0, best.length >= size ? size : 3);
  const isUsed = (g: TonightEdges["games"][number]) => g.players.some((p) => Object.values(p.quotes).some((l) => l.some((q) => skip.has(gameCode(q.ticker)))));
  const skipped = (data?.games ?? []).some(isUsed);
  const allUsed = skipped && data!.games.every(isUsed);
  const chance = parlayChance(legs);
  const stakeValue = parseFloat(stake), payoutValue = parseFloat(payout);
  const minimum = stakeValue > 0 ? minPayout(stakeValue, chance) : null;
  const offered = minimum != null && payoutValue > stakeValue;
  const tooLow = offered && payoutValue < minimum;

  async function save() {
    if (!requireLogin()) return;
    setSaving(true);
    setError("");
    const name = defaultName(names);
    try {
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
          notes:       `Kalshi YES ${x.prop} ${x.strike + 0.5}+ @ ${Math.round(x.ask * 100)}¢ · $${stakeValue} combo pays ${money(payoutValue)}`,
          kalshi_url:  x.pageUrl && kalshiOrderUrl(x.pageUrl, { ticker: x.ticker, side: "YES" }),
        })),
      });
      setSavedAs(name);
    } catch {
      setError("Couldn't save this parlay. Check your Bets page before trying again, in case it was saved.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="w-full max-w-xl mt-6 rounded-xl border border-border overflow-hidden bg-card">
      <div className="px-4 py-2.5 bg-muted/50 border-b flex items-center justify-between gap-2">
        <div className="flex flex-col">
          <span className="text-sm font-semibold">Tonight's Parlay</span>
          <span className="text-xs text-muted-foreground">Low lines these players almost always clear, one per game</span>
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
      {!loading && data?.status === "ok" && best.length < 3 && (
        <p className="px-4 py-3 text-sm text-muted-foreground">
          {allUsed ? "You've already used all of tonight's games in your parlays."
            : `No parlay right now: it needs a bet that passes the rule in 3 different ${skipped ? "games you haven't used" : "upcoming games"}, and only ${best.length} ${best.length === 1 ? "has" : "have"} one.`}
        </p>
      )}

      {!loading && best.length >= 3 && (
        <>
          <div className="px-4 pt-3 flex items-center justify-between gap-3">
            <div className="flex rounded-md border border-input overflow-hidden text-xs shrink-0">
              {([3, 5] as const).map((n) => (
                <button key={n} onClick={() => { setSize(n); setPayout(""); }} disabled={best.length < n || !!savedAs} aria-pressed={legs.length === n}
                  className={`px-3 py-1.5 font-semibold transition-colors disabled:opacity-40 ${legs.length === n ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:bg-muted"}`}>
                  {n} bets
                </button>
              ))}
            </div>
            <span className="text-xs text-right">
              <span className="font-semibold">{Math.round(chance * 100)}% chance</span>
              <span className="text-muted-foreground"> all {legs.length} hit, by Kalshi's prices</span>
            </span>
          </div>
          {skipped && (
            <p className="px-4 pt-2 text-xs text-amber-600 dark:text-amber-400">
              Second choice: this leaves out games you've already used, so the bets may be weaker.
            </p>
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
                </div>
                {x.pageUrl ? (
                  <a href={x.pageUrl} target="_blank" rel="noopener noreferrer"
                    className="shrink-0 text-xs font-semibold px-2.5 py-1 rounded border border-border text-muted-foreground hover:text-foreground hover:bg-muted transition-colors">
                    Kalshi {Math.round(x.ask * 100)}¢ ↗
                  </a>
                ) : <span className="shrink-0 text-xs font-semibold">{Math.round(x.ask * 100)}¢</span>}
              </div>
            ))}
          </div>

          <div className="px-4 py-3 border-t flex flex-col gap-2">
            {savedAs ? (
              <p className="text-sm text-emerald-600 dark:text-emerald-400">Saved to your Bets page as "{savedAs}".</p>
            ) : (
              <>
                <p className="text-xs text-muted-foreground">Build it as one parlay on Kalshi, then check what it pays before you place it.</p>
                <div className="flex flex-wrap items-end gap-3">
                  <label className="flex flex-col gap-1 text-xs text-muted-foreground">
                    Your bet ($)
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
              {!savedAs && <button onClick={save} disabled={!offered || saving} className={button}>{saving ? "Saving…" : "I placed it, save to Bets"}</button>}
              <button onClick={() => build([...skip, ...legs.map((x) => x.gameCode)])} className={button}>Build another from other games</button>
            </div>
          </div>
          <p className="px-4 py-2 text-[11px] text-muted-foreground border-t">
            Every bet has to hit. Shown: lines at 81–90¢ hit in 80%+ of the player's games this season and 8+ of the last 10, with steady minutes and no injury listed.
            Skip it if Kalshi pays less than {Math.round(MIN_PAYOUT_SHARE * 100)}% of what the prices add up to. Experimental — not yet proven against real results.
          </p>
        </>
      )}
    </div>
  );
}
