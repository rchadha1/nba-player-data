const MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"];

/** "2026-12-01" from KXNBAPTS-26DEC01LACPHX-…, so auto-settle looks up the right game. */
export function tickerDate(ticker?: string | null): string | null {
  const m = ticker?.match(/^[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})/);
  const month = m ? MONTHS.indexOf(m[2]) + 1 : 0;
  return m && month ? `20${m[1]}-${String(month).padStart(2, "0")}-${m[3]}` : null;
}

/** "Parlay 12/1" for the games' date, or "Parlay 12/1 #2" if that's taken (lowercase names). */
export function defaultName(taken: string[], gameDate: string | null): string {
  const d = gameDate ? new Date(`${gameDate}T00:00`) : new Date();
  const base = `Parlay ${d.getMonth() + 1}/${d.getDate()}`;
  let name = base;
  for (let i = 2; taken.includes(name.toLowerCase()); i++) name = `${base} #${i}`;
  return name;
}
