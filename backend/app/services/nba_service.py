"""
NBA data via ESPN's public API — no API key required.
Player search uses nba_api static JSON (no network call).
Game logs and play-by-play use ESPN's public API.
stats.nba.com endpoints use nba_api with browser-spoofed headers.
"""
import re
import time
import json
import threading
import unicodedata
import requests
from collections import Counter
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Optional
from nba_api.stats.static import players as nba_players, teams as nba_teams
from nba_api.stats.library.http import NBAStatsHTTP

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json",
}

# Required to bypass stats.nba.com bot detection
NBAStatsHTTP.headers = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip, deflate, br",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Host": "stats.nba.com",
    "Origin": "https://www.nba.com",
    "Pragma": "no-cache",
    "Referer": "https://www.nba.com/",
    "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
}

ESPN_SITE = "https://site.web.api.espn.com/apis/site/v2/sports/basketball/nba"
ESPN_WEB  = "https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba"


def _current_season() -> str:
    """Season string as ESPN names it (the season's end year): Oct 2026 onward → '2027'."""
    today = date.today()
    return str(today.year + 1 if today.month >= 10 else today.year)


# Evaluated at import — a server left running across Oct 1 needs a restart to roll over.
CURRENT_SEASON = _current_season()

_phase_cache: dict = {"ts": 0.0, "phase": "regular"}


def get_season_phase() -> str:
    """'playoffs' when ESPN's scoreboard reports the postseason (season type 3), else
    'regular' (includes preseason, play-in and off-season). Cached for 1 hour."""
    now = time.time()
    if now - _phase_cache["ts"] < 3600:
        return _phase_cache["phase"]
    try:
        data = get_scoreboard()
        season_type = data["leagues"][0]["season"]["type"]["type"]
        _phase_cache["phase"] = "playoffs" if season_type == 3 else "regular"
    except Exception as e:
        print(f"[season_phase] ESPN lookup failed, keeping '{_phase_cache['phase']}': {e}")
    _phase_cache["ts"] = now
    return _phase_cache["phase"]

# All 30 current NBA team abbreviations — used to filter out All-Star / exhibition games
_NBA_TEAM_ABBRS = {
    "ATL", "BOS", "BKN", "CHA", "CHI", "CLE", "DAL", "DEN", "DET", "GS",
    "HOU", "IND", "LAC", "LAL", "MEM", "MIA", "MIL", "MIN", "NO", "NY",
    "OKC", "ORL", "PHI", "PHX", "POR", "SAC", "SA", "TOR", "UTAH", "WSH",
}


class EspnUnavailable(Exception):
    """ESPN refused a request (403/429), so every ESPN request is paused instead of retried."""


_ESPN_PAUSE_S = 7200  # 2 hours — after a 403/429, send ESPN nothing until this passes; retrying sooner may prolong a block
_espn_paused_until = 0.0
_espn_counts: Counter = Counter()   # ESPN requests by type since the last log line
_espn_counts_since = time.time()
_espn_counts_lock = threading.Lock()


def _count_espn(kind: str) -> None:
    """Tally an ESPN request; at most once an hour, log the tally (shows in the Railway logs)."""
    global _espn_counts_since
    with _espn_counts_lock:
        _espn_counts[kind] += 1
        minutes = (time.time() - _espn_counts_since) / 60
        if minutes >= 60:
            sent = sum(v for k, v in _espn_counts.items() if k not in ("refused", "held back by pause"))
            print(f"[espn] {sent} request{'' if sent == 1 else 's'} in the last {minutes:.0f} min: "
                  + ", ".join(f"{k} {v}" for k, v in _espn_counts.most_common()))
            _espn_counts.clear()
            _espn_counts_since = time.time()


def _get(url: str, params: dict = {}) -> dict:
    global _espn_paused_until
    espn = "espn.com" in url
    if espn and time.time() < _espn_paused_until:
        _count_espn("held back by pause")
        raise EspnUnavailable("ESPN requests are paused after ESPN refused one")
    time.sleep(0.3)
    r = requests.get(url, params=params, headers=HEADERS, timeout=30)
    if espn:
        _count_espn(url.rstrip("/").rsplit("/", 1)[-1])   # scoreboard, summary, injuries, roster, teams, gamelog
    if espn and r.status_code in (403, 429):
        _count_espn("refused")
        _espn_paused_until = time.time() + _ESPN_PAUSE_S
        print(f"[espn] {r.status_code} from ESPN; pausing all ESPN requests for {_ESPN_PAUSE_S // 60} minutes")
        raise EspnUnavailable(f"ESPN returned {r.status_code}")
    r.raise_for_status()
    return r.json()


_SCOREBOARD_FUTURE_TTL = 12 * 3600  # a later day: only its tip times are used, and they rarely move
_SCOREBOARD_PREGAME_TTL = 3 * 3600  # today before the first tip: nothing changes but rare schedule moves
_SCOREBOARD_GAME_LENGTH = 3 * 3600  # after the last tip, assume games could be final after this long
_SCOREBOARD_TTL = 1800              # then check every 30 min until every game is final (overtime)
_SCOREBOARD_STALE_MAX = 6 * 3600    # if ESPN fails, keep serving the last good copy this long
_scoreboard_cache: dict[str, tuple[float, dict]] = {}   # "YYYYMMDD" (US Eastern day) → (time, data)
_scoreboard_lock = threading.Lock()


def _today_et() -> date:
    """US Eastern date (EST): servers run on UTC, where tonight's games are already "tomorrow"."""
    return (datetime.now(timezone.utc) - timedelta(hours=5)).date()


def _tip_time(event: dict) -> datetime:
    return datetime.fromisoformat(event["date"].replace("Z", "+00:00"))


def game_state(event: dict) -> str:
    """'pre' / 'in' / 'post', counting a game as started once its listed tip-off has passed,
    since the shared scoreboard copy can be up to 30 minutes old."""
    state = event["status"]["type"]["state"]
    if state == "pre" and datetime.now(timezone.utc) >= _tip_time(event):
        return "in"
    return state


def _scoreboard_fresh(dates: str, data: dict, age: float) -> bool:
    events = data.get("events", [])
    if all(e["status"]["type"]["state"] == "post" for e in events):
        return True   # every game final, or no games: this day won't change
    if dates > _today_et().strftime("%Y%m%d"):
        return age < _SCOREBOARD_FUTURE_TTL
    if all(game_state(e) == "pre" for e in events):
        return age < _SCOREBOARD_PREGAME_TTL
    # Games have tipped. "Started" comes from tip times, so nothing we use changes until the
    # games can be final; only the box score sync needs to learn that they are.
    last_tip = max(_tip_time(e) for e in events)
    if datetime.now(timezone.utc) < last_tip + timedelta(seconds=_SCOREBOARD_GAME_LENGTH):
        return True
    return age < _SCOREBOARD_TTL


def get_scoreboard(dates: str = "") -> dict:
    """ESPN's scoreboard for a YYYYMMDD day ("" = today, US Eastern), one copy shared app-wide."""
    dates = dates or _today_et().strftime("%Y%m%d")
    with _scoreboard_lock:   # one fetch at a time, so simultaneous callers share it
        hit = _scoreboard_cache.get(dates)
        if hit and _scoreboard_fresh(dates, hit[1], time.time() - hit[0]):
            return hit[1]
        try:
            data = _get(f"{ESPN_SITE}/scoreboard", {"dates": dates})
        except Exception:
            if hit and time.time() - hit[0] < _SCOREBOARD_STALE_MAX:
                return hit[1]
            raise
        _scoreboard_cache[dates] = (time.time(), data)
        return data


# ---------------------------------------------------------------------------
# Player search — uses local nba_api JSON (no network call)
# ---------------------------------------------------------------------------

def search_player(name: str) -> list[dict]:
    """Returns only currently rostered players matching the name.
    ESPN live rosters are the source of truth — catches rookies not in nba_api static data.
    """
    _build_espn_id_cache()
    name_lower = name.lower()

    if not _espn_id_cache:
        # ESPN rosters couldn't load: search players who have played this season instead
        from app.db import get_conn, fetchall
        with get_conn() as conn:
            rows = fetchall(conn, """
                SELECT player_id, MAX(player_name) AS player_name FROM box_scores
                WHERE season = ? AND LOWER(player_name) LIKE ? GROUP BY player_id ORDER BY 2
            """, (CURRENT_SEASON, f"%{name_lower}%"))
        return [{"id": r["player_id"], "full_name": r["player_name"]} for r in rows]

    # nba_api search, filtered to players currently on an ESPN roster
    results = {
        p["full_name"].lower(): {"id": str(p["id"]), "full_name": p["full_name"]}
        for p in nba_players.find_players_by_full_name(name)
        if p["full_name"].lower() in _espn_id_cache
    }

    # Also search live ESPN rosters — catches rookies not in nba_api static data
    for players in _espn_team_roster_cache.values():
        for player in players:
            pname_lower = player["full_name"].lower()
            if name_lower in pname_lower and pname_lower not in results:
                results[pname_lower] = {"id": player["id"], "full_name": player["full_name"]}

    return list(results.values())


# In-memory caches built from all 30 team rosters
_espn_id_cache: dict[str, str] = {}               # lowercase name → espn_id
_espn_player_team_cache: dict[str, str] = {}       # espn_id → team_id
_espn_team_roster_cache: dict[str, list] = {}      # team_id → [{id, full_name}]
_espn_team_abbr_cache: dict[str, str] = {}         # team_id → abbreviation

# ESPN abbreviations that differ from nba_api abbreviations
_ESPN_TO_NBA_ABBR: dict[str, str] = {
    "GS": "GSW", "SA": "SAS", "NO": "NOP", "NY": "NYK",
    "UTAH": "UTA", "WSH": "WAS",
}

# _build_espn_id_cache is called from ~13 places throughout this module. If
# ESPN_SITE is unreachable/blocked, the cache never populates, so every single
# call re-attempts the same failing request with no backoff. This cooldown
# stops that from hammering ESPN on every request during an outage.
_ESPN_SITE_COOLDOWN_S = 180  # 3 minutes
_espn_site_throttled_until: float = 0.0


_ROSTER_MAX_AGE_S = 24 * 3600     # trades and signings: a day-old roster is fine
_ROSTER_REFRESH_EVERY_S = 15 * 60  # refresh stale rosters this often...
_ROSTERS_PER_REFRESH = 2           # ...this many teams at a time, so 30 teams spread over hours
_roster_fetched_at: dict[str, float] = {}   # team_id → when its roster was downloaded
_espn_teams_list: list[dict] = []           # [{id, abbr, display_name, short_name, logo}], saved forever
_last_roster_refresh = 0.0
_espn_id_lock = threading.Lock()


def _cache_load(prefix: str) -> dict[str, tuple[float, object]]:
    """{key: (fetched_at, data)} from the espn_cache table for keys starting with prefix."""
    from app.db import get_conn, fetchall
    with get_conn() as conn:
        rows = fetchall(conn, "SELECT key, fetched_at, data FROM espn_cache WHERE key LIKE ?", (prefix + "%",))
    return {r["key"]: (float(r["fetched_at"]), json.loads(r["data"])) for r in rows}


def _cache_save(key: str, data: object) -> None:
    from app.db import get_conn, execute
    with get_conn() as conn:
        execute(conn, """
            INSERT INTO espn_cache (key, fetched_at, data) VALUES (?, ?, ?)
            ON CONFLICT (key) DO UPDATE SET fetched_at = EXCLUDED.fetched_at, data = EXCLUDED.data
        """, (key, time.time(), json.dumps(data)))


def _apply_roster(team_id: str, players: list[dict]) -> None:
    for p in players:
        _espn_id_cache[p["full_name"].lower()] = p["id"]
        _espn_player_team_cache[p["id"]] = team_id
    _espn_team_roster_cache[team_id] = players


