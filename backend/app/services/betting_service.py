"""
Analyses historical player events to generate a bet recommendation.
This is the core logic — expand with your own model over time.
"""
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from nba_api.stats.static import teams as nba_teams_static
from app.services.nba_service import (
    get_player_game_log, get_player_season_averages, get_team_defensive_matchup,
    get_team_pace_map, get_player_team_abbr, _ESPN_TO_NBA_ABBR,
    get_player_foul_trouble, get_player_shot_zones, get_paint_cause_analysis,
    get_player_injury_status, CURRENT_SEASON, get_season_phase,
)
from app.services.box_score_service import (
    get_position_defense, get_usage_profiles, get_last_season_averages, get_teammate_shots,
)

PRED_PROPS = ["PTS", "REB", "AST", "STL", "BLK", "3PT", "3PA", "FTM", "2PM", "FTA", "2PA"]
_COMBOS    = {"PTS+REB+AST": ["PTS", "REB", "AST"], "PTS+REB": ["PTS", "REB"],
              "PTS+AST": ["PTS", "AST"], "AST+REB": ["AST", "REB"]}
_SHRINK_K            = 8    # games shrinkage: pulls toward season avg
_SERIES_K            = 2    # series shrinkage: looser — even 1 game carries real signal
_DECAY               = 0.75 # recency decay per game (1.0 = equal weight, lower = heavier on recent)
_SERIES_DECAY        = 0.50 # heavier decay for series games — most recent game is the current truth
_REGRESS_K           = 4    # regression-to-mean anchor: higher = slower to trust deviations
_HOME_AWAY_K         = 10   # home/away split: slightly conservative (location is a weaker signal)
_DEF_ADJ_DAMPEN_K    = 1    # defender adj dampening: 1 series game → 50%, 2 → 33%, 3 → 25%
_MIN_WARNING_THRESH   = 0.75 # flag if last series game minutes < 75% of season average
_MIN_RESTRICTION_THRESH = 0.80 # last3 avg min < 80% of season avg → scale predictions down
_MIN_RISE_WEIGHT     = 0.30 # last3 avg min above season avg → raise by 30% of the rise (see min_rise_scale)
_MINUTES_SPIKE_RATIO  = 1.4  # last series game minutes > 1.4× prior avg → scale down counting stats
_BLOWOUT_MIN_THRESH   = 0.85 # last series game minutes < 85% of ref avg → scale up (blowout normalization)
_SERIES_DROP_RATIO   = 0.5  # last val < 0.5× prior series avg → opponent mid-series adjustment
_SERIES_SPIKE_RATIO  = 1.8  # last val > 1.8× prior series avg → outlier; use unweighted avg
_REGRESS_DAMPEN      = 0.5  # regression-to-mean pull strength
_PLAYOFF_K           = 10   # prior-round playoff games: conservative weight (different opponent, same intensity)
# Regular-season weights, backtested 2026-11-18 on 770 games (re-check as the season fills in):
_POS_DEF_WEIGHT      = 0.5  # opponent PTS/min allowed to player's position vs league
_POS_DEF_K           = 10   # opponent games for position-defense shrinkage
# No defender-matchup term in the regular season: last season's matchups vs the current
# roster pointed the right way 52% of the time (noise), and stats.nba.com blocks Railway.
# Last season's per-game average blended into this season's, worth K games (fades as games
# accumulate). Backtested 2026-11-19 on 1,645 games: every stat improved, PTS -0.069 MAE
# [-0.129, -0.008]; low-count stats want more history. Needs 10+ games last season.
_LAST_SEASON_K         = {"PTS": 5, "REB": 5, "AST": 5, "3PT": 5, "STL": 20, "BLK": 20}
_LAST_SEASON_MIN_GAMES = 10
# Key absence: an out teammate who starts and has high usage (≈ top 20%), newly out (played
# 3+ of the player's last 5) — the model can't price the role change, so bets get a warning
_KEY_USAGE           = 24.0
_KEY_START_RATE      = 0.5


def _get_prior_round_context(prior_postseason: list[dict], game_n: int) -> dict:
    """
    Returns stats from game N of the player's most recent prior playoff series.
    prior_postseason: all postseason games outside the current series, most-recent-first.
    game_n: the game number being predicted (n_series + 1).
    """
    if not prior_postseason or game_n < 1:
        return {}
    prev_opp = prior_postseason[0].get("opponent_name", "")
    prev_series = [g for g in prior_postseason if g.get("opponent_name") == prev_opp]
    if not prev_series:
        return {}
    chrono = list(reversed(prev_series))  # G1 first
    return {
        "opponent":      prev_opp,
        "series_length": len(prev_series),
        "game_n":        game_n,
        "game_n_stats":  chrono[game_n - 1] if len(chrono) >= game_n else None,
        "series_avgs":   {prop: _avg(prev_series, prop) for prop in PRED_PROPS},
    }


def _parse_stat(value) -> float:
    """Handle plain numbers and ESPN's 'made-attempted' strings like '2-5'."""
    try:
        return float(str(value or 0).split("-")[0])
    except ValueError:
        return 0.0


def _avg(games: list[dict], prop: str) -> float:
    vals = [_parse_stat(g.get(prop, 0)) for g in games]
    return round(sum(vals) / len(vals), 1) if vals else 0.0


def _wavg(games: list[dict], prop: str, decay: float = _DECAY) -> float:
    """Exponentially decay-weighted average — index 0 (most recent) gets weight 1.0."""
    vals = [_parse_stat(g.get(prop, 0)) for g in games]
    if not vals:
        return 0.0
    weights = [decay ** i for i in range(len(vals))]
    total_w = sum(weights)
    return round(sum(v * w for v, w in zip(vals, weights)) / total_w, 1)


def _stddev(games: list[dict], prop: str) -> Optional[float]:
    """Population std dev of a stat across games. None if fewer than 3 games."""
    vals = [_parse_stat(g.get(prop, 0)) for g in games]
    if len(vals) < 3:
        return None
    mean = sum(vals) / len(vals)
    variance = sum((v - mean) ** 2 for v in vals) / len(vals)
    return round(variance ** 0.5, 2)


def _weight(n: int, k: int = _SHRINK_K) -> float:
    """Bayesian shrinkage weight: 0 with no data, approaches 1 with large n."""
    return n / (n + k)



