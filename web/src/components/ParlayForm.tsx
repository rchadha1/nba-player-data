import { useState } from "react";
import { api } from "@/api/client";
import type { BetPick } from "@/api/client";
import { Button } from "@/components/ui/button";
import type { BetEvaluation } from "@/lib/betEvaluator";
import { defaultName, tickerDate } from "@/lib/parlayNames";
import { betKey } from "@/lib/savedBets";

const field = "h-9 w-full rounded-md border border-input bg-background px-3 text-sm";

function describe(prop: string, line: number, over: boolean): string {
  return over ? `${line + 0.5}+ ${prop}` : `Under ${line + 0.5} ${prop}`;
}

interface Props {
  bet: BetEvaluation;
  playerId: string | null;
  playerName: string;
  kalshiUrl?: string;
  gameLabel?: string;
  fallbackDate: string;   // used only if the contract has no date
  notes: string;
  picks: BetPick[];       // the user's saved bets
  onSaved: () => void;
}

/** Adds one bet to a new or existing parlay (the popup's Parlay tab). */
export function ParlayForm({ bet, playerId, playerName, kalshiUrl, gameLabel, fallbackDate, notes, picks, onSaved }: Props) {
  const parlays = new Map<string, BetPick[]>();
  for (const p of picks) if (p.parlay) parlays.set(p.parlay, [...(parlays.get(p.parlay) ?? []), p]);
  // Once any of its bets has a result, a parlay can't take more
  const open = [...parlays.entries()].filter(([, legs]) => legs.every(l => !l.result));

  const [selected, setSelected] = useState(open[0]?.[0] ?? "");   // "" = new parlay
  const [name, setName] = useState(() => defaultName([...parlays.keys()].map(n => n.toLowerCase()), tickerDate(bet.ticker)));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const legs = parlays.get(selected) ?? [];
  const duplicate = legs.some(l => betKey(l.player_name, l.prop) === betKey(playerName, bet.prop));

  async function handleSubmit(e: React.SyntheticEvent) {
    e.preventDefault();
    setSaving(true);
    setError("");
    try {
      await api.createPick({
        game_date:       tickerDate(bet.ticker) ?? fallbackDate,
        game_label:      gameLabel,
        player_id:       playerId ?? undefined,
        player_name:     playerName,
        prop:            bet.prop,
        line:            bet.line,
        pick:            bet.side === "YES" ? "OVER" : "UNDER",
        grade:           bet.grade,
        predicted_value: bet.expected,
        notes,
        kalshi_url:      kalshiUrl,
        parlay:          selected || name.trim(),
        new_parlay:      !selected,
      });
      onSaved();
    } catch (err) {
      setError(err instanceof Error && err.message.startsWith("API error 409")
        ? "You already have a parlay with that name. Choose a different name."
        : "Couldn't save this pick. Check your Picks page before trying again, in case it was saved.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <form onSubmit={handleSubmit} className="px-5 py-4 flex flex-col gap-3 overflow-y-auto">
      <select className={field} value={selected} aria-label="Parlay"
        onChange={e => { setSelected(e.target.value); setError(""); }}>
        <option value="">+ New parlay</option>
        {open.map(([n, l]) => <option key={n} value={n}>{n} ({l.length} {l.length === 1 ? "pick" : "picks"})</option>)}
      </select>

      {!selected && (
        <input className={field} placeholder="Parlay name" aria-label="Parlay name" maxLength={60} value={name}
          onChange={e => { setName(e.target.value); setError(""); }} />
      )}

      {legs.length > 0 && (
        <div className="text-sm">
          <p className="text-xs text-muted-foreground mb-1">Already in this parlay</p>
          {legs.map(l => (
            <p key={l.id}><span className="font-semibold">{l.player_name}</span> {describe(l.prop, l.line, l.pick === "OVER")}</p>
          ))}
        </div>
      )}

      <div className="text-sm">
        <p className="text-xs text-muted-foreground mb-1">Adding</p>
        <p><span className="font-semibold">{playerName}</span> {describe(bet.prop, bet.line, bet.side === "YES")}</p>
      </div>

      {duplicate && (
        <p className="text-xs text-amber-600 dark:text-amber-400">
          This parlay already has a {bet.prop} pick on {playerName}. Choose another parlay or start a new one.
        </p>
      )}
      {error && <p className="text-xs text-red-500">{error}</p>}

      <p className="text-xs text-muted-foreground">
        To add more picks, click Add to Slip on each one and choose this parlay. This only tracks the parlay:
        place it on Kalshi yourself, where the price may be different from multiplying each pick's price.
      </p>

      <Button type="submit" disabled={saving || duplicate || (!selected && !name.trim())}>
        {saving ? "Saving…" : selected ? "Add to Parlay" : "Create Parlay"}
      </Button>
    </form>
  );
}