def _download_roster(team_id: str) -> None:
    roster = _get(f"{ESPN_SITE}/teams/{team_id}/roster")
    players = [{"id": str(a["id"]), "full_name": a["displayName"]}
               for a in roster.get("athletes", []) if a.get("displayName") and a.get("id")]
    _apply_roster(team_id, players)
    _roster_fetched_at[team_id] = time.time()
    try:
        _cache_save(f"roster:{team_id}", players)
    except Exception as e:
        print(f"[rosters] couldn't save {team_id}: {type(e).__name__}: {e}")


def _build_espn_id_cache() -> None:
    """Player/team lookups from all 30 rosters. Saved in the database so a restart doesn't
    re-download them; rosters over a day old are refreshed 2 teams per 15 minutes."""
    global _last_roster_refresh, _espn_site_throttled_until
    if _espn_id_cache and time.time() - _last_roster_refresh < _ROSTER_REFRESH_EVERY_S:
        return
    # One builder at a time; callers that already have rosters don't wait for a refresh
    if not _espn_id_lock.acquire(blocking=not _espn_id_cache):
        return
    try:
        if not _espn_id_cache:
            try:
                saved = _cache_load("")
            except Exception as e:
                print(f"[rosters] couldn't load saved rosters: {type(e).__name__}: {e}")
                saved = {}
            _espn_teams_list[:] = (saved.get("teams") or (0, []))[1]
            for team in _espn_teams_list:
                _espn_team_abbr_cache[team["id"]] = team["abbr"]
            for key, (ts, players) in saved.items():
                if key.startswith("roster:"):
                    _apply_roster(key[7:], players)
                    _roster_fetched_at[key[7:]] = ts
        if time.time() < _espn_site_throttled_until:
            return  # ESPN failed recently: skip until the cooldown passes
        _last_roster_refresh = time.time()
        if not _espn_team_abbr_cache:
            teams_data = _get(f"{ESPN_SITE}/teams")
            teams = [{"id": str(t["id"]), "abbr": t["abbreviation"], "display_name": t["displayName"],
                      "short_name": t["shortDisplayName"], "logo": (t.get("logos") or [{}])[0].get("href", "")}
                     for sp in teams_data.get("sports", []) for lg in sp.get("leagues", [])
                     for t in (x["team"] for x in lg.get("teams", []))]
            _espn_teams_list[:] = teams
            for team in teams:
                _espn_team_abbr_cache[team["id"]] = team["abbr"]
            try:
                _cache_save("teams", teams)
            except Exception as e:
                print(f"[rosters] couldn't save teams: {type(e).__name__}: {e}")
        # Nothing saved yet (first run): every team now; otherwise the oldest few that are stale
        stale = sorted((_roster_fetched_at.get(t, 0.0), t) for t in _espn_team_abbr_cache
                       if time.time() - _roster_fetched_at.get(t, 0.0) >= _ROSTER_MAX_AGE_S)
        for _, team_id in (stale if not _espn_id_cache else stale[:_ROSTERS_PER_REFRESH]):
            _download_roster(team_id)
    except Exception as e:
        print(f"[rosters] {type(e).__name__}: {e}")
        _espn_site_throttled_until = time.time() + _ESPN_SITE_COOLDOWN_S
    finally:
        _espn_id_lock.release()


def _get_espn_athlete_id(player_name: str) -> Optional[str]:
    _build_espn_id_cache()
    return _espn_id_cache.get(player_name.lower())


def _resolve_to_nba_id(player_id: str) -> str:
    """Resolve either an ESPN ID or NBA stats ID to the NBA stats numeric ID."""
    if not player_id.isdigit():
        return player_id
    # Try as NBA stats ID first
    if nba_players.find_player_by_id(int(player_id)):
        return player_id
    # Must be an ESPN ID — look up name from the ESPN cache, then find in nba_api
    _build_espn_id_cache()
    reverse = {v: k for k, v in _espn_id_cache.items()}
    name = reverse.get(player_id)
    if name:
        matches = nba_players.find_players_by_full_name(name)
        if matches:
            return str(matches[0]["id"])
    return player_id


def get_player_headshot_url(athlete_id: str) -> Optional[str]:
    """Returns the ESPN headshot URL for a player given their NBA or ESPN ID."""
    _build_espn_id_cache()
    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            return f"https://a.espncdn.com/i/headshots/nba/players/full/{espn_id}.png"
    # If already an ESPN ID, use directly
    return f"https://a.espncdn.com/i/headshots/nba/players/full/{athlete_id}.png"


_injuries_cache: dict = {"ts": 0.0, "data": None}
_INJURIES_NEAR_TIP_WINDOW = 3 * 3600  # most reports land 30-120 min before tip-off
_INJURIES_NEAR_TIP_TTL = 15 * 60      # inside that window: matches the 15-minute pick checks
_INJURIES_FAR_TTL = 3 * 3600          # otherwise (morning, overnight, after tonight's tips)


def _injuries_ttl() -> float:
    """How long one league-wide injury report stays good, from today's upcoming tip times."""
    try:
        tips = [_tip_time(e) for e in get_scoreboard()["events"] if game_state(e) == "pre"]
    except Exception:
        return _INJURIES_NEAR_TIP_TTL   # tip times unknown: stay on the safe side
    if tips and min(tips) - datetime.now(timezone.utc) < timedelta(seconds=_INJURIES_NEAR_TIP_WINDOW):
        return _INJURIES_NEAR_TIP_TTL
    return _INJURIES_FAR_TTL


def _get_injuries() -> dict:
    """ESPN's league-wide injury report, cached. Raises if ESPN fails and nothing is cached."""
    now = time.time()
    if _injuries_cache["data"] is None or now - _injuries_cache["ts"] >= _injuries_ttl():
        try:
            _injuries_cache["data"] = _get(f"{ESPN_SITE}/injuries")
        except Exception:
            # Keep the last report rather than treating every player as healthy
            if _injuries_cache["data"] is None:
                raise
            return _injuries_cache["data"]
        _injuries_cache["ts"] = now
    return _injuries_cache["data"]


def get_player_injury_status(athlete_id: str) -> str:
    """Returns the player's own current injury status from ESPN (e.g. 'GTD', 'Out', 'Active')."""
    _build_espn_id_cache()
    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            athlete_id = espn_id
    try:
        data = _get_injuries()
    except Exception:
        return "Active"
    for team_entry in data.get("injuries", []):
        for inj in team_entry.get("injuries", []):
            a = inj.get("athlete", {})
            pid = None
            for link in a.get("links", []):
                if "playercard" in link.get("rel", []):
                    m = re.search(r"/id/(\d+)/", link.get("href", ""))
                    if m:
                        pid = m.group(1)
                    break
            if pid == athlete_id:
                return inj.get("status", "Active")
    return "Active"


def get_player_team_injuries(athlete_id: str) -> list[dict]:
    """Returns current injury report for the player's team from ESPN."""
    _build_espn_id_cache()

    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            athlete_id = espn_id

    team_id = _espn_player_team_cache.get(athlete_id)
    if not team_id:
        return []

    team_player_ids = {p["id"] for p in _espn_team_roster_cache.get(team_id, [])}

    try:
        data = _get_injuries()
    except Exception:
        return []

    results = []
    for team_entry in data.get("injuries", []):
        for inj in team_entry.get("injuries", []):
            a = inj.get("athlete", {})
            # Extract ESPN athlete ID from playercard href
            pid = None
            for link in a.get("links", []):
                if "playercard" in link.get("rel", []):
                    m = re.search(r"/id/(\d+)/", link.get("href", ""))
                    if m:
                        pid = m.group(1)
                    break
            if pid and pid in team_player_ids and pid != athlete_id:
                results.append({
                    "id":          pid,
                    "full_name":   a.get("displayName", ""),
                    "short_name":  a.get("shortName", ""),
                    "status":      inj.get("status", ""),
                    "comment":     inj.get("shortComment", ""),
                })
    return results


def get_player_teammates(athlete_id: str) -> list[dict]:
    """Returns the current roster of the team the player belongs to, excluding themselves."""
    _build_espn_id_cache()

    # Resolve NBA ID → ESPN ID if needed
    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            athlete_id = espn_id

    team_id = _espn_player_team_cache.get(athlete_id)
    if not team_id:
        return []

    return [p for p in _espn_team_roster_cache.get(team_id, []) if p["id"] != athlete_id]


def get_team_roster(team_id: str) -> list[dict]:
    """Returns the current roster for a given ESPN team ID."""
    _build_espn_id_cache()
    return _espn_team_roster_cache.get(team_id, [])


def _parse_stat(value) -> float:
    """Parse a stat value that may be a number or a 'made-attempted' string like '1-4'."""
    if not value:
        return 0.0
    s = str(value).split("-")[0]
    try:
        return float(s)
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# Game log — per-game box score stats for a player
# ---------------------------------------------------------------------------

_espn_gamelog_cache: dict[str, tuple[float, dict]] = {}
_GAMELOG_CACHE_TTL = 3 * 3600  # 3 hours — a log only changes after the player's game ends; past seasons never expire


def _resolve_espn_id(athlete_id: str) -> str:
    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            return espn_id
    return athlete_id


def _get_espn_gamelog(athlete_id: str, season: str) -> dict:
    """Fetch ESPN gamelog with TTL caching — shared by game_log and season_averages."""
    cache_key = f"{athlete_id}:{season}"
    now = time.time()
    cached = _espn_gamelog_cache.get(cache_key)
    if cached and (season != CURRENT_SEASON or now - cached[0] < _GAMELOG_CACHE_TTL):
        return cached[1]
    try:
        data = _get(f"{ESPN_WEB}/athletes/{athlete_id}/gamelog", {"season": season})
    except Exception:
        if cached:
            return cached[1]   # ESPN failed: the last copy beats no prediction
        raise
    _espn_gamelog_cache[cache_key] = (now, data)
    return data


def _team_name(espn_abbr: str) -> str:
    """ESPN's display name for a team ('LA Clippers' is the one that differs from nba_api)."""
    if espn_abbr == "LAC":
        return "LA Clippers"
    t = nba_teams.find_team_by_abbreviation(_ESPN_TO_NBA_ABBR.get(espn_abbr, espn_abbr))
    return t["full_name"] if t else espn_abbr


def _box_score_game_log(espn_id: str, season: str) -> list[dict]:
    """The player's games from the box_scores table, newest first, shaped like ESPN's game log.
    Each box score is downloaded from ESPN once, so this replaces a game log request per player."""
    from app.db import get_conn, fetchall
    with get_conn() as conn:
        rows = fetchall(conn, """
            SELECT game_id, game_date, season_type, opp_abbr, is_home, won,
                   min, pts, reb, ast, fg3m, fg3a, stl, blk, fgm, fga, ftm, fta, tov, pf
            FROM box_scores WHERE player_id = ? AND season = ? AND min > 0
              AND season_type IN (2, 3)   -- 6 = NBA Cup final, which the NBA leaves out of season stats
            ORDER BY game_date DESC
        """, (espn_id, season))
    years = f"{int(season) - 1}-{season[2:]}"
    n = lambda v: str(int(round(v or 0)))
    pct = lambda m, a: f"{m / a * 100:.1f}" if a else "0.0"
    games = []
    for r in rows:
        # is_home/won are empty only for rows saved before those columns existed
        side = {True: ("home", "vs"), False: ("away", "@")}.get(r["is_home"], ("", ""))
        games.append({
            "game_id":       r["game_id"],
            "date":          f"{r['game_date']}T00:00:00.000+00:00",
            "matchup":       f"{side[1]} {r['opp_abbr']}".strip(),
            "home_away":     side[0],
            "result":        {True: "W", False: "L"}.get(r["won"], ""),
            "opponent_abbr": r["opp_abbr"],
            "opponent_name": _team_name(r["opp_abbr"]),
            "is_all_star":   False,
            "season_type":   f"{years} {'Postseason' if r['season_type'] == 3 else 'Regular Season'}",
            "MIN": n(r["min"]),
            "FG":  f"{n(r['fgm'])}-{n(r['fga'])}",  "FG%": pct(r["fgm"], r["fga"]),
            "3PT": f"{n(r['fg3m'])}-{n(r['fg3a'])}", "3P%": pct(r["fg3m"], r["fg3a"]),
            "FT":  f"{n(r['ftm'])}-{n(r['fta'])}",  "FT%": pct(r["ftm"], r["fta"]),
            "REB": n(r["reb"]), "AST": n(r["ast"]), "BLK": n(r["blk"]), "STL": n(r["stl"]),
            "PF":  n(r["pf"]),  "TO":  n(r["tov"]), "PTS": n(r["pts"]),
            "FGA": float(r["fga"]), "3PA": float(r["fg3a"]), "FTA": float(r["fta"]), "FTM": float(r["ftm"]),
            "2PM": float(r["fgm"] - r["fg3m"]), "2PA": float(r["fga"] - r["fg3a"]),
        })
    return games


