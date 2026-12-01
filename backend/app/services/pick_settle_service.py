"""
Fills in the result of pending Kalshi bets once their game is over.

WIN / LOSS / VOID comes from Kalshi's own settlement of the exact contract in the bet's link
(a player who doesn't play settles as "scalar", recorded as VOID). The actual stat comes from
box_scores: Kalshi can settle an over mid-game, as soon as the number is reached, so its value
isn't always the final one. Waiting for the box score also means waiting for the final buzzer.

Only runs for accounts in AUTO_SETTLE_EMAILS ("*" = every account), and never touches a bet
that already has a result.

Preview without saving anything ('*' for every account):
    cd backend && .venv/bin/python -m app.services.pick_settle_service you@example.com
"""
import re
import sys
import threading
import time
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.parse import parse_qs, urlparse

import requests

from app.core.config import settings
from app.db import get_conn, execute, fetchall
from app.services.box_score_service import sync_box_scores
from app.services.nba_service import _KALSHI_BASE, _KALSHI_SERIES, _normalize_name

_STAT_COL = {"PTS": "pts", "REB": "reb", "AST": "ast", "3PT": "fg3m", "STL": "stl", "BLK": "blk", "FTM": "ftm"}
_TICKERS_PER_REQUEST = 50


def _contract(pick: dict) -> Optional[tuple[str, str]]:
    """(ticker, "yes"/"no") from the bet's saved Kalshi order link. None if the link or date is
    bad, or the link is for another stat: one bad bet must not stop everyone else's settling."""
    try:
        q = parse_qs(urlparse(pick["kalshi_url"]).query)
        date.fromisoformat(pick["game_date"])
    except ValueError:
        return None
    ticker = q.get("op_market_ticker", [""])[0]
    if not re.fullmatch(r"[A-Z0-9-]+", ticker) or _KALSHI_SERIES.get(ticker.split("-")[0]) != pick["prop"]:
        return None
    return ticker, q.get("op_order_side", [""])[0]


def _settled_markets(tickers: list[str]) -> dict[str, dict]:
    markets = {}
    for i in range(0, len(tickers), _TICKERS_PER_REQUEST):
        resp = requests.get(f"{_KALSHI_BASE}/markets", timeout=15, params={
            "tickers": ",".join(tickers[i:i + _TICKERS_PER_REQUEST]), "limit": _TICKERS_PER_REQUEST})
        resp.raise_for_status()
        for m in resp.json().get("markets", []):
            if m["status"] == "finalized" and m["result"] in ("yes", "no", "scalar"):
                markets[m["ticker"]] = m
    return markets


def _box_scores(dates: set[str]) -> dict[tuple[str, str], dict]:
    """{(game date, normalized player name): box score row}. Matched by name because bets
    hold NBA ids or ESPN ids depending on the page they were saved from."""
    with get_conn() as conn:
        rows = fetchall(conn, f"""
            SELECT game_date, player_name, {", ".join(_STAT_COL.values())} FROM box_scores
            WHERE game_date IN ({",".join("?" * len(dates))})
        """, [date.fromisoformat(d) for d in dates])
    return {(r["game_date"].isoformat(), _normalize_name(r["player_name"])): r for r in rows}


def settle_pending_picks(emails: list[str], dry_run: bool = False) -> list[tuple]:
    """Settle these accounts' pending bets (["*"] = every account). Returns [(pick, result, actual value or None)]."""
    if not emails:
        return []
    everyone = "*" in emails
    accounts = "" if everyone else f"LOWER(p.email) IN ({','.join('?' * len(emails))}) AND"
    # US Eastern date: servers run on UTC, where tonight's games are already "tomorrow"
    today_et = (datetime.utcnow() - timedelta(hours=5)).date()
    with get_conn() as conn:
        pending = fetchall(conn, f"""
            SELECT b.* FROM bet_picks b JOIN profiles p ON p.id = b.user_id
            WHERE {accounts} b.result IS NULL AND b.kalshi_url IS NOT NULL AND b.game_date <= ?
            ORDER BY b.game_date, b.id
        """, [*([] if everyone else emails), today_et.isoformat()])

    contracts = {p["id"]: _contract(p) for p in pending}
    pending = [p for p in pending if contracts[p["id"]]]
    markets = _settled_markets(sorted({contracts[p["id"]][0] for p in pending}))

    ready = []
    for p in pending:
        ticker, side = contracts[p["id"]]
        m = markets.get(ticker)
        # If the line or side was edited after saving, the link is for a different bet: leave it
        if m and side == ("yes" if p["pick"] == "OVER" else "no") and float(m["floor_strike"]) == p["line"]:
            result = "VOID" if m["result"] == "scalar" else "WIN" if m["result"] == side else "LOSS"
            ready.append((p, result))

    played = [p for p, result in ready if result != "VOID"]
    dates = {p["game_date"] for p in played}
    box = _box_scores(dates) if dates else {}
    key = lambda p: (p["game_date"], _normalize_name(p["player_name"]))
    if not dry_run and any(key(p) not in box for p in played):
        sync_box_scores()   # the regular sync only runs every 6 hours
        box = _box_scores(dates)

    settled = []
    for p, result in ready:
        actual = None
        if result != "VOID":
            row = box.get(key(p))
            if row:
                actual = sum(float(row[_STAT_COL[s]]) for s in p["prop"].split("+"))
            elif date.fromisoformat(p["game_date"]) >= today_et - timedelta(days=1):
                continue    # game still going, or its box score isn't in yet: try again next cycle
            # Older than that, the name doesn't match the box score: save Kalshi's result alone
        settled.append((p, result, actual))

    if settled and not dry_run:
        with get_conn() as conn:
            for p, result, actual in settled:
                execute(conn, "UPDATE bet_picks SET result=?, actual_value=? WHERE id=? AND result IS NULL",
                        (result, actual, p["id"]))
    return settled


def start_settle_loop(interval_minutes: float = 15) -> None:
    """Daemon thread: settle now, then every interval_minutes. Off unless AUTO_SETTLE_EMAILS is set."""
    emails = [e.strip().lower() for e in settings.auto_settle_emails.split(",") if e.strip()]
    if not emails:
        print("[settle] off (AUTO_SETTLE_EMAILS not set)")
        return

    def loop():
        while True:
            try:
                print(f"[settle] settled {len(settle_pending_picks(emails))} bets")
            except Exception as e:
                print(f"[settle] failed: {type(e).__name__}: {e}")
            time.sleep(interval_minutes * 60)
    threading.Thread(target=loop, daemon=True).start()


if __name__ == "__main__":
    for p, result, actual in settle_pending_picks([e.lower() for e in sys.argv[1:]], dry_run=True):
        print(f"{p['game_date']}  {p['player_name']} {p['pick']} {p['line']} {p['prop']}  ->  {result}  (actual: {actual})")
    print("Preview only, nothing saved.")
