"""
Records the last pregame quote for every Polymarket NBA player prop in polymarket_quotes, and
shows those prices next to Kalshi's on the same contract. Bets are still graded on Kalshi only.

Runs after each Kalshi price download while a game today hasn't tipped, only if
POLYMARKET_ENABLED is set. Each run sends one request for the game list plus one per game that
hasn't tipped, spaced out. Any failure ends the run, and a 403 or 429 pauses every request.
"""
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from psycopg2.extras import execute_values

from app.db import get_conn, fetchall
from app.services.nba_service import _match_kalshi_name, _normalize_name

_BASE = "https://gateway.polymarket.us"
_REQUEST_GAP_S = 2
_PAUSE_S = 1800  # 30 minutes — after a 403 or 429, send Polymarket nothing until this passes
_paused_until: float = 0.0
_run_lock = threading.Lock()

_STATS = {
    "basketball_player_points": "PTS",
    "basketball_player_rebounds": "REB",
    "basketball_player_assists": "AST",
    "basketball_player_threes": "3PT",
    "basketball_player_steals": "STL",
    "basketball_player_blocks": "BLK",
    "basketball_player_points_rebounds_assists": "PTS+REB+AST",
}


def _get(path: str, params: dict = None) -> dict:
    """Every Polymarket request goes through here: a 403 or 429 pauses them all."""
    global _paused_until
    if time.time() < _paused_until:
        raise RuntimeError("Polymarket requests paused after a refusal")
    resp = requests.get(f"{_BASE}{path}", params=params, timeout=15)
    if resp.status_code in (403, 429):
        _paused_until = time.time() + _PAUSE_S
        print(f"[polymarket] {resp.status_code} from Polymarket; pausing all requests for {_PAUSE_S // 60} minutes")
    resp.raise_for_status()
    return resp.json()


def _tip(event: dict) -> datetime:
    return datetime.fromisoformat(event["startTime"].replace("Z", "+00:00"))


def _eastern_date(t: datetime):
    return (t - timedelta(hours=5)).date()


def _quote_rows(event: dict, captured_at: datetime) -> list[tuple]:
    rows = []
    price = lambda quote: float(quote["value"]) if quote else 0
    for m in event["markets"]:
        stat = _STATS.get(m["sportsMarketType"])
        title = re.match(r"(.+) (\d+)\+ ", m["title"])  # "Jayson Tatum 10+ points"
        if not stat or not title or m["status"] != "MARKET_STATUS_OPEN":
            continue
        no_side = next(s for s in m["marketSides"] if not s["long"])
        rows.append((
            m["slug"], event["slug"], _eastern_date(_tip(event)), _tip(event), title[1], stat, int(title[2]) - 0.5,
            price(m.get("bestBidQuote")), price(m.get("bestAskQuote")), no_side["tradable"], m["feeCoefficient"],
            captured_at,
        ))
    return rows


def _save(rows: list[tuple]) -> None:
    with get_conn() as conn:
        execute_values(conn.cursor(), """
            INSERT INTO polymarket_quotes (slug, event_slug, game_date, tip_time, player_name, stat, strike,
                                           yes_bid, yes_ask, no_tradable, fee_rate, captured_at)
            VALUES %s
            ON CONFLICT (slug) DO UPDATE SET
                tip_time = EXCLUDED.tip_time, yes_bid = EXCLUDED.yes_bid, yes_ask = EXCLUDED.yes_ask,
                no_tradable = EXCLUDED.no_tradable, fee_rate = EXCLUDED.fee_rate, captured_at = EXCLUDED.captured_at
        """, rows)


def snapshot_polymarket_quotes() -> tuple[int, int]:
    """Upserts current quotes for today's games that haven't tipped. Returns (games, quotes) saved."""
    today = _eastern_date(datetime.now(timezone.utc))
    events = _get("/v2/leagues/nba/events", {"limit": 40})["events"]
    games = quotes = 0
    for e in events:
        if _eastern_date(_tip(e)) != today or _tip(e) <= datetime.now(timezone.utc):
            continue
        time.sleep(_REQUEST_GAP_S)
        event = _get(f"/v1/events/slug/{e['slug']}")["event"]
        now = datetime.now(timezone.utc)
        rows = _quote_rows(event, now) if _tip(event) > now else []
        if rows:
            _save(rows)
            games, quotes = games + 1, quotes + len(rows)
    return games, quotes


def record_in_background(expected_games: int) -> None:
    """Runs one snapshot on its own thread, so it can't delay or break the Kalshi pick check."""
    def run():
        if not _run_lock.acquire(blocking=False):
            return  # the last run is still going
        try:
            games, quotes = snapshot_polymarket_quotes()
            print(f"[polymarket] stored {quotes} quotes from {games} of {expected_games} pregame games")
        except Exception as e:
            print(f"[polymarket] snapshot failed: {type(e).__name__}: {e}")
        finally:
            _run_lock.release()
    threading.Thread(target=run, daemon=True).start()


_SHOW_MAX_AGE = timedelta(minutes=30)   # two missed runs: hide the prices rather than show old ones
_shown_cache: tuple = (0.0, {})         # (read_at, {normalized name: {(stat, strike): quote}})


def _current_quotes() -> dict:
    """Recent quotes for games that haven't tipped, read from the database at most once a minute."""
    global _shown_cache
    if time.time() - _shown_cache[0] < 60:
        return _shown_cache[1]
    now = datetime.now(timezone.utc)
    quotes: dict = {}
    try:
        with get_conn() as conn:
            rows = fetchall(conn, "SELECT * FROM polymarket_quotes WHERE tip_time > ? AND captured_at > ?",
                            (now, now - _SHOW_MAX_AGE))
        for r in rows:
            quotes.setdefault(_normalize_name(r["player_name"]), {})[(r["stat"], r["strike"])] = {
                "yes_bid": r["yes_bid"], "yes_ask": r["yes_ask"], "no_tradable": r["no_tradable"],
                "fee_rate": r["fee_rate"], "as_of": r["captured_at"].timestamp(),
                "url": f"https://polymarket.us/sports/nba/{r['event_slug']}",
            }
    except Exception as e:
        print(f"[polymarket] couldn't read quotes: {type(e).__name__}: {e}")
    _shown_cache = (time.time(), quotes)
    return quotes


def attach_polymarket(player_name: str, quotes: dict[str, list[dict]]) -> None:
    """Adds "polymarket" to each of the player's Kalshi quotes that Polymarket also offers. Never sends a request."""
    current = _current_quotes()
    key = _match_kalshi_name(player_name, current)
    for stat, ladder in quotes.items() if key else ():
        for q in ladder:
            if match := current[key].get((stat, q["strike"])):
                q["polymarket"] = match