def get_player_game_log(athlete_id: str, season: str = CURRENT_SEASON) -> list[dict]:
    """
    Returns per-game stats for a player.
    athlete_id can be an NBA player ID — we resolve to ESPN ID automatically.
    Season format: '2025' = 2024-25 season, '2024' = 2023-24, etc.
    This season comes from the box_scores table; past seasons from ESPN (cached forever).
    """
    athlete_id = _resolve_espn_id(athlete_id)
    if season == CURRENT_SEASON:
        return _box_score_game_log(athlete_id, season)
    data = _get_espn_gamelog(athlete_id, season)

    labels = data.get("labels", [])       # ['MIN', 'FG', 'FG%', '3PT', ...]
    names  = data.get("names", [])        # full stat names
    events = data.get("events", {})       # keyed by ESPN game ID

    season_types = data.get("seasonTypes", [])
    rows = []

    for season_type in season_types:
        for category in season_type.get("categories", []):
            for event_ref in category.get("events", []):
                game_id   = event_ref.get("eventId", "")
                stats_raw = event_ref.get("stats", [])
                event_info = events.get(game_id, {})

                opponent_info = event_info.get("opponent", {})
                opp_abbr = opponent_info.get("abbreviation", "")
                opp_name = opponent_info.get("displayName", "")
                at_vs = event_info.get("atVs", "vs") or "vs"
                matchup = f"{at_vs} {opp_abbr}" if opp_abbr else ""
                is_all_star = event_info.get("team", {}).get("isAllStar", False)
                game = {
                    "game_id":        game_id,
                    "date":           event_info.get("gameDate", ""),
                    "matchup":        matchup,
                    "home_away":      "home" if at_vs == "vs" else "away",
                    "result":         event_info.get("gameResult", ""),
                    "opponent_abbr":  opp_abbr,
                    "opponent_name":  opp_name,
                    "is_all_star":    is_all_star,
                    "season_type":    season_type.get("displayName", season_type.get("name", "")),
                }
                # zip stat labels to values
                for label, value in zip(labels, stats_raw):
                    game[label] = value

                # Extract attempted counts from made-attempted strings (e.g. "3-7" → 7)
                for _src, _key in (("FG", "FGA"), ("3PT", "3PA"), ("FT", "FTA")):
                    try:
                        parts = str(game.get(_src, "0-0")).split("-")
                        game[_key] = float(parts[1]) if len(parts) > 1 else 0.0
                    except (ValueError, IndexError):
                        game[_key] = 0.0
                # FTM as an explicit key (same value as FT first number, clearer naming)
                game["FTM"] = _parse_stat(game.get("FT", 0))
                # 2PM = total FGM minus 3-pointers made
                game["2PM"] = _parse_stat(game.get("FG", 0)) - _parse_stat(game.get("3PT", 0))
                # 2PA = total FGA minus 3-point attempts
                game["2PA"] = game.get("FGA", 0.0) - game.get("3PA", 0.0)

                if (_parse_stat(game.get("MIN", "0")) > 0
                        and not game.get("is_all_star")
                        and "Preseason" not in game.get("season_type", "")
                        and game.get("opponent_abbr", "") in _NBA_TEAM_ABBRS):
                    rows.append(game)

    return rows


def get_player_season_averages(athlete_id: str, season: str = CURRENT_SEASON) -> dict:
    """Returns ESPN's official season averages for a player (matches what ESPN displays)."""
    athlete_id = _resolve_espn_id(athlete_id)
    if season == CURRENT_SEASON:
        log = _box_score_game_log(athlete_id, season)
        # Like ESPN: averages for the newest season type (the playoffs once they start)
        games = [g for g in log if g["season_type"] == log[0]["season_type"]] if log else []
        if not games:
            return {}
        avg = lambda k: round(sum(_parse_stat(g[k]) for g in games) / len(games), 1)
        tot = lambda k: sum(g[k] for g in games)
        result = {k: avg(k) for k in ("MIN", "FG", "3PT", "FT", "REB", "AST", "BLK", "STL", "PF", "TO", "PTS")}
        for src, att, key in (("FG", "FGA", "FG%"), ("3PT", "3PA", "3P%"), ("FT", "FTA", "FT%")):
            made = sum(_parse_stat(g[src]) for g in games)
            result[key] = round(made / tot(att) * 100, 1) if tot(att) else 0.0
            result[att] = round(tot(att) / len(games), 1)
        result["3PT%"] = result["3P%"]
        return result
    data = _get_espn_gamelog(athlete_id, season)
    labels = data.get("labels", [])
    events = data.get("events", {})

    result: dict = {}
    target_categories = None

    for season_type in data.get("seasonTypes", []):
        for stat_group in season_type.get("summary", {}).get("stats", []):
            if stat_group.get("type") == "avg":
                raw = dict(zip(labels, stat_group.get("stats", [])))
                result = {k: _parse_stat(v) for k, v in raw.items()}
                target_categories = season_type.get("categories", [])
                break
        if result:
            break

    # Compute shooting %, attempt averages from individual game totals in the same
    # season type (regular season only). ESPN's labels don't include "3PT%" and
    # attempt columns like "3PA" aren't separate labels either, so we derive them
    # from the made-attempted strings ("2-7" → made=2, att=7).
    if target_categories:
        totals: dict[str, list[float]] = {"FG": [0.0, 0.0], "3PT": [0.0, 0.0], "FT": [0.0, 0.0]}
        n_games = 0
        for category in target_categories:
            for ev in category.get("events", []):
                ev_info = events.get(ev.get("eventId", ""), {})
                if ev_info.get("team", {}).get("isAllStar", False):
                    continue
                if ev_info.get("opponent", {}).get("abbreviation", "") not in _NBA_TEAM_ABBRS:
                    continue
                gs = dict(zip(labels, ev.get("stats", [])))
                if _parse_stat(gs.get("MIN", "0")) <= 0:
                    continue
                n_games += 1
                for src in ("FG", "3PT", "FT"):
                    parts = str(gs.get(src, "0-0")).split("-")
                    try:
                        m = float(parts[0]) if parts[0] else 0.0
                        a = float(parts[1]) if len(parts) > 1 and parts[1] else 0.0
                        totals[src][0] += m
                        totals[src][1] += a
                    except (ValueError, IndexError):
                        pass
        if totals["FG"][1] > 0:
            result["FG%"] = round(totals["FG"][0] / totals["FG"][1] * 100, 1)
        if totals["3PT"][1] > 0:
            result["3PT%"] = round(totals["3PT"][0] / totals["3PT"][1] * 100, 1)
        if totals["FT"][1] > 0:
            result["FT%"] = round(totals["FT"][0] / totals["FT"][1] * 100, 1)
        if n_games > 0:
            result["FGA"] = round(totals["FG"][1] / n_games, 1)
            result["3PA"] = round(totals["3PT"][1] / n_games, 1)
            result["FTA"] = round(totals["FT"][1] / n_games, 1)

    return result


# ---------------------------------------------------------------------------
# Play-by-play — every event in a game
# ---------------------------------------------------------------------------

def _resolve_to_espn_id(athlete_id: str) -> str:
    """Resolve an NBA player ID to ESPN athlete ID if needed."""
    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            return espn_id
    return athlete_id


def _parse_interaction(play: dict, player_a: str, player_b: str) -> Optional[dict]:
    """
    Returns a structured interaction if both players are in the play's participants.
    Participant ordering from ESPN: [primary actor, secondary actor]
      - Made shot with assist: [scorer, assister]
      - Blocked shot:          [shooter, blocker]   (text says "blocker blocks shooter" but order is reversed)
      - Steal/turnover:        [ball handler, stealer]
    """
    parts = play.get("participants", [])
    ids = [p["athlete"]["id"] for p in parts if "athlete" in p]
    if player_a not in ids or player_b not in ids:
        return None

    text = play.get("text", "")
    text_lower = text.lower()
    scoring = play.get("scoringPlay", False)
    shooting = play.get("shootingPlay", False)
    p0, p1 = ids[0], ids[1] if len(ids) > 1 else None

    if scoring and shooting:
        action, actor_id, target_id = "assisted", p1, p0
    elif shooting and not scoring and "block" in text_lower:
        action, actor_id, target_id = "blocked", p1, p0
    elif "steal" in text_lower:
        action, actor_id, target_id = "stole", p1, p0
    else:
        return None

    return {
        "period":      play.get("period", {}).get("number"),
        "clock":       play.get("clock", {}).get("displayValue"),
        "actor_id":    actor_id,
        "action":      action,
        "target_id":   target_id,
        "description": text,
        "score_value": play.get("scoreValue", 0),
    }


def _nba_season_str(season: str) -> str:
    """Convert ESPN season year ('2026') to NBA API format ('2025-26')."""
    year = int(season)
    return f"{year - 1}-{str(year)[2:]}"


def _parse_matchup_row(row: dict) -> dict:
    gp   = row.get("GP") or 1
    poss = row.get("PARTIAL_POSS") or 1
    fgm  = int(row.get("MATCHUP_FGM", 0))
    fga  = int(row.get("MATCHUP_FGA", 0))
    return {
        "games":             int(gp),
        "matchup_min":       row.get("MATCHUP_MIN", ""),
        "partial_poss":      round(float(poss), 1),
        "pts_total":         int(row.get("PLAYER_PTS", 0)),
        "pts_per_game":      round(row.get("PLAYER_PTS", 0) / gp, 1),
        "pts_per_100_poss":  round(row.get("PLAYER_PTS", 0) / poss * 100, 1),
        "fgm":               fgm,
        "fga":               fga,
        "misses":            fga - fgm,
        "fg_pct":            round(float(row.get("MATCHUP_FG_PCT", 0)), 3),
        "fg3m":              int(row.get("MATCHUP_FG3M", 0)),
        "fg3a":              int(row.get("MATCHUP_FG3A", 0)),
        "fg3_pct":           round(float(row.get("MATCHUP_FG3_PCT", 0)), 3),
        "turnovers":         int(row.get("MATCHUP_TOV", 0)),
        "blocks":            int(row.get("MATCHUP_BLK", 0)),
    }


def _get_matchup_stats(off_id: str, def_id: str, nba_season: str) -> dict:
    """
    Returns how the offensive player performed when guarded by the defensive player.
    Falls back to previous season if current season has no data yet.
    """
    from nba_api.stats.endpoints import LeagueSeasonMatchups

    prev_season = f"{int(nba_season[:4]) - 1}-{nba_season[2:4]}"

    for season, stype in [
        (nba_season,  "Regular Season"),
        (nba_season,  "Playoffs"),
        (prev_season, "Regular Season"),
        (prev_season, "Playoffs"),
    ]:
        time.sleep(0.3)
        try:
            r = LeagueSeasonMatchups(
                off_player_id_nullable=off_id,
                def_player_id_nullable=def_id,
                season=season,
                season_type_playoffs=stype,
                timeout=20,
            )
            df = r.get_data_frames()[0]
            if df.empty:
                continue
            result = _parse_matchup_row(df.iloc[0].to_dict())
            result["season"] = season
            result["season_type"] = stype
            return result
        except Exception:
            continue
    return {}


