from typing import Optional
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from app.services.betting_service import analyze_player_prop, predict_game_performance
from app.services.series_flow_service import get_series_flow
from app.services.nba_service import CURRENT_SEASON
from app.core.auth import get_current_user

router = APIRouter()


class PropRequest(BaseModel):
    player_id: str
    prop: str           # "PTS", "REB", "AST", "STL", "BLK", "3PT"
    line: float
    last_n_games: int = 10
    season: str = CURRENT_SEASON
    opponent: Optional[str] = None   # full team name, e.g. "Houston Rockets"


class PredictRequest(BaseModel):
    player_id: str
    opponent: str
    without_teammate_ids: Optional[list[str]] = None
    season: str = CURRENT_SEASON
    is_home: Optional[bool] = None
    spread: Optional[float] = None


@router.post("/predict")
def predict_game(req: PredictRequest):
    result = predict_game_performance(
        player_id=req.player_id,
        opponent=req.opponent,
        without_teammate_ids=req.without_teammate_ids,
        season=req.season,
        is_home=req.is_home,
        spread=req.spread,
    )
    return result


@router.get("/series-flow/{athlete_id}")
def series_flow(athlete_id: str, _: dict = Depends(get_current_user)):
    return get_series_flow(athlete_id)


@router.post("/analyze")
def analyze_prop(req: PropRequest, _: dict = Depends(get_current_user)):
    return analyze_player_prop(
        player_id=req.player_id,
        prop=req.prop,
        line=req.line,
        last_n_games=req.last_n_games,
        season=req.season,
        opponent=req.opponent,
    )
