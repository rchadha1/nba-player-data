import json
import re
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from app.db import get_conn, execute, fetchone, fetchall, lastrowid
from app.core.auth import get_current_user, require_premium
# from app.services.game_analysis_service import analyze_game  # "Analyze game" hidden, see below

router = APIRouter()

# The Bets page shows Kalshi and Polymarket bets only. Older picks from other sites (April–May
# 2026) stay in bet_picks but aren't returned. App slips save the market's link; picks typed in
# by hand have no link, so their notes start with "Kalshi".
_SHOWN_SITES = " AND (kalshi_url IS NOT NULL OR polymarket_url IS NOT NULL OR notes LIKE ?)"
_KALSHI_NOTE = "Kalshi%"


def _parlay_result(results: list) -> Optional[str]:
    """One loss loses the parlay, and it wins only if every bet wins. A void or push with no
    loss makes it VOID (left out of the record): Kalshi may not simply drop that bet.
    None = still pending, or fewer than 2 bets."""
    if len(results) < 2:
        return None
    if "LOSS" in results:
        return "LOSS"
    if not all(results):
        return None
    return "WIN" if all(r == "WIN" for r in results) else "VOID"


def _parlay_results(conn, user_id: str) -> dict[str, Optional[str]]:
    """{parlay name: result}, from all of its bets (the list endpoint only returns the newest)."""
    legs: dict[str, list] = {}
    for r in fetchall(conn, "SELECT parlay, result FROM bet_picks WHERE user_id=? AND parlay IS NOT NULL", (user_id,)):
        legs.setdefault(r["parlay"], []).append(r["result"])
    return {name: _parlay_result(results) for name, results in legs.items()}


class CreatePickRequest(BaseModel):
    game_date: Optional[str] = None
    game_label: Optional[str] = None
    player_id: Optional[str] = None
    player_name: str
    prop: str
    line: float
    pick: str               # "OVER" | "UNDER"
    result: Optional[str] = None   # "WIN" | "LOSS" | "PUSH"
    actual_value: Optional[float] = None
    line_type: str = "standard"    # "standard" | "goblin" | "demon"
    grade: Optional[str] = None    # "STRONG" | "LEAN" | "SKIP"
    predicted_value: Optional[float] = None
    notes: Optional[str] = None
    prediction_id: Optional[int] = None
    kalshi_url: Optional[str] = None
    polymarket_url: Optional[str] = None   # set = a Polymarket bet
    parlay: Optional[str] = None   # parlay name; None = straight bet
    new_parlay: bool = False       # refuse a name already in use, so it can't join an old parlay


class UpdatePickRequest(BaseModel):
    player_name: Optional[str] = None
    prop: Optional[str] = None
    line: Optional[float] = None
    pick: Optional[str] = None
    line_type: Optional[str] = None
    result: Optional[str] = None
    actual_value: Optional[float] = None
    grade: Optional[str] = None
    notes: Optional[str] = None


def _insert_pick(conn, req: CreatePickRequest, user_id: str) -> dict:
    parlay = (req.parlay or "").strip() or None
    if parlay and req.new_parlay and fetchone(
            conn, "SELECT id FROM bet_picks WHERE user_id=? AND LOWER(parlay)=LOWER(?)", (user_id, parlay)):
        raise HTTPException(status_code=409, detail="You already have a parlay with that name")
    cur = execute(conn, """
        INSERT INTO bet_picks
          (user_id, game_date, game_label, player_id, player_name, prop, line, pick,
           result, actual_value, line_type, grade, predicted_value, notes, prediction_id, kalshi_url, polymarket_url, parlay)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id
    """, (user_id, req.game_date, req.game_label, req.player_id, req.player_name,
          req.prop, req.line, req.pick, req.result, req.actual_value,
          req.line_type, req.grade, req.predicted_value, req.notes, req.prediction_id, req.kalshi_url,
          req.polymarket_url, parlay))
    return fetchone(conn, "SELECT * FROM bet_picks WHERE id=?", (lastrowid(conn, cur),))


@router.post("")
def create_pick(req: CreatePickRequest, user: dict = Depends(get_current_user)):
    with get_conn() as conn:
        return _insert_pick(conn, req, user["id"])


class CreateParlayRequest(BaseModel):
    name: str = Field(pattern=r"\S", max_length=60)
    picks: list[CreatePickRequest] = Field(min_length=2, max_length=10)