_defender_cache: dict[str, tuple[float, list]] = {}  # key → (timestamp, data)
_DEFENDER_CACHE_TTL = 7200  # 2 hours
_DEFENDER_DISK_PATH = Path(__file__).parent.parent.parent / "defender_cache.json"


def _load_defender_disk_cache() -> None:
    global _defender_cache
    try:
        if _DEFENDER_DISK_PATH.exists():
            payload = json.loads(_DEFENDER_DISK_PATH.read_text())
            now = time.time()
            _defender_cache = {
                k: (ts, data)
                for k, (ts, data) in payload.items()
                if now - ts < _DEFENDER_CACHE_TTL
            }
    except Exception:
        pass


def _save_defender_disk_cache() -> None:
    try:
        payload = {k: [ts, data] for k, (ts, data) in _defender_cache.items()}
        _DEFENDER_DISK_PATH.write_text(json.dumps(payload))
    except Exception:
        pass


_load_defender_disk_cache()


def get_player_defender_breakdown(player_id: str, season: str = CURRENT_SEASON) -> list[dict]:
    """
    Returns all defenders ranked by shots stopped against this offensive player.
    Falls back to previous season if no current season data.
    Uses LeagueSeasonMatchups with no defender filter.
    """
    from nba_api.stats.endpoints import LeagueSeasonMatchups

    cache_key = f"{player_id}:{season}"
    if cache_key in _defender_cache:
        ts, cached = _defender_cache[cache_key]
        if time.time() - ts < _DEFENDER_CACHE_TTL and cached:
            return cached

    nba_season = _nba_season_str(season)
    prev_season = f"{int(nba_season[:4]) - 1}-{nba_season[2:4]}"

    nba_id = _resolve_to_nba_id(player_id)

    for s, stype in [
        (nba_season,  "Regular Season"),
        (nba_season,  "Playoffs"),
        (prev_season, "Regular Season"),
        (prev_season, "Playoffs"),
    ]:
        try:
            time.sleep(1.0)
            r = LeagueSeasonMatchups(
                off_player_id_nullable=nba_id,
                season=s,
                season_type_playoffs=stype,
                timeout=30,
            )
            df = r.get_data_frames()[0]
            if df.empty:
                continue

            rows = []
            for _, row in df.iterrows():
                parsed = _parse_matchup_row(row.to_dict())
                parsed["defender_id"]   = str(int(row.get("DEF_PLAYER_ID", 0)))
                parsed["defender_name"] = row.get("DEF_PLAYER_NAME", "")
                parsed["season"]        = s
                parsed["season_type"]   = stype
                rows.append(parsed)

            # Sort by most shots faced (highest fga) to surface meaningful matchups
            rows.sort(key=lambda x: x["fga"], reverse=True)
            _defender_cache[cache_key] = (time.time(), rows)
            _save_defender_disk_cache()
            return rows
        except Exception:
            continue
    return []


def _pvp_row(player_id: str, vs_player_id: str, nba_season: str) -> dict:
    """
    Returns the player's box score stats in games where they faced vs_player_id's team.
    Uses PlayerVsPlayer from nba_api (stats.nba.com).
    """
    from nba_api.stats.endpoints import PlayerVsPlayer as _PVP
    try:
        r = _PVP(player_id=player_id, vs_player_id=vs_player_id, season=nba_season, timeout=20)
        df = r.get_data_frames()[0]
        if df.empty:
            return {}
        row = df.iloc[0].to_dict()
        gp = row.get("GP", 0) or 1
        return {
            "games":   int(gp),
            "wins":    int(row.get("W", 0)),
            "losses":  int(row.get("L", 0)),
            "per_game": {
                "PTS": round(row.get("PTS", 0) / gp, 1),
                "REB": round(row.get("REB", 0) / gp, 1),
                "AST": round(row.get("AST", 0) / gp, 1),
                "STL": round(row.get("STL", 0) / gp, 1),
                "BLK": round(row.get("BLK", 0) / gp, 1),
                "FG_PCT":  round(row.get("FG_PCT", 0), 3),
                "FG3_PCT": round(row.get("FG3_PCT", 0), 3),
                "TOV": round(row.get("TOV", 0) / gp, 1),
                "MIN": round(row.get("MIN", 0) / gp, 1),
            },
        }
    except Exception:
        return {}


def _resolve_nba_team_id(opponent: str) -> Optional[int]:
    """Map a team name or abbreviation string to an NBA stats team ID."""
    needle = opponent.strip().lower()
    # ESPN says "LA Clippers"; nba_api says "Los Angeles Clippers"
    if needle.startswith("la "):
        needle = "los angeles " + needle[3:]
    for t in nba_teams.get_teams():
        if (needle in t["full_name"].lower()
                or needle == t["abbreviation"].lower()
                or needle == t["nickname"].lower()):
            return t["id"]
    return None


_team_matchup_cache: dict[str, tuple[float, dict]] = {}
_TEAM_MATCHUP_CACHE_TTL = 7200  # 2 hours
_TEAM_MATCHUP_DISK_PATH = Path(__file__).parent.parent.parent / "team_matchup_cache.json"

# Circuit breaker: stats.nba.com intermittently throttles Railway's shared egress IP.
# When that happens, ALL attempts in a request time out together (not independently),
# so retrying within the same request is pointless. Once we see one timeout, skip
# stats.nba.com entirely for a cooldown window instead of eating another timeout per request.
_STATS_NBA_COOLDOWN_S = 180  # 3 minutes
_stats_nba_throttled_until: float = 0.0


def _load_team_matchup_disk_cache() -> None:
    global _team_matchup_cache
    try:
        if _TEAM_MATCHUP_DISK_PATH.exists():
            payload = json.loads(_TEAM_MATCHUP_DISK_PATH.read_text())
            now = time.time()
            # Load entries that are still within TTL
            _team_matchup_cache = {
                k: (ts, data)
                for k, (ts, data) in payload.items()
                if now - ts < _TEAM_MATCHUP_CACHE_TTL
            }
    except Exception:
        pass


def _save_team_matchup_disk_cache() -> None:
    try:
        payload = {k: [ts, data] for k, (ts, data) in _team_matchup_cache.items()}
        _TEAM_MATCHUP_DISK_PATH.write_text(json.dumps(payload))
    except Exception:
        pass


_load_team_matchup_disk_cache()


def get_team_defensive_matchup(
    off_player_id: str, opponent: str, season: str = CURRENT_SEASON
) -> dict:
    """
    Aggregates possession-level matchup data across ALL defenders on the opponent team.
    Returns team-level FG% allowed, total possessions, and per-defender breakdown.
    Falls back to previous season if current season has no data.
    """
    from nba_api.stats.endpoints import LeagueSeasonMatchups
    global _stats_nba_throttled_until

    cache_key = f"{off_player_id}:{opponent}:{season}"
    if cache_key in _team_matchup_cache:
        ts, cached = _team_matchup_cache[cache_key]
        if time.time() - ts < _TEAM_MATCHUP_CACHE_TTL and cached:
            return cached

    if time.time() < _stats_nba_throttled_until:
        print("[get_team_defensive_matchup] skipped — stats.nba.com in cooldown after recent timeout")
        return {}

    nba_team_id = _resolve_nba_team_id(opponent)
    if not nba_team_id:
        return {}

    nba_season = _nba_season_str(season)
    prev_season = f"{int(nba_season[:4]) - 1}-{nba_season[2:4]}"

    nba_id = _resolve_to_nba_id(off_player_id)

    for s, stype in [
        (nba_season,  "Regular Season"),
        (nba_season,  "Playoffs"),
        (prev_season, "Regular Season"),
        (prev_season, "Playoffs"),
    ]:
        time.sleep(0.3)
        _t0 = time.time()
        try:
            r = LeagueSeasonMatchups(
                off_player_id_nullable=nba_id,
                def_team_id_nullable=nba_team_id,
                season=s,
                season_type_playoffs=stype,
                timeout=6,
            )
            df = r.get_data_frames()[0]
            print(f"[get_team_defensive_matchup] {s} {stype} responded in {time.time() - _t0:.2f}s, empty={df.empty}")
            if df.empty:
                continue

            total_fgm  = int(df["MATCHUP_FGM"].sum())
            total_fga  = int(df["MATCHUP_FGA"].sum())
            total_poss = round(float(df["PARTIAL_POSS"].sum()), 1)
            total_pts  = int(df["PLAYER_PTS"].sum())
            team_fg_pct = round(total_fgm / total_fga, 3) if total_fga else 0.0

            defenders = []
            for _, row in df.sort_values("PARTIAL_POSS", ascending=False).iterrows():
                defenders.append({
                    "defender_name": row["DEF_PLAYER_NAME"],
                    "defender_id":   str(int(row["DEF_PLAYER_ID"])),
                    "partial_poss":  round(float(row["PARTIAL_POSS"]), 1),
                    "fgm":           int(row["MATCHUP_FGM"]),
                    "fga":           int(row["MATCHUP_FGA"]),
                    "misses":        int(row["MATCHUP_FGA"]) - int(row["MATCHUP_FGM"]),
                    "fg_pct":        round(float(row["MATCHUP_FG_PCT"]), 3),
                    "pts":           int(row["PLAYER_PTS"]),
                    "pts_total":     int(row["PLAYER_PTS"]),
                })

            result = {
                "season":       s,
                "season_type":  stype,
                "n_defenders":  len(defenders),
                "total_poss":   total_poss,
                "total_fgm":    total_fgm,
                "total_fga":    total_fga,
                "total_pts":    total_pts,
                "team_fg_pct":  team_fg_pct,
                "defenders":    defenders,
            }
            _team_matchup_cache[cache_key] = (time.time(), result)
            _save_team_matchup_disk_cache()
            return result
        except Exception as e:
            print(f"[get_team_defensive_matchup] {s} {stype} failed after {time.time() - _t0:.2f}s: {type(e).__name__}: {e}")
            _stats_nba_throttled_until = time.time() + _STATS_NBA_COOLDOWN_S
            break
    return {}


_game_matchup_cache: dict[str, tuple[float, list]] = {}
_GAME_MATCHUP_CACHE_TTL = 86400  # 24 hours — box scores don't change
_GAME_MATCHUP_DISK_PATH = Path(__file__).parent.parent.parent / "game_matchup_cache.json"


def _load_game_matchup_disk_cache() -> None:
    global _game_matchup_cache
    try:
        if _GAME_MATCHUP_DISK_PATH.exists():
            payload = json.loads(_GAME_MATCHUP_DISK_PATH.read_text())
            now = time.time()
            _game_matchup_cache = {
                k: (float(v[0]), v[1])
                for k, v in payload.items()
                if now - float(v[0]) < _GAME_MATCHUP_CACHE_TTL
            }
    except Exception:
        pass


def _save_game_matchup_disk_cache() -> None:
    try:
        payload = {k: [ts, data] for k, (ts, data) in _game_matchup_cache.items()}
        _GAME_MATCHUP_DISK_PATH.write_text(json.dumps(payload))
    except Exception:
        pass


_load_game_matchup_disk_cache()


def _parse_game_date(raw: str) -> str:
    """Convert an ESPN gameDate string to MM/DD/YYYY for LeagueGameFinder."""
    for fmt in ("%m/%d/%Y", "%Y-%m-%dT%H:%M%z", "%Y-%m-%dT%H:%MZ", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw[:len(fmt)], fmt).strftime("%m/%d/%Y")
        except ValueError:
            pass
    # fallback: let dateutil try
    try:
        from dateutil import parser as _dp
        return _dp.parse(raw).strftime("%m/%d/%Y")
    except Exception:
        return raw


