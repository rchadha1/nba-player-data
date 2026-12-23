import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends
from fastapi import HTTPException
from pydantic import BaseModel
from app.core.auth import get_optional_user
from app.core.config import settings
from app.services.betting_service import predict_game_performance
from app.services.box_score_service import expected_home_margin, get_last_game_date, get_parlay_absences, get_season_games
from app.services import nba_service
from app.services.pick_log_service import record_picks
from app.services.kalshi_snapshot_service import snapshot_kalshi_quotes
from app.services.polymarket_service import attach_polymarket, record_in_background
from app.services.nba_service import (
    get_play_by_play, get_today_games, get_game_roster, get_playoff_games, get_kalshi_quotes, kalshi_lines_from_quotes,
    get_kalshi_urls, get_scoreboard, game_state, _get, ESPN_SITE,
)

router = APIRouter()

_edges_cache: dict[str, tuple[float, dict]] = {}
_EDGES_CACHE_TTL = 1200  # 20 minutes — outlives the 15-minute warm cycle so warmed games stay hot
_EDGES_WORKERS   = 5     # predictions in flight at once — each mostly waits on ESPN
_EDGES_WARM_MIN  = 15    # pre-compute today's pregame games this often


@router.get("/today")
async def today_games():
    """Returns today's NBA games with scores and status."""
    return get_today_games()


@router.get("/playoff")
async def playoff_games():
    """Returns recent and upcoming NBA playoff games (last 14 days + next 7 days)."""
    return get_playoff_games()


@router.get("/{game_id}/roster")
async def game_roster(game_id: str):
    """Returns players for both teams in a game with injury status."""
    return get_game_roster(game_id)


class ParlayLegIn(BaseModel):
    game_id: str
    player_id: str
    prop: str
    strike: float


class ParlayAbsencesIn(BaseModel):
    legs: list[ParlayLegIn]


@router.post("/parlay-absences")
def parlay_absences(body: ParlayAbsencesIn):
    """Injured starters on either team for each parlay bet, in the same order (see get_parlay_absences)."""
    out: list = [None] * len(body.legs)
    for game_id in {l.game_id for l in body.legs}:
        idx = [i for i, l in enumerate(body.legs) if l.game_id == game_id]
        for i, alerts in zip(idx, get_parlay_absences(game_id, [body.legs[i].model_dump() for i in idx])):
            out[i] = alerts
    return out


@router.get("/{game_id}/pbp")
async def play_by_play(game_id: str):
    return get_play_by_play(game_id)


@router.get("/{game_id}/edges")
def game_edges(game_id: str, user: Optional[dict] = Depends(get_optional_user)):
    """
    Prediction + Kalshi quotes for every non-Out player in the game who has Kalshi markets.
    Grading stays client-side (betEvaluator.ts) so the rules live in one place.
    Kalshi quotes come from the cached full-board fetch, so this adds no Kalshi requests.

    Predictions are cached; quotes and game_state ('pre' / 'in' / 'post') are attached fresh
    on every call — prices move, and after tip-off they react to the game, which the
    pregame model can't see.
    """
    t0 = time.time()
    # Today's games come from the shared scoreboard; only other days need the game's own summary.
    # Today's games are public; other days cost an ESPN request each, so they need a login.
    state = next((g["status_state"] for g in get_today_games() if g["id"] == game_id), None)
    if state is None and user is None:
        raise HTTPException(status_code=401, detail="Sign in to see picks for games not played today")
    state = state or _get(f"{ESPN_SITE}/summary", {"event": game_id})["header"]["competitions"][0]["status"]["type"]["state"]
    result, cached = _cached_edges(game_id)
    if result is None:
        return {"status": "unavailable", "players": [], "failed": [], "game_state": state}
    response = _with_quotes(result, state)
    print(f"[edges] {game_id}: {len(result['players'])} players in {time.time() - t0:.1f}s ({'cached' if cached else 'computed'})")
    return response


@router.get("/tonight-edges")
def tonight_edges():
    """
    Best Bets data for every game today that hasn't tipped, for the cross-game Top Picks.
    One ESPN scoreboard call for game states; predictions come from the warm cache (computed
    once if missing); quotes come from the shared Kalshi board fetch, so this adds no
    Kalshi requests however many games there are.
    """
    t0 = time.time()
    games = []
    for g in get_today_games():
        if g["status_state"] != "pre":
            continue
        result, _cached = _cached_edges(g["id"])
        edges = _with_quotes(result, "pre") if result is not None else None
        if edges is None or edges["status"] == "unavailable":
            return {"status": "unavailable", "games": []}
        games.append({**edges, "id": g["id"], "tip_time": g["tip_time"], "home_abbr": g["home_abbr"], "away_abbr": g["away_abbr"],
                      "home_name": g["home_name"], "away_name": g["away_name"],
                      "home_short": g["home_short"], "away_short": g["away_short"],
                      # For the parlay card's skip of tired underdogs (2026-12-22)
                      "home_margin": expected_home_margin(g["home_abbr"], g["away_abbr"])})
    print(f"[edges] tonight: {len(games)} games in {time.time() - t0:.1f}s")
    # When the shared Kalshi board was fetched — prices can be up to its 5-minute cache old
    return {"status": "ok", "games": games, "prices_as_of": nba_service._kalshi_cache_ts}