def _find_nba_abbr(opponent: str) -> Optional[str]:
    """Resolve any opponent string (full name, nickname, abbr) to an nba_api abbreviation."""
    needle = opponent.strip().lower()
    for team in nba_teams_static.get_teams():
        if (needle == team["abbreviation"].lower()
                or needle in team["full_name"].lower()
                or needle == team["nickname"].lower()
                or needle == team["city"].lower()):
            return team["abbreviation"]
    # Fallback: try ESPN→NBA mapping
    return _ESPN_TO_NBA_ABBR.get(opponent.strip().upper())


def _filter_vs(games: list[dict], opponent: str) -> list[dict]:
    needle = opponent.strip().lower()
    return [
        g for g in games
        if needle in g.get("opponent_name", "").lower()
        or needle in g.get("opponent_abbr", "").lower()
        or needle in g.get("matchup", "").lower()
    ]


def _filter_series(opp_games: list[dict], max_gap_days: int = 10) -> list[dict]:
    """
    Current playoff series: most-recent consecutive games vs opponent
    with no gap larger than max_gap_days between them.
    A gap >10 days signals a series/season boundary (playoff series games
    are 2-4 days apart; regular-season-to-playoff gap is typically 2+ weeks).
    """
    if not opp_games:
        return []
    # Only treat postseason games as a series — avoids regular season games
    # bleeding in when a new playoff series starts with no games played yet
    if "Postseason" not in opp_games[0].get("season_type", ""):
        return []
    series = [opp_games[0]]
    anchor_type = opp_games[0].get("season_type", "")
    for i in range(1, len(opp_games)):
        try:
            t_newer = datetime.fromisoformat(opp_games[i - 1]["date"].replace("Z", "+00:00"))
            t_older = datetime.fromisoformat(opp_games[i]["date"].replace("Z", "+00:00"))
            game_type = opp_games[i].get("season_type", "")
            if (t_newer - t_older).days <= max_gap_days and (not anchor_type or not game_type or game_type == anchor_type):
                series.append(opp_games[i])
            else:
                break  # gap too large or crossed a season-type boundary
        except Exception:
            break
    return series


def _parse_fga(game: dict) -> float:
    """Extract field goal attempts from ESPN's 'made-attempted' FG string."""
    fg = str(game.get("FG", "0-0"))
    if "-" in fg:
        parts = fg.split("-")
        try:
            return float(parts[1]) if len(parts) > 1 else 0.0
        except ValueError:
            return 0.0
    return 0.0


def _role_index(game: dict) -> Optional[float]:
    """AST / (AST + FGA). 1.0 = pure facilitator, 0.0 = pure scorer."""
    ast = _parse_stat(game.get("AST", 0))
    fga = _parse_fga(game)
    total = ast + fga
    return round(ast / total, 2) if total > 0 else None


def _detect_role_pattern(series_games: list[dict]) -> dict:
    """
    Returns the role pattern across series games (most recent first).
    pattern: 'alternating' | 'trending_scorer' | 'trending_facilitator' | 'scorer' | 'facilitator' | 'unknown'
    """
    indices = [i for i in [_role_index(g) for g in series_games] if i is not None]
    if not indices:
        return {"pattern": "unknown", "last_role": None, "indices": []}

    last_role = "facilitator" if indices[0] >= 0.45 else "scorer"

    if len(indices) < 2:
        return {"pattern": last_role, "last_role": last_role, "indices": indices}

    prev_role = "facilitator" if indices[1] >= 0.45 else "scorer"

    if last_role != prev_role:
        pattern = "alternating"
    elif last_role == "scorer":
        pattern = "trending_scorer"
    else:
        pattern = "trending_facilitator"

    return {"pattern": pattern, "last_role": last_role, "indices": indices}


def _generate_summary(
    opponent: str,
    props_out: dict,
    sample_sizes: dict,
    pace_ratio: float,
    without_teammate_ids: Optional[list[str]],
    foul_trouble: dict,
    shot_zones: dict,
    role_pattern: dict,
    is_home: Optional[bool],
) -> str:
    pts = props_out.get("PTS", {})
    ast = props_out.get("AST", {})
    n_series = sample_sizes.get("series", 0)
    parts = []

    # Role pattern — lead with this if we have series data, it's the most actionable signal
    if n_series >= 2 and role_pattern.get("pattern") not in ("unknown", None):
        p = role_pattern["pattern"]
        lr = role_pattern["last_role"]
        ri = role_pattern.get("indices", [])
        ri_strs = [f"G{i+1}: {round(v*100)}% AST-rate" for i, v in enumerate(ri)]
        if p == "alternating":
            next_role = "facilitator" if lr == "scorer" else "scorer"
            parts.append(
                f"Role has alternated each game this series ({', '.join(ri_strs)}) — "
                f"last game was {lr}-first, projection leans {next_role} for Game {n_series + 1}."
            )
        elif p == "trending_scorer":
            parts.append(f"Scoring-first in both series games ({', '.join(ri_strs)}) — slight scorer continuation edge applied.")
        elif p == "trending_facilitator":
            parts.append(f"Facilitator-first in both series games ({', '.join(ri_strs)}) — slight playmaker continuation applied, dampening PTS.")

    # Pace
    if abs(pace_ratio - 1.0) >= 0.04:
        pct = round(abs(1 - pace_ratio) * 100, 1)
        direction = "slower" if pace_ratio < 1.0 else "faster"
        parts.append(
            f"Matchup pace is {pct}% {direction} than regular season, pulling all averages {'down' if pace_ratio < 1.0 else 'up'} before blending."
        )

    # Without teammate effect on scoring
    if without_teammate_ids and pts.get("without_teammate_avg") is not None and pts.get("season_avg") is not None:
        diff = round(pts["without_teammate_avg"] - pts["season_avg"], 1)
        if abs(diff) >= 1.5:
            direction = "higher" if diff > 0 else "lower"
            parts.append(
                f"Without his teammates, scoring avg runs {abs(diff)} pts {direction} ({pts['without_teammate_avg']} vs {pts['season_avg']} season) — heavier usage load factored in."
            )

    # Series form vs corrections
    if n_series >= 1 and pts.get("series_avg") is not None:
        parts.append(
            f"Series average of {pts['series_avg']} pts across {n_series} game{'s' if n_series > 1 else ''}."
        )

    # Defender matchup
    def_adj = pts.get("defender_adj")
    if def_adj is not None and abs(def_adj) >= 0.8:
        direction = "favorable" if def_adj > 0 else "unfavorable"
        parts.append(
            f"Defender matchup is {direction} ({'+' if def_adj > 0 else ''}{def_adj} pts) based on possession-level matchup data vs {opponent}."
        )

    # Foul trouble
    if foul_trouble.get("warning"):
        avg_f = foul_trouble.get("avg_fouls", 0)
        parts.append(
            f"Foul trouble risk ({avg_f} fouls/game avg in series) applies a minutes-reduction to all counting stats."
        )

    # Shot zone drift
    if shot_zones and shot_zones.get("paint_drift_warning"):
        drift = shot_zones.get("drift", {}).get("paint", 0.0)
        parts.append(
            f"Paint access down {round(abs(drift) * 100, 1)}pp in this series vs baseline — shot zone adjustment applied to PTS."
        )

    # Road game note
    if is_home is False and n_series == 0:
        parts.append(f"Road game vs {opponent}.")

    return " ".join(parts[:5])