def get_game_matchups(
    off_player_id: str, game_date: str, opponent: str, season: str = CURRENT_SEASON
) -> list:
    """
    Returns per-defender matchup stats for a specific game using BoxScoreMatchupsV3.
    Resolves ESPN game date + opponent team → NBA stats game_id via LeagueGameFinder,
    then fetches box-score-level matchup data.
    """
    from nba_api.stats.endpoints import LeagueGameFinder, BoxScoreMatchupsV3

    nba_id = _resolve_to_nba_id(off_player_id)
    nba_team_id = _resolve_nba_team_id(opponent)
    if not nba_team_id:
        return []

    date_fmt = _parse_game_date(game_date)

    # Step 1: find the NBA stats game_id for this date + team
    game_cache_key = f"{date_fmt}:{nba_team_id}"
    nba_game_id: Optional[str] = None

    if game_cache_key in _game_matchup_cache:
        ts, cached = _game_matchup_cache[game_cache_key]
        if time.time() - ts < _GAME_MATCHUP_CACHE_TTL:
            # cached value for game_id lookup is stored as a list with one string
            if cached and isinstance(cached[0], str) and cached[0].startswith("00"):
                nba_game_id = cached[0]

    if not nba_game_id:
        for attempt in range(3):
            try:
                time.sleep(1.0 + attempt * 3.0)  # 1s, 4s, 7s
                finder = LeagueGameFinder(
                    player_or_team_abbreviation="T",
                    date_from_nullable=date_fmt,
                    date_to_nullable=date_fmt,
                    team_id_nullable=str(nba_team_id),
                    timeout=25,
                )
                df = finder.get_data_frames()[0]
                if not df.empty:
                    nba_game_id = str(df.iloc[0]["GAME_ID"])
                    _game_matchup_cache[game_cache_key] = (time.time(), [nba_game_id])
                    _save_game_matchup_disk_cache()
                    break
            except Exception:
                continue

    if not nba_game_id:
        return []

    # Step 2: fetch box-score matchup data for that game
    box_cache_key = f"box:{nba_game_id}:{nba_id}"
    if box_cache_key in _game_matchup_cache:
        ts, cached = _game_matchup_cache[box_cache_key]
        if time.time() - ts < _GAME_MATCHUP_CACHE_TTL:
            return cached

    for attempt in range(3):
        try:
            time.sleep(1.0 + attempt * 3.0)
            r = BoxScoreMatchupsV3(game_id=nba_game_id, timeout=25)
            df = r.get_data_frames()[0]
            if df.empty:
                return []

            player_rows = df[df["personIdOff"].astype(str) == str(nba_id)]
            if player_rows.empty:
                return []

            defenders = []
            for _, row in player_rows.sort_values("partialPossessions", ascending=False).iterrows():
                fga = int(row.get("matchupFieldGoalsAttempted", 0) or 0)
                fgm = int(row.get("matchupFieldGoalsMade", 0) or 0)
                fg_pct = float(row.get("matchupFieldGoalsPercentage", 0) or 0)
                poss = round(float(row.get("partialPossessions", 0) or 0), 1)
                pts = int(row.get("playerPoints", 0) or 0)
                defenders.append({
                    "defender_name": f"{row.get('firstNameDef', '')} {row.get('familyNameDef', '')}".strip(),
                    "defender_id":   str(int(row.get("personIdDef", 0) or 0)),
                    "partial_poss":  poss,
                    "fgm":           fgm,
                    "fga":           fga,
                    "misses":        fga - fgm,
                    "fg_pct":        fg_pct,
                    "pts_total":     pts,
                })

            _game_matchup_cache[box_cache_key] = (time.time(), defenders)
            _save_game_matchup_disk_cache()
            return defenders
        except Exception:
            continue
    return []


def get_player_head_to_head(
    player_a_id: str, player_b_id: str, season: str = CURRENT_SEASON
) -> dict:
    """
    Returns head-to-head data between two players:
      - box_scores: each player's per-game averages in games vs the other's team
                    (from NBA official stats via PlayerVsPlayer)
      - interactions: play-level blocks/steals/assists between them
                      (from ESPN play-by-play)
    player_a_id / player_b_id: NBA player IDs (resolved to ESPN IDs for PBP).
    """
    nba_season = _nba_season_str(season)

    # --- Box scores + scored-on data from NBA stats API ---
    box_a = _pvp_row(player_a_id, player_b_id, nba_season)
    time.sleep(0.5)
    box_b = _pvp_row(player_b_id, player_a_id, nba_season)
    time.sleep(0.5)
    # a_scores_on_b: how A performed offensively when B was the primary defender
    a_scores_on_b = _get_matchup_stats(player_a_id, player_b_id, nba_season)
    time.sleep(0.5)
    # b_scores_on_a: how B performed offensively when A was the primary defender
    b_scores_on_a = _get_matchup_stats(player_b_id, player_a_id, nba_season)

    # --- Play-level interactions from ESPN PBP ---
    _build_espn_id_cache()
    espn_a = _resolve_to_espn_id(player_a_id)
    espn_b = _resolve_to_espn_id(player_b_id)

    games_a = get_player_game_log(espn_a, season)
    games_b = get_player_game_log(espn_b, season)
    shared_game_ids = {g["game_id"] for g in games_a} & {g["game_id"] for g in games_b}
    game_date_map = {g["game_id"]: g.get("date", "") for g in games_a}

    interactions: list[dict] = []
    for game_id in sorted(shared_game_ids):
        raw = _get(f"{ESPN_SITE}/summary", {"event": game_id})
        for play in raw.get("plays", []):
            ix = _parse_interaction(play, espn_a, espn_b)
            if ix:
                ix["game_id"] = game_id
                ix["date"] = game_date_map.get(game_id, "")
                interactions.append(ix)

    def _count(actor: str, action: str) -> int:
        return sum(1 for i in interactions if i["actor_id"] == actor and i["action"] == action)

    n = len(shared_game_ids) or 1
    interaction_summary = {
        "a_blocks_b":  _count(espn_a, "blocked"),
        "b_blocks_a":  _count(espn_b, "blocked"),
        "a_steals_b":  _count(espn_a, "stole"),
        "b_steals_a":  _count(espn_b, "stole"),
        "a_assists_b": _count(espn_a, "assisted"),
        "b_assists_a": _count(espn_b, "assisted"),
        "a_blocks_b_per_game":  round(_count(espn_a, "blocked") / n, 2),
        "b_blocks_a_per_game":  round(_count(espn_b, "blocked") / n, 2),
        "a_steals_b_per_game":  round(_count(espn_a, "stole") / n, 2),
        "b_steals_a_per_game":  round(_count(espn_b, "stole") / n, 2),
    }

    return {
        "player_a_id":          player_a_id,
        "player_b_id":          player_b_id,
        "shared_games":         len(shared_game_ids),
        "player_a_box":         box_a,
        "player_b_box":         box_b,
        "a_scores_on_b":        a_scores_on_b,
        "b_scores_on_a":        b_scores_on_a,
        "interaction_summary":  interaction_summary,
        "interactions":         interactions,
    }


_pbp_cache: dict[str, list[dict]] = {}
_PBP_DISK_PATH = Path(__file__).parent.parent.parent / "pbp_cache.json"


def _load_pbp_disk_cache() -> None:
    global _pbp_cache
    try:
        if _PBP_DISK_PATH.exists():
            _pbp_cache = json.loads(_PBP_DISK_PATH.read_text())
    except Exception:
        pass


def _save_pbp_disk_cache() -> None:
    try:
        _PBP_DISK_PATH.write_text(json.dumps(_pbp_cache))
    except Exception:
        pass


_load_pbp_disk_cache()


def get_play_by_play(game_id: str) -> list[dict]:
    """
    Returns all play-by-play events for a game.
    Each event includes: period, clock, type, text description, participants, score.
    Example text: 'LeBron James blocks Anthony Edwards layup'
    """
    if game_id in _pbp_cache:
        return _pbp_cache[game_id]

    data = _get(f"{ESPN_SITE}/summary", {"event": game_id})
    plays = data.get("plays", [])

    result = []
    for play in plays:
        result.append({
            "id":           play.get("id"),
            "sequence":     play.get("sequenceNumber"),
            "period":       play.get("period", {}).get("number"),
            "clock":        play.get("clock", {}).get("displayValue"),
            "type":         play.get("type", {}).get("text"),
            "description":  play.get("text"),
            "home_score":   play.get("homeScore"),
            "away_score":   play.get("awayScore"),
            "scoring_play": play.get("scoringPlay"),
            "score_value":  play.get("scoreValue", 0),
            "participants": [
                p["athlete"]["id"]
                for p in play.get("participants", [])
                if "athlete" in p
            ],
        })

    _pbp_cache[game_id] = result
    _save_pbp_disk_cache()
    return result


# ---------------------------------------------------------------------------
# Game summary — boxscore + odds + win probability
# ---------------------------------------------------------------------------

def get_game_summary(game_id: str) -> dict:
    data = _get(f"{ESPN_SITE}/summary", {"event": game_id})
    return {
        "boxscore":        data.get("boxscore"),
        "odds":            data.get("odds"),
        "win_probability": data.get("winprobability"),
        "leaders":         data.get("leaders"),
    }


# ---------------------------------------------------------------------------
# Player games list — find recent game IDs for a player
# ---------------------------------------------------------------------------

def get_player_recent_games(athlete_id: str, season: str = CURRENT_SEASON) -> list[str]:
    """Returns a list of ESPN game IDs the player appeared in."""
    games = get_player_game_log(athlete_id, season)
    return [g["game_id"] for g in games if g.get("game_id")]


# ---------------------------------------------------------------------------
# Teams — all 30 NBA teams
# ---------------------------------------------------------------------------

def get_teams() -> list[dict]:
    """Returns all NBA teams sorted alphabetically, from the saved team list (no ESPN request)."""
    _build_espn_id_cache()
    return sorted(({"id": t["id"], "abbreviation": t["abbr"], "display_name": t["display_name"],
                    "short_name": t["short_name"], "logo": t["logo"]} for t in _espn_teams_list),
                  key=lambda x: x["display_name"])


# ---------------------------------------------------------------------------
# Today's games scoreboard
# ---------------------------------------------------------------------------

def get_today_games() -> list[dict]:
    """Returns today's (US Eastern) NBA games from the shared scoreboard; once they're all
    final, the next day's (unless it has no games, e.g. Thanksgiving)."""
    today = _today_et()
    data = get_scoreboard(today.strftime("%Y%m%d"))
    events = data.get("events", [])
    if events and all(e.get("status", {}).get("type", {}).get("state") == "post" for e in events):
        nxt = get_scoreboard((today + timedelta(days=1)).strftime("%Y%m%d"))
        if nxt.get("events"):
            data = nxt
    games = []
    for event in data.get("events", []):
        competitions = event.get("competitions", [])
        if not competitions:
            continue
        comp = competitions[0]
        competitors = comp.get("competitors", [])
        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if not home or not away:
            continue
        status = event.get("status", {})
        status_type = status.get("type", {})
        home_team = home.get("team", {})
        away_team = away.get("team", {})
        home_logos = home_team.get("logos", [])
        away_logos = away_team.get("logos", [])
        games.append({
            "id":              event.get("id"),
            "name":            event.get("name", ""),
            "tip_time":        event.get("date", ""),
            "status_state":    game_state(event),  # pre, in, post (in once the tip time passes)
            "status_detail":   status.get("displayClock", ""),
            "status_period":   status.get("period", 0),
            "status_short":    status_type.get("shortDetail", ""),
            "completed":       status_type.get("completed", False),
            "home_team_id":    home_team.get("id"),
            "home_abbr":       home_team.get("abbreviation", ""),
            "home_name":       home_team.get("displayName", ""),
            "home_short":      home_team.get("shortDisplayName", ""),
            "home_logo":       home_logos[0].get("href", "") if home_logos else "",
            "home_score":      home.get("score", ""),
            "home_record":     (home.get("records") or [{}])[0].get("summary", ""),
            "away_team_id":    away_team.get("id"),
            "away_abbr":       away_team.get("abbreviation", ""),
            "away_name":       away_team.get("displayName", ""),
            "away_short":      away_team.get("shortDisplayName", ""),
            "away_logo":       away_logos[0].get("href", "") if away_logos else "",
            "away_score":      away.get("score", ""),
            "away_record":     (away.get("records") or [{}])[0].get("summary", ""),
        })
    return games