def _cached_edges(game_id: str) -> tuple[Optional[dict], bool]:
    """(predictions for the game, whether they came from cache). Computes on a miss."""
    hit = _edges_cache.get(game_id)
    if hit and time.time() - hit[0] < _EDGES_CACHE_TTL:
        return hit[1], True
    return _compute_edges(game_id), False


def _compute_edges(game_id: str) -> Optional[dict]:
    """Predictions for every non-Out player with Kalshi markets; cached. None if Kalshi is down."""
    roster = get_game_roster(game_id)
    teams = list(roster.values())
    if len(teams) != 2:
        return {"status": "ok", "players": [], "failed": []}

    jobs = []
    for team, opp in ((teams[0], teams[1]), (teams[1], teams[0])):
        out_ids = [p["id"] for p in team["players"] if p["status"] == "Out"]
        for p in team["players"]:
            if p["status"] == "Out":
                continue
            quotes = get_kalshi_quotes(p["name"])
            if quotes is None:
                return None
            if quotes:
                jobs.append((p, team, opp, out_ids))

    def run(job):
        p, team, opp, out_ids = job
        prediction = predict_game_performance(
            player_id=p["id"],
            opponent=opp["name"],
            without_teammate_ids=out_ids or None,
            is_home=team["home_away"] == "home" if team.get("home_away") else None,
        )
        return {"id": p["id"], "name": p["name"], "team_abbr": team["abbr"], "status": p["status"],
                "prediction": prediction, "season_games": get_season_games(p["id"]),
                "last_game": get_last_game_date(p["id"])}

    players, failed = [], []
    with ThreadPoolExecutor(max_workers=_EDGES_WORKERS) as pool:
        for job, fut in [(j, pool.submit(run, j)) for j in jobs]:
            try:
                result = fut.result()
                if result["prediction"]:
                    players.append(result)
                else:
                    failed.append(job[0]["name"])
            except Exception as e:
                print(f"[game_edges] {job[0]['name']} failed: {type(e).__name__}: {e}")
                failed.append(job[0]["name"])

    result = {"status": "ok", "players": players, "failed": failed}
    _edges_cache[game_id] = (time.time(), result)
    return result


def start_edges_warm_loop() -> None:
    """Daemon thread: every _EDGES_WARM_MIN minutes, pre-compute Best Bets for today's games
    that haven't tipped, so a click is served from cache instead of waiting ~10-30s, and log
    every prop's grade to model_picks for the money test. Each cycle first records Kalshi quotes, so
    the pick check reuses that Kalshi download instead of making its own."""
    def loop():
        while True:
            try:
                print(f"[kalshi_quotes] stored {snapshot_kalshi_quotes()} pregame quotes")
            except Exception as e:
                print(f"[kalshi_quotes] snapshot failed: {e}")
            try:
                # US Eastern date: servers run on UTC, where tonight's games are already "tomorrow"
                today_et = (datetime.now(timezone.utc) - timedelta(hours=5)).date()
                board = get_scoreboard(today_et.strftime("%Y%m%d"))
                pre = [ev for ev in board.get("events", []) if game_state(ev) == "pre"]
                if pre and settings.polymarket_enabled:
                    record_in_background(len(pre))
                t0, logged = time.time(), 0
                for ev in pre:
                    result = _compute_edges(ev["id"])
                    if result is None:
                        continue
                    edges = _with_quotes(result, "pre")
                    if edges["status"] == "unavailable":
                        continue
                    try:
                        logged += record_picks(ev["id"], today_et, ev["date"], edges)
                    except Exception as e:
                        print(f"[picks] log failed for {ev['id']}: {type(e).__name__}: {e}")
                print(f"[edges] warmed {len(pre)} pregame games in {time.time() - t0:.0f}s, logged {logged} props")
            except Exception as e:
                print(f"[edges] warm failed: {type(e).__name__}: {e}")
            time.sleep(_EDGES_WARM_MIN * 60)
    threading.Thread(target=loop, daemon=True).start()


def _with_quotes(result: dict, state: str) -> dict:
    """Attach current Kalshi quotes (plus reference lines and kalshi.com links) to cached predictions."""
    players = []
    for p in result["players"]:
        quotes = get_kalshi_quotes(p["name"])
        if quotes is None:
            return {"status": "unavailable", "players": [], "failed": [], "game_state": state}
        attach_polymarket(p["name"], quotes)
        players.append({**p, "quotes": quotes, "lines": kalshi_lines_from_quotes(quotes),
                        "urls": get_kalshi_urls(p["name"])})
    return {**result, "players": players, "game_state": state}