def _compute_blowout_risk(series_games: list[dict]) -> dict:
    default = {"warning": False, "team_trailing": False, "series_record": None, "message": ""}
    if not series_games:
        return default
    s_wins   = sum(1 for g in series_games if g.get("result") == "W")
    s_losses = sum(1 for g in series_games if g.get("result") == "L")
    record_str = f"{s_wins}-{s_losses}"
    if s_losses > s_wins:
        return {"warning": True, "team_trailing": True, "series_record": record_str, "message": (
            f"Team is down {record_str} in this series. "
            "Desperation game script risk — secondary scorers on the losing team "
            "can exceed projections in garbage time or comeback attempts. "
            "Treat UNDER bets on role players with extra caution."
        )}
    if s_wins > s_losses:
        return {"warning": True, "team_trailing": False, "series_record": record_str, "message": (
            f"Team leads {record_str} in this series. "
            "If this game becomes a blowout, starters may be rested late. "
            "OVER bets on stars carry sit-risk; UNDER bets on role players carry garbage-time inflation risk."
        )}
    return default  # tied series


def _compute_pace_ratio(
    player_id: str, opponent: str, season: str
) -> tuple[float, Optional[float], Optional[float], str]:
    """Returns (pace_ratio, player_pace, matchup_pace, pace_source)."""
    try:
        player_espn_abbr = get_player_team_abbr(player_id)
        if not player_espn_abbr:
            return 1.0, None, None, "none"
        player_nba_abbr = _ESPN_TO_NBA_ABBR.get(player_espn_abbr.upper(), player_espn_abbr.upper())
        opp_nba_abbr    = _find_nba_abbr(opponent)
        reg_paces       = get_team_pace_map(season, "Regular Season")
        playoff_paces   = get_team_pace_map(season, "Playoffs")
        player_pace     = reg_paces.get(player_nba_abbr)
        if player_pace and opp_nba_abbr:
            p1 = playoff_paces.get(player_nba_abbr) or player_pace
            p2 = playoff_paces.get(opp_nba_abbr) or reg_paces.get(opp_nba_abbr)
            if p2:
                matchup_pace = (p1 + p2) / 2
                pace_ratio   = matchup_pace / player_pace
                pace_source  = "playoffs" if playoff_paces.get(player_nba_abbr) else "regular_season"
                return pace_ratio, player_pace, matchup_pace, pace_source
        return 1.0, player_pace, None, "none"
    except Exception:
        return 1.0, None, None, "none"


def _compute_shot_zone_factors(
    paint_drift: float,
    series_shot_attempts: int,
    player_id: str,
    opponent: str,
    series_games: list[dict],
    season: str,
) -> tuple[dict[str, float], dict]:
    """Returns (shot_zone_factors, paint_cause). Both empty dicts when conditions not met."""
    _SZ_MULT  = {"PTS": 0.30, "REB": 0.25, "BLK": 0.25, "AST": 0.15, "FTM": 0.40}
    _SZ_FLOOR = {"PTS": 0.90, "REB": 0.92, "BLK": 0.92, "AST": 0.94, "FTM": 0.82}
    if paint_drift >= -0.12 or series_shot_attempts < 4:
        return {}, {}
    try:
        paint_cause = get_paint_cause_analysis(player_id, opponent, series_games, season)
    except Exception:
        paint_cause = {"cause": "insufficient_data", "details": {}}
    if paint_cause.get("cause") not in ("opponent_scheme", "insufficient_data"):
        return {}, paint_cause
    factors = {
        stat: max(_SZ_FLOOR[stat], 1.0 + paint_drift * _SZ_MULT[stat])
        for stat in _SZ_MULT
    }
    return factors, paint_cause