# ---------------------------------------------------------------------------
# Game roster — players from both teams for a given game
# ---------------------------------------------------------------------------

_game_teams_cache: dict[str, list[dict]] = {}   # game_id → [{team, homeAway}]; a game's teams never change


def _game_teams(game_id: str) -> list[dict]:
    """The game's two teams as [{team, homeAway}]: from a saved scoreboard when the game is on one
    (today's and tomorrow's always are), otherwise from the game's summary, kept for good."""
    for _, board in list(_scoreboard_cache.values()):
        for ev in board.get("events", []):
            if ev.get("id") == game_id:
                return ev["competitions"][0]["competitors"]
    if game_id not in _game_teams_cache:
        data = _get(f"{ESPN_SITE}/summary", {"event": game_id})
        _game_teams_cache[game_id] = data.get("boxscore", {}).get("teams", [])
    return _game_teams_cache[game_id]


def get_game_roster(game_id: str) -> dict:
    """Returns players for both teams in a game, with injury status where available."""
    _build_espn_id_cache()

    teams_data = _game_teams(game_id)

    result = {}
    injury_map: dict[str, dict] = {}

    # Build injury map from ESPN injury feed
    try:
        inj_data = _get_injuries()
        for team_entry in inj_data.get("injuries", []):
            for inj in team_entry.get("injuries", []):
                a = inj.get("athlete", {})
                pid = None
                for link in a.get("links", []):
                    if "playercard" in link.get("rel", []):
                        m = re.search(r"/id/(\d+)/", link.get("href", ""))
                        if m:
                            pid = m.group(1)
                        break
                if pid:
                    injury_map[pid] = {
                        "status":  inj.get("status", ""),
                        "comment": inj.get("shortComment", ""),
                    }
    except Exception:
        pass

    for team_entry in teams_data:
        team_info = team_entry.get("team", {})
        team_id = str(team_info.get("id", ""))
        abbr = team_info.get("abbreviation", "")
        logo = team_info.get("logo") or (team_info.get("logos") or [{}])[0].get("href", "")
        players_raw = _espn_team_roster_cache.get(team_id, [])
        players = []
        for p in players_raw:
            inj = injury_map.get(p["id"], {})
            players.append({
                "id":      p["id"],
                "name":    p["full_name"],
                "status":  inj.get("status", "Active"),
                "comment": inj.get("comment", ""),
            })
        result[abbr] = {
            "team_id":    team_id,
            "abbr":       abbr,
            "name":       team_info.get("displayName", ""),
            "short_name": team_info.get("shortDisplayName", ""),
            "logo":       logo,
            "home_away":  team_entry.get("homeAway"),
            "players":    sorted(players, key=lambda x: x["name"]),
        }

    return result


# ---------------------------------------------------------------------------
# Matchup — player stats filtered to games vs a specific opponent
# ---------------------------------------------------------------------------

def get_player_vs_team(athlete_id: str, opponent: str, season: str = CURRENT_SEASON) -> list[dict]:
    """
    Returns game log rows for games against a specific opponent.
    Matches against opponent_name, opponent_abbr, and matchup string (all case-insensitive).
    opponent: full team name (e.g. 'Houston Rockets') or abbreviation (e.g. 'HOU').
    """
    games = get_player_game_log(athlete_id, season)
    needle = opponent.strip().lower()
    return [
        g for g in games
        if needle in g.get("opponent_name", "").lower()
        or needle in g.get("opponent_abbr", "").lower()
        or needle in g.get("matchup", "").lower()
    ]


# ---------------------------------------------------------------------------
# With/Without splits — player stats with vs. without a teammate
# ---------------------------------------------------------------------------

SPLIT_PROPS = ["PTS", "REB", "AST", "STL", "BLK", "3PT"]



def _avg_stats(games: list[dict]) -> dict:
    if not games:
        return {p: 0.0 for p in SPLIT_PROPS}
    return {
        p: round(sum(_parse_stat(g.get(p, 0)) for g in games) / len(games), 1)
        for p in SPLIT_PROPS
    }


def get_player_without_teammate(
    player_id: str, teammate_id: str, season: str = CURRENT_SEASON
) -> dict:
    """
    Returns per-stat averages split into games where the teammate played
    vs. games where they did not appear (DNP / injured / rested).
    ESPN only includes games a player actually played in their game log,
    so a missing game_id means the teammate was out.
    """
    player_games, teammate_games = (
        get_player_game_log(player_id, season),
        get_player_game_log(teammate_id, season),
    )

    teammate_game_ids = {g["game_id"] for g in teammate_games}

    with_games    = [g for g in player_games if g["game_id"] in teammate_game_ids]
    without_games = [g for g in player_games if g["game_id"] not in teammate_game_ids]

    return {
        "with_teammate": {
            "games":    len(with_games),
            "averages": _avg_stats(with_games),
        },
        "without_teammate": {
            "games":    len(without_games),
            "averages": _avg_stats(without_games),
        },
    }


# ---------------------------------------------------------------------------
# Team pace — possessions per 48 min from NBA Stats API
# ---------------------------------------------------------------------------

_pace_cache: dict[str, dict[str, float]] = {}
_pace_cache_ts: dict[str, float] = {}
_PACE_CACHE_TTL = 3600  # 1 hour


def _to_nba_season(season: str) -> str:
    """Convert ESPN/internal season '2026' → nba_api format '2025-26'."""
    year = int(season)
    return f"{year - 1}-{str(year)[-2:]}"


def get_team_pace_map(season: str = CURRENT_SEASON, season_type: str = "Playoffs") -> dict[str, float]:
    """Returns {nba_abbreviation: pace} for all teams. Cached for 1 hour."""
    cache_key = f"{season}_{season_type}"
    now = time.time()
    if cache_key in _pace_cache and now - _pace_cache_ts.get(cache_key, 0) < _PACE_CACHE_TTL:
        return _pace_cache[cache_key]

    try:
        from nba_api.stats.endpoints import leaguedashteamstats
        df = leaguedashteamstats.LeagueDashTeamStats(
            measure_type_detailed_defense="Advanced",
            per_mode_detailed="PerGame",
            season=_to_nba_season(season),
            season_type_all_star=season_type,
        ).get_data_frames()[0]
        # column is TEAM_NAME, not TEAM_ABBREVIATION — map via nba_api static data
        name_to_abbr = {t["full_name"]: t["abbreviation"] for t in nba_teams.get_teams()}
        result = {}
        for _, row in df.iterrows():
            if row.get("PACE") is None:
                continue
            abbr = name_to_abbr.get(str(row["TEAM_NAME"]))
            if abbr:
                result[abbr] = float(row["PACE"])
    except Exception:
        result = {}

    _pace_cache[cache_key] = result
    _pace_cache_ts[cache_key] = now
    return result


def get_player_team_abbr(athlete_id: str) -> Optional[str]:
    """Returns the ESPN team abbreviation for a player (resolved from NBA or ESPN ID)."""
    _build_espn_id_cache()
    nba_match = nba_players.find_player_by_id(int(athlete_id)) if athlete_id.isdigit() else None
    if nba_match:
        espn_id = _get_espn_athlete_id(nba_match["full_name"])
        if espn_id:
            athlete_id = espn_id
    team_id = _espn_player_team_cache.get(athlete_id)
    if not team_id:
        return None
    return _espn_team_abbr_cache.get(team_id)


# ---------------------------------------------------------------------------
# Kalshi player prop lines
# ---------------------------------------------------------------------------
# Kalshi lists each prop as a ladder of "X+" contracts (e.g. 15+, 20+, 25+ points)
# priced 0-1. We derive a single over/under line per stat from the point where the
# market implies a 50% chance, so callers get the same {stat: line} shape as before.

_KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
_kalshi_cache: dict = {}
_kalshi_cache_ts: float = 0.0   # time of last successful fetch
_kalshi_retry_at: float = 0.0   # after a failed fetch, don't retry before this
_KALSHI_CACHE_TTL = 300         # 5 minutes — bets are graded on these prices
_KALSHI_MAX_AGE   = 24 * 3600   # never serve lines older than this

_KALSHI_SERIES = {
    "KXNBAPTS": "PTS",
    "KXNBAREB": "REB",
    "KXNBAAST": "AST",
    "KXNBA3PT": "3PT",
    "KXNBABLK": "BLK",
    "KXNBASTL": "STL",
    "KXNBAPRA": "PTS+REB+AST",
}


def _normalize_name(name: str) -> str:
    # Strip diacritics (ć→c, č→c, ū→u, etc.) so "Jokic" matches "Jokić"
    nfd = unicodedata.normalize("NFD", name)
    ascii_name = "".join(c for c in nfd if unicodedata.category(c) != "Mn")
    return ascii_name.lower().replace(".", "").replace("'", "").replace("-", " ").strip()


_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}


def _kalshi_event_date(event_ticker: str) -> date:
    # "KXNBAPTS-26NOV18GSWDAL" -> 2026-11-18
    return datetime.strptime(event_ticker.split("-")[1][:7], "%y%b%d").date()


def _ladder_to_line(ladder: list[tuple[float, float]]) -> Optional[float]:
    """Given [(strike, P(stat > strike))], return the x.5 line nearest the 50% point.
    None if the ladder doesn't straddle 50% (no reliable line)."""
    ladder.sort()
    for (s1, p1), (s2, p2) in zip(ladder, ladder[1:]):
        if p1 >= 0.5 >= p2 and p1 != p2:
            fair = s1 + (p1 - 0.5) / (p1 - p2) * (s2 - s1)
            return int(fair) + 0.5
    return None


_KALSHI_PAUSE_S = 1800  # 30 minutes — after a 429, send Kalshi nothing until this passes
_kalshi_paused_until: float = 0.0


class KalshiUnavailable(Exception):
    """Kalshi refused a request (429), so every Kalshi request is paused instead of retried."""


def _kalshi_get(params: dict) -> dict:
    """GET {_KALSHI_BASE}/markets. Every Kalshi request goes through here: a 429 pauses them all."""
    global _kalshi_paused_until
    if time.time() < _kalshi_paused_until:
        raise KalshiUnavailable("Kalshi requests paused after a 429")
    resp = requests.get(f"{_KALSHI_BASE}/markets", params=params, timeout=15)
    if resp.status_code == 429:
        _kalshi_paused_until = time.time() + _KALSHI_PAUSE_S
        print(f"[kalshi] 429 from Kalshi; pausing all Kalshi requests for {_KALSHI_PAUSE_S // 60} minutes"
              f" (Retry-After={resp.headers.get('Retry-After')!r}, server={resp.headers.get('Server')!r},"
              f" body={resp.text[:200]!r})")
    resp.raise_for_status()
    return resp.json()


_KALSHI_REQUEST_GAP_S = 1  # after each download request: sent back to back, the later ones got 429s
_kalshi_download_cache: tuple = (0.0, [])   # (fetched_at, [(stat, market)])
_kalshi_download_lock = threading.Lock()


def _kalshi_markets() -> tuple[float, list]:
    """(fetched_at, [(stat, market)]) for every open NBA player-prop market. One download is shared
    by the price recorder and the pick check for _KALSHI_CACHE_TTL. Raises on HTTP failure."""
    global _kalshi_download_cache
    with _kalshi_download_lock:
        if time.time() - _kalshi_download_cache[0] < _KALSHI_CACHE_TTL:
            return _kalshi_download_cache
        markets = []
        for series, stat in _KALSHI_SERIES.items():
            cursor = ""
            while True:
                data = _kalshi_get({"series_ticker": series, "status": "open", "limit": 1000, "cursor": cursor})
                markets += [(stat, m) for m in data.get("markets", [])]
                time.sleep(_KALSHI_REQUEST_GAP_S)
                cursor = data.get("cursor") or ""
                if not cursor:
                    break
        _kalshi_download_cache = (time.time(), markets)
        return _kalshi_download_cache


_KALSHI_LINE_MAX_SPREAD = 0.10  # quotes wider than this are too thin to infer a line from