@router.post("/parlay")
def create_parlay(req: CreateParlayRequest, user: dict = Depends(get_current_user)):
    """Saves a whole new parlay in one transaction: all of its bets or none."""
    with get_conn() as conn:
        return [_insert_pick(conn, p.model_copy(update={"parlay": req.name, "new_parlay": i == 0}), user["id"])
                for i, p in enumerate(req.picks)]


class ParlaySuggestionRequest(BaseModel):
    mode: str = Field(pattern=r"^(all|points)$")
    swapped: bool
    used_players: list[str] = Field(max_length=100)
    used_games: list[str] = Field(max_length=100)
    suggested: list[str] = Field(min_length=1, max_length=5)   # tickers, best first
    pool: list[dict] = Field(max_length=500)                   # every line passing the rule at that moment


@router.post("/parlay-suggestions")
def log_parlay_suggestion(req: ParlaySuggestionRequest, user: dict = Depends(get_current_user)):
    """Records a parlay Tonight's Parlay showed, for the nightly analysis (2026-12-27): the closing-price
    replay matched the card's first parlay on 0 of 14 nights, so grade what the card actually showed."""
    code = re.search(r"-(\d{2}[A-Z]{3}\d{2})", req.suggested[0])
    if not code:
        raise HTTPException(status_code=422, detail="Not a Kalshi ticker")
    game_date = datetime.strptime(code[1], "%y%b%d").date()
    with get_conn() as conn:
        execute(conn, """
            INSERT INTO parlay_suggestions (user_id, game_date, mode, swapped, used_players, used_games, suggested, pool)
            VALUES (?,?,?,?,?,?,?,?)
        """, (user["id"], game_date, req.mode, req.swapped, json.dumps(req.used_players), json.dumps(req.used_games),
              json.dumps(req.suggested), json.dumps(req.pool)))
    return {"ok": True}


@router.get("")
def list_picks(
    player_id: Optional[str] = None,
    game_label: Optional[str] = None,
    result: Optional[str] = None,
    limit: int = 200,
    user: dict = Depends(get_current_user),
):
    query = "SELECT * FROM bet_picks WHERE user_id=?" + _SHOWN_SITES
    params: list = [user["id"], _KALSHI_NOTE]
    if player_id:
        query += " AND player_id=?"
        params.append(player_id)
    if game_label:
        query += " AND game_label LIKE ?"
        params.append(f"%{game_label}%")
    if result:
        query += " AND result=?"
        params.append(result.upper())
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    with get_conn() as conn:
        rows = fetchall(conn, query, params)
        parlays = _parlay_results(conn, user["id"])
    return [{**r, "parlay_result": parlays.get(r["parlay"])} for r in rows]


@router.get("/stats")
def pick_stats(player_id: Optional[str] = None, user: dict = Depends(get_current_user)):
    """Straight bets only; each parlay counts once, in its own record."""
    query = "SELECT * FROM bet_picks WHERE user_id=? AND result IS NOT NULL AND parlay IS NULL" + _SHOWN_SITES
    params: list = [user["id"], _KALSHI_NOTE]
    if player_id:
        query += " AND player_id=?"
        params.append(player_id)
    with get_conn() as conn:
        rows = [{**r, "site": "Polymarket" if r["polymarket_url"] else "Kalshi"} for r in fetchall(conn, query, params)]
        results = list(_parlay_results(conn, user["id"]).values())
    parlays = {"wins": results.count("WIN"), "losses": results.count("LOSS"), "voids": results.count("VOID")}

    if not rows:
        return {"total": 0, "wins": 0, "losses": 0, "voids": 0, "win_rate": None,
                "by_site": {}, "by_prop": {}, "by_grade": {}, "by_line_type": {}, "by_prop_pick": {}, "parlays": parlays}

    wins   = sum(1 for r in rows if r["result"] == "WIN")
    losses = sum(1 for r in rows if r["result"] == "LOSS")
    voids  = sum(1 for r in rows if r["result"] == "VOID")
    total  = wins + losses

    def breakdown(key: str) -> dict:
        groups: dict[str, dict] = {}
        for r in rows:
            val = r.get(key) or "unknown"
            g = groups.setdefault(val, {"wins": 0, "losses": 0})
            if r["result"] == "WIN":    g["wins"] += 1
            elif r["result"] == "LOSS": g["losses"] += 1
        for g in groups.values():
            t = g["wins"] + g["losses"]
            g["total"] = t
            g["win_rate"] = round(g["wins"] / t, 3) if t else None
        return dict(sorted(groups.items(), key=lambda x: x[1]["total"], reverse=True))

    def breakdown_prop_direction() -> dict:
        groups: dict[str, dict] = {}
        for r in rows:
            prop = r.get("prop") or "unknown"
            direction = r.get("pick") or "unknown"
            groups.setdefault(prop, {}).setdefault(direction, {"wins": 0, "losses": 0})
            g = groups[prop][direction]
            if r["result"] == "WIN":    g["wins"] += 1
            elif r["result"] == "LOSS": g["losses"] += 1
        for directions in groups.values():
            for g in directions.values():
                t = g["wins"] + g["losses"]
                g["total"] = t
                g["win_rate"] = round(g["wins"] / t, 3) if t else None
        return dict(sorted(groups.items(), key=lambda x: sum(d["total"] for d in x[1].values()), reverse=True))

    return {
        "total":        total, "wins": wins, "losses": losses, "voids": voids,
        "win_rate":     round(wins / total, 3) if total else None,
        "by_site":      breakdown("site"),
        "by_prop":      breakdown("prop"),
        "by_grade":     breakdown("grade"),
        "by_line_type": breakdown("line_type"),
        "by_prop_pick": breakdown_prop_direction(),
        "parlays":      parlays,
    }