def predict_game_performance(
    player_id: str,
    opponent: str,
    without_teammate_ids: Optional[list[str]],
    season: str = CURRENT_SEASON,
    is_home: Optional[bool] = None,
    spread: Optional[float] = None,
    phase: Optional[str] = None,
) -> dict:
    """
    Projects per-stat expected values for an upcoming game.

    phase: 'regular' or 'playoffs' (default: detected from ESPN). Playoff-only signals
    (series games, prior rounds) are naturally empty in the regular season; the few
    places that would otherwise misbehave without them branch on phase explicitly.

    Formula (additive, Bayesian-shrunk):
      expected_PTS = season_avg
        + (opp_team_avg  - season_avg) * weight(n_opp_games,  K=8)   # box-score vs this team
        + (wo_avg        - season_avg) * weight(n_wo_games,   K=8)   # without teammate
        + (last5_avg     - season_avg) * weight(5,            K=8)   # recent form
        + (def_factor-1) * season_avg * weight(total_poss,   K=50)  # possession-level defender adjustment

    def_factor = team_matchup_fg_pct / season_fg_pct
      Aggregates FG% allowed across ALL opponent defenders vs this player.
      K=50 possessions so thin samples barely move the needle.

    All other stats (REB/AST/STL/BLK/3PT) use the first three terms only —
    possession-level matchup data only gives reliable signal for PTS via FG%.

    Regular season: no defender term; PTS is instead scaled by the opponent's points
    allowed to the player's position (_POS_DEF_WEIGHT).
    """
    phase = phase or get_season_phase()
    regular = phase == "regular"

    # --- Phase 1: all independent network calls in parallel ---
    with ThreadPoolExecutor(max_workers=10) as pool:
        f_all_games     = pool.submit(get_player_game_log, player_id, season)
        f_official_avgs = pool.submit(get_player_season_averages, player_id, season)
        f_def_matchup   = pool.submit(get_team_defensive_matchup, player_id, opponent, season) if not regular else None
        f_pos_def       = pool.submit(get_position_defense, player_id, opponent) if regular else None
        f_last_season   = pool.submit(get_last_season_averages, player_id) if regular else None
        # No pace in the regular season: backtested 2026-11-19, team paces are close enough that
        # the ratio stays within ±2% and changed no stat's accuracy; stats.nba.com also stalls Railway
        f_pace          = pool.submit(_compute_pace_ratio, player_id, opponent, season) if not regular else None
        f_injury        = pool.submit(get_player_injury_status, player_id)
        tm_futures      = {
            tid: pool.submit(get_player_game_log, tid, season)
            for tid in (without_teammate_ids or [])
        }

    all_games     = f_all_games.result()
    official_avgs = f_official_avgs.result()
    def_matchup   = f_def_matchup.result() if f_def_matchup else {}
    pace_ratio, player_pace, matchup_pace, pace_source = f_pace.result() if f_pace else (1.0, None, None, "none")
    try:
        injury_status = f_injury.result()
    except Exception:
        injury_status = "Active"
    try:
        pos_def = f_pos_def.result() if f_pos_def else None
    except Exception as e:
        print(f"[position_defense] lookup failed: {e}")
        pos_def = None
    try:
        last_season = f_last_season.result() if f_last_season else None
    except Exception as e:
        print(f"[last_season] lookup failed: {e}")
        last_season = None
    if last_season and last_season["games"] < _LAST_SEASON_MIN_GAMES:
        last_season = None
    tm_game_logs: dict[str, list[dict]] = {tid: f.result() for tid, f in tm_futures.items()}

    if not all_games:
        return {}

    last5_games   = all_games[:5]

    season_pf  = official_avgs.get("PF", 0.0)
    season_min = official_avgs.get("MIN", 0.0)
    pf_per_36  = round(season_pf / season_min * 36, 1) if season_min > 0 else 0.0

    min_std_dev = _stddev(all_games[:15], "MIN")

    # Blowout spread penalty: road underdog in a big spread game sees suppressed stats
    # from game-script distortion (chasing, desperate shot selection, reduced Q4 run).
    # Positive spread = player's team is underdog by that many points.
    spread_blowout_penalty = 1.0
    if spread is not None and is_home is False and spread >= 7:
        spread_blowout_penalty = max(0.80, 1.0 - ((spread - 7) / 3.5) * 0.05)
    opp_games     = _filter_vs(all_games, opponent)
    series_games  = _filter_series(opp_games)

    if without_teammate_ids:
        tm_game_ids: set[str] = set()
        for logs in tm_game_logs.values():
            tm_game_ids.update(g["game_id"] for g in logs)
        wo_games = [g for g in all_games if g["game_id"] not in tm_game_ids]
        ix_games = [g for g in opp_games  if g["game_id"] not in tm_game_ids]
    else:
        wo_games = all_games
        ix_games = opp_games

    home_games     = [g for g in all_games if g.get("home_away") == "home"]
    away_games     = [g for g in all_games if g.get("home_away") == "away"]
    location_games = (home_games if is_home else away_games) if is_home is not None else None

    n_season   = len(all_games)
    n_opp      = len(opp_games)
    n_wo       = len(wo_games)
    n_ix       = len(ix_games)
    n_l5       = len(last5_games)
    n_series   = len(series_games)
    n_location = len(location_games) if location_games is not None else 0

    # --- Series game IDs (used by foul trouble + shot zones) ---
    series_game_ids    = [g["game_id"] for g in series_games if g.get("game_id")]
    series_game_id_set = set(series_game_ids)
    # Baseline = most recent non-series games (up to 5) for shot zone comparison
    baseline_game_ids  = [g["game_id"] for g in all_games if g.get("game_id") and g["game_id"] not in series_game_id_set][:5]

    # --- Phase 2: PBP calls — playoffs only (needs current-series games) ---
    foul_trouble: dict = {}
    shot_zones: dict   = {}
    if phase == "playoffs" and series_game_ids:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_foul  = pool.submit(get_player_foul_trouble, player_id, series_game_ids)
            f_shots = pool.submit(get_player_shot_zones, player_id, series_game_ids, baseline_game_ids)
        try:
            foul_trouble = f_foul.result()
        except Exception:
            pass
        try:
            shot_zones = f_shots.result()
        except Exception:
            pass

    # --- Minutes flag ---
    # Warn if the most recent series game saw the player in a significantly
    # reduced role vs their season average (coaching decision / benching).
    season_avg_min   = _parse_stat(official_avgs.get("MIN", 0))
    # Ejection/forced-exit filter: if the most recent series game has < 40% of the prior-series
    # average minutes, its stats are artificial (ejection, early injury, foul-trouble benching).
    # Drop it so it doesn't anchor the projection. Uses prior-series avg as the reference because
    # injury-shortened regular seasons can depress season_avg_min below a meaningful threshold.
    # Games at 40-75% of normal minutes are handled by the blowout scaling below (1.5x scale-up).
    if n_series >= 2 and season_avg_min > 0:
        _last_min      = _parse_stat(series_games[0].get("MIN", 0))
        _prior_min_avg = sum(_parse_stat(g.get("MIN", 0)) for g in series_games[1:]) / (n_series - 1)
        _ref_min       = max(_prior_min_avg, season_avg_min * 0.85)
        if _ref_min > 0 and _last_min < _ref_min * 0.40:
            series_games = series_games[1:]
            n_series -= 1
    series_game_mins = [_parse_stat(g.get("MIN", 0)) for g in series_games]
    last5_mins       = [_parse_stat(g.get("MIN", 0)) for g in last5_games]
    last_series_min  = series_game_mins[0] if series_game_mins else None
    last5_avg_min    = round(sum(last5_mins) / len(last5_mins), 1) if last5_mins else None
    min_warning      = (
        last_series_min is not None
        and season_avg_min > 0
        and last_series_min < _MIN_WARNING_THRESH * season_avg_min
    )

    last3_mins    = [_parse_stat(g.get("MIN", 0)) for g in all_games[:3]]
    last3_avg_min = round(sum(last3_mins) / len(last3_mins), 1) if last3_mins else None
    # Rising minutes carry into the next game (+13.9% vs season when last 3 were 10%+ above), and the
    # projection ran 7% low for them. Raise by 30% of the rise. Fit on 2026-11-20..12-06 model picks,
    # checked on 12-07..12-14: error -2.3% for these players (money_test_scripts/minutes_trend_up.py).
    min_rise_scale = 1.0
    if last3_avg_min is not None and season_avg_min >= 12 and n_season >= 8 and last3_avg_min > season_avg_min:
        min_rise_scale = round(1 + _MIN_RISE_WEIGHT * (last3_avg_min / season_avg_min - 1), 3)
    min_restriction_scale = 1.0
    if (last3_avg_min is not None
            and season_avg_min > 0
            and last3_avg_min < _MIN_RESTRICTION_THRESH * season_avg_min):
        min_restriction_scale = round(last3_avg_min / season_avg_min, 3)

    # Series-compression check: catches players with elevated playoff roles (series_avg_min >>
    # season_avg_min) where the season baseline is irrelevant. If the most recent series game
    # is below 80% of the series average, the role is shrinking within this series.
    if n_series >= 3 and series_game_mins:
        series_avg_min_val = sum(series_game_mins) / n_series
        if series_avg_min_val > 0 and series_game_mins[0] < _MIN_RESTRICTION_THRESH * series_avg_min_val:
            series_compression_scale = round(series_game_mins[0] / series_avg_min_val, 3)
            min_restriction_scale = min(min_restriction_scale, series_compression_scale)

    all_postseason      = [g for g in all_games if "Postseason" in g.get("season_type", "")]
    last3_post_mins     = [_parse_stat(g.get("MIN", 0)) for g in all_postseason[:3]]
    minutes_declining   = (
        len(last3_post_mins) >= 3
        and last3_post_mins[0] < last3_post_mins[1] < last3_post_mins[2]
    )

    # --- Prior-round playoff context ---
    # All postseason games from earlier rounds (not in the current series).
    # Used to: (1) blend a playoff-calibrated baseline into predictions, and
    # (2) surface the player's game-N stats from their prior series as context.
    prior_postseason = [
        g for g in all_postseason
        if g.get("game_id") not in series_game_id_set
    ]
    n_prior_post    = len(prior_postseason)
    prior_round_ctx = _get_prior_round_context(prior_postseason, n_series + 1)

    # --- Key absences: newly-out high-usage starters (warning only, no adjustment) ---
    key_absences = []
    if tm_game_logs:
        try:
            profiles = get_usage_profiles(list(tm_game_logs))
        except Exception as e:
            print(f"[key_absences] usage lookup failed: {e}")
            profiles = {}
        last5_ids = {g["game_id"] for g in last5_games}
        for tid, logs in tm_game_logs.items():
            prof = profiles.get(tid)
            tm_ids = {g["game_id"] for g in logs}
            if (prof and prof["usage"] >= _KEY_USAGE and prof["start_rate"] >= _KEY_START_RATE
                    and len(tm_ids & last5_ids) >= 3):
                key_absences.append({
                    **prof,
                    "games_without": sum(1 for g in all_games if g["game_id"] not in tm_ids),
                })

    # --- Missing/returning teammates' shots (a note on the bet only, no adjustment) ---
    # Tested 2026-11-30: scaling projections by it helped against a simplified baseline, but
    # didn't improve odds error on 9 Kalshi nights
    teammate_shots = None
    if regular:
        try:
            teammate_shots = get_teammate_shots(player_id, without_teammate_ids or [])
        except Exception as e:
            print(f"[teammate_shots] lookup failed: {e}")

    # --- Minutes redistribution: when teammates are out, estimate expanded role ---
    # Only fires when active player has series data (establishes their baseline minutes)
    # and at least one missing player contributes freed minutes.
    # No regular-season version: backtested 2026-11-18 on 442 games with a regular teammate
    # out, a last-5-minutes boost projected +3.3 min vs +1.1 actually played and made
    # PTS/REB/3PT less accurate at every strength tried.
    minutes_scale     = 1.0
    projected_minutes = None
    if tm_game_logs and n_series >= 1 and series_game_mins:
        series_min = sum(series_game_mins) / len(series_game_mins)
        if series_min > 0:
            freed_min = 0.0
            for _, tm_logs in tm_game_logs.items():
                tm_opp_games = _filter_vs(tm_logs, opponent)
                tm_series    = _filter_series(tm_opp_games)
                if tm_series:
                    tm_mins    = [_parse_stat(g.get("MIN", 0)) for g in tm_series]
                    freed_min += sum(tm_mins) / len(tm_mins)
                elif tm_logs:
                    # Player injured before series started — use recent avg as proxy
                    recent_mins = [_parse_stat(g.get("MIN", 0)) for g in tm_logs[:5]]
                    if recent_mins:
                        freed_min += sum(recent_mins) / len(recent_mins)
            if freed_min > 0:
                share         = series_min / 240.0  # player's fraction of team minutes
                projected_min = min(46.0, series_min + freed_min * share)
                minutes_scale = min(1.5, projected_min / series_min)
                projected_minutes = round(projected_min, 1)

    blowout_risk = _compute_blowout_risk(series_games)

    # Foul trouble minutes reduction: each foul above 2 costs ~2.5 min
    # Cap reduction at 15% so the adjustment stays conservative
    avg_fouls = foul_trouble.get("avg_fouls", 0.0)
    if avg_fouls > 2.0 and season_avg_min > 0:
        mins_lost = (avg_fouls - 2.0) * 2.5
        foul_adj_factor = max(0.85, 1.0 - mins_lost / season_avg_min)
    else:
        foul_adj_factor = 1.0

    # Shot zone paint drift — negative adjustment to PTS when player is pushed off paint
    paint_drift = shot_zones.get("drift", {}).get("paint", 0.0) if shot_zones else 0.0
    series_shot_attempts = shot_zones.get("series", {}).get("total_attempts", 0) if shot_zones else 0

    shot_zone_factors, paint_cause = _compute_shot_zone_factors(
        paint_drift, series_shot_attempts, player_id, opponent, series_games, season
    )

    # --- Role pattern (facilitator vs scorer) from series PBP box scores ---
    role_pattern = _detect_role_pattern(series_games)

    # Role adjustment factors — only applied when we have 2+ series games
    role_pts_factor = 1.0
    role_ast_factor = 1.0
    if n_series >= 2:
        p  = role_pattern["pattern"]
        lr = role_pattern["last_role"]
        if p == "alternating":
            if lr == "scorer":
                # Last game scorer → predict bounce to facilitator
                role_pts_factor = 0.93
                role_ast_factor = 1.12
            else:
                # Last game facilitator → predict bounce to scorer
                role_pts_factor = 1.07
                role_ast_factor = 0.90
        elif p == "trending_scorer":
            role_pts_factor = 1.03
            role_ast_factor = 0.96
        elif p == "trending_facilitator":
            role_pts_factor = 0.97
            role_ast_factor = 1.04

    # --- Possession-level defender adjustment (PTS only) ---
    # def_matchup and pace_ratio already fetched in Phase 1 parallel block above
    # ESPN stores FG% as e.g. 51.5 (percentage); convert to decimal
    _raw_fg = official_avgs.get("FG%") or official_avgs.get("FG_PCT") or 0.0
    season_fg_pct = _raw_fg / 100.0 if _raw_fg > 1.0 else _raw_fg
    def_factor      = 1.0
    def_poss        = 0
    def_season_used = None

    if def_matchup and season_fg_pct and def_matchup.get("total_fga", 0) >= 5:
        def_factor      = def_matchup["team_fg_pct"] / season_fg_pct
        def_poss        = def_matchup["total_poss"]
        def_season_used = f"{def_matchup['season']} {def_matchup['season_type']}"

    # K=50 possessions for defender weight (vs K=8 games for box-score factors)
    def_w = def_poss / (def_poss + 50) if def_poss else 0.0

    # Position defense multiplier for PTS, shrunk by how many games the opponent has played
    pos_def_factor = 1.0
    if pos_def:
        shrink = pos_def["n_games"] / (pos_def["n_games"] + _POS_DEF_K)
        pos_def_factor = 1.0 + _POS_DEF_WEIGHT * shrink * (pos_def["raw_factor"] - 1.0)

    props_out = {}
    for prop in PRED_PROPS:
        raw_season_avg = official_avgs.get(prop) if official_avgs.get(prop) else _avg(all_games, prop)

        # Apply pace ratio to all per-game averages derived from regular-season data.
        # series_avg is already at the matchup pace — do not scale it.
        season_avg = round(raw_season_avg * pace_ratio, 1)
        opp_avg    = round(_avg(opp_games,    prop) * pace_ratio, 1) if n_opp  else season_avg
        wo_avg     = round(_avg(wo_games,     prop) * pace_ratio, 1) if n_wo   else season_avg
        l5_avg     = round(_wavg(last5_games, prop) * pace_ratio, 1) if n_l5   else season_avg
        ix_avg     = round(_avg(ix_games,     prop) * pace_ratio, 1) if n_ix   else None
        # Prior-round playoff avg — not pace-adjusted (already at playoff pace).
        playoff_avg = round(_avg(prior_postseason, prop), 1) if n_prior_post > 0 else None
        # Minutes spike: if the most recent series game had >40% more minutes than
        # the prior series average, scale that game's counting stats down proportionally
        # before computing averages. Prevents heavy-usage outlier games (e.g. a bench
        # player doubling their usual role for one game) from inflating projections.
        series_games_adj = list(series_games)
        if n_series >= 1 and season_avg_min > 0:
            last_min = _parse_stat(series_games[0].get("MIN", 0))
            ref_min  = (
                sum(_parse_stat(g.get("MIN", 0)) for g in series_games[1:]) / (n_series - 1)
                if n_series >= 2 else season_avg_min
            )
            # Floor the reference at 85% of season avg — prevents a single foul-trouble
            # or blowout game from making normal minutes look like a spike next game.
            ref_min = max(ref_min, season_avg_min * 0.85)
            if ref_min > 0 and last_min > 0:
                if last_min > ref_min * _MINUTES_SPIKE_RATIO:
                    # Spike: unusually high minutes — scale counting stats down
                    min_scale      = ref_min / last_min
                    adjusted       = dict(series_games[0])
                    adjusted[prop] = round(_parse_stat(series_games[0].get(prop, 0)) * min_scale, 1)
                    series_games_adj = [adjusted] + list(series_games[1:])
                elif last_min < ref_min * _BLOWOUT_MIN_THRESH:
                    # Blowout: garbage-time minutes — scale stats up to estimate full-minutes
                    # output. Cap at 1.5× to avoid inflating short-stint outliers.
                    blowout_scale  = min(ref_min / last_min, 1.5)
                    adjusted       = dict(series_games[0])
                    adjusted[prop] = round(_parse_stat(series_games[0].get(prop, 0)) * blowout_scale, 1)
                    series_games_adj = [adjusted] + list(series_games[1:])

        # Outlier cap: with only 1-2 series games, a freak stat line anchors the series avg
        # too heavily. Cap any single game that exceeds 2.5× season avg at 1.5× season avg
        # before feeding into series calculations. Prevents one 12-block game from projecting 5+ blocks.
        if n_series <= 2:
            raw_season = _parse_stat(official_avgs.get(prop) or 0) or _avg(all_games, prop)
            if raw_season > 0.5:
                capped = []
                for sg in series_games_adj:
                    val = _parse_stat(sg.get(prop, 0))
                    if val > raw_season * 2.5:
                        sg = dict(sg)
                        sg[prop] = round(raw_season * 1.5, 1)
                    capped.append(sg)
                series_games_adj = capped

        series_avg          = _avg(series_games_adj,  prop)                          if n_series else None
        series_avg_weighted = _wavg(series_games_adj, prop, decay=_SERIES_DECAY)     if n_series else None

        # Detect opponent mid-series adjustment: most recent game dropped >50% vs prior series avg.
        # Signals a deliberate defensive scheme change, not random variance.
        # Also detect upward spikes (>1.8x prior avg) — treats them as partial outliers by
        # falling back to the unweighted series average so recency decay doesn't over-index.
        series_reversal: Optional[dict] = None
        series_spike = False
        if n_series >= 3:
            # Require 3+ series games so prior_avg is based on ≥2 games.
            # With n_series=2 a single prior game becomes the baseline, making
            # normal game-to-game variance look like a scheme change.
            last_val  = _parse_stat(series_games[0].get(prop, 0))  # use original, not adjusted
            prior_avg = _avg(series_games[1:], prop)
            if prior_avg > 1.0 and last_val < prior_avg * _SERIES_DROP_RATIO:
                series_reversal = {"last": last_val, "prior_avg": round(prior_avg, 1)}
                series_avg_weighted = round(last_val * 0.5 + prior_avg * 0.5, 1)  # 50/50 blend: respect the drop but don't anchor fully
            elif prior_avg > 1.0 and last_val > prior_avg * _SERIES_SPIKE_RATIO:
                series_spike = True
                series_avg_weighted = prior_avg  # anchor to pre-spike baseline, excluding the outlier

        opp_w    = _weight(n_opp)
        wo_w     = _weight(n_wo)
        l5_w     = _weight(n_l5)

        additive = round(
            season_avg
            + (opp_avg - season_avg) * opp_w
            + (wo_avg  - season_avg) * wo_w
            + (l5_avg  - season_avg) * l5_w,
            1,
        )

        if ix_avg is not None and n_ix > 0:
            ix_w     = _weight(n_ix)
            additive = round((1 - ix_w) * additive + ix_w * ix_avg, 1)

        # Prior-round playoff baseline: adjusts toward the player's actual playoff
        # performance level before series blending. Captures playoff-mode intensity,
        # usage, and pace that regular season averages can't reflect.
        if playoff_avg is not None and n_prior_post > 0:
            playoff_w = _weight(n_prior_post, k=_PLAYOFF_K)
            additive  = round(additive + (playoff_avg - season_avg) * playoff_w, 1)

        # Same-series signal: tighter K so even 1 game moves the needle
        if series_avg_weighted is not None and n_series > 0:
            s_w      = _weight(n_series, k=_SERIES_K)
            additive = round((1 - s_w) * additive + s_w * series_avg_weighted, 1)

        # Home/away split — applied after series blend, before defender adj
        loc_avg = None
        if location_games is not None and n_location > 0:
            loc_avg  = round(_avg(location_games, prop) * pace_ratio, 1)
            loc_w    = _weight(n_location, k=_HOME_AWAY_K)
            additive = round(additive + (loc_avg - season_avg) * loc_w, 1)

        # Apply defender adjustment to PTS only.
        # Dampen aggressively once series games exist — 1 actual game is stronger
        # evidence than all pre-series possession history combined.
        if prop == "PTS" and def_w > 0:
            series_dampen = 1.0 - _weight(n_series, k=_DEF_ADJ_DAMPEN_K) if n_series else 1.0
            def_adj  = round((def_factor - 1.0) * season_avg * def_w * series_dampen, 1)
            expected = round(additive + def_adj, 1)
        else:
            def_adj  = 0.0
            expected = additive

        # Regression-to-mean: pull back toward pace-adjusted season_avg.
        # Strength weakens as confirmed series data accumulates. In the regular season
        # n_series is 0, so the pull stays at full strength — backtested 2026-11-18:
        # loosening it with season sample size instead made every stat less accurate.
        n_anchor  = n_series
        revert_w  = 1.0 - _weight(n_anchor, k=_REGRESS_K)
        expected  = round(expected - (expected - season_avg) * revert_w * _REGRESS_DAMPEN, 1)
        # Report the defender adj's effect after the pull above, which shrinks it too
        def_adj   = round(def_adj * (1.0 - revert_w * _REGRESS_DAMPEN), 1)

        pos_def_adj = None
        if prop == "PTS" and pos_def_factor != 1.0:
            before      = expected
            expected    = round(expected * pos_def_factor, 1)
            pos_def_adj = round(expected - before, 1)

        # Foul trouble — proportional minutes reduction on all counting stats
        if foul_adj_factor < 1.0:
            expected = round(expected * foul_adj_factor, 1)

        # Shot zone drift — paint access loss hurts PTS, REB, BLK, AST
        if prop in shot_zone_factors:
            expected = round(expected * shot_zone_factors[prop], 1)

        # Role adjustment — PTS and AST shift based on facilitator/scorer pattern
        if prop == "PTS" and role_pts_factor != 1.0:
            expected = round(expected * role_pts_factor, 1)
        elif prop == "AST" and role_ast_factor != 1.0:
            expected = round(expected * role_ast_factor, 1)

        if phase == "regular":
            # No series in the regular season; trust grows with this season's sample
            confidence = "high" if n_season >= 10 else "medium" if n_season >= 5 else "low"
        elif n_series >= 3 or n_ix >= 3:
            confidence = "high"
        elif n_opp >= 3 and n_wo >= 5:
            confidence = "medium"
        else:
            confidence = "low"

        # Shot profile validator: 3PT prop needs real 3PT volume to be meaningful.
        # If player averages < 1.5 attempts/game the line has structural no-go risk.
        shot_profile_warning = False
        if prop == "3PT" and official_avgs.get("3PA", 10.0) < 1.5:
            shot_profile_warning = True
            confidence = "low"

        # Foul rate risk: high-foul players lose minutes unpredictably in playoffs.
        # PF/36 > 4.0 is the danger zone for counting stats that require floor time.
        foul_rate_warning = False
        if pf_per_36 >= 4.0 and prop in ("REB", "AST", "BLK"):
            foul_rate_warning = True
            if confidence == "high":
                confidence = "medium"

        # Rotation instability: high minute variance = fragmented stints = unreliable volume.
        rotation_risk = False
        if min_std_dev is not None and min_std_dev > 6.0 and prop in ("PTS", "REB", "AST"):
            rotation_risk = True
            if confidence == "high":
                confidence = "medium"

        # Apply spread blowout penalty on counting stats for road underdogs.
        if spread_blowout_penalty < 1.0 and prop in ("PTS", "REB", "AST", "STL", "BLK", "3PT", "FTM"):
            expected = round(expected * spread_blowout_penalty, 1)

        # Minutes redistribution: scale up when key teammates are out and active player
        # is projected to absorb freed minutes. Only scales up (never punishes).
        if minutes_scale > 1.0 and prop in ("PTS", "REB", "AST", "STL", "BLK", "3PT", "FTM"):
            expected = round(expected * minutes_scale, 1)

        # Minutes restriction: scale down when last 3 games show a significant minutes
        # drop vs season avg — captures injury returns, load management, foul trouble trends.
        # Skip when foul_adj_factor already fired: foul trouble is the cause of the short
        # minutes, so applying both penalties double-counts the same lost minutes.
        if min_restriction_scale < 1.0 and foul_adj_factor >= 1.0 and prop in ("PTS", "REB", "AST", "STL", "BLK", "3PT", "FTM", "2PM"):
            expected = round(expected * min_restriction_scale, 1)

        # Last season: shift by how far the blended baseline moves from this season's average
        last_season_avg = None
        if last_season and prop in _LAST_SEASON_K:
            last_season_avg = round(last_season[prop], 1)
            k        = _LAST_SEASON_K[prop]
            blended  = (n_season * raw_season_avg + k * last_season[prop]) / (n_season + k)
            expected = round(max(0.0, expected + blended - raw_season_avg), 1)

        # Rising minutes (not on top of the playoff redistribution, which already projects more minutes)
        if min_rise_scale > 1.0 and minutes_scale <= 1.0 and prop in ("PTS", "REB", "AST", "STL", "BLK", "3PT"):
            expected = round(expected * min_rise_scale, 1)

        wo_direction_warning = bool(without_teammate_ids) and wo_avg < season_avg

        # Std dev from last 15 games — enough sample to measure volatility without going stale
        std_dev = _stddev(all_games[:15], prop)
        # Std dev within the current series — catches within-series volatility season std_dev misses
        series_std_dev = _stddev(series_games_adj, prop) if n_series >= 3 else None

        props_out[prop] = {
            "season_avg":           season_avg,
            "vs_opponent_avg":      opp_avg,
            "without_teammate_avg": wo_avg,
            "last5_avg":            l5_avg,
            "series_avg":           series_avg,
            "intersection_avg":     ix_avg,
            "defender_adj":         def_adj if prop == "PTS" else None,
            "position_def_adj":     pos_def_adj,
            "last_season_avg":      last_season_avg,
            "location_avg":        loc_avg,
            "pace_factor":          round(pace_ratio, 4) if pace_ratio != 1.0 else None,
            "expected":             expected,
            "confidence":           confidence,
            "wo_direction_warning": wo_direction_warning,
            "std_dev":              std_dev,
            "series_std_dev":       series_std_dev,
            "series_reversal":      series_reversal,
            "series_spike":         series_spike,
            "shot_profile_warning": shot_profile_warning,
            "foul_rate_warning":    foul_rate_warning,
            "rotation_risk":        rotation_risk,
            "spread_blowout_applied": spread_blowout_penalty < 1.0,
            "minutes_scale_applied": minutes_scale if minutes_scale > 1.0 else None,
            "minutes_rise_applied":  min_rise_scale if min_rise_scale > 1.0 and minutes_scale <= 1.0 and prop in ("PTS", "REB", "AST", "STL", "BLK", "3PT") else None,
            "playoff_avg":           playoff_avg,
            "prior_round_game_n":    _parse_stat(prior_round_ctx["game_n_stats"].get(prop, 0)) if prior_round_ctx.get("game_n_stats") else None,
        }

    summary = _generate_summary(
        opponent=opponent,
        props_out=props_out,
        sample_sizes={
            "season": n_season, "vs_opponent": n_opp, "series": n_series,
            "without_teammate": n_wo if without_teammate_ids else None,
            "last5": n_l5, "def_poss": def_poss,
        },
        pace_ratio=pace_ratio,
        without_teammate_ids=without_teammate_ids,
        foul_trouble=foul_trouble,
        shot_zones=shot_zones,
        role_pattern=role_pattern,
        is_home=is_home,
    )

    return {
        "player_id":  player_id,
        "opponent":   opponent,
        "phase":      phase,
        "minutes_flag": {
            "warning":           min_warning,
            "season_avg_min":    round(season_avg_min, 1),
            "last_series_min":   last_series_min,
            "last5_avg_min":     last5_avg_min,
            "last3_avg_min":     last3_avg_min,
            "restriction_scale": round(min_restriction_scale, 3) if min_restriction_scale < 1.0 else None,
            "minutes_declining": minutes_declining,
            "series_game_mins":  series_game_mins,
            "min_std_dev":       round(min_std_dev, 2) if min_std_dev is not None else None,
            "projected_minutes": projected_minutes,
            "minutes_scale":     round(minutes_scale, 3) if minutes_scale > 1.0 else None,
        },
        "risk_flags": {
            "pf_per_36":              pf_per_36,
            "foul_rate_high":         pf_per_36 >= 4.0,
            "rotation_instability":   min_std_dev is not None and min_std_dev > 6.0,
            "minutes_declining":      minutes_declining,
            "spread":                 spread,
            "spread_blowout_penalty": round(spread_blowout_penalty, 3) if spread_blowout_penalty < 1.0 else None,
        },
        "pace_info": {
            "player_season_pace": round(player_pace, 1) if player_pace else None,
            "matchup_pace":       round(matchup_pace, 1) if matchup_pace else None,
            "pace_ratio":         round(pace_ratio, 4),
            "source":             pace_source,
        },
        "sample_sizes": {
            "season":           n_season,
            "vs_opponent":      n_opp,
            "series":           n_series,
            "without_teammate": n_wo if without_teammate_ids else None,
            "intersection":     n_ix if without_teammate_ids else None,
            "last5":            n_l5,
            "def_poss":         def_poss,
        },
        "defender_matchup": {
            "season_used":  def_season_used,
            "team_fg_pct":  def_matchup.get("team_fg_pct") if def_matchup else None,
            "season_fg_pct": season_fg_pct,
            "def_factor":   round(def_factor, 3),
            "total_poss":   def_poss,
            "defenders":    def_matchup.get("defenders", []) if def_matchup else [],
        },
        "position_defense": {**pos_def, "factor": round(pos_def_factor, 4)} if pos_def else None,
        "key_absences": key_absences,
        "teammate_shots": teammate_shots,
        # Spread of each combo's per-game total (not the sum of part spreads, which overstates it)
        "combo_std_dev": {
            combo: _stddev([{combo: sum(_parse_stat(g.get(p, 0)) for p in parts)} for g in all_games[:15]], combo)
            for combo, parts in _COMBOS.items()
        },
        "props": props_out,
        "prior_round_context": prior_round_ctx,
        "role_pattern": role_pattern,
        "summary": summary,
        "blowout_risk": blowout_risk,
        "foul_trouble": foul_trouble,
        "injury_status": injury_status,
        "shot_zones": {**shot_zones, "paint_cause": paint_cause} if shot_zones else shot_zones,
        "without_teammate_games": [
            {"date": g.get("date"), "matchup": g.get("matchup"), "result": g.get("result")}
            for g in wo_games
        ] if without_teammate_ids else [],
    }