def _fetch_kalshi() -> Optional[dict]:
    """Returns {normalized_name: {stat: [(strike, yes_bid, yes_ask, ticker), ...]}} for each player's
    soonest game, or None if Kalshi is unreachable and we have no data younger than
    _KALSHI_MAX_AGE."""
    global _kalshi_cache, _kalshi_cache_ts, _kalshi_retry_at
    now = time.time()

    if now - _kalshi_cache_ts < _KALSHI_CACHE_TTL or now < _kalshi_retry_at:
        return _kalshi_cache if now - _kalshi_cache_ts < _KALSHI_MAX_AGE else None

    # {(name, stat): {event_ticker: [(strike, yes_bid, yes_ask, ticker)]}}
    ladders: dict = {}
    try:
        fetched_at, markets = _kalshi_markets()
        for stat, m in markets:
            bid = float(m.get("yes_bid_dollars") or 0)
            ask = float(m.get("yes_ask_dollars") or 0)
            if m.get("strike_type") != "greater" or not ask or m.get("floor_strike") is None:
                continue
            name = m.get("title", "").split(":")[0]
            by_event = ladders.setdefault((_normalize_name(name), stat), {})
            by_event.setdefault(m["event_ticker"], []).append((float(m["floor_strike"]), bid, ask, m["ticker"]))
    except Exception as e:
        print(f"[kalshi] fetch failed: {e}")
        _kalshi_retry_at = now + 120
        return _kalshi_cache if now - _kalshi_cache_ts < _KALSHI_MAX_AGE else None

    result: dict[str, dict[str, list]] = {}
    events: dict[str, str] = {}
    # A finished game's markets stay open until Kalshi settles them; past midnight ET they're
    # yesterday's game and would shadow a back-to-back team's next game
    today_et = (datetime.utcnow() - timedelta(hours=5)).date()
    for (name, stat), by_event in ladders.items():
        by_event = {ev: q for ev, q in by_event.items() if _kalshi_event_date(ev) >= today_et}
        if not by_event:
            continue
        # If a player has markets for more than one game open, use the soonest
        soonest = min(by_event, key=_kalshi_event_date)
        result.setdefault(name, {})[stat] = sorted(by_event[soonest])
        if name not in events or _kalshi_event_date(soonest) < _kalshi_event_date(events[name]):
            events[name] = soonest

    _kalshi_cache = result
    _kalshi_events.clear()
    _kalshi_events.update(events)
    _kalshi_cache_ts = fetched_at
    return result


_kalshi_events: dict[str, str] = {}  # normalized name -> event ticker of the game in _kalshi_cache


def _match_kalshi_name(player_name: str, data: dict) -> Optional[str]:
    """The key in data for player_name, or None if the player isn't listed."""
    key = _normalize_name(player_name)

    # 1. Exact match
    if key in data:
        return key

    # 2. Fuzzy: all query words appear in stored key (handles Kalshi having extra words)
    words = key.split()
    for stored_key in data:
        if all(w in stored_key for w in words):
            return stored_key

    # 3. Suffix-stripped: drop trailing Jr/Sr/II/III/IV then retry
    # Handles "Wendell Carter Jr" (NBA) vs "Wendell Carter" (Kalshi)
    core_words = [w for w in words if w not in _NAME_SUFFIXES]
    if len(core_words) < len(words):
        core_key = " ".join(core_words)
        if core_key in data:
            return core_key
        for stored_key in data:
            if all(w in stored_key for w in core_words):
                return stored_key

    return None


def get_kalshi_quotes(player_name: str) -> Optional[dict[str, list[dict]]]:
    """Returns {stat: [{strike, yes_bid, yes_ask, ticker}, ...]} for a player from Kalshi
    ({} if not listed), or None if Kalshi data is unavailable. YES pays $1 if stat > strike."""
    data = _fetch_kalshi()
    if data is None:
        return None
    key = _match_kalshi_name(player_name, data)
    if key is None:
        return {}
    return {stat: [{"strike": s, "yes_bid": b, "yes_ask": a, "ticker": t} for s, b, a, t in q]
            for stat, q in data[key].items()}


def get_kalshi_game_state(player_name: str) -> Optional[str]:
    """ESPN state ('pre' / 'in' / 'post') of the game the player's Kalshi quotes are for,
    or None if unknown. After tip-off those quotes react to the game."""
    data = _fetch_kalshi()
    key = _match_kalshi_name(player_name, data) if data else None
    event = _kalshi_events.get(key) if key else None
    if not event:
        return None
    code = event.split("-")[1][7:]  # "KXNBAPTS-26NOV18MILMIA" -> "MILMIA"
    teams = {code[:3], code[3:]}
    board = get_scoreboard(_kalshi_event_date(event).strftime("%Y%m%d"))
    for ev in board.get("events", []):
        comp = ev["competitions"][0]
        abbrs = {_ESPN_TO_NBA_ABBR.get(c["team"]["abbreviation"], c["team"]["abbreviation"]) for c in comp["competitors"]}
        if abbrs == teams:
            return game_state(ev)
    return None


def get_kalshi_urls(player_name: str) -> dict[str, str]:
    """{stat: kalshi.com page of the player's game for that stat}, e.g. the game's points
    page listing every player's ladder ({} if not listed). The middle path segment is a
    display slug Kalshi doesn't route on."""
    data = _fetch_kalshi()
    key = _match_kalshi_name(player_name, data) if data else None
    event = _kalshi_events.get(key) if key else None
    if not event:
        return {}
    game = event.split("-")[1].lower()  # "KXNBAPTS-26NOV18MILMIA" -> "26nov18milmia"
    return {stat: f"https://kalshi.com/markets/{series.lower()}/nba/{series.lower()}-{game}"
            for series, stat in _KALSHI_SERIES.items() if stat in data[key]}


def kalshi_lines_from_quotes(quotes: dict[str, list[dict]]) -> dict[str, float]:
    """Reference x.5 line per stat from the 50% point of the ladder, using only quotes
    tight enough to mean something. Bets are graded on quotes, not on these lines."""
    lines = {}
    for stat, q in quotes.items():
        ladder = [(x["strike"], (x["yes_bid"] + x["yes_ask"]) / 2) for x in q
                  if x["yes_bid"] and x["yes_ask"] - x["yes_bid"] <= _KALSHI_LINE_MAX_SPREAD]
        line = _ladder_to_line(ladder)
        if line is not None:
            lines[stat] = line
    return lines


# ---------------------------------------------------------------------------
# Foul trouble analysis
# ---------------------------------------------------------------------------

def _nba_id_to_espn_id(nba_player_id: str) -> Optional[str]:
    """Convert an NBA Stats player ID to ESPN athlete ID."""
    _build_espn_id_cache()
    try:
        nba_match = nba_players.find_player_by_id(int(nba_player_id))
        if nba_match:
            return _espn_id_cache.get(nba_match["full_name"].lower())
    except Exception:
        pass
    return None


def get_player_foul_trouble(nba_player_id: str, series_game_ids: list[str]) -> dict:
    """
    Parse ESPN PBP for series games to extract per-quarter foul counts.
    Returns avg fouls/game, early-foul-game count, and a warning flag.
    """
    espn_id = _nba_id_to_espn_id(nba_player_id)
    if not espn_id or not series_game_ids:
        return {"avg_fouls": 0.0, "early_foul_games": 0, "games": [], "warning": False}

    games_data = []
    for game_id in series_game_ids:
        try:
            pbp = get_play_by_play(game_id)
        except Exception:
            continue

        seen: set[tuple] = set()
        fouls_by_q: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}
        for event in pbp:
            if espn_id not in (event.get("participants") or []):
                continue
            desc = (event.get("description") or "").lower()
            etype = (event.get("type") or "").lower()
            if "foul" not in desc and "foul" not in etype:
                continue
            # skip foul turnover duplicates — same clock/period as the foul itself
            key = (event.get("period"), event.get("clock"))
            if key in seen:
                continue
            seen.add(key)
            q = int(event.get("period") or 0)
            if q in fouls_by_q:
                fouls_by_q[q] += 1

        total = sum(fouls_by_q.values())
        early_foul = fouls_by_q[1] >= 2 or fouls_by_q[2] >= 2
        games_data.append({
            "game_id": game_id,
            "fouls_by_quarter": fouls_by_q,
            "total_fouls": total,
            "early_foul": early_foul,
        })

    if not games_data:
        return {"avg_fouls": 0.0, "early_foul_games": 0, "games": [], "warning": False}

    avg_fouls = round(sum(g["total_fouls"] for g in games_data) / len(games_data), 1)
    early_foul_games = sum(1 for g in games_data if g["early_foul"])
    warning = avg_fouls >= 3.0 or early_foul_games >= 2

    return {
        "avg_fouls": avg_fouls,
        "early_foul_games": early_foul_games,
        "games": games_data,
        "warning": warning,
    }


# ---------------------------------------------------------------------------
# Shot zone profile (paint / mid-range / 3PT) from PBP descriptions
# ---------------------------------------------------------------------------

_PAINT_KEYWORDS = {"layup", "dunk", "driving", "hook", "finger roll", "alley", "tip", "putback", "floater"}
_MID_KEYWORDS   = {"jump shot", "pull-up", "turnaround", "fadeaway", "bank"}


def _shot_zone(event: dict) -> Optional[str]:
    """Categorise a PBP event as 'paint', 'mid', or 'three'. None if not a shot."""
    score_val = event.get("score_value", 0)
    desc = (event.get("description") or "").lower()
    etype = (event.get("type") or "").lower()

    is_attempt = score_val in (2, 3) or "miss" in desc
    if not is_attempt:
        return None

    if score_val == 3 or "3-point" in etype or "three" in desc or "3-pt" in desc:
        return "three"
    if any(k in desc for k in _PAINT_KEYWORDS):
        return "paint"
    if any(k in desc for k in _MID_KEYWORDS):
        return "mid"
    if score_val == 2:  # unclassified 2PT — assume mid
        return "mid"
    return None


def _parse_shot_zones(espn_id: str, game_ids: list[str]) -> dict:
    counts: dict[str, int] = {"paint": 0, "mid": 0, "three": 0}
    for gid in game_ids:
        try:
            pbp = get_play_by_play(gid)
        except Exception:
            continue
        for event in pbp:
            if espn_id not in (event.get("participants") or []):
                continue
            zone = _shot_zone(event)
            if zone:
                counts[zone] += 1
    total = sum(counts.values())
    if total == 0:
        return {"paint": 0.0, "mid": 0.0, "three": 0.0, "total_attempts": 0}
    return {k: round(counts[k] / total, 3) for k in counts} | {"total_attempts": total}


def get_player_shot_zones(nba_player_id: str, series_game_ids: list[str], baseline_game_ids: list[str]) -> dict:
    """
    Returns shot zone distributions for series vs baseline (recent games).
    Drift values: positive = more of that zone in series vs baseline.
    """
    espn_id = _nba_id_to_espn_id(nba_player_id)
    if not espn_id:
        return {}

    series   = _parse_shot_zones(espn_id, series_game_ids)   if series_game_ids   else {}
    baseline = _parse_shot_zones(espn_id, baseline_game_ids) if baseline_game_ids else {}

    drift: dict[str, float] = {}
    if series.get("total_attempts", 0) > 0 and baseline.get("total_attempts", 0) > 0:
        for k in ("paint", "mid", "three"):
            drift[k] = round(series.get(k, 0.0) - baseline.get(k, 0.0), 3)

    return {
        "series":              series,
        "baseline":            baseline,
        "drift":               drift,
        "paint_drift_warning": drift.get("paint", 0.0) < -0.12,
    }


# ---------------------------------------------------------------------------
# Paint drift cause detection
# ---------------------------------------------------------------------------