@router.patch("/{pick_id}")
def update_pick(pick_id: int, req: UpdatePickRequest, user: dict = Depends(get_current_user)):
    with get_conn() as conn:
        if not fetchone(conn, "SELECT id FROM bet_picks WHERE id=? AND user_id=?", (pick_id, user["id"])):
            raise HTTPException(status_code=404, detail="Pick not found")
        fields, params = [], []
        upper_cols = {"result", "pick", "grade"}
        for col in ("player_name", "prop", "line", "pick", "line_type", "result", "actual_value", "grade", "notes"):
            val = getattr(req, col)
            if val is not None:
                fields.append(f"{col}=?")
                params.append(val.upper() if isinstance(val, str) and col in upper_cols else val)
        if fields:
            params.extend([pick_id, user["id"]])
            execute(conn, f"UPDATE bet_picks SET {', '.join(fields)} WHERE id=? AND user_id=?", params)
        return fetchone(conn, "SELECT * FROM bet_picks WHERE id=?", (pick_id,))


# "Analyze game" is hidden for now (each run made 2-4 uncached ESPN requests).
# To bring it back, uncomment this and the import above, and set ANALYZE_ENABLED in web/src/pages/Bets.tsx.
# class AnalyzeGameRequest(BaseModel):
#     game_label: str
#     game_date: Optional[str] = None
#
#
# @router.post("/analyze-game")
# def analyze_game_picks(req: AnalyzeGameRequest, user: dict = Depends(require_premium)):
#     with get_conn() as conn:
#         if req.game_date:
#             rows = fetchall(conn,
#                 "SELECT * FROM bet_picks WHERE user_id=? AND game_label LIKE ? AND game_date=? AND parlay IS NULL ORDER BY created_at ASC",
#                 (user["id"], f"%{req.game_label}%", req.game_date))
#         else:
#             rows = fetchall(conn,
#                 "SELECT * FROM bet_picks WHERE user_id=? AND game_label LIKE ? AND parlay IS NULL ORDER BY created_at ASC",
#                 (user["id"], f"%{req.game_label}%"))
#
#     if not rows:
#         raise HTTPException(status_code=404, detail=f"No picks found for game '{req.game_label}'")
#
#     game_date = req.game_date or (rows[0].get("game_date") or "")
#     result = analyze_game(req.game_label, game_date, rows)
#     if result.get("error") and not result.get("report"):
#         raise HTTPException(status_code=404, detail=result["error"])
#     return result


@router.delete("/{pick_id}")
def delete_pick(pick_id: int, user: dict = Depends(get_current_user)):
    with get_conn() as conn:
        if not fetchone(conn, "SELECT id FROM bet_picks WHERE id=? AND user_id=?", (pick_id, user["id"])):
            raise HTTPException(status_code=404, detail="Pick not found")
        execute(conn, "DELETE FROM bet_picks WHERE id=? AND user_id=?", (pick_id, user["id"]))
    return {"deleted": pick_id}