def _hit_rate(values: list[float], line: float) -> float:
    """% of games a player went over the given line."""
    if not values:
        return 0.0
    return round(sum(1 for v in values if v > line) / len(values), 3)


def analyze_player_prop(
    player_id: str,
    prop: str,  # "PTS", "REB", "AST", "STL", "BLK", "3PT"
    line: float,
    last_n_games: int = 10,
    season: str = CURRENT_SEASON,
    opponent: Optional[str] = None,
) -> dict:
    """
    Returns a simple hit-rate analysis for a player prop over the last N games.
    If opponent is provided, analysis is restricted to games vs that team only.
    """
    games = get_player_game_log(player_id, season)

    if opponent:
        needle = opponent.strip().lower()
        games = [
            g for g in games
            if needle in g.get("opponent_name", "").lower()
            or needle in g.get("opponent_abbr", "").lower()
            or needle in g.get("matchup", "").lower()
        ]

    recent = games[:last_n_games]

    values = [float(str(g.get(prop, 0) or 0).split("-")[0] or 0) for g in recent]
    avg = round(sum(values) / len(values), 2) if values else 0.0
    hit = _hit_rate(values, line)

    recommendation = "OVER" if hit >= 0.6 else "UNDER" if hit <= 0.4 else "PASS"

    return {
        "player_id":   player_id,
        "prop":        prop,
        "line":        line,
        "last_n_games": last_n_games,
        "opponent":    opponent,
        "games_found": len(games),
        "average":     avg,
        "hit_rate":    hit,
        "recommendation": recommendation,
        "game_values": values,
    }