def _get_nba_game_ids_for_dates(
    team_abbr: str,
    date_strs: list[str],
    nba_season: str,
) -> dict[str, str]:
    """
    Maps ESPN game dates → NBA Stats game IDs for a given team.
    Returns {espn_date_str: nba_game_id}.  Unmatched dates are omitted.
    """
    from nba_api.stats.endpoints import LeagueGameFinder

    try:
        result = LeagueGameFinder(
            team_abbreviation_nullable=team_abbr,
            season_nullable=nba_season,
            timeout=25,
        ).get_data_frames()[0]
    except Exception:
        return {}

    # GAME_DATE format from NBA Stats: 'YYYY-MM-DD'
    date_to_gameid: dict[str, str] = {}
    for _, row in result.iterrows():
        nba_date_str = str(row.get("GAME_DATE", ""))[:10]          # 'YYYY-MM-DD'
        game_id      = str(row.get("GAME_ID", ""))
        if nba_date_str and game_id:
            date_to_gameid[nba_date_str] = game_id

    mapping: dict[str, str] = {}
    for espn_date in date_strs:
        # ESPN dates look like '2026-04-20T00:00Z' or '2026-04-20'
        try:
            dt = datetime.fromisoformat(espn_date.replace("Z", "+00:00"))
            short = dt.strftime("%Y-%m-%d")
        except Exception:
            short = espn_date[:10]
        if short in date_to_gameid:
            mapping[espn_date] = date_to_gameid[short]

    return mapping


def _get_opponent_boxouts(nba_game_id: str, opponent_team_id: int) -> Optional[float]:
    """
    Returns the opponent team's defensive box-out rate for one game
    using BoxScoreHustleV2.  Returns None on failure.
    """
    from nba_api.stats.endpoints import BoxScoreHustleV2
    time.sleep(0.4)
    try:
        df = BoxScoreHustleV2(game_id=nba_game_id, timeout=20).get_data_frames()[1]  # team stats
        team_row = df[df["TEAM_ID"] == opponent_team_id]
        if team_row.empty:
            return None
        row = team_row.iloc[0]
        def_boxouts = float(row.get("DEF_BOXOUTS", 0) or 0)
        return def_boxouts
    except Exception:
        return None


def _get_player_paint_touches(nba_game_id: str, nba_player_id_int: int) -> Optional[float]:
    """
    Returns the player's paint touch count for one game using
    BoxScorePlayerTrackV3 (falls back to V2 if V3 unavailable).
    """
    from nba_api.stats.endpoints import BoxScorePlayerTrackV3, BoxScorePlayerTrackV2
    time.sleep(0.4)
    for EndpointCls in (BoxScorePlayerTrackV3, BoxScorePlayerTrackV2):
        try:
            df = EndpointCls(game_id=nba_game_id, timeout=20).get_data_frames()[0]
            player_row = df[df["personId"] == nba_player_id_int] if "personId" in df.columns else df[df["PLAYER_ID"] == nba_player_id_int]
            if player_row.empty:
                continue
            row = player_row.iloc[0]
            col = next((c for c in ("paintTouches", "PAINT_TOUCHES") if c in row.index), None)
            if col is None:
                continue
            return float(row[col] or 0)
        except Exception:
            continue
    return None


def get_paint_cause_analysis(
    nba_player_id: str,
    opponent: str,
    series_games: list[dict],
    season: str = CURRENT_SEASON,
) -> dict:
    """
    Determines the cause of a player's reduced paint access in the series:
      - 'opponent_scheme'   — opponent is boxing out heavily (above season avg)
      - 'player_execution'  — opponent box-outs are normal; player choosing fewer paint touches
      - 'normal_variance'   — neither metric clearly elevated
      - 'insufficient_data' — NBA Stats IDs couldn't be mapped or API call failed

    Also returns per-game raw numbers so the summary can explain the finding.
    """
    from nba_api.stats.endpoints import LeagueHustleStatsTeam, LeagueDashPtStats

    nba_season = _nba_season_str(season)

    # Resolve player to NBA numeric ID
    try:
        nba_match = nba_players.find_player_by_id(int(nba_player_id))
        nba_id_int = nba_match["id"] if nba_match else int(nba_player_id)
    except Exception:
        return {"cause": "insufficient_data", "details": {}}

    # Resolve opponent to NBA team ID + abbreviation
    opp_team = None
    for t in nba_teams.get_teams():
        needle = opponent.strip().lower()
        if needle in t["full_name"].lower() or needle == t["abbreviation"].lower() or needle == t["nickname"].lower():
            opp_team = t
            break
    if not opp_team:
        return {"cause": "insufficient_data", "details": {}}
    opp_team_id  = int(opp_team["id"])
    opp_nba_abbr = opp_team["abbreviation"]

    # Map ESPN game dates → NBA Stats game IDs
    espn_dates = [g.get("date", "") for g in series_games if g.get("date")]
    date_to_nba = _get_nba_game_ids_for_dates(opp_nba_abbr, espn_dates, nba_season)
    if not date_to_nba:
        return {"cause": "insufficient_data", "details": {"reason": "no_game_id_mapping"}}

    nba_game_ids = list(date_to_nba.values())

    # --- Per-game: opponent defensive box-outs and player paint touches ---
    series_opp_boxouts: list[float] = []
    series_player_paints: list[float] = []
    for nba_gid in nba_game_ids:
        bo = _get_opponent_boxouts(nba_gid, opp_team_id)
        if bo is not None:
            series_opp_boxouts.append(bo)
        pt = _get_player_paint_touches(nba_gid, nba_id_int)
        if pt is not None:
            series_player_paints.append(pt)

    if not series_opp_boxouts and not series_player_paints:
        return {"cause": "insufficient_data", "details": {"reason": "api_data_unavailable"}}

    # --- Season baselines ---
    season_avg_boxouts: Optional[float]  = None
    season_avg_paints:  Optional[float]  = None

    try:
        time.sleep(0.4)
        hustle_df = LeagueHustleStatsTeam(
            season=nba_season,
            season_type_all_star="Playoffs",
            timeout=20,
        ).get_data_frames()[0]
        opp_row = hustle_df[hustle_df["TEAM_ID"] == opp_team_id]
        if not opp_row.empty:
            season_avg_boxouts = float(opp_row.iloc[0].get("DEF_BOXOUTS", 0) or 0)
    except Exception:
        pass

    try:
        time.sleep(0.4)
        touch_df = LeagueDashPtStats(
            season=nba_season,
            season_type_all_star="Playoffs",
            pt_measure_type="Touches",
            per_mode_simple="PerGame",
            timeout=20,
        ).get_data_frames()[0]
        player_row = touch_df[touch_df["PLAYER_ID"] == nba_id_int]
        if player_row.empty:
            # fallback: regular season
            time.sleep(0.4)
            touch_df2 = LeagueDashPtStats(
                season=nba_season,
                season_type_all_star="Regular Season",
                pt_measure_type="Touches",
                per_mode_simple="PerGame",
                timeout=20,
            ).get_data_frames()[0]
            player_row = touch_df2[touch_df2["PLAYER_ID"] == nba_id_int]
        if not player_row.empty:
            paint_col = next((c for c in ("PAINT_TOUCHES", "paintTouches") if c in player_row.columns), None)
            if paint_col:
                season_avg_paints = float(player_row.iloc[0][paint_col] or 0)
    except Exception:
        pass

    # --- Determine cause ---
    avg_series_boxouts = round(sum(series_opp_boxouts) / len(series_opp_boxouts), 1) if series_opp_boxouts else None
    avg_series_paints  = round(sum(series_player_paints) / len(series_player_paints), 1) if series_player_paints else None

    opponent_elevated = (
        avg_series_boxouts is not None
        and season_avg_boxouts is not None
        and avg_series_boxouts > season_avg_boxouts * 1.10  # >10% above baseline
    )
    player_low = (
        avg_series_paints is not None
        and season_avg_paints is not None
        and avg_series_paints < season_avg_paints * 0.85  # >15% below baseline
    )

    if opponent_elevated:
        cause = "opponent_scheme"
    elif player_low and not opponent_elevated:
        cause = "player_execution"
    else:
        cause = "normal_variance"

    return {
        "cause": cause,
        "details": {
            "avg_series_opp_boxouts":   avg_series_boxouts,
            "season_avg_opp_boxouts":   round(season_avg_boxouts, 1) if season_avg_boxouts else None,
            "avg_series_player_paints": avg_series_paints,
            "season_avg_player_paints": round(season_avg_paints, 1) if season_avg_paints else None,
            "opponent_elevated":        opponent_elevated,
            "player_low":               player_low,
            "games_mapped":             len(nba_game_ids),
        },
    }


# ---------------------------------------------------------------------------
# Playoff games — recent + upcoming, cached for 10 minutes
# ---------------------------------------------------------------------------
_playoff_cache: dict = {"ts": 0.0, "data": []}
_playoff_lock  = threading.Lock()

def get_playoff_games() -> list[dict]:
    """
    Returns recent and upcoming NBA games for the current phase: playoff games from
    the last 14 days through the next 7, or regular-season games from the last 3 days
    through the next 1 (~7 games a night, so a shorter window keeps the list usable).
    Results are cached for 10 minutes; each day comes from the shared scoreboard.
    """
    with _playoff_lock:
        if time.time() - _playoff_cache["ts"] < 600:
            return _playoff_cache["data"]

    playoffs    = get_season_phase() == "playoffs"
    season_type = 3 if playoffs else 2
    today       = _today_et()
    start_date  = today - timedelta(days=14 if playoffs else 3)
    end_date    = today + timedelta(days=7 if playoffs else 1)

    # One day at a time from the shared scoreboard: today and tomorrow are already saved for
    # the background loops, and finished days are saved for good
    events: list[dict] = []
    current = start_date
    while current <= end_date:
        try:
            day = get_scoreboard(current.strftime("%Y%m%d"))
            events.extend(e for e in day.get("events", []) if e.get("season", {}).get("type") == season_type)
        except Exception:
            pass
        current += timedelta(days=1)

    games: list[dict] = []
    seen:  set[str]   = set()

    for event in events:
        eid = event.get("id")
        if not eid or eid in seen:
            continue
        seen.add(eid)

        comps = event.get("competitions") or [{}]
        comp  = comps[0]
        competitors = comp.get("competitors", [])
        home = next((c for c in competitors if c.get("homeAway") == "home"), None)
        away = next((c for c in competitors if c.get("homeAway") == "away"), None)
        if not home or not away:
            continue

        home_team = home.get("team", {})
        away_team = away.get("team", {})
        status    = event.get("status", {})
        status_t  = status.get("type", {})

        # Try to extract game number from ESPN notes
        game_num: int | None = None
        series_text = ""
        for note in event.get("notes", []):
            txt = note.get("headline", "") or note.get("text", "") or ""
            m = re.search(r"game\s*(\d+)", txt, re.IGNORECASE)
            if m:
                game_num = int(m.group(1))
            if txt:
                series_text = txt

        away_short = away_team.get("shortDisplayName", away_team.get("abbreviation", ""))
        home_short = home_team.get("shortDisplayName", home_team.get("abbreviation", ""))
        if game_num:
            label = f"{away_short} at {home_short} G{game_num}"
        else:
            label = f"{away_short} at {home_short}"

        # Return raw UTC ISO timestamp — the frontend converts to the user's local timezone.
        date_raw  = event.get("date", "")
        game_date = date_raw  # e.g. "2026-04-25T02:00:00Z"

        games.append({
            "id":           eid,
            "label":        label,
            "name":         event.get("name", ""),
            "series":       series_text,
            "game_date":    game_date,
            "status_state": game_state(event),  # in once the tip time passes
            "completed":    status_t.get("completed", False),
            "home_abbr":    home_team.get("abbreviation", ""),
            "home_name":    home_team.get("displayName", ""),
            "home_short":   home_short,
            "away_abbr":    away_team.get("abbreviation", ""),
            "away_name":    away_team.get("displayName", ""),
            "away_short":   away_short,
            "home_score":   home.get("score", ""),
            "away_score":   away.get("score", ""),
        })

    games.sort(key=lambda g: g["game_date"], reverse=True)

    with _playoff_lock:
        _playoff_cache["ts"]   = time.time()
        _playoff_cache["data"] = games

    return games
