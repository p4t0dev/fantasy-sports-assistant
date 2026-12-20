import os
import json
import re
import itertools
import time
import requests
import urllib.request
import urllib.parse
import sleeper_api
import signals
import lineup
import projections
import usage
import forecast
import gameday
import nba
import playoffs

class EspnUnavailable(Exception):
    """ESPN did not answer - a gap to retry, not a verdict on the player."""


def _espn_get(url):
    """GET an ESPN endpoint: the response, None for a 404, EspnUnavailable otherwise."""
    try:
        res = requests.get(url, timeout=5)
    except requests.RequestException as e:
        raise EspnUnavailable(str(e)) from e
    if res.status_code == 404:
        return None
    if res.status_code != 200:
        raise EspnUnavailable(f"HTTP {res.status_code}")
    try:
        return res.json()
    except ValueError as e:
        raise EspnUnavailable("invalid JSON") from e


def fetch_espn_college_stats(player_name):
    """College stats from ESPN's open API, keyed like 'RECEIVING_YDS'.

    Returns None when ESPN has no college record for the player, and raises
    EspnUnavailable when ESPN could not be asked. The two used to be the same
    None, and the caller stored both as "not found": a refresh with ESPN
    unreachable marked a whole batch of rookies as having no college record,
    for good.
    """
    query = urllib.parse.quote(player_name)
    res = _espn_get("https://site.web.api.espn.com/apis/search/v2?region=us&lang=en"
                    f"&query={query}&limit=3&page=1&type=player")
    if not res or not res.get("results"):
        return None

    # The first football player. NFL and college players share an ESPN id,
    # which sits at the end of the web URL (.../player/_/id/4605951/...).
    espn_id = None
    for result in res["results"]:
        if result.get("type") != "player":
            continue
        for content in result.get("contents") or []:
            web_url = (content.get("link") or {}).get("web", "")
            if content.get("sport") == "football" and "/id/" in web_url:
                espn_id = web_url.split("/id/")[1].split("/")[0]
                break
        if espn_id:
            break
    if not espn_id:
        return None

    stats_data = _espn_get("https://site.web.api.espn.com/apis/common/v3/sports/football/"
                           f"college-football/athletes/{espn_id}/stats")
    if not stats_data:
        return None
    parsed = {}
    for cat in stats_data.get("categories", []):
        labels, totals = cat.get("labels", []), cat.get("totals", [])
        if len(labels) != len(totals):
            continue
        for label, total in zip(labels, totals):
            try:
                parsed[f"{cat.get('name', '').upper()}_{label}"] = float(total.replace(",", ""))
            except ValueError:
                pass
    return parsed or None


# A college profile ESPN did not have is looked for again after this long:
# a rookie's college page can appear after he is first searched.
COLLEGE_RECHECK_DAYS = 30
# Consecutive ESPN failures after which a refresh stops asking: ESPN is down,
# and every further request is a five-second timeout.
ESPN_MAX_FAILURES = 3


def _college_due(entry, now):
    """Whether a stored college entry should be looked up again."""
    if entry is None:
        return True
    if not entry.get("_not_found"):
        return False
    # Misses from before the check date existed include every network error
    # ever stored as one, so they are all due.
    checked = entry.get("_checked")
    return not checked or now - checked > COLLEGE_RECHECK_DAYS * 86400


DATA_DIR = os.path.join(os.path.dirname(__file__), "data")

# Cloud Functions ship a read-only filesystem; only /tmp is writable. The old
# update endpoint wrote straight into DATA_DIR and could only ever fail in prod.
def _writable_dir():
    override = os.environ.get("FSA_DATA_DIR")
    if override:
        os.makedirs(override, exist_ok=True)
        return override
    if os.access(DATA_DIR, os.W_OK):
        return DATA_DIR
    tmp = "/tmp/fsa-data"
    os.makedirs(tmp, exist_ok=True)
    return tmp

CACHE_DIR = _writable_dir()

# Loaded JSON is held for the life of the container: players.json alone is 16 MB
# and was being re-read and re-parsed on every single request.
_JSON_CACHE = {}
_JSON_CACHE_TTL = 900
_BUCKET_TRIED = set()


def _bucket():
    try:
        from firebase_admin import storage
        return storage.bucket()
    except Exception:
        return None


def _pull_from_storage(filename):
    """Fetch a refreshed copy that the scheduled updater uploaded."""
    if filename in _BUCKET_TRIED:
        return None
    _BUCKET_TRIED.add(filename)
    bucket = _bucket()
    if not bucket:
        return None
    try:
        blob = bucket.blob(f"data/{filename}")
        if not blob.exists():
            return None
        target = os.path.join(CACHE_DIR, filename)
        blob.download_to_filename(target)
        return target
    except Exception as e:
        print(f"Storage download failed for {filename}: {e}")
        return None


def _resolve_data_path(filename):
    cached = os.path.join(CACHE_DIR, filename)
    if os.path.exists(cached):
        return cached
    pulled = _pull_from_storage(filename)
    if pulled:
        return pulled
    bundled = os.path.join(DATA_DIR, filename)
    return bundled if os.path.exists(bundled) else None


def _push_to_storage(filename, path):
    bucket = _bucket()
    if not bucket:
        return False
    try:
        bucket.blob(f"data/{filename}").upload_from_filename(path)
        return True
    except Exception as e:
        print(f"Storage upload failed for {filename}: {e}")
        return False


def _write_data(filename, payload):
    path = os.path.join(CACHE_DIR, filename)
    with open(path, "w") as f:
        json.dump(payload, f)
    _JSON_CACHE.pop(filename, None)
    _push_to_storage(filename, path)
    return path


def load_json(filename):
    entry = _JSON_CACHE.get(filename)
    now = time.time()
    if entry and now - entry[0] < _JSON_CACHE_TTL:
        return entry[1]

    path = _resolve_data_path(filename)
    data = {}
    if path:
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except (ValueError, OSError) as e:
            print(f"Could not read {filename}: {e}")
            data = {}

    _JSON_CACHE[filename] = (now, data)
    return data


def players_file(sport):
    return "players.json" if sport == "nfl" else f"players_{sport}.json"


def stats_file(sport, year):
    return f"stats_{year}.json" if sport == "nfl" else f"stats_{sport}_{year}.json"


def projections_file(sport, year):
    return f"projections_{sport}_{year}.json"


def week_projections_file(sport, year):
    return f"projections_{sport}_{year}_weekly.json"


def week_stats_file(sport, year):
    return f"stats_{sport}_{year}_weekly.json"


def current_season(sport):
    state = sleeper_api.get_state(sport) or {}
    return str(state.get("league_season") or state.get("season") or "2026")


def load_projections(sport="nfl"):
    """Season projections, from the daily snapshot when it exists and live
    otherwise. A missing snapshot must not silently disable the forward-looking
    half of the model, so the first request in a cold container pays for a
    fetch and everything after it is served from the JSON cache."""
    filename = projections_file(sport, current_season(sport))
    data = load_json(filename)
    if data:
        return data
    data = projections.fetch_season_projections(sport, current_season(sport))
    if data:
        _JSON_CACHE[filename] = (time.time(), data)
    return data


def projected_points(sport, scoring_settings, players_db):
    """Projected season total per player, scored under this league's settings.

    Sleeper ships projections on the same stat schema as the stats files, so the
    league's own scoring runs over them unchanged - there is no second scoring
    model to keep in sync.
    """
    raw = load_projections(sport)
    out = {}
    for pid, p_stats in (raw or {}).items():
        player = (players_db or {}).get(str(pid))
        pos = player.get("position") if player else None
        points = calculate_custom_score(p_stats, pos, scoring_settings, sport)
        out[str(pid)] = round(points * projections.season_factor(p_stats, sport), 2)
    return out


# Weeks the weekly model looks ahead, this one included: what a waiver pickup
# is worth over the next month, not over a season half of which a manager
# may not survive.
WEEK_HORIZON = 5


def schedule_file(sport, season):
    return f"schedule_{sport}_{season}.json"


def load_schedule(sport):
    """The season's schedule, stored by the refresh and fetched live otherwise."""
    season = current_season(sport)
    filename = schedule_file(sport, season)
    data = load_json(filename)
    if data:
        return data
    data = sleeper_api.get_schedule(sport, season) or []
    if data:
        _JSON_CACHE[filename] = (time.time(), data)
    return data


def current_week(sport):
    """The week lineups are being set for, or None outside the regular season.

    Sleeper's `week` turns over on Tuesday, when the previous week is scored,
    so from then on it names the week whose games are coming up.

    The NBA's week is read off the schedule instead (functions/nba.py): its
    weeks run Monday to Sunday, and the week is the one whose games are not
    all over yet - from a few days before opening night, so the first
    lineup can be set with the first forecast.
    """
    if sport == "nba":
        return nba.week_of(load_schedule(sport), _today_us())
    if sport != "nfl":
        return None
    state = sleeper_api.get_state(sport) or {}
    if state.get("season_type") != "regular":
        return None
    try:
        return int(state.get("week"))
    except (TypeError, ValueError):
        return None


def fetch_week_window(sport, season, week):
    """Projections for `week` and the weeks behind it, as stored on disk."""
    weeks = {}
    for w in range(week, week + WEEK_HORIZON):
        if sport == "nba":
            # One row per game; the schedule itself comes from the schedule.
            games = projections.fetch_week_games(sport, season, w)
            if not games:
                break  # failed, or past the end of the regular season
            weeks[str(w)] = {"games": games}
            continue
        data = projections.fetch_week_projections(sport, season, w)
        if data is None:
            # A failed request must not pass for a bye week, so the window
            # stops at the first gap instead of carrying a hole.
            break
        if not data["opp"]:
            break  # past the end of the regular season
        weeks[str(w)] = data
    return {"season": str(season), "week": week, "fetched_at": int(time.time()),
            "weeks": weeks}


def load_week_projections(sport="nfl"):
    """The stored weekly window, or a live fetch when it does not cover this week.

    Sleeper's week turns over on Tuesday and the scheduled refresh follows a
    few hours later. In between, the stored file starts a week early - still
    usable, it just looks one week less far ahead.
    """
    week = current_week(sport)
    if not week:
        return None
    season = current_season(sport)
    filename = week_projections_file(sport, season)
    data = load_json(filename)
    if data and str(week) in (data.get("weeks") or {}):
        return data
    data = fetch_week_window(sport, season, week)
    if data["weeks"]:
        _JSON_CACHE[filename] = (time.time(), data)
        return data
    return None


# Bumped when the stored box scores change shape; an older file is refetched.
PLAYED_WEEKS_VERSION = 3


def fetch_played_weeks(sport, season, week, have=None):
    """Box scores of every week before `week`, reusing the ones in `have`.

    A played week does not change any more, so only the newest one is
    refetched (stat corrections land in the days after a game) together with
    any week that is missing.
    """
    # A file from before every position was fetched holds offense only.
    same_schema = (have or {}).get("version") == PLAYED_WEEKS_VERSION
    weeks = dict((have or {}).get("weeks") or {}) if same_schema else {}
    for w in range(1, week):
        if str(w) in weeks and w < week - 1:
            continue
        data = projections.fetch_week_stats(sport, season, w)
        if data:
            weeks[str(w)] = data
    return {"season": str(season), "week": week, "fetched_at": int(time.time()),
            "version": PLAYED_WEEKS_VERSION, "weeks": weeks}


def load_played_weeks(sport="nfl"):
    """Stored box scores, topped up live when the stored file is behind."""
    week = current_week(sport)
    if not week or week < 2:
        return None
    season = current_season(sport)
    filename = week_stats_file(sport, season)
    data = load_json(filename)
    if (data and data.get("version") == PLAYED_WEEKS_VERSION
            and all(str(w) in (data.get("weeks") or {}) for w in range(1, week))):
        return data
    data = fetch_played_weeks(sport, season, week, data)
    if data["weeks"]:
        _JSON_CACHE[filename] = (time.time(), data)
        return data
    return None


def usage_signals(sport, scoring_settings, players_db):
    """Role and usage per player from the weeks played so far ({} when none).

    Never allowed to break a lineup: without box scores every adjustment is
    1.0 and the weekly projection stands as it is.
    """
    try:
        data = load_played_weeks(sport)
        if not data:
            return {}

        def score(pid, stats):
            pos = (players_db.get(pid) or {}).get("position")
            return calculate_custom_score(stats, pos, scoring_settings, sport)

        now_ms = int(time.time() * 1000)

        def is_out(pid):
            player = players_db.get(pid) or {}
            # Doubtful counts: most of them sit, and the stand-in keeps the job.
            return signals.injury_signal(player, now_ms)["severity"] >= 2

        # xFP in this league's scoring, fitted on this season's played weeks.
        rows = []
        for week_rows in data["weeks"].values():
            for pid, row in week_rows.items():
                pos = (players_db.get(pid) or {}).get("position")
                stats = row.get("stats") or {}
                rows.append((forecast.group_of(pos), stats,
                             calculate_custom_score(stats, pos, scoring_settings, sport)))
        model = forecast.fit_xfp(rows)

        def expected(pid, stats):
            pos = (players_db.get(pid) or {}).get("position")
            return forecast.xfp(stats, forecast.group_of(pos), model)

        return usage.build_usage(data["weeks"], players_db, score, is_out, expected)
    except Exception as e:  # noqa: BLE001 - a missing signal, not a failed request
        print(f"Usage signals failed: {e}")
        return {}


def points_allowed_table(sport, scoring_settings, players_db):
    """Points each defense allowed per game, per position group, so far.

    Scored under this league's settings from the played weeks' box scores.
    """
    try:
        data = load_played_weeks(sport)
        if not data:
            return {}, {}, {}
        rows = []
        for week, week_rows in data["weeks"].items():
            for pid, row in week_rows.items():
                pos = (players_db.get(pid) or {}).get("position")
                pts = calculate_custom_score(row.get("stats") or {}, pos, scoring_settings, sport)
                rows.append((int(week), row.get("opp"), forecast.group_of(pos), pts))
        return forecast.points_allowed(rows)
    except Exception as e:  # noqa: BLE001 - a missing factor, not a failed request
        print(f"Points allowed failed: {e}")
        return {}, {}, {}


def previous_season_rates(sport, scoring_settings, players_db):
    """{pid: (points per game, games)} for last season, in this league's scoring."""
    try:
        year = int(current_season(sport)) - 1
    except ValueError:
        return {}
    out = {}
    for pid, p_stats in (load_json(stats_file(sport, year)) or {}).items():
        gp = p_stats.get("gp") or 0
        if gp:
            pos = (players_db.get(pid) or {}).get("position")
            out[pid] = (calculate_custom_score(p_stats, pos, scoring_settings, sport) / gp, gp)
    return out


def gameday_file(sport, season, week):
    return f"gameday_{sport}_{season}_w{week}.json"


def load_gameday(sport, week):
    """Weather and Vegas lines for this week, stored by the refresh.

    Fetched live when the refresh has not stored them yet - weather only:
    the odds quota is for the scheduled job.
    """
    season = current_season(sport)
    filename = gameday_file(sport, season, week)
    data = load_json(filename)
    if data:
        return data
    try:
        schedule = sleeper_api.get_schedule(sport, season)
        games = gameday.week_games(schedule, week)
        data = {"week": week, "games": games, "weather": gameday.fetch_weather(games),
                "odds": {}}
    except Exception as e:  # noqa: BLE001
        print(f"Game day context failed: {e}")
        return {}
    _JSON_CACHE[filename] = (time.time(), data)
    return data


def _today_us():
    """Today's date where the games are played. A game dated before it is over."""
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        return datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        from datetime import datetime, timedelta, timezone
        return (datetime.now(timezone.utc) - timedelta(hours=4)).date().isoformat()


def weekly_points(sport, scoring_settings, players_db):
    """This week and the horizon behind it, scored under this league's settings.

    Returns None outside the regular season, and callers fall back to the
    season projection then. Otherwise:

      week    the week lineups are being set for
      weeks   the weeks that were projected, this one first
      pts     {pid: [points per week in `weeks`]}; a missing row is 0.0 - a
              player Sleeper does not project to play scores nothing
      opp     {week: {team: opponent}}; a team missing from a week is on bye
      date    {team: game date this week}
      today   today's date in the US, to tell which games are over
    """
    data = load_week_projections(sport)
    if not data:
        return None
    week = current_week(sport)
    weeks = sorted(int(w) for w in data["weeks"] if int(w) >= week)[:WEEK_HORIZON]
    if not weeks:
        return None
    if sport == "nba":
        return _nba_weekly(data, week, weeks, scoring_settings, players_db)

    pts = {}
    for i, w in enumerate(weeks):
        for pid, p_stats in data["weeks"][str(w)]["stats"].items():
            player = (players_db or {}).get(str(pid))
            pos = player.get("position") if player else None
            row = pts.setdefault(str(pid), [0.0] * len(weeks))
            row[i] = round(calculate_custom_score(p_stats, pos, scoring_settings, sport), 2)

    allowed = points_allowed_table(sport, scoring_settings, players_db or {})
    return {
        "sport": sport,
        "pace_weeks": projections.SEASON_GAMES["nfl"],
        "week": week,
        "weeks": weeks,
        "pts": pts,
        "opp": {w: data["weeks"][str(w)]["opp"] for w in weeks},
        "date": data["weeks"][str(weeks[0])].get("date", {}),
        "today": _today_us(),
        "usage": usage_signals(sport, scoring_settings, players_db or {}),
        "allowed": allowed,
        "opp_tiers": forecast.opponent_tiers(allowed[0], allowed[2]),
        "prev": previous_season_rates(sport, scoring_settings, players_db or {}),
        "context": load_gameday(sport, week),
    }


def current_games_file(sport, year):
    return f"stats_{sport}_{year}_current.json"


# Box scores of this week's games are what the lock-in decision is made on,
# the morning after. Older than this, they are fetched again.
CURRENT_GAMES_TTL = 3600


def load_current_games(sport, week):
    """{pid: [{date, team, opp, stats}]} for the games of `week` played so far."""
    season = current_season(sport)
    filename = current_games_file(sport, season)
    data = load_json(filename) or {}
    fresh = time.time() - (data.get("fetched_at") or 0) < CURRENT_GAMES_TTL
    if data.get("week") == week and fresh:
        return data.get("games") or {}
    games = projections.fetch_week_games(sport, season, week, base=projections.STATS_URL)
    if games is None:
        # A failed fetch keeps what is stored for this week rather than none.
        return (data.get("games") or {}) if data.get("week") == week else {}
    _JSON_CACHE[filename] = (time.time(), {"week": week, "fetched_at": int(time.time()),
                                            "games": games})
    return games


def nba_scoring_scale(scoring_settings):
    """This league's points for an average starter's game against Sleeper's
    default - how far one game swings scales with it."""
    default = calculate_custom_score(nba.REFERENCE_LINE, "PG", {}, "nba")
    league = calculate_custom_score(nba.REFERENCE_LINE, "PG", scoring_settings or {}, "nba")
    return league / default if default > 0 and league > 0 else 1.0


def _nba_weekly(data, week, weeks, scoring_settings, players_db):
    """The NBA's half of `weekly_points`: games, not weeks (functions/nba.py).

      games     {week: {pid: [(date, opponent, Sleeper points)]}}, scored
                under this league's settings, one entry per projected game
      schedule  {week: {team: [(date, opponent)]}}; a team missing has no game
      dates     {team: every game date of the season}, for back-to-backs
      played    {pid: [(date, points)]}: this week's games already over
    """
    players_db = players_db or {}

    def score(pid, stats):
        pos = (players_db.get(str(pid)) or {}).get("position")
        return round(calculate_custom_score(stats, pos, scoring_settings, "nba"), 2)

    games = {}
    for w in weeks:
        games[w] = {pid: [(g["date"], g.get("opp"), score(pid, g["stats"])) for g in rows]
                    for pid, rows in (data["weeks"][str(w)].get("games") or {}).items()}
    schedule = load_schedule("nba")
    today = _today_us()
    played = {}
    try:
        for pid, rows in (load_current_games("nba", week) or {}).items():
            done = [(g["date"], score(pid, g["stats"])) for g in rows if g["date"] < today]
            if done:
                played[pid] = done
    except Exception as e:  # noqa: BLE001 - lock advice, never a failed request
        print(f"Current NBA games failed: {e}")
    return {
        "sport": "nba",
        "pace_weeks": nba.SEASON_WEEKS,
        "week": week,
        "weeks": weeks,
        "games": games,
        "schedule": {w: nba.team_games(schedule, w) for w in weeks},
        "dates": nba.team_dates(schedule),
        "played": played,
        "today": today,
        "scale": nba_scoring_scale(scoring_settings),
    }


def load_team_strength():
    """Relative team strength, kept in data/ so it can be updated per season
    instead of living as a hardcoded dict in the scoring code."""
    return (load_json("team_strength.json") or {}).get("tiers", {})


def load_players(sport="nfl"):
    return load_json(players_file(sport))


def load_college_stats():
    return load_json("college_stats.json")


# How much a season counts towards the long-term picture: most recent first.
RECENCY_WEIGHTS = [1.0, 0.6, 0.35]

# Weight of the season in progress, once it is complete. Until then it counts
# for the share of a season a player has actually played.
IN_SEASON_WEIGHT = 1.0

# QBs out-score everyone in raw points, TEs score least; normalize before comparing.
POSITION_NORMALIZATION = {"QB": 0.5, "RB": 0.8, "WR": 0.8, "TE": 1.2}

IDP_POSITIONS = ["LB", "DB", "DL", "DE", "DT", "CB", "S"]
NBA_POSITIONS = ["PG", "SG", "SF", "PF", "C", "G", "F"]

# Sleeper stamps every player with its sport, so the scoring engine can branch
# on the player itself instead of threading the sport through every call.
def sport_of(player):
    return player.get("sport") or "nfl"


def offensive_positions(sport):
    return list(NBA_POSITIONS) if sport == "nba" else ["QB", "RB", "WR", "TE"]


ROSTERABLE_STATUSES = {
    "nfl": {"Active", "Injured Reserve", "PUP", None},
    "nba": {"ACT", "TWO-WAY", None},
}


def is_rosterable(player, sport):
    """Is this player on an actual pro roster? Status vocabularies differ per sport."""
    allowed = ROSTERABLE_STATUSES.get(sport, ROSTERABLE_STATUSES["nfl"])
    return player.get("status") in allowed

# (max_age, multiplier), first match wins. The tails have to keep falling —
# a 34-year-old RB is not worth what a 28-year-old RB is worth in dynasty.
AGE_CURVES = {
    "RB":  [(22, 1.35), (23, 1.30), (24, 1.20), (25, 1.05), (26, 0.85), (27, 0.65),
            (28, 0.50), (29, 0.38), (30, 0.28), (31, 0.20), (99, 0.12)],
    "WR":  [(22, 1.35), (23, 1.30), (24, 1.25), (25, 1.20), (26, 1.10), (27, 1.00),
            (28, 0.90), (29, 0.78), (30, 0.62), (31, 0.48), (32, 0.35), (99, 0.22)],
    "TE":  [(23, 1.25), (24, 1.20), (25, 1.15), (26, 1.10), (27, 1.05), (28, 0.95),
            (29, 0.85), (30, 0.72), (31, 0.58), (32, 0.45), (99, 0.30)],
    "QB":  [(24, 1.25), (25, 1.20), (27, 1.10), (29, 1.00), (31, 0.95), (33, 0.85),
            (35, 0.70), (36, 0.58), (37, 0.45), (99, 0.30)],
    "IDP": [(23, 1.25), (24, 1.20), (26, 1.10), (27, 1.00), (28, 0.88), (29, 0.75),
            (30, 0.60), (31, 0.45), (99, 0.30)],
    # NBA careers peak later and decline more gently than NFL ones.
    "NBA": [(21, 1.35), (22, 1.30), (23, 1.25), (24, 1.20), (26, 1.10), (28, 1.00),
            (30, 0.90), (31, 0.78), (32, 0.65), (33, 0.52), (34, 0.40), (99, 0.28)],
}
DEFAULT_AGE_CURVE = [(25, 1.1), (28, 1.0), (30, 0.8), (32, 0.6), (99, 0.4)]


# Sleeper's standard NBA scoring, for a stat the league's settings leave out.
NBA_DEFAULT_SCORING = {"pts": 1.0, "reb": 1.2, "ast": 1.5, "stl": 3.0, "blk": 3.0,
                       "to": -1.0, "tpm": 0.5}


def _score_nba(p_stats, scoring):
    """Sleeper NBA scoring: every stat the league scores, times its points.

    Every key, not a fixed list. A league that scores shooting (fgm +2,
    fga -1, ftm +1, fta -1) had those left out: a 22-point night on 8 of 24
    read 52 here and 43 in Sleeper, and the lock-in calls were made on it.
    """
    rules = {**NBA_DEFAULT_SCORING, **(scoring or {})}
    score = sum((p_stats.get(key, 0) or 0) * (points or 0) for key, points in rules.items())
    return round(score, 2)


def _score_nfl_idp(p_stats, scoring):
    def val(key, default):
        return (p_stats.get(key, 0) or 0) * scoring.get(key, default)

    score = (
        val("idp_tkl_solo", 2.0) + val("idp_tkl_ast", 1.0) + val("idp_tkl_loss", 2.0) +
        val("idp_sack", 6.0) + val("idp_qb_hit", 1.0) + val("idp_ff", 3.0) +
        val("idp_fum_rec", 3.0) + val("idp_int", 6.0) + val("idp_pass_def", 3.0) +
        val("idp_safe", 3.0) + val("idp_def_td", 6.0) + val("idp_blk_kick", 3.0)
    )
    return round(score, 2)


def _score_nfl_offense(p_stats, pos, scoring):
    def val(key, default):
        return (p_stats.get(key, 0) or 0) * scoring.get(key, default)

    score = (
        val("pass_yd", 0.04) + val("pass_td", 4.0) + val("pass_int", -2.0) +
        val("rush_yd", 0.1) + val("rush_td", 6.0) +
        val("rec_yd", 0.1) + val("rec_td", 6.0) + val("fum_lost", -2.0) +
        val("pass_2pt", 2.0) + val("rush_2pt", 2.0) + val("rec_2pt", 2.0)
    )

    rec = p_stats.get("rec", 0) or 0
    rec_score = rec * scoring.get("rec", 1.0)
    if pos == "TE":
        rec_score += rec * scoring.get("bonus_rec_te", 0.0)
    elif pos == "RB":
        rec_score += rec * scoring.get("bonus_rec_rb", 0.0)
    elif pos == "WR":
        rec_score += rec * scoring.get("bonus_rec_wr", 0.0)

    return round(score + rec_score, 2)


# Kickers and team defenses are scored the way Sleeper scores everything: the
# stat keys *are* the scoring keys, and the score is their dot product. Both
# used to fall through to the offense scorer, which knows no `fgm_*` and no
# `pts_allow_*` - so every kicker and every defense scored exactly 0.0, and a
# K slot looked empty however good the kicker in it.
#
# Each position only reads its own keys. A defense row also carries `pr_yd`
# and `kr_yd`, which a league may score for individual returners; summing
# every matching key would pay a defense for those too.
_KICKER_PREFIXES = ("fgm", "xpm")  # also covers fgmiss*, xpmiss
_DEF_PREFIXES = ("def_", "pts_allow_", "yds_allow_")
_DEF_KEYS = {"sack", "int", "fum_rec", "ff", "safe", "blk_kick", "tkl_loss", "qb_hit"}


def _kicker_stats(p_stats):
    """Fill in the kicking keys a league may score but a row may not carry.

    Projections list misses by distance and never as a total, and leagues
    split long field goals as 50+ or as 50-59 / 60+. Derived keys are only
    added when missing, so a row that has them is never counted twice.
    """
    out = dict(p_stats)
    if "fgmiss" not in out:
        buckets = [v or 0 for k, v in out.items() if k.startswith("fgmiss_")]
        if buckets:
            out["fgmiss"] = sum(buckets)
        elif "fga" in out and "fgm" in out:
            out["fgmiss"] = max(0, (out["fga"] or 0) - (out["fgm"] or 0))
    if "fgm_50p" not in out and ("fgm_50_59" in out or "fgm_60p" in out):
        out["fgm_50p"] = (out.get("fgm_50_59") or 0) + (out.get("fgm_60p") or 0)
    if "fgm_50_59" not in out and "fgm_60p" not in out and "fgm_50p" in out:
        # 60+ yarders are rare enough that 50+ is almost entirely 50-59.
        out["fgm_50_59"] = out["fgm_50p"]
    return out


def _score_by_keys(p_stats, scoring, prefixes=(), keys=()):
    total = 0.0
    for key, weight in (scoring or {}).items():
        if not isinstance(weight, (int, float)):
            continue
        if key in keys or key.startswith(prefixes):
            total += (p_stats.get(key) or 0) * weight
    return round(total, 2)


def calculate_custom_score(p_stats, pos, scoring, sport="nfl"):
    """Scores a season under the league's own scoring settings."""
    if sport == "nba":
        return _score_nba(p_stats, scoring)

    if not scoring:
        return max(p_stats.get("pts_ppr", 0) or 0, p_stats.get("pts_idp", 0) or 0)

    if pos == "K":
        return _score_by_keys(_kicker_stats(p_stats), scoring, _KICKER_PREFIXES)
    if pos == "DEF":
        return _score_by_keys(p_stats, scoring, _DEF_PREFIXES, _DEF_KEYS)
    if pos in IDP_POSITIONS:
        return _score_nfl_idp(p_stats, scoring)
    return _score_nfl_offense(p_stats, pos, scoring)


def recent_seasons(sport, count=4):
    """Candidate seasons, newest last. One more than we weight, because the
    current season is often still empty (preseason) and would otherwise push a
    season with real data out of the window."""
    state = sleeper_api.get_state(sport) or {}
    try:
        year = int(state.get("league_season") or state.get("season"))
    except (TypeError, ValueError):
        year = 2026
    return list(range(year - count + 1, year + 1))


def load_multi_year_stats(years=[2023, 2024, 2025], scoring_settings=None, players_db=None, sport="nfl"):
    """Aggregates per-season scoring. `pts_w` is recency weighted, `pts` stays the raw sum.

    Only complete seasons take a recency slot. The season in progress is
    blended in on top of them, as a pace weighted by the games behind it.
    It used to take the top slot like any other season - as a season *total*.
    One week in, that put a one-game total at weight 1.0 next to full seasons
    and halved the history of everyone who had played (Drake Maye 294.8 ->
    150.8), while a player who sat week 1 out kept his full number. Injured
    players ranked up for being injured.
    """
    aggregated_stats = {}
    ordered = sorted(years, reverse=True)
    full_season = projections.SEASON_GAMES.get(sport, 17)

    idx = 0
    newest = True
    for year in ordered:
        stats = load_json(stats_file(sport, year))
        # Sleeper ships a stats file for the current season during preseason, full
        # of zero-game entries. It is not empty, but it carries no signal - so
        # check for actual games played before it counts as a season at all.
        played = max(((s.get("gp") or 0) for s in stats.values()), default=0)
        if not played:
            continue
        in_progress = newest and played < full_season
        newest = False
        if not in_progress:
            if idx >= len(RECENCY_WEIGHTS):
                break
            weight = RECENCY_WEIGHTS[idx]
            idx += 1
        for pid, p_stats in stats.items():
            if pid not in aggregated_stats:
                aggregated_stats[pid] = {"pts": 0, "gp": 0, "tkl": 0, "rec": 0,
                                        "years_played": 0, "_wpts": 0.0, "_wsum": 0.0,
                                        "_pace": None}
            gp = p_stats.get("gp", 0) or 0
            if gp > 0:
                pos = None
                if players_db and pid in players_db:
                    pos = players_db[pid].get("position")
                pts = calculate_custom_score(p_stats, pos, scoring_settings, sport)
                agg = aggregated_stats[pid]
                agg["pts"] += pts
                agg["gp"] += gp
                agg["tkl"] += (p_stats.get("idp_tkl", 0) or 0)
                agg["rec"] += (p_stats.get("rec", 0) or 0)
                agg["years_played"] += 1
                if in_progress:
                    agg["_pace"] = (pts / gp * full_season, min(gp, full_season) / full_season)
                else:
                    agg["_wpts"] += pts * weight
                    agg["_wsum"] += weight

    for agg in aggregated_stats.values():
        pace = agg.pop("_pace")
        if pace and agg["_wsum"]:
            # Worth its share of a season at full weight: one game is a
            # seventeenth of a season, and counts as one.
            value, share = pace
            agg["_wpts"] += value * IN_SEASON_WEIGHT * share
            agg["_wsum"] += IN_SEASON_WEIGHT * share
        elif pace:
            # Nothing complete to weigh a pace against - a rookie, or a player
            # back from years away. One big game extrapolates to a monster
            # season, so report what he has actually done so far instead.
            value, share = pace
            agg["pts_w"] = round(value * share, 2)
            continue
        agg["pts_w"] = round(agg["_wpts"] / agg["_wsum"], 2) if agg["_wsum"] else 0.0

    return aggregated_stats


def _pos_group(pos):
    if pos in IDP_POSITIONS:
        return "IDP"
    if pos in NBA_POSITIONS:
        return "NBA"
    return pos


def _age_multiplier(pos, age):
    curve = AGE_CURVES.get(_pos_group(pos), DEFAULT_AGE_CURVE)
    for max_age, mult in curve:
        if age <= max_age:
            return mult
    return curve[-1][1]


def _weighted_production(p_stats):
    if not p_stats:
        return 0.0
    if p_stats.get("pts_w") is not None:
        return p_stats["pts_w"]
    years = max(p_stats.get("years_played", 1), 1)
    return p_stats.get("pts", 0) / years


def _role_multiplier(player, signal=None, projected=False):
    """Depth chart role. A backup is worth less, but not 90% less — and a man
    who just moved up because the starter went down is not a backup any more.

    With a projection in hand this must not fire at full strength: the
    projection already prices the depth chart, so multiplying by it again
    charged every backup twice and pushed rookies to zero. What a projection
    cannot know is a job that opened up after it was published, so in that case
    the role signal is kept as an upgrade only.
    """
    if projected:
        opportunity = (signal or {}).get("opportunity", {}).get("score", 0)
        if opportunity >= 3:
            return 1.15
        if opportunity == 2:
            return 1.05
        return 1.0

    order = player.get("depth_chart_order")
    if sport_of(player) == "nba":
        # Sleeper only fills the NBA depth chart for a fraction of the league,
        # so an absent entry must not be read as a demotion.
        return 1.0
    if order is None:
        mult = 0.6  # no depth chart entry is missing data, not proof of irrelevance
    elif order == 1:
        mult = 1.0
    elif order == 2:
        mult = 0.7 if player.get("position") == "RB" else 0.55
    elif order == 3:
        mult = 0.35
    else:
        mult = 0.2

    opportunity = (signal or {}).get("opportunity", {}).get("score", 0)
    if opportunity >= 3:
        mult = max(mult, 0.80)
    elif opportunity == 2:
        mult = max(mult, 0.60)
    return mult


def _market_component(player):
    """Consensus market value. Sleeper parks irrelevant players at ~9999999."""
    rank = player.get("search_rank")
    if not rank or rank >= 100000:
        return 0
    if rank <= 25:  return 100
    if rank <= 50:  return 80
    if rank <= 100: return 60
    if rank <= 200: return 40
    if rank <= 300: return 25
    if rank <= 600: return 12
    if rank <= 1500: return 5
    return 0


def _prospect_component(player, college_data):
    """Rookie / second-year upside. Scaled by draft capital so that UDFA camp
    bodies (search_rank ~9999999) score zero instead of outranking contributors."""
    years_exp = player.get("years_exp") or 0
    if years_exp >= 2:
        return 0

    rank = player.get("search_rank") or 999999
    if rank <= 100:    base = 90
    elif rank <= 300:  base = 60
    elif rank <= 800:  base = 30
    elif rank <= 3000: base = 10
    else:              base = 0
    if years_exp == 1:
        base *= 0.5

    if base == 0:
        return 0

    pos = player.get("position")
    pid = str(player.get("player_id"))
    bonus = 0
    if college_data and pid in college_data:
        cstats = college_data[pid]
        if cstats and not cstats.get("_not_found"):
            if pos in ["WR", "TE"]:
                yds = cstats.get("RECEIVING_YDS", 0)
                tds = cstats.get("RECEIVING_TD", 0)
                if yds > 2000: bonus += 25
                elif yds > 1000: bonus += 15
                if tds > 20: bonus += 15
                elif tds > 10: bonus += 10
            elif pos == "RB":
                yds = cstats.get("RUSHING_YDS", 0)
                tds = cstats.get("RUSHING_TD", 0)
                if yds > 2500: bonus += 25
                elif yds > 1500: bonus += 15
                if tds > 25: bonus += 15
                elif tds > 15: bonus += 10
            elif pos == "QB":
                yds = cstats.get("PASSING_YDS", 0)
                tds = cstats.get("PASSING_TD", 0)
                if yds > 6000: bonus += 25
                elif yds > 3000: bonus += 15
                if tds > 50: bonus += 15
                elif tds > 25: bonus += 10
            elif pos in IDP_POSITIONS:
                tck = cstats.get("DEFENSIVE_TOT", 0)
                sck = cstats.get("DEFENSIVE_SACK", 0)
                if tck > 150: bonus += 20
                elif tck > 80: bonus += 10
                if sck > 15: bonus += 15
                elif sck > 5: bonus += 10
            bonus = bonus or 15
        else:
            bonus = 5

    return base + bonus


def expected_points(player, p_stats, signal=None, proj=None):
    """Points this player is expected to put on the board this season, in the
    league's own scoring.

    Deliberately *not* position normalised. RVS scales QBs down and TEs up so
    that assets are comparable across positions, which is right for ranking a
    trade board and wrong for filling a lineup: a FLEX slot compares real
    points. Building the lineup off RVS meant a TE projected for 150 beat an RB
    projected for 170, and a 333-point QB lost his SUPER_FLEX seat to a
    292-point RB. Availability still applies — a player who is out scores
    nothing whatever his talent says.
    """
    projected = proj is not None
    pts = proj if projected else _weighted_production(p_stats)
    pts *= _role_multiplier(player, signal, projected)
    if signal:
        pts *= signal["injury"]["redraft_mult"]
    return round(pts, 1)


def calculate_rvs(player, p_stats, signal=None, proj=None):
    """Redraft Value Score — what this player is worth for the current season.

    A projection is the answer to exactly this question, so when one exists it
    *is* the production term. History only stands in when no projection was
    published. Team strength and depth chart role are skipped in the projected
    case for the same reason: Sleeper already priced both, and applying them a
    second time was double counting.
    """
    projected = proj is not None
    rvs = proj if projected else _weighted_production(p_stats)
    rvs *= POSITION_NORMALIZATION.get(player.get("position"), 1.0)
    rvs *= _role_multiplier(player, signal, projected)

    if not projected:
        team = player.get("team")
        tiers = load_team_strength()
        if team in tiers:
            rvs *= tiers[team]

    # A designation published after the projection is the freshest thing we
    # have, so this one still applies either way.
    if signal:
        rvs *= signal["injury"]["redraft_mult"]

    return round(rvs, 1)


def calculate_dvs(player, p_stats, college_data, signal=None, proj=None):
    """Dynasty Value Score — long-term asset value.

    Built from independent components so that the additive market/prospect value
    is never scaled by a short-term setback. A temporary IR stint or a preseason
    depth chart entry must not erase a young player's dynasty value.
    """
    pos = player.get("position")
    age = player.get("age") or 25

    # Dynasty spans more than the coming season, so the multi-year record keeps
    # the larger share - but a rookie with no record at all is not worth zero,
    # which is what a purely historical term claimed.
    projected = proj is not None
    history = _weighted_production(p_stats)
    production = 0.55 * history + 0.45 * proj if projected else history
    production *= POSITION_NORMALIZATION.get(pos, 1.0)
    # Long-term value cares about role, but far less than the current season does.
    production *= 0.5 + 0.5 * _role_multiplier(player, signal, projected)

    dvs = production + _market_component(player) + _prospect_component(player, college_data)
    dvs *= _age_multiplier(pos, age)

    if signal:
        # Long-term designations bite; a weekly "Questionable" barely registers.
        dvs *= signal["injury"]["dynasty_mult"]

    return round(dvs, 1)


def canonical_pos(player, allowed=None):
    """The position a league's roster slots address him by.

    Sleeper's `position` is the real-life one (CB, SS, DE, NT); the slots use
    `fantasy_positions` (DB, DL, LB). Displaying and grouping by the raw value
    is why cornerbacks never matched DB slots.

    With `allowed` - the positions this league starts - it is the first of
    his fantasy positions the league actually uses. Travis Hunter is listed
    DB first and WR second; in a league without DB slots he was graded
    against a DB replacement level that league does not have.
    """
    fantasy = player.get("fantasy_positions") or []
    if allowed:
        for pos in fantasy:
            if pos in allowed:
                return pos
    return fantasy[0] if fantasy else (player.get("position") or "UNK")


DIRECT_SLOTS = ['QB', 'RB', 'WR', 'TE', 'K', 'DEF', 'DL', 'LB', 'DB',
                'PG', 'SG', 'SF', 'PF', 'C']

# How the demand of a flex slot spreads over the positions allowed to fill it.
FLEX_WEIGHTS = {
    "SUPER_FLEX": {"QB": 1.00},
    "FLEX":       {"RB": 0.40, "WR": 0.45, "TE": 0.15},
    "REC_FLEX":   {"WR": 0.70, "TE": 0.30},
    "WRRB_FLEX":  {"RB": 0.50, "WR": 0.50},
    "IDP_FLEX":   {"LB": 0.40, "DB": 0.35, "DL": 0.25},
    "G":          {"PG": 0.50, "SG": 0.50},
    "F":          {"SF": 0.50, "PF": 0.50},
    "UTIL":       {"PG": 0.20, "SG": 0.20, "SF": 0.20, "PF": 0.20, "C": 0.20},
}


def starter_requirements(roster_positions):
    """Effective starter demand per position, flex slots included.

    Used only to size replacement levels; the lineup itself is built by real
    slot matching in lineup.py.
    """
    req = {}
    for slot in roster_positions or []:
        if slot in DIRECT_SLOTS:
            req[slot] = req.get(slot, 0) + 1.0
        elif slot in FLEX_WEIGHTS:
            for pos, weight in FLEX_WEIGHTS[slot].items():
                req[pos] = req.get(pos, 0) + weight
    return req


LEVEL_METRICS = ("dvs", "rvs", "pts")


def replacement_levels(rosters, players, stats, college_data, sigs, req, num_teams,
                       sport="nfl", fallback_pool=True, projs=None,
                       roster_positions=None, weekly=None, horizon_weights=None):
    """League-relative baseline per position: the value of the last player who
    would still be starting somewhere in this league.

    That sentence is now implemented literally, by filling the league's whole
    set of starting slots and reading the bar off the assignment
    (`lineup.marginal_starters`). It used to be approximated per position, as
    "the (slots x teams)-th best player eligible here" - which is only the same
    thing when eligibility is exclusive. It is not in a league with G/F/UTIL
    slots, where one player counts against three or four positions at once:
    every pool came out several times larger than the slots behind it, and the
    bar with it. On a 12-team NBA league that put the SG baseline at a top-25
    NBA guard, so a roster with an obvious starter at the position reported one
    startable shooting guard out of nine.

    The per-position ranking is kept as the fallback for positions the
    assignment cannot speak about - a position with no slot in this league has
    no marginal starter, and a zero there would make every player at it read as
    above replacement.

    With `weekly`, the `pts` bar is measured in forecast pace over the horizon -
    the currency the waiver board ranks in. A bar in season points under a
    board in pace would compare two different numbers.
    """
    pool = []
    seen = set()

    def collect(pid, player):
        p_stats = stats.get(str(pid), {})
        sig = sigs.get(str(pid))
        proj = (projs or {}).get(str(pid))
        pts = None
        if weekly:
            pts = _week_fields(pid, player, sig, weekly, proj, horizon_weights)["pts_pace"]
        if pts is None:
            pts = expected_points(player, p_stats, sig, proj)
        return {
            "elig": lineup.player_positions(player),
            "dvs": calculate_dvs(player, p_stats, college_data, sig, proj),
            "rvs": calculate_rvs(player, p_stats, sig, proj),
            "pts": pts,
        }

    by_pos = {}
    for roster in rosters or []:
        for pid in (roster.get("players") or []):
            player = players.get(str(pid))
            if not player or str(pid) in seen:
                continue
            seen.add(str(pid))
            entry = collect(pid, player)
            pool.append(entry)
            for pos in entry["elig"]:
                by_pos.setdefault(pos, []).append(entry)

    # During a live startup draft Sleeper leaves the rosters empty, so there is
    # nothing to rank and every baseline would come out as zero - which silently
    # disables need detection. Fall back to the player pool: "the Nth best player
    # still obtainable at this position" is the same idea, and is arguably the
    # better reference mid-draft.
    if fallback_pool:
        needed = {pos: max(1, int(round(req.get(pos, 1) * max(1, num_teams))))
                  for pos in req}
        thin = [pos for pos, n in needed.items() if len(by_pos.get(pos, [])) < n]
        if thin:
            thin_set = set(thin)
            for pid, player in players.items():
                if str(pid) in seen or not is_rosterable(player, sport):
                    continue
                positions = lineup.player_positions(player) & thin_set
                if not positions:
                    continue
                seen.add(str(pid))
                entry = collect(pid, player)
                pool.append(entry)
                for pos in positions:
                    by_pos.setdefault(pos, []).append(entry)

    levels = {}
    for pos, values in by_pos.items():
        starters = max(1, int(round(req.get(pos, 1) * max(1, num_teams))))
        idx = min(len(values) - 1, starters - 1)
        levels[pos] = {
            metric: sorted(values, key=lambda v: -v[metric])[idx][metric]
            for metric in LEVEL_METRICS
        }

    for metric in LEVEL_METRICS:
        bars = lineup.marginal_starters(pool, roster_positions, num_teams,
                                        lambda p, m=metric: p[m])
        for pos, value in bars.items():
            levels.setdefault(pos, {})[metric] = value

    # A position the assignment reached on one metric but not another would be
    # left half-filled, and every reader of `levels` does `.get(metric, 0)`.
    for level in levels.values():
        for metric in LEVEL_METRICS:
            level.setdefault(metric, 0)
    return levels


def replacement_points(levels):
    """Baseline in real league points — the bar a lineup decision is measured
    against."""
    return {pos: lv["pts"] for pos, lv in levels.items()}


# In season the waiver board ranks by forecast pace (per week × a season's
# weeks: 17 in the NFL, 25 in the NBA); every number it prints is divided back
# to a week, the unit the lineup page uses.
PACE_UNIT = (float(projections.SEASON_GAMES["nfl"]), "Pkt/Woche")


def _pace_unit(weekly):
    return (float(weekly.get("pace_weeks") or PACE_UNIT[0]), PACE_UNIT[1]) if weekly else None


def roster_needs(my_players, roster_positions, levels, unit=None):
    """Needs come from the lineup and from real positional depth, not from a
    headcount of primary positions."""
    return lineup.positional_needs(
        my_players, roster_positions, replacement_points(levels), _start_value,
        starter_requirements(roster_positions), unit=unit or lineup.SEASON_UNIT)


# Headcount vs. what the league actually requires - not startable quality.
# "Bin ich hier dünn" and "wie viele Körper habe ich hier" are different
# questions on this page: the needs cards already answer the first in terms of
# lineup impact, this answers the second in terms a manager can eyeball the
# roster with, so it deliberately does not read from the same field.
DEPTH_TIERS = {
    "bad":  "Zu wenig Spieler für die Startplätze",
    "ok":   "Genau gedeckt, kein Polster",
    "good": "Ausreichend Polster",
}


def roster_depth_overview(my_players, roster_positions, levels, league_positions):
    """One line per position the league starts: bodies owned vs. bodies needed.

    `spare` is headcount above demand, not startable-quality headcount - a
    roster with six DL, none of them any good, is a headcount "good" and a
    lineup-need "kritisch" at the same time, and both are true statements about
    different questions.
    """
    demand = lineup.position_demand(roster_positions,
                                    starter_requirements(roster_positions))
    out = []
    for pos in sorted(league_positions):
        need = demand.get(pos, 0)
        eligible = sum(1 for p in my_players if pos in p["elig"])
        spare = eligible - need
        tier = "bad" if spare < 0 else "ok" if spare == 0 else "good"
        out.append({
            "pos": pos,
            "count": eligible,
            "needed": need,
            "spare": spare,
            "tier": tier,
            "label": DEPTH_TIERS[tier],
        })
    return out


def _start_value(player):
    """What a player is worth to *this week's* lineup.

    Real projected points, not RVS: startability is a points question, and the
    position normalisation baked into RVS distorts every cross-position slot.
    """
    return player.get("pts", 0) or 0


# How a league's format changes what a waiver move is for. Sleeper's
# settings.type: 0 redraft, 1 keeper, 2 dynasty, 3 chopped (guillotine).
#
#   dvs_weight      share of dynasty value in the waiver score
#   depth_metric    what a depth move compares above replacement: dynasty
#                   value, or forecast points
#   protect_youth   young players with draft capital are never drops
#   horizon_weights how the weeks of the horizon count, this week first
#
# In a chopped league the lowest score is eliminated every week, and a
# roster's future is worth exactly as much as surviving this week lets it
# have: dynasty value is worthless, this week counts three times. A redraft
# league ends in January: dynasty value is worthless, the weeks count alike.
LEAGUE_PROFILES = {
    "dynasty": {"label": "Dynasty", "dvs_weight": 0.25, "depth_metric": "dvs",
                "protect_youth": True, "horizon_weights": None},
    "keeper":  {"label": "Keeper", "dvs_weight": 0.12, "depth_metric": "dvs",
                "protect_youth": True, "horizon_weights": None},
    "redraft": {"label": "Redraft", "dvs_weight": 0.0, "depth_metric": "pts",
                "protect_youth": False, "horizon_weights": None},
    "chopped": {"label": "Chopped", "dvs_weight": 0.0, "depth_metric": "pts",
                "protect_youth": False, "horizon_weights": [3, 2, 1, 1, 1]},
}
LEAGUE_TYPES = {0: "redraft", 1: "keeper", 2: "dynasty", 3: "chopped"}


def league_profile(league):
    """The waiver strategy for this league's format (dynasty when unknown)."""
    settings = (league or {}).get("settings") or {}
    key = LEAGUE_TYPES.get(settings.get("type"), "dynasty")
    return {"key": key, **LEAGUE_PROFILES[key]}


DYNASTY = {"key": "dynasty", **LEAGUE_PROFILES["dynasty"]}


def waiver_score(dvs, pts, sig, need_severity, replacement_pts=0, profile=DYNASTY):
    """Waiver ranking is not dynasty ranking: usable value this season plus the
    news that just changed it. A rank-999 backup who inherits a starting job
    outranks a well-known name whose situation did not move.

    Anchored on projected points *above the position's replacement level*, since
    that is the only number that says whether a pickup can do anything for a
    lineup. The market terms are modifiers on that value, not a substitute for
    it: a flat +160 for trending used to exceed the entire base score of a
    fringe player, so the board filled with whoever was hot regardless of
    whether they projected for anything at all.
    """
    opportunity = sig["opportunity"]["score"]
    intensity = sig["trend"].get("intensity") or 0
    net = sig["trend"].get("net") or 0

    surplus = pts - (replacement_pts or 0)
    base = max(0.0, surplus) + 0.35 * pts + profile["dvs_weight"] * dvs

    score = base * (1 + 0.25 * opportunity) * (1 + 0.35 * intensity)
    score += 40 * intensity    # live market heat: sharp, fires for a handful
    score += 15 * opportunity  # depth chart move: noisier, rests on the snapshot
    score += 20 * need_severity
    if net < 0:
        score *= 0.85  # the market is moving away from him
    return round(score, 1)


def faab_recommendation(sig, need_severity, budget_left, is_upgrade):
    """Bid as a share of remaining budget. Both checked leagues run waiver_type 2."""
    if not budget_left or budget_left <= 0:
        return None
    opportunity = sig["opportunity"]["score"]
    intensity = sig["trend"].get("intensity") or 0

    if opportunity >= 3 or intensity >= 0.65:
        lo, hi, tier = 0.18, 0.35, "aggressiv"
    elif opportunity == 2 or intensity >= 0.30:
        lo, hi, tier = 0.07, 0.16, "solide"
    elif is_upgrade:
        lo, hi, tier = 0.03, 0.07, "moderat"
    else:
        lo, hi, tier = 0.01, 0.03, "spekulativ"

    boost = 1 + 0.12 * need_severity
    return {
        "min": max(1, int(round(budget_left * lo * boost))),
        "max": max(1, int(round(budget_left * hi * boost))),
        "tier": tier,
        "budget_left": budget_left,
    }


# A player in his first three seasons is an asset to hold in dynasty and keeper
# leagues up to this Sleeper rank - or, in the NBA, at this age or younger. In
# the NFL, rank 600 covers about half of the young skill players; the NBA's
# pool is a fifth the size, and 600 covered three in four of its young players,
# the whole end of every bench. Rank 300 is roughly who is rostered at all in
# a 12-team dynasty league - but Sleeper ranks a 19-year-old rookie stash
# (Karim Lopez, 380) below that, and an NBA prospect is bought for the years
# he has not played yet. So the age keeps him.
YOUTH_RANK = {"nfl": 600, "nba": 300}
YOUTH_AGE = {"nba": 22}


def _young_asset(player):
    if (player.get("years_exp") or 0) > 2:
        return False
    sport = sport_of(player)
    if (player.get("search_rank") or 999999) <= YOUTH_RANK.get(sport, 600):
        return True
    age = player.get("age")
    return sport in YOUTH_AGE and isinstance(age, (int, float)) and age <= YOUTH_AGE[sport]


def drop_protection(player, dvs, pts, sig, levels, profile=DYNASTY, pos=None):
    """Reasons never to recommend dropping someone.

    Guards the case that made the old engine suggest dropping Ricky Pearsall -
    a 25 year old first round WR - because a temporary IR stint and a preseason
    depth chart entry had wiped out 90% of his score.

    Levels are keyed by fantasy position (DB, DL, LB), so they have to be looked
    up that way. Keying by the real-life position meant every cornerback and
    edge rusher missed the table, read a threshold of zero, and came back
    "liefert noch Startwert" - which protected the entire IDP half of a roster
    from ever being offered as a drop.
    """
    level = levels.get(pos or canonical_pos(player), {})
    threshold = level.get("dvs", 0)

    if profile["protect_youth"] and _young_asset(player):
        return "Junges Asset mit Draft-Kapital — halten"
    # An ageing star has little dynasty value left but can still be a weekly
    # starter. Dropping him for a younger bench piece loses points right now.
    if pts >= (level.get("pts") or 0):
        return "Liefert aktuell noch Startwert — halten"
    if sig["injury"]["term"] == "long" and dvs >= threshold * 0.6:
        return "Nur verletzt, nicht wertlos — stashen statt droppen"
    # Out for a week is a zero in one week of the horizon, not a verdict on
    # the player. Without this, the zero plus a thin form sample offered
    # Nick Bosa - Out with a calf, two games played - as depth to cut.
    if sig["injury"]["term"] == "short" and sig["injury"]["severity"] >= 2 \
            and dvs >= threshold * 0.6:
        return "Fällt nur kurz aus — halten"
    if sig["opportunity"]["score"] >= 2:
        return "Rückt in der Depth Chart auf — halten"
    return None


# ---------------------------------------------------------------------------
# Positional accounting for moves
#
# Every cross-position comparison in here goes through a replacement level.
# Raw DVS is not comparable across positions: in an IDP league the defensive
# back pool is deep and scores high, so "194 beats 118" recommended a fourth
# tight end over a starting running back purely because tight ends and backs
# are graded on different curves. Measured against what the league can freely
# replace at each position, the same two numbers usually say the opposite.
# ---------------------------------------------------------------------------

def _dvs_edge(player, levels, metric="dvs"):
    """Value above what this league replaces the position with - dynasty value,
    or forecast points where dynasty value means nothing (see LEAGUE_PROFILES)."""
    level = (levels or {}).get(player["pos"], {})
    return (player.get(metric) or 0) - (level.get(metric) or 0)


def _best_edge(value, positions, levels, metric):
    """Value above replacement at the position that suits this player best.

    A player eligible at three positions will only ever occupy the one where he
    is worth the most, so that is where his edge is read. Keying off
    `canonical_pos` graded a forward against the centre baseline purely because
    Sleeper happens to list C first in his `fantasy_positions`.
    """
    best, best_pos = None, None
    for pos in positions or []:
        bar = ((levels or {}).get(pos) or {}).get(metric) or 0
        edge = (value or 0) - bar
        if best is None or edge > best:
            best, best_pos = edge, pos
    return round(best or 0, 1), best_pos


def _reserve_value(player, levels, use_dvs=True):
    """How strongly a player claims one of his position's reserve spots.

    The better of what he gives the lineup now and what he is worth going
    forward, each divided by his own position's replacement level so the two
    are on one scale. A 30 year old back coming off an injury is neither, and
    loses his spot to the younger body behind him - which is the whole reason
    the reserve is not simply a projection ranking.
    """
    level = (levels or {}).get(player["pos"], {})
    pts_ref, dvs_ref = level.get("pts") or 0, level.get("dvs") or 0
    now = (player.get("pts") or 0) / pts_ref if pts_ref > 0 else 0
    later = (player.get("dvs") or 0) / dvs_ref if dvs_ref > 0 and use_dvs else 0
    return max(now, later)


# Positions in one of these states are short of real starters, not merely
# without a spare. A position you are already short at keeps one body more than
# it strictly has to field: giving one away there is the move a manager objects
# to on sight, and "he was only my RB3" is no answer when the roster has no RB2
# worth starting either.
SHORT_KINDS = {"empty", "below_level", "flex_gap"}


def depth_reserves(roster, roster_positions, levels, needs=None, profile=DYNASTY):
    """Players a position cannot spare, as {player id: positions he covers}.

    For each position, the best `demand` bodies eligible there - the ones that
    have to exist for the position to keep filling its own slots and its share
    of the flex - plus one more where the position is already short. This is the
    guard that was missing entirely: the engine offered a benched RB2 for a
    third-string tight end at a roster whose one running back slot plus flex
    needs two bodies, because nothing in the depth path ever asked what the
    position looked like after the drop.

    Reserved is not the same as untouchable. A reserved player may still be
    traded in for someone at *his own* position - that is an upgrade, not a
    hole - which is what the position set in the value is for.
    """
    demand = lineup.position_demand(roster_positions,
                                    starter_requirements(roster_positions))
    short = {n["pos"] for n in (needs or []) if n.get("kind") in SHORT_KINDS}

    reserved = {}
    for pos, need in demand.items():
        keep = need + 1 if pos in short else need
        eligible = sorted((p for p in roster if pos in p["elig"]),
                          key=lambda p: (-_reserve_value(p, levels,
                                                         profile["depth_metric"] == "dvs"),
                                         -(p.get("pts") or 0), p["id"]))
        for p in eligible[:keep]:
            reserved.setdefault(p["id"], set()).add(pos)
    return reserved


# One position should not soak up the whole waiver budget, not even through
# balance-neutral upgrades.
def _lineup_value(players, roster_positions):
    return lineup.lineup_value(
        lineup.build_lineup(players, roster_positions, _start_value), _start_value)


def plan_moves(my_players, available, roster_positions, levels, needs=None,
               max_moves=5, target_pool=40, unit=None, profile=DYNASTY):
    """Plans a sequence of add/drop moves by simulating the actual lineup.

    A move is only worth making if the resulting starting lineup is better than
    the current one. That single rule replaces the old per-position counters and
    caps: once a position is covered, another player there adds nothing, so the
    engine stops on its own instead of recommending three DBs for one DB slot
    and paying for them by gutting LB.

    Cost is kept down by scoring each add and each drop against the lineup once
    per round (O(n+m) matchings) and only verifying the best pairing exactly.
    """
    roster = list(my_players)
    used_targets, used_drops = set(), set()
    moves = []
    # Never pay for an add by thinning a position below the bodies it needs,
    # unless the add lands at that same position. Severity used to gate this and
    # only at severity 3, which let every position the lineup override had
    # capped at 1 - the thin ones a manager complains about - be raided freely.
    reserved = depth_reserves(roster, roster_positions, levels, needs, profile)

    # Best few per position is plenty; scanning every waiver player would cost
    # a matching each without changing the answer.
    pool = []
    per_pos = {}
    for t in available:
        key = t["pos"]
        if per_pos.get(key, 0) >= 6:
            continue
        per_pos[key] = per_pos.get(key, 0) + 1
        pool.append(t)
        if len(pool) >= target_pool:
            break

    while len(moves) < max_moves:
        base = _lineup_value(roster, roster_positions)

        gains = []
        for t in pool:
            if t["id"] in used_targets:
                continue
            gain = _lineup_value(roster + [t], roster_positions) - base
            if gain > 0:
                gains.append((gain, t))
        if not gains:
            break
        gains.sort(key=lambda g: -g[0])

        losses = []
        for d in roster:
            if d["id"] in used_drops or d.get("protected"):
                continue
            remaining = [p for p in roster if p["id"] != d["id"]]
            losses.append((base - _lineup_value(remaining, roster_positions), d))
        if not losses:
            break
        losses.sort(key=lambda l: l[0])

        # Ignore rounding-level improvements; a waiver claim costs FAAB and a
        # roster spot. The lineup is measured in projected season points now, so
        # the bar is one too: roughly a point and a half per week.
        min_gain = max(10.0, 0.01 * base)

        best = None
        for gain, target in gains[:8]:
            for loss, drop in losses[:8]:
                if gain - loss <= min_gain:
                    continue
                blocked = reserved.get(drop["id"], set())
                if blocked and not (blocked & target["elig"]):
                    continue
                candidate = [p for p in roster if p["id"] != drop["id"]] + [target]
                delta = _lineup_value(candidate, roster_positions) - base
                if delta > min_gain and (best is None or delta > best[0]):
                    best = (delta, target, drop)
        if not best:
            break

        delta, target, drop = best
        roster = [p for p in roster if p["id"] != drop["id"]] + [target]
        used_targets.add(target["id"])
        used_drops.add(drop["id"])
        reserved = depth_reserves(roster, roster_positions, levels, needs, profile)

        divisor, label = unit or (1.0, "Punkte")
        shown = round(delta / divisor, 1)
        why = [f"Verbessert deine Startaufstellung um {shown} {label} "
               f"({target['pos']} rein, {drop['pos']} raus)."]
        why.extend(target.get("signals", [])[:2])

        after = lineup.build_lineup(roster, roster_positions, _start_value)
        moves.append({
            "kind": "lineup",
            "drop": drop,
            "add": target,
            "reason": " ".join(why),
            "faab": target.get("faab"),
            "balance": {
                "pos_in": target["pos"],
                "pos_out": drop["pos"],
                "lineup_gain": shown,
                "starts": target["id"] in {p["id"] for _, p in after if p is not None},
                "empty_slots": [s for s, p in after if p is None],
            },
        })

    if len(moves) < max_moves:
        moves.extend(_depth_moves(roster, pool, roster_positions, used_targets,
                                  used_drops, max_moves - len(moves), levels,
                                  needs, profile=profile, unit=unit))
    return moves


# A deep roster in a deep league will not find a free agent who beats a starter,
# and the honest answer to "which claim improves my lineup" is then "none". That
# is correct and useless: the actual question at that point is which end-of-bench
# body is worth less than what is sitting on waivers.
#
# How much dynasty value a stash has to add, measured above each position's own
# replacement level, before it is worth a roster spot and a claim.
# Positions nobody carries depth at: swapped only for their own kind.
SINGLE_SLOT_POS = {"K", "DEF"}
DEPTH_MOVE_MIN_EDGE = 25.0
# The same floor where depth moves compare forecast points (redraft, chopped):
# a season of one point a week - 17 in season-scale pace (the unit's divisor,
# 25 in the NBA).
DEPTH_MOVE_MIN_EDGE_PTS = 17.0
# One recommendation set should not empty a position. Twice from a position the
# roster is comfortable at is already generous; a flagged position gives up one
# body at most, which is what stopped the board offering two of a manager's six
# defensive linemen while telling him he was thin at DL.
DEPTH_DROPS_PER_POS = 2
DEPTH_DROPS_PER_NEED_POS = 1
# Five claims that all land at the same position is a plan for one position, not
# for a roster.
DEPTH_ADDS_PER_POS = 2
# A stash at a position the roster is actually short of is worth more than the
# same edge somewhere it is already covered. Only from severity 2 up: in a deep
# league almost every position comes back at 1, so bonusing that tier is a
# constant - it moved nothing and it made every card claim the position was a
# problem.
DEPTH_NEED_BONUS = 25.0
DEPTH_NEED_MIN_SEVERITY = 2


def _depth_moves(roster, pool, roster_positions, used_targets, used_drops, limit,
                 levels=None, needs=None, profile=DYNASTY, unit=None):
    """Bench upgrades: swap the least valuable expendable player for a clearly
    better asset, when no move improves the starting lineup at all.

    Constraints that keep this from turning into vandalism:

    - a player who still projects above his position's replacement level is off
      limits, however flat the dynasty age curve has made him. Without this the
      engine offered Alvin Kamara for a rookie edge rusher, purely on DVS.
    - a player his position still needs as a body cannot be dropped for someone
      at a different position. This is the fix for the run of moves that offered
      an RB2 for a third tight end and two of six defensive linemen for two more
      defensive backs, on a roster flagged thin at both RB and DL.
    - value is compared above each position's replacement level, never raw, so
      deep and shallow position pools are on one scale.
    - a player added by an earlier move in the same sequence cannot be the drop
      in a later one, which it happily did - adding a man and dropping him two
      moves later.
    """
    moves = []
    metric = profile["depth_metric"]
    min_edge = (DEPTH_MOVE_MIN_EDGE if metric == "dvs"
                else unit[0] if unit else DEPTH_MOVE_MIN_EDGE_PTS)
    severity = {n["pos"]: n["severity"] for n in (needs or [])}
    drops_per_pos, adds_per_pos = {}, {}
    # A sequence that adds a tight end for a lineman and then a lineman for a
    # tight end has recommended two claims to arrive back where it started. Once
    # a position has been reinforced in this set it stops being a source, and
    # once it has given someone up it stops being a destination. Like-for-like
    # swaps are exempt: those are upgrades at one position, not a shuffle.
    reinforced, thinned = set(), set()
    # Frozen once, deliberately. Recomputing it per move let each accepted add
    # push a real starter onto the bench and make him droppable on the next
    # pass: two tight ends in, and the engine offered up a starting running back.
    protected_starters = {p["id"] for _, p in
                          lineup.build_lineup(roster, roster_positions, _start_value)
                          if p is not None}

    while len(moves) < limit:
        reserved = depth_reserves(roster, roster_positions, levels, needs, profile)

        droppable = []
        for p in roster:
            if p["id"] in protected_starters or p["id"] in used_drops:
                continue
            if p["id"] in used_targets or p.get("protected"):
                continue
            replacement = (levels or {}).get(p["pos"], {}).get("pts", 0)
            if (p.get("pts") or 0) >= replacement:
                continue
            cap = (DEPTH_DROPS_PER_NEED_POS if severity.get(p["pos"], 0)
                   else DEPTH_DROPS_PER_POS)
            if drops_per_pos.get(p["pos"], 0) >= cap:
                continue
            droppable.append(p)
        if not droppable:
            break

        # Worst first, but only as a search order - the pairing decides, because
        # the cheapest man to lose is not always the one with a legal upgrade.
        droppable.sort(key=lambda p: _dvs_edge(p, levels, metric))

        best = None
        for drop in droppable[:8]:
            blocked = reserved.get(drop["id"], set())
            drop_edge = _dvs_edge(drop, levels, metric)
            for target in pool:
                if target["id"] in used_targets:
                    continue
                # A stash still has to be a player. Sleeper projects nothing at
                # all for someone who is on no depth chart, and no dynasty
                # upside justifies spending a roster spot on a zero.
                if not (target.get("pts") or 0) > 0:
                    continue
                if adds_per_pos.get(target["pos"], 0) >= DEPTH_ADDS_PER_POS:
                    continue
                # Nobody stashes a second kicker or defense for depth. Their
                # replacement level sits so low that any of them read as a
                # huge edge: Trey Smack was offered for Cooper Kupp, at up to
                # 76 FAAB. Only a like-for-like upgrade of the one you start.
                if (target["pos"] in SINGLE_SLOT_POS or drop["pos"] in SINGLE_SLOT_POS) \
                        and target["pos"] != drop["pos"]:
                    continue
                if target["pos"] != drop["pos"] and (
                        drop["pos"] in reinforced or target["pos"] in thinned):
                    continue
                # His position still needs him: only a like-for-like upgrade.
                if blocked and not (blocked & target["elig"]):
                    continue
                edge = _dvs_edge(target, levels, metric) - drop_edge
                if edge < min_edge:
                    continue
                short = max(0, severity.get(target["pos"], 0)
                            - DEPTH_NEED_MIN_SEVERITY + 1)
                rank = edge + DEPTH_NEED_BONUS * short
                if best is None or rank > best[0]:
                    best = (rank, edge, target, drop)
        if not best:
            break

        _, edge, target, drop = best
        roster = [p for p in roster if p["id"] != drop["id"]] + [target]
        used_targets.add(target["id"])
        used_drops.add(drop["id"])
        adds_per_pos[target["pos"]] = adds_per_pos.get(target["pos"], 0) + 1
        drops_per_pos[drop["pos"]] = drops_per_pos.get(drop["pos"], 0) + 1
        if target["pos"] != drop["pos"]:
            reinforced.add(target["pos"])
            thinned.add(drop["pos"])

        why = [_depth_reason(target, drop, edge, severity, levels, metric, unit)]
        why.extend(target.get("signals", [])[:2])

        moves.append({
            "kind": "depth",
            "drop": drop,
            "add": target,
            "reason": " ".join(why),
            "faab": target.get("faab"),
            "balance": {
                "pos_in": target["pos"],
                "pos_out": drop["pos"],
                "lineup_gain": 0.0,
                "dvs_gain": round(target["dvs"] - drop["dvs"], 1),
                "edge_gain": round(edge if metric == "dvs" else edge / (unit or (1.0,))[0], 1),
                "edge_unit": "DVS" if metric == "dvs" else (unit or (1.0, "Punkte"))[1],
                "starts": False,
                "empty_slots": [],
            },
        })
    return moves


# A week fix is a pickup for one game week, so it offers alternatives - pick one
# - rather than a plan of several moves.
WEEK_FIX_OPTIONS = 2
# Free agents worth pricing exactly; the rest cannot beat these on gain.
WEEK_FIX_POOL = 8


def on_waivers(league, week, now_ms=None):
    """Players Sleeper still holds on waivers: dropped within `waiver_clear_days`.

    They cannot be added on the spot, and a claim only clears on the waiver
    day - for a hole in this week's lineup that is usually after the game.
    """
    if not week:
        return set()
    days = ((league or {}).get("settings") or {}).get("waiver_clear_days")
    days = 2 if days is None else days
    now_ms = now_ms or time.time() * 1000
    held = set()
    for rnd in {week, max(1, week - 1)}:
        for tx in sleeper_api.get_transactions(league["league_id"], rnd) or []:
            if tx.get("status") != "complete" or not tx.get("drops"):
                continue
            if now_ms - (tx.get("status_updated") or 0) < days * 86_400_000:
                held.update(str(pid) for pid in tx["drops"])
    return held


def _hole_text(player):
    if player is None:
        return "einen leeren Startplatz"
    why = ("Bye" if player.get("bye")
           else (player.get("injury") or {}).get("status") or f"{_week_value(player):.1f} Pkt")
    return f"{player['name']} ({why})"


def _drop_evidence(player):
    """What makes this drop cheap, in the terms a manager checks it by."""
    parts = []
    if player.get("team") in (None, "", "FA"):
        parts.append("ohne Team")
    status = (player.get("injury") or {}).get("status")
    if status:
        parts.append(status)
    if player.get("pace_weeks"):
        parts.append(f"Prognose {(player.get('pts') or 0) / player['pace_weeks']:.1f} Pkt/Woche")
    if player.get("age"):
        parts.append(f"{player['age']} J.")
    return ", ".join(parts) or f"{player.get('pts') or 0:.0f} Pkt"


def _metric_text(value, metric):
    return f"{value:.0f} DVS" if metric == "dvs" else f"{value:.0f} Pkt"


def week_fix_moves(roster, available, roster_positions, current, levels, needs=None,
                   profile=DYNASTY, limits=None, held=frozenset(), open_spot=False):
    """Free agents who fix *this week's* lineup, paid for with a drop that
    costs nothing beyond this week.

    The waiver plan judges a pickup over the coming weeks, which is right for
    building a roster and blind to the one week where a starter is out with
    nobody behind him - Hurts out in a superflex league is a zero in the
    lineup, not a reason to restructure the roster. This answers that week:

    - only players who can be added right now: a free agent whose game has not
      started, not one still on waivers (a claim clears too late);
    - only a gain the lineup check itself calls worth acting on;
    - only a drop that does no lasting harm: never protected, never a season
      starter, never depth his position still needs, never above his
      position's replacement level, and never worth more than the best
      player this league's waiver wire offers at his position - and of
      those the cheapest to lose.
      With an open active roster spot, no drop at all.
    """
    limits = limits or LINEUP_THRESHOLDS["nfl"]
    min_gain = limits["bench_urgent"]
    base = best_lineup_now(roster, roster_positions, current)["total"]

    candidates = []
    for target in available:
        if target.get("locked") or target["id"] in held or not (target.get("pts_week") or 0) > 0:
            continue
        gain = best_lineup_now(roster + [target], roster_positions, current)["total"] - base
        if gain >= min_gain:
            candidates.append((gain, target))
    if not candidates:
        return []
    candidates.sort(key=lambda c: -c[0])

    droppable = []
    metric = profile["depth_metric"]
    # What this league's waiver wire offers per position right now, in the
    # format's own currency (dynasty value, or points in redraft).
    wire = {}
    for p in available:
        wire[p["pos"]] = max(wire.get(p["pos"], 0), p.get(metric) or 0)
    if not open_spot:
        season_starters = {p["id"] for _, p in
                           lineup.build_lineup(roster, roster_positions, _start_value) if p}
        reserved = depth_reserves(roster, roster_positions, levels, needs, profile)
        for p in roster:
            if p.get("protected") or p.get("locked") or p["id"] in season_starters:
                continue
            if (p.get("pts") or 0) >= (levels or {}).get(p["pos"], {}).get("pts", 0):
                continue
            # Dynasty and keeper: points now are not the whole of a player.
            # One who holds value above what the league starts is not a free
            # drop for one week.
            if metric == "dvs" and _dvs_edge(p, levels, "dvs") > 0:
                continue
            # The test that makes this league-specific: the replacement level
            # is the league's last *starter*, and in a deep dynasty league
            # plenty of stashes worth keeping sit below that. A drop is free
            # only if the wire offers his equal at his position today - the
            # thinner the wire, the less is droppable.
            if (p.get(metric) or 0) > wire.get(p["pos"], 0):
                continue
            droppable.append(p)
        droppable.sort(key=lambda p: _dvs_edge(p, levels, metric))

    moves = []
    for _, target in candidates[:WEEK_FIX_POOL]:
        if len(moves) >= WEEK_FIX_OPTIONS:
            break
        drop, after = None, None
        if open_spot:
            after = best_lineup_now(roster + [target], roster_positions, current)
        else:
            for candidate in droppable:
                blocked = reserved.get(candidate["id"], set())
                if blocked and not (blocked & target["elig"]):
                    continue
                trial = best_lineup_now([p for p in roster if p["id"] != candidate["id"]]
                                        + [target], roster_positions, current)
                if trial["total"] - base >= min_gain:
                    drop, after = candidate, trial
                    break
            if drop is None:
                continue
        gain = round(after["total"] - base, 1)
        swap = next((c for c in lineup_changes(current, after["slots"], _week_value)
                     if c["in"]["id"] == target["id"]), None)
        out = swap["out"] if swap else None
        slot = next((seat["slot"] for seat in current if out
                     and (seat.get("player") or {}).get("id") == out["id"]),
                    swap["slot"] if swap else None)
        why = [f"Füllt diese Woche {_hole_text(out)}: +{gain} Pkt in der Aufstellung.",
               "Sofort als Free Agent holbar, kein FAAB."]
        why.append(f"Raus: {drop['name']} ({_drop_evidence(drop)}) - kein Stammspieler, "
                   f"nicht geschützt, und der Waiver Wire dieser Liga bietet gerade "
                   f"gleichwertigen Ersatz ({drop['pos']} bis {_metric_text(wire.get(drop['pos'], 0), metric)})."
                   if drop else "Ein aktiver Kaderplatz ist frei: kein Drop nötig.")
        moves.append({
            "kind": "week",
            "add": target,
            "drop": drop,
            "out": _strip_one(out),
            "slot": slot,
            "gain": gain,
            "reason": " ".join(why),
            "faab": None,
            "balance": {"pos_in": target["pos"], "pos_out": drop["pos"] if drop else None,
                        "lineup_gain": gain, "starts": True, "empty_slots": []},
        })
    return moves


def _signed(value):
    return f"{value:+.0f}"


# Every depth move rests on the same precondition, so every depth move used to
# repeat it: five cards in a row opening with "Kein Zugang verbessert aktuell
# deine Startelf." The sentence is true once, for the whole section, and is
# shipped that way - see `moves_note` on the waiver response.
DEPTH_MOVES_NOTE = ("Kein Zugang verbessert aktuell deine Startelf. Die folgenden "
                    "Moves zielen deshalb auf Kadertiefe: das schwächste Asset, "
                    "das weder startet noch über Ersatzniveau liegt, gegen das "
                    "beste verfügbare.")


def _depth_reason(target, drop, edge, severity, levels, metric="dvs", unit=None):
    """Say what the move is, in the terms it was actually decided in.

    The old text quoted two raw DVS numbers side by side, which is exactly the
    comparison that was wrong: across positions "194 statt 118" reads as an
    argument for a move nobody would make. What the engine weighs is each
    player's distance from his *own* position's replacement level, so that is
    what it reports - and it says DVS, because these are dynasty-value units and
    calling them Punkte invited them to be read as projected scoring.
    """
    t_edge = _dvs_edge(target, levels, metric)
    d_edge = _dvs_edge(drop, levels, metric)
    if metric == "dvs":
        label, fmt = "DVS", _signed
    else:
        # Forecast points: per week in season, like every other number there.
        divisor, label = unit or (1.0, "Punkte")
        t_edge, d_edge = t_edge / divisor, d_edge / divisor

        def fmt(value):
            return f"{value:+.1f}"

    if drop["pos"] == target["pos"]:
        body = (f"Kadertiefe {target['pos']}: {target['name']} liegt "
                f"{fmt(t_edge)} {label} zum {target['pos']}-Ersatzniveau, "
                f"{drop['name']} {fmt(d_edge)}.")
    else:
        body = (f"Kadertiefe: {target['name']} liegt {fmt(t_edge)} {label} zum "
                f"{target['pos']}-Ersatzniveau, {drop['name']} {fmt(d_edge)} "
                f"zum {drop['pos']}-Ersatzniveau — und {drop['pos']} bleibt auch "
                f"ohne ihn gedeckt.")
    if severity.get(target["pos"], 0) >= DEPTH_NEED_MIN_SEVERITY:
        body += f" {target['pos']} ist auf deinem Roster eine offene Baustelle."
    return body


def _week_availability(sig):
    """How much of this week's projection a player can be expected to deliver.

    `redraft_mult` prices a designation over a season: an "Out" costs a tenth
    of it. For the one game he is out of, it costs all of it.

    "Questionable" costs nothing here. Most questionable players play, and
    whether this one does is known before kickoff, not on the Friday the
    lineup is checked - the 20% season discount benched Joe Burrow for Tyler
    Shough. The designation is flagged on the lineup check instead, which is
    the actual instruction: look again before the game. "Doubtful" players
    mostly sit, and keep the discount.
    """
    injury = (sig or {}).get("injury") or {}
    severity = injury.get("severity") or 0
    if severity >= 3:
        return 0.0
    if severity <= 1:
        return 1.0
    return injury.get("redraft_mult", 1.0)


# Snap share in his team's latest game above which a player Sleeper does not
# project is read as overlooked rather than as not expected to play.
STAND_IN_SNAPS = 0.5


def _overlooked(player, use, injury):
    """Whether a player without a Sleeper projection plays anyway.

    Sleeper leaves some starters unprojected - Jalyx Hunt, at 79 % of the
    Eagles' defensive snaps, has no row in any week. Most unprojected players
    are what the missing row says: practice squad, depth, released. Only
    what he did in his team's latest game tells them apart, so only a player
    who was on the field for most of it gets a forecast from form and
    quality; everyone else scores what Sleeper expects, nothing.
    """
    if player.get("status") != "Active" or (injury.get("severity") or 0) >= 2:
        return False
    return bool(use and use.get("current") and (use.get("snap_pct") or 0) >= STAND_IN_SNAPS)


def _forecast_week(pid, player, sig, weekly, proj, i, locked=False):
    """The forecast for one week of the horizon, or None when his team has no game.

    Week 0 is the week lineups are being set for and gets everything: weather
    and the Vegas line (both only exist for it), usage, a short-term injury
    designation, the lock. A later week gets the same base and matchup against
    its own opponent; of the designations only a long-term one - IR, PUP,
    suspension - reaches it. "Questionable" on a Friday says nothing about
    the game three weeks out.
    """
    weeks = weekly["weeks"]
    team = player.get("team")
    opp = weekly["opp"][weeks[i]].get(team) if team else None
    if not opp:
        return None
    row = weekly["pts"].get(pid)
    injury = (sig or {}).get("injury") or {}
    if i and injury.get("term") != "long":
        injury = {}
    now = i == 0
    use = (weekly.get("usage") or {}).get(pid)

    S = row[i] if row and row[i] else None
    unprojected = S is None
    if unprojected and _overlooked(player, use, injury):
        S = None  # the base rests on form and quality
    elif unprojected:
        # Sleeper projects every player it expects to see the field. No
        # projection, on a team it has projected in full, means no snaps -
        # and a game or two of form is not a reason to overrule that.
        S = 0.0

    pos = player.get("position")
    group = forecast.group_of(pos)
    allowed, league_avg, opp_games = weekly.get("allowed") or ({}, {}, {})
    context = (weekly.get("context") or {}) if now else {}
    prev = (weekly.get("prev") or {}).get(pid) or (None, 0)
    fc = forecast.forecast(
        pos, S,
        history=list((use or {}).get("pts_by_week", {}).values()),
        xfp_history=list((use or {}).get("xfp_by_week", {}).values()),
        Q=forecast.quality(proj, *prev),
        usage_adj=None if locked or not use or not now else use["adj"],
        allowed=allowed.get((opp, group)), league_avg=league_avg.get(group),
        opp_games=opp_games.get(opp, 0),
        vegas_ratio=gameday.vegas_ratio(context.get("odds"), team),
        wx=(context.get("weather") or {}).get(team),
        injury=injury, locked=locked and now)
    if S is None:
        fc["explain"].insert(0, f"Keine Sleeper-Prognose, aber {round(use['snap_pct'] * 100)} % "
                                "der Snaps im letzten Spiel - Basis aus Form und Qualität")
    elif unprojected:
        fc = forecast.forecast(pos, 0.0, [], None, injury=injury, locked=locked and now)
        fc["explain"].insert(0, "Keine Sleeper-Prognose: kein Einsatz erwartet")
    fc["opp"] = opp
    return fc


def _week_fields(pid, player, sig, weekly, proj=None, horizon_weights=None, starting=False,
                 lock_date=None):
    """This week's forecast and schedule for one player, or Nones off-season.

    `pts_week` is the forecast of functions/forecast.py - Sleeper's number,
    form and quality blended, corrected for role, matchup and weather, times
    availability. `pts_week_base` keeps Sleeper's number as it came, so the
    two can always be compared.

    `horizon` runs the same forecast over this week and the next ones
    (`WEEK_HORIZON`), each against its own opponent, a bye as 0. `pts_pace`
    is that horizon as a season: per week times a season's games, so it
    lives on the same scale as the season projection it replaces for waivers.

    `starting` - whether he sits in a starting slot of his roster right now -
    only matters in the NBA, where only a starter's game can be locked, and
    so does `lock_date`: the game the manager marked as locked.
    """
    if not weekly:
        return {"pts_week": None, "pts_week_base": None, "pts_horizon": None,
                "pts_pace": None, "pace_weeks": None, "season_games": None,
                "horizon": None, "opp": None, "opp_tier": None,
                "bye": False, "bye_week": None, "locked": False, "usage": None,
                "forecast": None, "games_week": None, "lock": None, "spread": None,
                "played_week": None, "locked_game": None}
    if weekly.get("sport") == "nba":
        return _nba_week_fields(str(pid), player, sig, weekly, horizon_weights, starting,
                                lock_date)

    pid = str(pid)
    weeks = weekly["weeks"]
    row = weekly["pts"].get(pid)
    team = player.get("team")
    opp = weekly["opp"][weeks[0]].get(team) if team else None
    byes = [w for w in weeks if team and team not in weekly["opp"][w]]
    date = weekly["date"].get(team) if team else None
    locked = bool(date) and date < weekly["today"]
    use = (weekly.get("usage") or {}).get(pid)

    horizon = []
    fc = None
    for i, week in enumerate(weeks):
        week_fc = _forecast_week(pid, player, sig, weekly, proj, i, locked)
        if i == 0:
            fc = week_fc
        horizon.append({"week": week, "opp": week_fc["opp"] if week_fc else None,
                        "pts": week_fc["P"] if week_fc else 0.0})
    pts_week = fc["P"] if fc else 0.0
    total = sum(h["pts"] for h in horizon)
    # Weighted per week: a chopped league counts this week more than the
    # ones it may not survive to (LEAGUE_PROFILES). Uniform otherwise.
    w = (horizon_weights or [1] * len(horizon))[:len(horizon)]
    w += [1] * (len(horizon) - len(w))
    per_week = sum(wi * h["pts"] for wi, h in zip(w, horizon)) / sum(w)

    sleeper = (row[0] if row else 0.0) * (1.0 if locked else _week_availability(sig))
    return {
        "pts_week": pts_week,
        "pts_week_base": round(sleeper, 1),
        "pts_horizon": round(total, 1),
        "pts_pace": round(per_week * weekly["pace_weeks"], 1),
        "pace_weeks": weekly["pace_weeks"],
        # What the season projection in `pts_season` divides by: games, which
        # in the NBA are not weeks.
        "season_games": projections.SEASON_GAMES[weekly["sport"]],
        "horizon": horizon,
        "opp": opp,
        # How hard this opponent is for his position: red, yellow or green in
        # the app. Follows the defense's rank, so it says nothing the forecast
        # has not already priced in.
        "opp_tier": (weekly.get("opp_tiers") or {}).get((opp, forecast.group_of(player.get("position")))),
        "bye": bool(byes) and byes[0] == weeks[0],
        "bye_week": byes[0] if byes else None,
        # His game is over: whatever he scored is on the board, and he can be
        # neither started nor benched any more.
        "locked": locked,
        "usage": ({"label": use["label"], "adj": use["adj"], "rank": use["rank"],
                   "snap_pct": use["snap_pct"], "avg_pts": use["avg_pts"],
                   "pts_by_week": {str(w): p for w, p in use["pts_by_week"].items()},
                   "xfp_by_week": {str(w): x for w, x in (use.get("xfp_by_week") or {}).items()}}
                  if use else None),
        "forecast": ({k: fc[k] for k in ("P", "B", "K", "A", "S", "F", "n", "Q",
                                         "weights", "R", "M", "W", "explain")}
                     if fc else None),
        "games_week": None,
        "lock": None,
        "spread": None,
        "played_week": None,
        "locked_game": None,
    }


def _weighted_mean(values, weights):
    w = (weights or [1] * len(values))[:len(values)]
    w += [1] * (len(values) - len(w))
    return sum(wi * v for wi, v in zip(w, values)) / sum(w) if values else 0.0


def _nba_week(rows, team, weekly, injury):
    """[(mu, sigma, q)] for these games, and the calibrated means alone."""
    dates = (weekly.get("dates") or {}).get(team)
    qs = nba.dnp_chances(len(rows), injury)
    spec = []
    for (date, _, S), q in zip(rows, qs):
        mu = nba.game_mean(S, nba.is_back_to_back(dates, date))
        spec.append((mu, nba.sigma(mu, weekly.get("scale") or 1.0), q))
    return spec


def _nba_week_fields(pid, player, sig, weekly, horizon_weights=None, starting=False,
                     lock_date=None):
    """`_week_fields` for the NBA: one game per starter and week (Lock-In).

    Each week is worth the optimal lock-in value over his games in it
    (functions/nba.py). This week counts only the games still to come, plus,
    for a starter, the one he just played while it can still be locked:
    whichever is more, that game's score or what the rest is worth. A starter
    whose last game of the week is over is `locked` - his score stands.

    A game played from the bench (or a free agent's) cannot be locked and
    never counts: moving a bench player up after a big night buys his
    remaining games, not that night. Without this the optimizer started him
    on a score he could not get, and the opponent's bench inflated the
    matchup the same way. Whether he started that game the API does not say;
    where he sits now stands in for it.

    Whether he was locked the API does not say either. Sleeper's matchup
    points looked like it - the score that counts right now - but are not:
    they kept a game nobody locked (Derik Queen 48) and lost one that was
    (Kobe Sanders 44, back to -3 an hour later). So the manager marks the
    lock (`lock_date`, `save_lock`): that game's score stands, his week is
    over, and he cannot be moved.

    A team without a game this week is a bye.
    """
    weeks = weekly["weeks"]
    team = player.get("team")
    today = weekly["today"]
    injury = (sig or {}).get("injury") or {}
    played = (weekly["played"].get(pid) or []) if starting else []
    played_bench = not starting and bool(weekly["played"].get(pid))
    earlier = next((g for g in played if g[0] == lock_date), None) if lock_date else None

    horizon = []
    now = None
    for i, week in enumerate(weeks):
        rows = weekly["games"][week].get(pid) or []
        sched = (weekly["schedule"].get(week) or {}).get(team) if team else None
        if i == 0:
            rows = [r for r in rows if r[0] >= today]
        week_injury = injury if i == 0 or injury.get("term") == "long" else {}
        spec = _nba_week(rows, team, weekly, week_injury)
        value, thresholds = nba.lockin_value(spec)
        if i == 0:
            healthy, _ = nba.lockin_value(_nba_week(rows, team, weekly, {}))
            now = {"rows": rows, "spec": spec, "value": value, "healthy": healthy,
                   "sched": sched or []}
        horizon.append({"week": week,
                        "opp": "/".join(o for _, o in sched) if sched else None,
                        "games": len(rows), "pts": round(value, 1)})

    rows, spec, rest = now["rows"], now["spec"], now["value"]
    last = played[-1] if played else None
    # His week is over: a starter's last game stands, a bench player's games
    # are gone. Neither can be moved any more.
    locked = earlier is not None or ((bool(played) or played_bench) and not rows)
    lock = None
    if last is not None and earlier is None:
        lock = nba.lock_advice(last[1], rest if rows else None)
        lock["date"] = last[0]
    if earlier:
        pts_week = base = earlier[1]
    elif locked:
        # Never locked earlier: a starter's last game counts, a bench player's
        # nothing.
        pts_week = last[1] if last else 0.0
        base = pts_week
    elif lock:
        pts_week = max(last[1], rest)
        base = max(last[1], now["healthy"])
    else:
        pts_week = rest
        base = now["healthy"]

    mus = [mu for mu, _, _ in spec]
    raw = [S for _, _, S in rows]
    mean_mu = sum(mus) / len(mus) if mus else 0.0
    explain = []
    if earlier:
        explain.append(f"Eingelockt am {earlier[0][8:]}.{earlier[0][5:7]}.: "
                       f"{_fmt1(earlier[1])} - seine Woche steht")
    elif rows:
        explain.append(f"Lock-In: pro Woche zählt ein Spiel - {len(rows)} "
                       f"{'Spiel' if len(rows) == 1 else 'Spiele'} übrig "
                       f"({', '.join(d[5:].replace('-', '.') for d, _, _ in rows)})")
        explain.append("Sleeper pro Spiel " + " / ".join(_fmt1(x) for x in raw)
                       + f", kalibriert Ø {_fmt1(mean_mu)}")
        risky = [q for _, _, q in spec if q > nba.PARAMS["dnp"]]
        if risky:
            label = injury.get("label") or injury.get("status") or "Verletzung"
            explain.append(f"{label}: Ausfallrisiko nächstes Spiel {round(spec[0][2] * 100)} %")
        if len(rows) > 1:
            explain.append(f"Wert bei optimalem Einlocken: {_fmt1(rest)} - mehr Spiele "
                           "sind mehr Chancen auf ein gutes, nicht mehr Punkte")
    elif played_bench:
        explain.append("Alle Spiele der Woche gespielt, nicht aus der Startaufstellung - "
                       "sie zählen nicht")
    elif not played:
        explain.append("Keine Sleeper-Prognose für ein Spiel diese Woche"
                       if now["sched"] else "Diese Woche kein Spiel")
    if lock and not lock["final"]:
        verb = "jetzt einlocken" if lock["lock"] else "nicht einlocken, weiterspielen"
        cmp = "≥" if lock["lock"] else "<"
        explain.append(f"Letztes Spiel {_fmt1(lock['score'])} {cmp} {_fmt1(lock['rest'])} "
                       f"Restwert → {verb}")
    elif locked and last and not earlier:
        explain.append(f"Alle Spiele gespielt - es zählt {_fmt1(last[1])} "
                       "(oder das früher eingelockte Spiel)")
    explain.append(f"Prognose {_fmt1(pts_week)}")

    total = sum(h["pts"] for h in horizon)
    per_week = _weighted_mean([h["pts"] for h in horizon], horizon_weights)
    return {
        "pts_week": round(pts_week, 1),
        "pts_week_base": round(base, 1),
        "pts_horizon": round(total, 1),
        "pts_pace": round(per_week * weekly["pace_weeks"], 1),
        "pace_weeks": weekly["pace_weeks"],
        # What the season projection in `pts_season` divides by: games, which
        # in the NBA are not weeks.
        "season_games": projections.SEASON_GAMES[weekly["sport"]],
        "horizon": horizon,
        "opp": horizon[0]["opp"],
        "opp_tier": None,
        "bye": not now["sched"],
        "bye_week": next((h["week"] for h in horizon if not h["opp"]), None),
        "locked": locked,
        "usage": None,
        "forecast": {"P": round(pts_week, 1), "B": round(mean_mu, 1), "K": 1.0,
                     "A": round(pts_week / base, 2) if base else 1.0,
                     "S": round(sum(raw) / len(raw), 1) if raw else None,
                     "F": None, "n": 0, "Q": None,
                     "weights": {"S": 1.0, "F": 0.0, "Q": 0.0},
                     "R": 1.0, "M": 1.0, "W": 1.0, "explain": explain},
        "games_week": len(rows),
        "lock": lock,
        "spread": round(nba.sigma(mean_mu, weekly.get("scale") or 1.0), 1) if mus else None,
        # A starter's games so far, the ones he can be marked as locked on.
        "played_week": [{"date": d, "score": round(x, 1)} for d, x in played] if starting else None,
        "locked_game": {"date": earlier[0], "score": round(earlier[1], 1)} if earlier else None,
    }


def _fmt1(value):
    return f"{value:.1f}"


def _starter_ids(roster):
    """Who sits in a starting slot of this roster right now ("0" is an empty one)."""
    return {str(pid) for pid in (roster or {}).get("starters") or [] if str(pid) != "0"}


def _player_entry(pid, player, stats, college_data, sig, levels, extra=None, projs=None,
                  weekly=None, horizon_pts=False, horizon_weights=None, positions=None,
                  starting=False, lock_date=None):
    """One enriched player record, keyed by the positions the league's slots use.

    With `horizon_pts` - the waiver board - `pts` is the forecast pace over the
    horizon instead of the season projection, and the season projection moves
    to `pts_season`. A pickup is judged on the weeks it is picked up for, by
    the same forecast that sets the lineup: the season projection is a number
    from August that knows neither the last games, nor the byes ahead, nor
    who he plays next.
    """
    p_stats = stats.get(str(pid), {})
    proj = (projs or {}).get(str(pid))
    rvs = calculate_rvs(player, p_stats, sig, proj)
    dvs = calculate_dvs(player, p_stats, college_data, sig, proj)
    pts = expected_points(player, p_stats, sig, proj)
    entry = {
        "id": str(pid),
        "name": f"{player.get('first_name')} {player.get('last_name')}",
        "pos": canonical_pos(player, positions),
        "elig": lineup.player_positions(player),
        "real_pos": player.get("position"),
        "team": player.get("team") or "FA",
        "age": player.get("age", "N/A"),
        "exp": player.get("years_exp", 0),
        "status": player.get("status", "Active"),
        "rvs": rvs,
        "dvs": dvs,
        "pts": pts,
        "proj": proj,
        "signals": sig["labels"] if sig else [],
        "injury": sig["injury"] if sig else None,
        # Carried for every player, not just waiver targets: the same badges
        # that explain an add explain a drop, and a roster view without them
        # says nothing about why a player is where he is.
        "trend": sig["trend"] if sig else None,
        "opportunity": sig["opportunity"] if sig else None,
        "news_days": sig["recency"]["news_days"] if sig else None,
        # ESPN's headline on him, and a teammate's absence that explains his
        # numbers (signals.team_context).
        "news": sig.get("news") if sig else None,
        "context": ({k: v for k, v in sig["context"].items() if k != "pid"}
                    if sig and sig.get("context") else None),
    }
    entry.update(_week_fields(pid, player, sig, weekly, proj, horizon_weights, starting,
                              lock_date))
    if horizon_pts and entry["pts_pace"] is not None:
        entry["pts_season"] = pts
        entry["pts"] = entry["pts_pace"]
    if extra:
        entry.update(extra)
    return entry


def _model_base(sport):
    """The half of the model inputs that no league setting changes."""
    players = load_players(sport)
    return players, load_college_stats(), signals.build_signals(players, sport)


def _my_roster(rosters, user_id):
    return next((r for r in rosters or [] if r.get("owner_id") == user_id), None)


def _playoff_week(sport):
    """The week the brackets are read against: the app's own week where it
    has one (the NBA's comes off the schedule), else Sleeper's."""
    week = current_week(sport)
    if week is not None:
        return week
    try:
        return int((sleeper_api.get_state(sport) or {}).get("week"))
    except (TypeError, ValueError):
        return None


def playoff_standing(league, my_roster, sport="nfl"):
    """Where this roster stands in the league's playoffs, or None before them.

    None also when Sleeper does not answer: a league whose brackets did not
    load is treated as still running, never as one the user is out of.
    """
    if not league or not my_roster:
        return None
    week = _playoff_week(sport)
    if not playoffs.in_playoffs(league, week):
        return None
    winners = sleeper_api.get_winners_bracket(league["league_id"])
    losers = sleeper_api.get_losers_bracket(league["league_id"])
    if winners is None and losers is None:
        return None
    return playoffs.standing(league, my_roster.get("roster_id"), winners or [], losers or [], week)


def playoff_badges(leagues, user_id, sport="nfl"):
    """Sets `playoff` on every listed league that is in its postseason.

    For the dashboard, so a league the user is out of says so before anyone
    opens it. Three Sleeper requests per league, run side by side: the
    listing should not wait for eight leagues one after another.
    """
    from concurrent.futures import ThreadPoolExecutor
    week = _playoff_week(sport)
    todo = [l for l in leagues if not l.get("archived") and playoffs.in_playoffs(l, week)]

    def one(league):
        try:
            mine = _my_roster(sleeper_api.get_rosters(league["league_id"]), user_id)
            league["playoff"] = playoff_standing(league, mine, sport)
        except Exception as e:  # noqa: BLE001 - a badge, never a failed listing
            print(f"Playoff badge failed for {league.get('league_id')}: {e}")

    if todo:
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
            list(pool.map(one, todo))
    return leagues


def league_window(weekly, league, stand=None):
    """The forecast window as it counts in this league, and its week weights.

    The shared window runs WEEK_HORIZON weeks from now for every league. A
    league is over after its final playoff week, so the weeks behind it are
    cut - a game after the final is worth nothing to anyone. In the
    postseason only the weeks this roster still plays count: a bye week
    weighs 0. Week 0 always stays first, since the forecast gives it the live
    context (weather, Vegas, injuries, locks).
    """
    if not weekly:
        return weekly, None
    settings = (league or {}).get("settings") or {}
    last = (stand or {}).get("last_week") if (stand or {}).get("alive") else None
    last = last or playoffs.final_week(settings)
    weeks = weekly["weeks"]
    if last:
        kept = [w for w in weeks if w <= last]
        if kept and len(kept) < len(weeks):
            weekly = {**weekly, "weeks": kept}
    return weekly, playoffs.horizon(weekly["weeks"], stand)


def _model_inputs(sport, scoring_settings, base=None):
    """Everything the scoring model reads, loaded once per request.

    All three analysis endpoints need exactly this bundle; keeping it in one
    place is what stops the projection layer from being wired into two of them
    and forgotten in the third.
    """
    players, college_data, signals_by_pid = base or _model_base(sport)
    stats = load_multi_year_stats(recent_seasons(sport), scoring_settings, players, sport)
    projs = projected_points(sport, scoring_settings, players)
    weekly = weekly_points(sport, scoring_settings, players)
    return players, college_data, stats, signals_by_pid, projs, weekly


def drop_order(player):
    """Most expendable first: unprotected before protected, then the lowest
    forecast, then the lowest dynasty value - a teamless free agent at zero
    goes ahead of a rookie at zero."""
    return (player.get("protected") is not None, player.get("pts") or 0, player.get("dvs") or 0)


def board_roster(my_roster, inputs, levels, profile, league_positions):
    """My players as the waiver board values them: forecast pace over the
    horizon, dynasty value, and why each one may not be dropped.

    Split into the active roster and the stash. Taxi and IR players are owned
    but not active: they cannot fill a slot, and dropping one frees a taxi or
    IR seat, not the active spot a claim needs. They stay out of needs, depth,
    lineup and drops. Shared by the waiver board and the lineup check, so a
    drop named next to a taxi activation is the one the drop list leads with.
    """
    players, college_data, stats, signals_by_pid, projs, weekly = inputs
    hw = profile["horizon_weights"]
    my_starters = _starter_ids(my_roster)
    stash = roster_stash(my_roster)
    active, stashed = [], []
    for pid in my_roster.get("players") or []:
        p = players.get(str(pid))
        if not p:
            continue
        sig = signals_by_pid.get(str(pid))
        entry = _player_entry(pid, p, stats, college_data, sig, levels, projs=projs,
                              weekly=weekly, horizon_pts=True,
                              horizon_weights=hw, positions=league_positions,
                              starting=str(pid) in my_starters)
        if str(pid) in stash:
            entry["stash"] = stash[str(pid)]
            stashed.append(entry)
            continue
        entry["protected"] = ((drop_protection(p, entry["dvs"], entry["pts"], sig, levels,
                                               profile, entry["pos"])
                               if sig else None)
                              or context_hold(entry, sig, levels, profile)
                              or recent_role(entry, levels))
        entry["is_liability"] = (entry["pts"] < levels.get(entry["pos"], {}).get("pts", 0)
                                 and not entry["protected"])
        active.append(entry)
    return active, stashed


def context_hold(entry, sig, levels, profile):
    """Dynasty and keeper: a forecast pressed down by his quarterback's
    absence is not a verdict on him.

    Hurts on IR took every Eagles receiver's projection with him, and the
    market dropped them by the hundred thousand. In redraft that is the season
    as it now stands and the forecast says so. In dynasty the quarterback comes
    back and so does the receiver - one who was producing before (half a
    starter's points a week, on his season average) is not a free drop.
    """
    context = (sig or {}).get("context")
    if not context or profile.get("depth_metric") != "dvs":
        return None
    avg = (entry.get("usage") or {}).get("avg_pts") or 0
    bar = (levels or {}).get(entry.get("pos"), {}).get("pts", 0)
    pace_weeks = entry.get("pace_weeks")
    if not (bar and pace_weeks) or avg < bar / pace_weeks / 2:
        return None
    return (f"Prognose gedrückt, weil {context['name']} ausfällt ({context['status']}) "
            f"- vorher Ø {avg:.1f} Pkt; in Dynasty halten")


# The last games that count as "recently", and the snap share of a starter.
RECENT_GAMES = 2
RECENT_SNAPS = 0.75


def recent_role(entry, levels):
    """A role the forecast has not caught up with: why he may not be dropped.

    The weekly forecast for receivers is Sleeper's projection alone - the
    backtest found nothing better - and that projection lags a breakout and
    drops on a headline. Darius Cooper scored 19.1 and 15.6 on 86 % of the
    snaps, the Eagles moved a receiver ahead of him on the depth chart, and
    the board read 4.9 a week and offered him as a free drop. Whether the
    newcomer takes his snaps is a judgement call; a drop that costs nothing
    is not.
    """
    use = entry.get("usage") or {}
    weeks = use.get("pts_by_week") or {}
    recent = [weeks[w] for w in sorted(weeks, key=int)[-RECENT_GAMES:]]
    pace_weeks = entry.get("pace_weeks")
    bar = (levels or {}).get(entry.get("pos"), {}).get("pts", 0)
    avg = sum(recent) / len(recent) if len(recent) == RECENT_GAMES else 0
    snaps = use.get("snap_pct") or 0
    if not (pace_weeks and bar):
        return None
    week_bar = bar / pace_weeks
    # A starter's snaps count only with some production behind them: a
    # blocking tight end plays most snaps and scores nothing.
    if avg >= week_bar or (snaps >= RECENT_SNAPS and avg >= week_bar / 2):
        return (f"Zuletzt starke Rolle (Ø {avg:.1f} Pkt in {RECENT_GAMES} Spielen, "
                f"Snaps {snaps:.0%}) — halten")
    return None


def analyze_waivers_api(username, league_id, sport="nfl", user=None, league_info=None,
                        inputs=None, rosters=None, stand=None):
    """Waiver board, needs and move plan for one league.

    `user`, `league_info`, `inputs`, `rosters` and `stand` (the playoff
    standing) let the cross-league overview pass in what it has already
    loaded instead of fetching it once per league.
    """
    user = user or sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    user_id = user["user_id"]

    league_info = league_info or sleeper_api.get_league(league_id) or {}
    roster_positions = league_info.get("roster_positions") or []
    scoring_settings = league_info.get("scoring_settings") or {}
    league_settings = league_info.get("settings") or {}
    num_teams = league_info.get("total_rosters") or 12
    profile = league_profile(league_info)
    hw = profile["horizon_weights"]
    waiver_budget = (league_settings.get("waiver_budget")
                     if league_settings.get("waiver_type") == 2 else None)

    rosters = rosters or sleeper_api.get_rosters(league_id)
    if not rosters:
        return {"error": "Keine Roster für diese Liga gefunden."}
    my_roster = _my_roster(rosters, user_id)
    if not my_roster:
        return {"error": "Roster not found"}
    my_player_ids = my_roster.get("players") or []
    if not my_player_ids:
        return {"error": "Dein Roster in dieser Liga ist leer."}

    budget_left = None
    if waiver_budget:
        budget_left = waiver_budget - (my_roster.get("settings") or {}).get("waiver_budget_used", 0)

    players, college_data, stats, signals_by_pid, projs, weekly = (
        inputs or _model_inputs(sport, scoring_settings))
    # Playoffs: only the weeks still to play count, a bye week not at all.
    if stand is None:
        stand = playoff_standing(league_info, my_roster, sport)
    weekly, playoff_weights = league_window(weekly, league_info, stand)
    if playoff_weights:
        profile = {**profile, "horizon_weights": playoff_weights}
        hw = playoff_weights

    rostered_ids = {str(pid) for r in rosters for pid in (r.get("players") or [])}

    req = starter_requirements(roster_positions)
    levels = replacement_levels(rosters, players, stats, college_data,
                                signals_by_pid, req, num_teams, sport, projs=projs,
                                roster_positions=roster_positions, weekly=weekly,
                                horizon_weights=hw)

    # Anyone whose eligibility touches a slot this league actually starts.
    league_positions = set(lineup.positions_in_use(roster_positions))

    # ---- My roster -------------------------------------------------------
    my_players_stats, stashed = board_roster(
        my_roster, (players, college_data, stats, signals_by_pid, projs, weekly),
        levels, profile, league_positions)

    needs = roster_needs(my_players_stats, roster_positions, levels,
                         unit=_pace_unit(weekly))
    need_by_pos = {n["pos"]: n for n in needs}

    # ---- Available players ----------------------------------------------
    roster_depth = roster_depth_overview(my_players_stats, roster_positions,
                                         levels, league_positions)

    my_players_stats.sort(key=drop_order)

    available = []
    for pid, p in players.items():
        if pid in rostered_ids or not is_rosterable(p, sport):
            continue
        if not (lineup.player_positions(p) & league_positions):
            continue

        sig = signals_by_pid.get(pid)
        intensity = sig["trend"].get("intensity") or 0

        # Not on a pro roster: a camp body unless the market says otherwise. The
        # old filter kept teamless rookies and dropped exactly the veterans who
        # had just been released and were being added everywhere.
        if p.get("team") in (None, "FA") and intensity < 0.05:
            continue
        if sig["injury"]["severity"] >= 4 and intensity < 0.05:
            continue

        entry = _player_entry(pid, p, stats, college_data, sig, levels, projs=projs,
                              weekly=weekly, horizon_pts=True,
                              horizon_weights=hw, positions=league_positions)
        pos = entry["pos"]
        severity = need_by_pos.get(pos, {}).get("severity", 0)
        replacement_pts = levels.get(pos, {}).get("pts", 0)
        entry["is_upgrade"] = entry["pts"] >= replacement_pts
        entry["score"] = waiver_score(entry["dvs"], entry["pts"], sig, severity,
                                      replacement_pts, profile)
        entry["faab"] = faab_recommendation(sig, severity, budget_left, entry["is_upgrade"])
        available.append(entry)

    available.sort(key=lambda p: -p["score"])

    # Keep the board representative: the best of every position the league
    # starts, so an IDP-heavy score distribution cannot crowd out every RB.
    per_pos_cap = max(6, 40 // max(1, len(league_positions)))
    board, seen = [], {}
    for p in available:
        if seen.get(p["pos"], 0) >= per_pos_cap:
            continue
        seen[p["pos"]] = seen.get(p["pos"], 0) + 1
        board.append(p)

    recommendations = plan_moves(my_players_stats, available, roster_positions, levels, needs,
                                 unit=_pace_unit(weekly), profile=profile)

    state = sleeper_api.get_state(sport) or {}
    activity = signals.league_activity(league_id, state.get("week") or 1, players)

    # This week's holes, priced for this week only. Off-season there is no week.
    week_fixes = []
    if weekly:
        try:
            held = on_waivers(league_info, weekly.get("week"))
        except Exception as e:  # noqa: BLE001 - without it, assume nobody is held
            print(f"Waiver status failed: {e}")
            held = set()
        planned = {r["add"]["id"] for r in recommendations}
        week_fixes = week_fix_moves(
            my_players_stats, [p for p in available if p["id"] not in planned],
            roster_positions, current_lineup(my_roster, roster_positions, my_players_stats),
            levels, needs, profile, _thresholds(weekly), held,
            open_spot=len(my_players_stats) < len(roster_positions))

    lineup_now = lineup.lineup_report(my_players_stats, roster_positions, _start_value)

    return {
        "league": {"name": league_info.get("name"), "teams": num_teams,
                   "season": league_info.get("season")},
        # True for the whole section, so it is stated once above the cards
        # instead of opening every one of them.
        "moves_note": (DEPTH_MOVES_NOTE
                       if recommendations and all(r["kind"] == "depth" for r in recommendations)
                       else None),
        "drop_candidates": _strip(my_players_stats[:15]),
        # Owned, but neither startable nor a drop that makes room for a claim.
        "stashed": _strip(sorted(stashed, key=lambda p: -p["pts"])),
        "waiver_targets": _strip(sorted(board, key=lambda p: -p["score"])),
        "smart_recommendations": [
            {**rec, "drop": _strip_one(rec["drop"]), "add": _strip_one(rec["add"])}
            for rec in recommendations
        ],
        # Pick one: pickups that fill a hole in this week's lineup.
        "week_fixes": [
            {**fix, "drop": _strip_one(fix["drop"]), "add": _strip_one(fix["add"])}
            for fix in week_fixes
        ],
        "roster_needs": needs,
        "roster_depth": roster_depth,
        "lineup": {
            "slots": [{"slot": s["slot"], "player": _strip_one(s["player"])}
                      for s in lineup_now["slots"]],
            "bench": _strip(lineup_now["bench"][:12]),
            "total": lineup_now["total"],
            "empty": lineup_now["empty"],
        },
        "positions": sorted(league_positions),
        # What `pts` means on this board: forecast pace over these weeks, or
        # the season projection off-season.
        "horizon": ({"weeks": weekly["weeks"], "weights": hw,
                     "pace_weeks": weekly["pace_weeks"]} if weekly else None),
        # The waiver strategy for this format, so the page can say which.
        "profile": {"key": profile["key"], "label": profile["label"]},
        "playoff": stand,
        "faab": {"budget": waiver_budget, "left": budget_left,
                 "waiver_type": league_settings.get("waiver_type")},
        "league_activity": activity,
    }


def _strip_one(player):
    """`elig` is a set and not JSON serialisable; export it as a sorted list."""
    if player is None:
        return None
    out = dict(player)
    out["elig"] = sorted(out.get("elig") or [])
    return out


def current_lineup(my_roster, roster_positions, squad):
    """The lineup as it actually stands in Sleeper right now.

    `starters` is positional: it lines up index for index with the non-bench
    entries of `roster_positions`, and an unfilled slot is the string "0".
    Without this the optimizer could only ever show its own answer, never the
    thing the answer is supposed to be compared against.
    """
    slots = lineup.starting_slots(roster_positions)
    starters = (my_roster or {}).get("starters") or []
    by_id = {p["id"]: p for p in squad}

    out = []
    for i, slot in enumerate(slots):
        pid = str(starters[i]) if i < len(starters) else "0"
        out.append({"slot": slot, "player": by_id.get(pid)})
    return out


def lineup_changes(current, optimal, value_of=_start_value):
    """Who should be starting who is not, and who should sit for them.

    Compared per player rather than per slot. Two players swapping between two
    identical DL slots changes nothing a manager needs to do, but slot-wise
    comparison reports it twice - once in each direction, with equal and
    opposite "gains" - and that noise buried the two or three moves that
    actually matter.

    The instruction is acted on as "start Y instead of X", so each addition is
    paired with a player it displaces - first with one leaving the same kind
    of seat, and only then, across positions, by value. Pairing by value
    alone read "start the 7-point kicker over the 14-point running back" in a
    league where the kicker was replacing the kicker and the back a back. No
    per-pair gain is reported: a pair that still crosses positions is no
    like-for-like swap. The gain lives on the report as a whole, where it
    reconciles exactly.
    """
    now_ids = {s["player"]["id"] for s in current if s.get("player")}
    best_ids = {s["player"]["id"] for s in optimal if s.get("player")}

    slot_of = {}
    for s in optimal:
        player = s.get("player")
        if player:
            slot_of[player["id"]] = s["slot"]
    seat_now = {s["player"]["id"]: s["slot"] for s in current if s.get("player")}

    sit = sorted((s["player"] for s in current
                  if s.get("player") and s["player"]["id"] not in best_ids),
                 key=value_of)
    start = sorted((s["player"] for s in optimal
                    if s.get("player") and s["player"]["id"] not in now_ids),
                   key=value_of, reverse=True)

    partner = {}
    for player in start:
        same_seat = next((o for o in sit if o["id"] not in partner.values()
                          and seat_now.get(o["id"]) == slot_of.get(player["id"])), None)
        if same_seat:
            partner[player["id"]] = same_seat["id"]
    rest = iter(o for o in sit if o["id"] not in partner.values())
    by_id = {o["id"]: o for o in sit}

    changes = []
    for player in start:
        out = by_id.get(partner.get(player["id"])) or next(rest, None)
        changes.append({
            "slot": slot_of.get(player["id"]),
            "in": _strip_one(player),
            "out": _strip_one(out),
        })
    return changes


def _strip(players):
    return [_strip_one(p) for p in players]


def _week_value(player):
    """What a player is worth to the lineup being set right now.

    This week's projection: a lineup is set for one game, and ranking it by
    season totals started a player on bye over a healthy one, and a
    receiver with a soft matchup behind one with a brutal one. Off-season
    there is no weekly projection for anyone, and the season projection
    stands in for everyone at once - never for a single player next to
    weekly numbers, which would compare a season with a game.
    """
    week = player.get("pts_week")
    return week if week is not None else _start_value(player)


def best_lineup_now(squad, roster_positions, current, value_of=_week_value):
    """The best lineup that can still be set.

    A player whose game is over is fixed where he is: a starter keeps his seat
    and his points, a benched one cannot come in any more. On a Friday the
    Thursday game is done, and a recommendation to bench a player who has
    already scored is one nobody can follow. Only the open seats are
    optimised, over the players still to play.
    """
    slots = lineup.starting_slots(roster_positions)
    fixed = {i: seat["player"] for i, seat in enumerate(current)
             if seat.get("player") and seat["player"].get("locked")}
    fixed_ids = {p["id"] for p in fixed.values()}
    open_seats = [i for i in range(len(slots)) if i not in fixed]
    pool = [p for p in squad if not p.get("locked") and p["id"] not in fixed_ids]
    # On a tie the man already in the lineup keeps his seat. The matching
    # takes players in value order and a stable sort leaves ties in roster
    # order, which read "start Jayden Reed (bye, 0) for Jalen Hurts (out, 0)":
    # a change with nothing to gain that a manager can only undo.
    now = {seat["player"]["id"] for seat in current if seat.get("player")}
    pool.sort(key=lambda p: p["id"] not in now)

    seated = [None] * len(slots)
    for i, player in fixed.items():
        seated[i] = player
    placed = lineup.build_lineup(pool, [slots[i] for i in open_seats], value_of)
    for i, (_, player) in zip(open_seats, placed):
        seated[i] = player

    starting = {p["id"] for p in seated if p is not None}
    bench = sorted((p for p in squad if p["id"] not in starting), key=lambda p: -value_of(p))
    return {
        "slots": [{"slot": slot, "player": seated[i]} for i, slot in enumerate(slots)],
        "bench": bench,
        "total": round(sum(value_of(p) for p in seated if p is not None), 1),
        "empty": [slot for i, slot in enumerate(slots) if seated[i] is None],
    }


# Up to this many open lock-in calls are decided by trying every combination
# (2^n lineups); beyond it, one call at a time until none improves.
LOCK_EXHAUSTIVE = 8


def _open_lock(player):
    lock = (player or {}).get("lock")
    return bool(lock) and not lock["final"] and not player.get("locked")


def _lock_variant(player, lock):
    """The starter as the lineup sees him once his lock-in call is made.

    Locked, his last game counts and he stays in his seat for the rest of the
    week. Not locked, that game is gone: he is worth his remaining games only,
    and can be benched like anyone else.
    """
    if lock:
        return {**player, "locked": True, "pts_week": player["lock"]["score"]}
    return {**player, "pts_week": player["lock"]["rest"]}


def _lineup_with_calls(squad, roster_positions, current, calls):
    variant = {p["id"]: _lock_variant(p, calls[p["id"]]) if p["id"] in calls else p
               for p in squad}
    seats = [{**s, "player": variant[s["player"]["id"]] if s.get("player") else None}
             for s in current]
    report = best_lineup_now(list(variant.values()), roster_positions, seats)
    raw = sum(_week_value(s["player"]) for s in report["slots"] if s["player"])
    return raw, report, seats


def best_lineup_with_locks(squad, roster_positions, current):
    """`best_lineup_now` for NBA Lock-In, with the lock-in calls made as part
    of the lineup rather than player by player.

    Locking a starter's last game closes his seat for the week: he can no
    longer be benched, and nobody else can score there. So "lock 17 points"
    is not a question of his own remaining games (13.4) but of what the seat
    is worth kept open - a bench guard with three games left may be worth
    21.8 there. Judged alone, the call read "lock McCain" while the optimizer
    benched him for that guard: two instructions that cannot both be followed.

    Each open call is tried both ways against the best lineup that goes with
    it; ties go to locking, a score in hand. Each call then carries `open`,
    the score at which locking and playing on come out even (what the seat is
    worth open, knock-on moves included), and `via`, who takes his seat when
    he is not locked and sits.

    Returns (report, seats, calls): the lineup, the current seats as the
    calls leave them (a starter played on is worth his remaining games), and
    {player id: lock?}.
    """
    open_ids = [s["player"]["id"] for s in current if _open_lock(s.get("player"))]
    if not open_ids:
        return best_lineup_now(squad, roster_positions, current), current, {}

    def score(calls):
        raw, _, _ = _lineup_with_calls(squad, roster_positions, current, calls)
        return round(raw, 2), sum(calls.values())

    if len(open_ids) <= LOCK_EXHAUSTIVE:
        best = max((dict(zip(open_ids, combo))
                    for combo in itertools.product((True, False), repeat=len(open_ids))),
                   key=score)
    else:
        # Start from each call on its own, then flip whatever still gains.
        best = {pid: next(s["player"]["lock"]["lock"] for s in current
                          if s.get("player") and s["player"]["id"] == pid) for pid in open_ids}
        improved = True
        while improved:
            improved = False
            for pid in open_ids:
                flipped = {**best, pid: not best[pid]}
                if score(flipped) > score(best):
                    best, improved = flipped, True

    total, report, seats = _lineup_with_calls(squad, roster_positions, current, best)
    # Who comes in for him, paired as the swap list pairs it. A starter who
    # only changes seats has no one taking his place.
    heirs = {c["out"]["id"]: c["in"]["name"]
             for c in lineup_changes(seats, report["slots"], _week_value) if c["out"]}
    for pid in open_ids:
        flipped, _, _ = _lineup_with_calls(squad, roster_positions, current,
                                           {**best, pid: not best[pid]})
        edge = total - flipped
        player = next(p for p in squad if p["id"] == pid)
        lock = player["lock"]
        # Shared with every copy of him, so badges and issues read the same call.
        lock.update({
            "lock": best[pid],
            "open": round(lock["score"] - edge if best[pid] else lock["score"] + edge, 1),
            "via": heirs.get(pid),
        })
        explain = (player.get("forecast") or {}).get("explain")
        if explain:
            explain[:] = [line for line in explain if not line.startswith("Letztes Spiel")]
            explain.insert(len(explain) - 1, _lock_text(lock))
    return report, seats, best


def _lock_text(lock):
    """One line on a lock-in call, for the forecast's explanation."""
    if lock["lock"]:
        return (f"Letztes Spiel {_fmt1(lock['score'])} ≥ {_fmt1(lock['open'])}, was sein "
                "Platz ohne Lock noch bringt → jetzt einlocken")
    if lock.get("via"):
        return (f"Letztes Spiel {_fmt1(lock['score'])} < {_fmt1(lock['open'])} mit offenem "
                f"Platz → nicht einlocken, {lock['via']} übernimmt")
    return (f"Letztes Spiel {_fmt1(lock['score'])} < {_fmt1(lock['open'])} Restwert "
            "→ nicht einlocken, weiterspielen")


# Below this, "start X instead of Y" is a coin flip between two projections and
# not worth a manager's attention - every league would be flagged every week.
ISSUE_BENCH_GAIN = 1.5
# From here it is worth acting on: roughly the gap between a flex starter and a
# bench body. In between it is a hint, not a problem - grading +1.7 like an
# empty slot put seven of eight leagues under "needs action".
ISSUE_BENCH_GAIN_URGENT = 5.0


# A forecast this far from Sleeper's number is worth a line of explanation.
FORECAST_NOTE_GAP = 1.0


# Ahead or behind by this much in your own matchup, a close call is decided by
# risk instead of by the tenth of a point between two forecasts.
FAVORITE_MARGIN = 10.0

# The same lines for the NBA, scaled by how far a week swings: one locked
# NBA game spreads about 10 points (tools/backtest_nba.py), an NFL week about
# 7, and an NBA lineup has ten starters instead of nine.
LINEUP_THRESHOLDS = {
    "nfl": {"bench": ISSUE_BENCH_GAIN, "bench_urgent": ISSUE_BENCH_GAIN_URGENT,
            "favorite": FAVORITE_MARGIN, "close_call": forecast.CLOSE_CALL},
    "nba": {"bench": 2.0, "bench_urgent": 7.0, "favorite": 15.0, "close_call": 2.0},
}


def _thresholds(weekly):
    return LINEUP_THRESHOLDS.get((weekly or {}).get("sport"), LINEUP_THRESHOLDS["nfl"])


def _spread_of(player):
    if player.get("spread") is not None:
        return player["spread"]
    weeks = list(((player.get("usage") or {}).get("pts_by_week") or {}).values())
    return forecast.spread(player.get("real_pos") or player.get("pos"), weeks)


def close_calls(changes, stance=None, close=forecast.CLOSE_CALL):
    """Recommended swaps whose two forecasts are a coin flip apart - and which
    of the two to take given where you stand in your matchup.

    A favourite needs a floor: the likely win is lost by a bad week, not won
    by a great one, so the steadier player is the one to start. An underdog
    needs the opposite, a ceiling. In between it stays a coin flip. The
    optimal lineup itself is never changed by this - it is advice on the one
    decision the forecast cannot make.
    """
    out = []
    for change in changes:
        a, b = change.get("in"), change.get("out")
        if not (a and b) or abs((a.get("pts_week") or 0) - (b.get("pts_week") or 0)) >= close:
            continue
        # A player on bye or ruled out has no week to be steady or wild in:
        # "take Chase for his ceiling" read that way while Chase was on bye.
        if any(p.get("bye") or not p.get("pts_week") for p in (a, b)):
            continue
        sa, sb = _spread_of(a), _spread_of(b)
        call = {"in": a["name"], "out": b["name"],
                "gap": round(a["pts_week"] - b["pts_week"], 1),
                "spread_in": sa, "spread_out": sb, "pick": None, "advice": None}
        kind = (stance or {}).get("kind")
        if kind in ("favorite", "chopped") and abs(sa - sb) >= 0.5:
            steady = a if sa < sb else b
            call["pick"] = steady["name"]
            reason = ("Chopped: nicht Letzter werden" if kind == "chopped"
                      else f"Favorit ({stance['margin']:+.1f})")
            call["advice"] = (f"{reason} - nimm den sichereren Spieler: {steady['name']} "
                              f"(±{min(sa, sb)} statt ±{max(sa, sb)})")
        elif kind == "underdog" and abs(sa - sb) >= 0.5:
            wild = a if sa > sb else b
            call["pick"] = wild["name"]
            call["advice"] = (f"Außenseiter ({stance['margin']:+.1f}) - du brauchst Potenzial: "
                              f"{wild['name']} (±{max(sa, sb)} statt ±{min(sa, sb)})")
        out.append(call)
    return out


def matchup_stance(league, my_roster, rosters, roster_positions, inputs, my_total, week,
                   margin_line=FAVORITE_MARGIN):
    """Where you stand this week: your best lineup against your opponent's.

    Both through the same forecast. The opponent is credited with his best
    lineup, not the one he has set - a manager who has not set his lineup on
    Friday usually has by Sunday. A chopped league has no opponent: the only
    thing that matters is not being last, so it always plays for the floor.
    """
    if ((league or {}).get("settings") or {}).get("type") == 3:
        return {"kind": "chopped", "margin": None, "opponent": None,
                "my_total": my_total, "opp_total": None}
    matchups = sleeper_api.get_matchups(league["league_id"], week) or []
    mine = next((m for m in matchups if m.get("roster_id") == my_roster.get("roster_id")), None)
    if not mine or mine.get("matchup_id") is None:
        return None
    opp_row = next((m for m in matchups if m.get("matchup_id") == mine["matchup_id"]
                    and m.get("roster_id") != mine.get("roster_id")), None)
    opp_roster = next((r for r in rosters if opp_row and r.get("roster_id") == opp_row["roster_id"]), None)
    if not opp_roster:
        return None
    players, college_data, stats, signals_by_pid, projs, weekly = inputs
    squad = []
    opp_starters = _starter_ids(opp_roster)
    opp_stash = roster_stash(opp_roster)
    for pid in opp_roster.get("players") or []:
        p = players.get(str(pid))
        if p and str(pid) not in opp_stash:
            squad.append(_player_entry(pid, p, stats, college_data, signals_by_pid.get(str(pid)),
                                       None, projs=projs, weekly=weekly,
                                       starting=str(pid) in opp_starters))
    opp_total = best_lineup_with_locks(squad, roster_positions,
                                       current_lineup(opp_roster, roster_positions, squad))[0]["total"]
    users = {u["user_id"]: u.get("display_name") or u.get("username")
             for u in sleeper_api.get_users_in_league(league["league_id"]) or []}
    margin = round(my_total - opp_total, 1)
    kind = ("favorite" if margin >= margin_line
            else "underdog" if margin <= -margin_line else "even")
    return {"kind": kind, "margin": margin, "opponent": users.get(opp_roster.get("owner_id")),
            "my_total": my_total, "opp_total": round(opp_total, 1)}


def lineup_issues(current, gain, limits=None, activations=None):
    """What is wrong with the lineup as it is set in Sleeper right now.

    Graded 3 (scores nothing unless fixed), 2 (likely costs points), 1 (worth
    a look). A player whose game is over is skipped - there is nothing left
    to do about him.
    """
    issues = []
    for seat in current:
        player = seat.get("player")
        if player is None:
            issues.append({"kind": "empty", "severity": 3, "slot": seat["slot"], "player": None})
            continue
        if player.get("locked"):
            continue
        entry = {"slot": seat["slot"], "player": _strip_one(player)}
        severity = ((player.get("injury") or {}).get("severity") or 0)
        if player.get("bye"):
            issues.append({"kind": "bye", "severity": 3, **entry})
        elif severity >= 3:
            issues.append({"kind": "out", "severity": 3, **entry})
        elif severity == 2:
            issues.append({"kind": "doubtful", "severity": 2, **entry})
        elif severity == 1:
            issues.append({"kind": "questionable", "severity": 1, **entry})
        lock = player.get("lock")
        if lock and lock["lock"] and not lock["final"]:
            issues.append({"kind": "lock", "severity": 2, "score": lock["score"],
                           "rest": lock["rest"], "open": lock.get("open", lock["rest"]),
                           **entry})
    limits = limits or LINEUP_THRESHOLDS["nfl"]
    if gain >= limits["bench"]:
        issues.append({"kind": "bench", "slot": None, "player": None, "gain": gain,
                       "severity": 2 if gain >= limits["bench_urgent"] else 1})
    # Never louder than "worth a look": the gain is real, but it costs a drop
    # or a taxi seat, and whether that is worth it is the manager's call.
    for option in activations or []:
        issues.append({"kind": "activation", "severity": 1, "slot": option["slot"],
                       "player": option["player"], "gain": option["gain"],
                       "from": option["from"], "needs_drop": option["needs_drop"]})
    issues.sort(key=lambda i: -i["severity"])
    return issues


def lock_calls(current):
    """Lock-in calls for the starters who just played (NBA, Lock-In mode).

    The game a starter just played can be locked until his next one starts,
    and only from a starting slot - Sleeper does not let a bench player lock.
    Whether he was locked earlier in the week the API does not say, so each
    call holds only if he was not. The calls themselves are made with the
    lineup (`best_lineup_with_locks`): `open` is what his seat is worth if he
    is not locked, `via` who takes it then.
    """
    out = []
    for seat in current:
        player = seat.get("player") or {}
        lock = player.get("lock")
        if not lock or lock["final"]:
            continue
        out.append({"slot": seat["slot"], "id": player["id"], "name": player["name"],
                    "lock": lock["lock"], "score": lock["score"], "rest": lock["rest"],
                    "open": lock.get("open", lock["rest"]), "via": lock.get("via"),
                    "date": lock.get("date")})
    out.sort(key=lambda c: (not c["lock"], -abs(c["score"] - c["open"])))
    return out


def roster_stash(my_roster):
    """Who sits outside the active roster, and where: "taxi" or "ir".

    Sleeper lists these players in `players` too, but neither can be started -
    getting one into the lineup is a roster move first, and usually a drop.
    Treating them as bench bodies is what read "start your taxi rookie" as a
    one-click swap.
    """
    stash = {str(pid): "ir" for pid in (my_roster or {}).get("reserve") or []}
    stash.update({str(pid): "taxi" for pid in (my_roster or {}).get("taxi") or []})
    return stash


def activation_rules(league, my_roster, roster_positions, week):
    """What it takes to bring a taxi or IR player onto the active roster.

    The active roster holds `roster_positions` (starters plus BN); taxi and IR
    are extra seats on top. A full active roster means a drop first. After the
    taxi deadline (`taxi_deadline`, a week; 0 for none) nobody can be moved
    onto the taxi squad any more, so a seat emptied by a promotion stays empty
    for the rest of the season.
    """
    settings = (league or {}).get("settings") or {}
    stash = roster_stash(my_roster)
    active = sum(1 for pid in (my_roster or {}).get("players") or [] if str(pid) not in stash)
    deadline = settings.get("taxi_deadline") or 0
    return {
        "roster_full": active >= len(roster_positions or []),
        "taxi_deadline": deadline or None,
        "taxi_closed": bool(deadline and week and week > deadline),
    }


def activation_options(stashed, pool, roster_positions, current, report, rules, limits=None):
    """Taxi or IR players who would improve this week's lineup, kept apart
    from the swaps.

    A swap is a click in Sleeper; this is a roster decision with a price - a
    drop when the active roster is full, and after the taxi deadline a taxi
    seat that cannot be refilled. It is offered as an option with that price
    attached, never as part of the optimal lineup.
    """
    limits = limits or LINEUP_THRESHOLDS["nfl"]
    out = []
    for player in stashed:
        if player.get("locked"):
            continue
        alt = best_lineup_now(pool + [player], roster_positions, current)
        gain = round(alt["total"] - report["total"], 1)
        if gain < limits["bench"]:
            continue
        # Who he pushes out of the *optimal* lineup - the one the option is
        # added to. Paired against the lineup as set, a league with a dozen
        # pending changes matched him with whoever was left over: a receiver
        # "for Brenton Cox (LB)". Ties no longer move anyone (best_lineup_now),
        # so Hurts, out at zero, is the man he replaces and not a bench body
        # the optimizer had shuffled in.
        swap = next((c for c in lineup_changes(report["slots"], alt["slots"], _week_value)
                     if c["in"]["id"] == player["id"]), None)
        source = player["stash"]
        caveats = []
        if rules["roster_full"]:
            caveats.append("Aktiver Kader ist voll: dafür musst du einen Spieler entlassen.")
        if source == "taxi" and rules["taxi_closed"]:
            caveats.append(f"Taxi-Deadline (W{rules['taxi_deadline']}) ist vorbei: der "
                           "Taxi-Platz bleibt bis Saisonende leer.")
        elif source == "taxi" and rules["taxi_deadline"]:
            caveats.append(f"Bis zur Taxi-Deadline (W{rules['taxi_deadline']}) kannst du "
                           "den freien Taxi-Platz noch neu besetzen.")
        elif source == "taxi":
            caveats.append("Keine Taxi-Deadline: der freie Taxi-Platz lässt sich neu besetzen.")
        out.append({
            "player": _strip_one(player),
            "from": source,
            "gain": gain,
            # The seat the outgoing player holds in the optimal lineup; the
            # newcomer may land elsewhere while the lineup shifts around him.
            # His seat as you set it, if he has one: the optimizer may have
            # swapped two quarterbacks between QB and SUPERFLEX on the way.
            "slot": next((seat["slot"] for seat in current + report["slots"]
                          if swap and swap["out"]
                          and (seat.get("player") or {}).get("id") == swap["out"]["id"]),
                         swap["slot"] if swap else None),
            "out": swap["out"] if swap else None,
            "needs_drop": rules["roster_full"],
            "drop": None,
            # Who starts once he is in: the drop must not be one of them.
            "_starting": {p["id"] for p in (seat["player"] for seat in alt["slots"]) if p},
            "permanent": source == "taxi" and rules["taxi_closed"],
            "caveats": caveats,
        })
    out.sort(key=lambda o: -o["gain"])
    return out


def activation_drop(active, starting):
    """The most expendable active player who is neither protected, nor locked,
    nor in the lineup the activation produces."""
    return next((p for p in sorted(active, key=drop_order)
                 if not p.get("protected") and not p.get("locked")
                 and p["id"] not in starting), None)


def name_activation_drops(activations, my_roster, roster_positions, inputs, league, rosters):
    """The drop that pays for each activation on a full roster.

    "Dafür musst du einen Spieler entlassen" left the decision to the manager
    while the waiver page already had an answer at the top of its drop list -
    a teamless free agent - and the option read as if the starter it pushes
    out of the lineup were the one to go. Same valuation as that list
    (`board_roster`, `drop_order`), minus anyone the activation still starts.
    """
    weekly = inputs[5]
    profile = league_profile(league)
    levels = replacement_levels(
        rosters, inputs[0], inputs[2], inputs[1], inputs[3],
        starter_requirements(roster_positions), league.get("total_rosters") or 12,
        (weekly or {}).get("sport") or "nfl", projs=inputs[4],
        roster_positions=roster_positions, weekly=weekly,
        horizon_weights=profile["horizon_weights"])
    active, _ = board_roster(my_roster, inputs, levels, profile,
                             set(lineup.positions_in_use(roster_positions)))
    for option in activations:
        if not option["needs_drop"]:
            continue
        drop = activation_drop(active, option["_starting"])
        option["drop"] = _strip_one(drop)
        option["caveats"][0] = (
            f"Aktiver Kader ist voll. Drop-Vorschlag: {drop['name']} ({_drop_evidence(drop)}) "
            "- der entbehrlichste Spieler, wie auf der Waiver-Seite."
            if drop else
            "Aktiver Kader ist voll, und jeder Kandidat ist geschützt: wen du dafür "
            "abgibst, entscheide bewusst.")


def _lineup_analysis(my_roster, roster_positions, inputs, league=None, rosters=None):
    """Current lineup, best lineup still possible, and the gap between them.

    Shared by the optimizer page and the cross-league overview, so both give
    the same answer for the same league.
    """
    players, college_data, stats, signals_by_pid, projs, weekly = inputs
    my_starters = _starter_ids(my_roster)
    stash = roster_stash(my_roster)
    # NBA Lock-In: the games the manager marked as locked (`save_lock`).
    locks = (load_locks(league["league_id"], weekly["week"])
             if league and weekly and weekly.get("sport") == "nba" else {})
    squad, stashed = [], []
    for pid in my_roster.get("players") or []:
        p = players.get(str(pid))
        if not p:
            continue
        entry = _player_entry(pid, p, stats, college_data,
                              signals_by_pid.get(str(pid)), None,
                              projs=projs, weekly=weekly,
                              starting=str(pid) in my_starters,
                              lock_date=locks.get(str(pid)))
        if str(pid) in stash:
            entry["stash"] = stash[str(pid)]
            stashed.append(entry)
        else:
            squad.append(entry)

    current = current_lineup(my_roster, roster_positions, squad)
    report, called, _ = best_lineup_with_locks(squad, roster_positions, current)
    activations = activation_options(
        stashed, [p for p in squad if not p.get("locked")], roster_positions, current, report,
        activation_rules(league, my_roster, roster_positions, (weekly or {}).get("week")),
        _thresholds(weekly))
    if league and rosters and any(o["needs_drop"] for o in activations):
        try:
            name_activation_drops(activations, my_roster, roster_positions, inputs,
                                  league, rosters)
        except Exception as e:  # noqa: BLE001 - the option stands without a name
            print(f"Activation drop failed: {e}")
    for option in activations:
        option.pop("_starting", None)
    starters = {s["player"]["id"] for s in report["slots"] if s["player"]}

    slots = []
    for entry in report["slots"]:
        slot, player = entry["slot"], entry["player"]
        accepts = lineup.slot_accepts(slot)
        # Who else could take this slot if the starter is out?
        alternatives = sorted(
            (p for p in squad
             if p["elig"] & accepts and p["id"] not in starters and not p.get("locked")),
            key=lambda p: -_week_value(p),
        )[:3]
        slots.append({
            "slot": slot,
            "accepts": sorted(accepts),
            "player": _strip_one(player),
            "alternatives": _strip(alternatives),
        })

    # A starter who is hurt is the thing you actually need to see here - unless
    # his game is over, and there is nothing left to do about him this week.
    warnings = []
    for entry in report["slots"]:
        player = entry["player"]
        if (player and not player.get("locked")
                and (player.get("injury") or {}).get("severity", 0) >= 1):
            warnings.append({
                "slot": entry["slot"],
                "player": player["name"],
                "injury": player["injury"],
            })

    # Where the forecast parts ways with Sleeper, starters first: the lines to
    # read before trusting a lineup built on them.
    forecast_notes = sorted(
        ({"name": p["name"], "pos": p["pos"], "starting": p["id"] in starters,
          "pts_week": p["pts_week"], "pts_week_base": p["pts_week_base"],
          # NBA: the base is our own week without the injury risk, not
          # Sleeper's number - the model takes Sleeper's per game as it is.
          "base_label": "ohne Ausfall" if p.get("games_week") is not None else "Sleeper",
          "explain": p["forecast"]["explain"]}
         for p in squad
         if p.get("forecast") and not p.get("locked")
         and abs(p["pts_week"] - p["pts_week_base"]) >= FORECAST_NOTE_GAP),
        key=lambda n: (not n["starting"], -abs(n["pts_week"] - n["pts_week_base"])))

    # Against the seats as the lock-in calls leave them: a starter who plays on
    # is benched at his remaining games, not at the night he did not lock.
    changes = lineup_changes(called, report["slots"], _week_value)
    stance = None
    if league and rosters and weekly:
        try:
            stance = matchup_stance(league, my_roster, rosters, roster_positions, inputs,
                                    report["total"], weekly["week"],
                                    _thresholds(weekly)["favorite"])
        except Exception as e:  # noqa: BLE001 - advice, never a failed request
            print(f"Matchup stance failed: {e}")
    current_total = round(
        sum(_week_value(s["player"]) for s in current if s["player"]), 1)
    gain = round(report["total"] - current_total, 1)

    return {
        "week": weekly["week"] if weekly else None,
        "slots": slots,
        # Not "current": the frontend's React compiler reads any `.current`
        # property access as a ref and stops optimizing the component around it.
        "current_slots": [{"slot": s["slot"], "player": _strip_one(s["player"])}
                          for s in current],
        "current_total": current_total,
        "gain": gain,
        "changes": changes,
        "bench": _strip(report["bench"]),
        "total": report["total"],
        "empty": report["empty"],
        "warnings": warnings,
        "forecast_notes": forecast_notes,
        "matchup": stance,
        "close_calls": close_calls(changes, stance, _thresholds(weekly)["close_call"]),
        "issues": lineup_issues(current, gain, _thresholds(weekly), activations),
        "lock_calls": lock_calls(current),
        "activations": activations,
        "stashed": _strip(sorted(stashed, key=lambda p: -_week_value(p))),
        "positions": sorted(lineup.positions_in_use(roster_positions)),
    }


def optimize_lineup_api(username, league_id, sport="nfl"):
    """Best legal starting lineup for this roster, plus what sits behind it."""
    user = sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    user_id = user["user_id"]

    league_info = sleeper_api.get_league(league_id) or {}
    roster_positions = league_info.get("roster_positions") or []
    if not roster_positions:
        return {"error": "Liga nicht gefunden oder ohne Roster-Konfiguration."}
    scoring_settings = league_info.get("scoring_settings") or {}
    num_teams = league_info.get("total_rosters") or 12

    rosters = sleeper_api.get_rosters(league_id)
    if not rosters:
        return {"error": "Keine Roster für diese Liga gefunden."}
    my_roster = _my_roster(rosters, user_id)
    if not my_roster:
        return {"error": "Roster not found"}
    if not my_roster.get("players"):
        return {"error": "Dein Roster in dieser Liga ist leer."}

    result = _lineup_analysis(my_roster, roster_positions,
                              _model_inputs(sport, scoring_settings),
                              league=league_info, rosters=rosters)
    result["league"] = {"name": league_info.get("name"), "teams": num_teams}
    # The page still shows the lineup when the roster is out or on a bye -
    # the banner says it does not count this week.
    result["playoff"] = playoff_standing(league_info, my_roster, sport)
    return result


# A league whose lineups still count: the regular season and the playoffs.
ACTIVE_STATUSES = ("in_season", "post_season")


def _playoff_skip(stand):
    """Why the overview passes over a league in the postseason, or None."""
    if not stand:
        return None
    if not stand["alive"]:
        return "eliminated"
    if not stand["playing"]:
        return "playoff_bye"
    return None


def _league_format(league):
    """What kind of league this is, as far as setting a lineup is concerned.

    Deliberately narrow for now: the waiver strategy per format is its own
    change. Best ball matters here because Sleeper sets those lineups itself.
    """
    settings = league.get("settings") or {}
    return {
        "best_ball": bool(settings.get("best_ball")),
        "type": settings.get("type"),
    }


def forecast_model_api():
    """The forecast model as it runs right now: fitted weights, the backtest
    they came from, and the fixed limits and weather rules. The app's
    explanation page is built from this, so it can never describe a model
    other than the one producing the numbers."""
    return {
        "params": forecast.PARAMS,
        "backtest": forecast.BACKTEST,
        "form_games": forecast.FORM_GAMES,
        "form_without_s": forecast.FORM_WITHOUT_S,
        "limits": {"k_min": forecast.K_MIN, "k_max": forecast.K_MAX,
                   "role_max": forecast.ROLE_MAX, "matchup_max": forecast.MATCHUP_MAX,
                   "matchup_shrink": forecast.MATCHUP_SHRINK,
                   "vegas_weight": forecast.VEGAS_WEIGHT,
                   "close_call": forecast.CLOSE_CALL},
        "weather": {"wind_strong": forecast.WIND_STRONG, "wind_severe": forecast.WIND_SEVERE,
                    "rain_heavy": forecast.RAIN_HEAVY, "effect": forecast.WEATHER_EFFECT},
        "nba": {"params": nba.PARAMS,
                "backtest": ({k: nba.BACKTEST.get(k) for k in ("season", "split_week", "game", "week")}
                             if nba.BACKTEST else None),
                "season_weeks": nba.SEASON_WEEKS,
                "next_game_dnp": {str(k): v for k, v in nba.NEXT_GAME_DNP.items()},
                "out_later_dnp": nba.OUT_LATER_DNP,
                "thresholds": LINEUP_THRESHOLDS["nba"]},
    }


def lineup_overview_api(username, sport="nfl"):
    """The lineup check for every league the user is in this season.

    One pass over all leagues, sharing everything that does not depend on a
    league's scoring: the player database, college profiles and the signal
    layer (which makes live trending requests) are built once, and leagues
    with identical scoring share their projections too.
    """
    user = sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    user_id = user["user_id"]
    season = current_season(sport)
    leagues = sleeper_api.get_leagues(user_id, sport, season) or []

    base = _model_base(sport)
    by_scoring = {}
    week = None
    out = []
    for league in leagues:
        entry = {
            "league_id": league.get("league_id"),
            "name": league.get("name"),
            "teams": league.get("total_rosters"),
            "format": _league_format(league),
            "skipped": None,
            "severity": 0,
        }
        out.append(entry)
        if league.get("status") not in ACTIVE_STATUSES:
            entry["skipped"] = "not_in_season"
            continue
        rosters = sleeper_api.get_rosters(league["league_id"]) or []
        my_roster = _my_roster(rosters, user_id)
        if not my_roster or not my_roster.get("players"):
            entry["skipped"] = "no_roster"
            continue
        # Only leagues the user is still playing in, for the title or in the
        # toilet bowl; one that is out is done for the season.
        entry["playoff"] = playoff_standing(league, my_roster, sport)
        entry["skipped"] = _playoff_skip(entry["playoff"])
        if entry["skipped"]:
            continue
        if entry["format"]["best_ball"]:
            entry["skipped"] = "best_ball"
            continue

        scoring = league.get("scoring_settings") or {}
        key = json.dumps(scoring, sort_keys=True)
        if key not in by_scoring:
            by_scoring[key] = _model_inputs(sport, scoring, base)
        analysis = _lineup_analysis(my_roster, league.get("roster_positions") or [],
                                    by_scoring[key], league=league, rosters=rosters)
        week = week or analysis["week"]
        entry.update(_overview_fields(analysis))

    out.sort(key=_overview_order)
    return {"username": username, "sport": sport, "season": season, "week": week,
            "leagues": out}


def _overview_fields(analysis):
    """What the overview keeps of one league's lineup analysis."""
    return {
        "issues": analysis["issues"],
        "lock_calls": analysis["lock_calls"],
        "activations": analysis["activations"],
        "changes": analysis["changes"],
        "forecast_notes": analysis["forecast_notes"],
        "close_calls": analysis["close_calls"],
        "matchup": analysis["matchup"],
        "current_total": analysis["current_total"],
        "total": analysis["total"],
        "gain": analysis["gain"],
        "severity": max((i["severity"] for i in analysis["issues"]), default=0),
    }


def _overview_order(entry):
    """Leagues that need something first, the biggest gain first among them."""
    return (entry["skipped"] is not None, -entry["severity"],
            -(entry.get("gain") or 0), entry["name"] or "")


WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def _waiver_schedule(settings):
    """When claims run in this league, as Sleeper's settings say.

    `waiver_day_of_week` counts from Monday (2 is Sleeper's default
    Wednesday). With daily waivers on, claims also run every day.
    """
    kind = "faab" if settings.get("waiver_type") == 2 else "priority"
    day = settings.get("waiver_day_of_week")
    return {
        "kind": kind,
        "day": WEEKDAYS[day] if isinstance(day, int) and 0 <= day < 7 else None,
        "daily": bool(settings.get("daily_waivers")),
        "clear_days": settings.get("waiver_clear_days"),
    }


def _move_summary(rec):
    add, drop = rec["add"], rec["drop"]

    def side(p):
        if p is None:
            return None
        return {"id": p["id"], "name": p["name"], "pos": p["pos"], "team": p["team"],
                "per_week": round((p.get("pts") or 0) / (p.get("pace_weeks") or PACE_UNIT[0]), 1)
                if p.get("pts_season") is not None else None,
                "pts_week": p.get("pts_week"),
                "injury": p.get("injury")}

    return {"kind": rec["kind"], "add": side(add), "drop": side(drop),
            "reason": rec["reason"], "faab": rec.get("faab"),
            "lineup_gain": (rec.get("balance") or {}).get("lineup_gain"),
            "edge_gain": (rec.get("balance") or {}).get("edge_gain"),
            "edge_unit": (rec.get("balance") or {}).get("edge_unit"),
            # Week fixes: whose seat it fills.
            "out": side(rec.get("out")), "slot": rec.get("slot")}


def waiver_overview_api(username, sport="nfl"):
    """The waiver plan for every league the user is in this season.

    One pass, sharing what does not depend on a league's scoring - the same
    economy as the lineup check. Leagues with a move that improves the
    starting lineup come first; depth-only leagues after them.
    """
    user = sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    season = current_season(sport)
    leagues = sleeper_api.get_leagues(user["user_id"], sport, season) or []
    base = _model_base(sport)
    by_scoring = {}
    out = []
    for league in leagues:
        settings = league.get("settings") or {}
        entry = {"league_id": league.get("league_id"), "name": league.get("name"),
                 "profile": {"key": league_profile(league)["key"],
                             "label": league_profile(league)["label"]},
                 "schedule": _waiver_schedule(settings), "skipped": None,
                 "moves": [], "lineup_moves": 0}
        out.append(entry)
        if league.get("status") not in ACTIVE_STATUSES:
            entry["skipped"] = "not_in_season"
            continue
        rosters = sleeper_api.get_rosters(league["league_id"]) or []
        stand = playoff_standing(league, _my_roster(rosters, user["user_id"]), sport)
        entry["playoff"] = stand
        # A bye is no reason to skip waivers: the pickup is for next week.
        if stand and not stand["alive"]:
            entry["skipped"] = "eliminated"
            continue
        scoring = league.get("scoring_settings") or {}
        key = json.dumps(scoring, sort_keys=True)
        if key not in by_scoring:
            by_scoring[key] = _model_inputs(sport, scoring, base)
        result = analyze_waivers_api(username, league["league_id"], sport, user=user,
                                     league_info=league, inputs=by_scoring[key],
                                     rosters=rosters or None, stand=stand)
        if "error" in result:
            # A roster that is really gone is not the same as one that did
            # not load; the page says which.
            gone = result["error"] in ("Roster not found", "Dein Roster in dieser Liga ist leer.")
            entry["skipped"] = "no_roster" if gone else "error"
            entry["error"] = None if gone else result["error"]
            continue
        moves = [_move_summary(r) for r in result["smart_recommendations"]]
        entry.update({
            "moves": moves,
            "week_fixes": [_move_summary(r) for r in result.get("week_fixes") or []],
            "lineup_moves": sum(1 for m in moves if m["kind"] == "lineup"),
            "moves_note": result.get("moves_note"),
            "faab": result["faab"],
            "needs": [{"pos": n["pos"], "severity": n["severity"], "label": n.get("label")}
                      for n in result["roster_needs"] if n["severity"] >= 2],
        })
    out.sort(key=lambda e: (e["skipped"] is not None, not e.get("week_fixes"),
                            -e["lineup_moves"], -len(e["moves"]), e["name"] or ""))
    return {"leagues": out}


def update_sleeper_data_api(sport="nfl", college_batch=25):
    """Refreshes the local player/stats snapshot.

    Writes through `_write_data`, which lands in a writable directory and
    mirrors to Cloud Storage. The previous version wrote directly into the
    function's own package directory, which is read-only on Cloud Run, so this
    endpoint could only ever return a 500 in production.
    """
    updated = []
    errors = []

    players = sleeper_api.get_all_players(sport)
    if players:
        _write_data(players_file(sport), players)
        updated.append(f"{len(players)} Spieler")
    else:
        errors.append("Spielerdaten konnten nicht geladen werden")

    state = sleeper_api.get_state(sport) or {}
    try:
        current_year = int(state.get("league_season") or state.get("season"))
    except (TypeError, ValueError):
        current_year = 2026

    for year in [current_year - 2, current_year - 1, current_year]:
        stats = sleeper_api.get_stats(sport, year)
        if stats:
            _write_data(stats_file(sport, year), stats)
            updated.append(f"Stats {year}")
        else:
            errors.append(f"Stats {year}")

    # Projections carry the entire forward-looking half of the model, and they
    # move as depth charts and injuries move — so they are refreshed on the same
    # daily cadence as the rest, not fetched once and left to rot.
    season_projections = projections.fetch_season_projections(sport, str(current_year))
    if season_projections:
        _write_data(projections_file(sport, str(current_year)), season_projections)
        updated.append(f"{len(season_projections)} Projections")
    else:
        errors.append("Projections")

    # The weekly window moves every Tuesday and its projections move with every
    # injury report, so it is refetched on every run rather than topped up.
    if sport == "nba":
        # The NBA's week is read off the schedule, so it is stored first.
        schedule = sleeper_api.get_schedule(sport, str(current_year))
        if schedule:
            _write_data(schedule_file(sport, str(current_year)), schedule)
            updated.append(f"Spielplan {len(schedule)} Spiele")
        else:
            errors.append("Spielplan")
    week = current_week(sport)
    if week:
        window = fetch_week_window(sport, str(current_year), week)
        if window["weeks"]:
            _write_data(week_projections_file(sport, str(current_year)), window)
            first, last = min(window["weeks"], key=int), max(window["weeks"], key=int)
            updated.append(f"Wochenprojektionen W{first}-W{last}")
        else:
            errors.append("Wochenprojektionen")
        if sport == "nba":
            # What the lock-in calls of the morning after are made on.
            games = projections.fetch_week_games(sport, str(current_year), week,
                                                 base=projections.STATS_URL)
            if games is not None:
                _write_data(current_games_file(sport, str(current_year)),
                            {"week": week, "fetched_at": int(time.time()), "games": games})
                updated.append(f"Box-Scores W{week}")
            else:
                errors.append("Box-Scores")
        schedule = sleeper_api.get_schedule(sport, str(current_year)) if sport == "nfl" else None
        if schedule:
            context = gameday.fetch_context(schedule, week)
            # A failed fetch returns roofs only. Keep the last good forecast
            # for the week rather than overwrite it with nothing.
            stored = load_json(gameday_file(sport, str(current_year), week)) or {}
            outdoor = lambda wx: sum(1 for v in (wx or {}).values() if not v.get("dome"))
            if outdoor(context["weather"]) < outdoor(stored.get("weather")):
                context["weather"] = stored["weather"]
            if not context["odds"] and stored.get("odds"):
                context["odds"] = stored["odds"]
            _write_data(gameday_file(sport, str(current_year), week), context)
            bits = [f"Wetter {len(context['weather'])} Teams"]
            bits.append(f"Vegas {len(context['odds'])} Teams" if context["odds"]
                        else "keine Vegas-Linien (ODDS_API_KEY fehlt?)")
            updated.append(", ".join(bits))
        if sport == "nfl" and week >= 2:
            filename = week_stats_file(sport, str(current_year))
            played = fetch_played_weeks(sport, str(current_year), week, load_json(filename))
            if played["weeks"]:
                _write_data(filename, played)
                updated.append(f"Spielstatistiken W1-W{week - 1}")
            else:
                errors.append("Spielstatistiken")

    # College profiles are only relevant for the NFL rookie model, and each one
    # costs an ESPN round trip - so they are topped up in batches.
    fetched = 0
    if sport == "nfl" and players:
        college_data = load_college_stats() or {}
        now = time.time()
        pending = []
        for pid, p in players.items():
            if not _college_due(college_data.get(str(pid)), now):
                continue
            if p.get("years_exp") == 0 and p.get("status") == "Active":
                pos = p.get("position")
                rank = p.get("search_rank") or 99999
                if (pos in ['QB', 'RB', 'WR', 'TE'] and rank <= 800) or pos in IDP_POSITIONS:
                    pending.append((pid, p))
        # Never-searched players first, re-checks after them.
        pending.sort(key=lambda item: str(item[0]) in college_data)

        failures = 0
        for pid, p in pending[:college_batch]:
            name = f"{p.get('first_name')} {p.get('last_name')}"
            try:
                c_stats = fetch_espn_college_stats(name)
            except EspnUnavailable as e:
                failures += 1
                print(f"ESPN unavailable for {name}: {e}")
                if failures >= ESPN_MAX_FAILURES:
                    errors.append("ESPN nicht erreichbar")
                    break
                continue  # nothing stored: asked again next run
            failures = 0
            # A real miss is remembered, with the date, so it is not asked
            # every run but is asked again in a month.
            college_data[str(pid)] = c_stats or {"_not_found": True, "_checked": int(now)}
            fetched += 1

        if fetched:
            _write_data("college_stats.json", college_data)
            updated.append(f"{fetched} College-Profile")

    if errors and not updated:
        return {"status": "error", "message": "Update fehlgeschlagen: " + ", ".join(errors)}

    message = "Aktualisiert: " + ", ".join(updated)
    if errors:
        message += " — fehlgeschlagen: " + ", ".join(errors)
    return {"status": "success", "message": message, "storage": _bucket() is not None}


_USERNAME_OK = set("abcdefghijklmnopqrstuvwxyz0123456789_")


def overview_file(sport, username):
    name = (username or "").strip().lower()
    if not name or not set(name) <= _USERNAME_OK:
        return None
    return f"overview_{sport}_{name}.json"


def build_overview_snapshot(username, sport="nfl"):
    """Compute the cross-league overview and store it for the page to read.

    The overview is a snapshot, not a live view: nine leagues through the
    full model is far too slow for a page load, and the answer only changes
    when projections and injury reports do - which is what the scheduled
    refresh picks up.
    """
    filename = overview_file(sport, username)
    if not filename:
        return {"status": "error", "message": f"Ungültiger Username: {username!r}"}
    started = time.time()
    lineup_part = lineup_overview_api(username, sport)
    if "error" in lineup_part:
        return {"status": "error", "message": lineup_part["error"]}
    snapshot = {
        "username": username,
        "sport": sport,
        "season": lineup_part["season"],
        "week": lineup_part["week"],
        "generated_at": int(time.time()),
        "lineup": {"leagues": lineup_part["leagues"]},
    }
    # The waiver half fails on its own: a lineup check without it is still
    # worth storing.
    try:
        waiver_part = waiver_overview_api(username, sport)
        if "error" not in waiver_part:
            snapshot["waivers"] = waiver_part
    except Exception as e:  # noqa: BLE001
        print(f"Waiver overview failed: {e}")
    _write_data(filename, snapshot)
    return {"status": "success",
            "message": f"Übersicht {username}: {len(lineup_part['leagues'])} Ligen "
                       f"in {time.time() - started:.0f}s"}


_SNAPSHOT_CACHE = {}
_SNAPSHOT_TTL = 120


def load_overview_snapshot(username, sport="nfl"):
    """The stored overview, read fresh from Cloud Storage.

    Not through `load_json`: that pulls a file from the bucket once per
    container and serves the local copy from then on, which is fine for data
    refreshed daily and wrong for a snapshot that is rebuilt three times a day
    in a different container. Locally, without a bucket, the file on disk is
    the snapshot.
    """
    filename = overview_file(sport, username)
    if not filename:
        return None
    hit = _SNAPSHOT_CACHE.get(filename)
    if hit and time.time() - hit[0] < _SNAPSHOT_TTL:
        return hit[1]

    data = _read_fresh(filename)
    if data is not None:
        _SNAPSHOT_CACHE[filename] = (time.time(), data)
    return data


def _read_fresh(filename):
    """A data file as Cloud Storage has it right now, or None.

    Not through `load_json`, which keeps the first copy a container pulled.
    Locally, without a bucket, the file on disk is the one.
    """
    bucket = _bucket()
    if bucket:
        try:
            blob = bucket.blob(f"data/{filename}")
            if blob.exists():
                return json.loads(blob.download_as_bytes())
        except Exception as e:
            print(f"Fresh read failed for {filename}: {e}")
    path = os.path.join(CACHE_DIR, filename)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return None


# ---- NBA Lock-In: locks the manager marked ----------------------------------
#
# Sleeper's API does not say who is locked (`_nba_week_fields`), so the
# manager marks it in the app: per league, the game of each player he locked
# this week. A week's marks are dropped when the next week starts.

def locks_file(league_id):
    league_id = str(league_id or "")
    return f"locks_nba_{league_id}.json" if league_id.isdigit() else None


def load_locks(league_id, week):
    """{pid: date of the locked game} for this league and week."""
    filename = locks_file(league_id)
    data = (_read_fresh(filename) if filename else None) or {}
    return dict(data.get("locks") or {}) if data.get("week") == week else {}


def save_lock(league_id, week, pid, date):
    """Mark `pid` as locked on the game of `date`, or unmark him (date None)."""
    filename = locks_file(league_id)
    locks = load_locks(league_id, week)
    if date:
        locks[str(pid)] = date
    else:
        locks.pop(str(pid), None)
    _write_data(filename, {"week": week, "locks": locks})
    return locks


def set_lock_api(username, league_id, player_id, date):
    """Mark a starter's game as locked (or unmark it) and answer with the
    lineup as it now stands. The stored overview gets the same league
    recomputed, so it does not keep calling a swap for him until its next
    scheduled run."""
    player_id = str(player_id or "")
    if not locks_file(league_id) or not player_id.isalnum():
        return {"error": "Ungültige Liga oder Spieler."}
    if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date)):
        return {"error": "Ungültiges Datum."}
    user = sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    rosters = sleeper_api.get_rosters(league_id) or []
    my_roster = next((r for r in rosters if r.get("owner_id") == user["user_id"]), None)
    if not my_roster or player_id not in {str(p) for p in my_roster.get("players") or []}:
        return {"error": "Der Spieler ist nicht in deinem Kader."}
    week = current_week("nba")
    if week is None:
        return {"error": "Gerade läuft keine NBA-Woche."}
    save_lock(league_id, week, player_id, date or None)

    result = optimize_lineup_api(username, league_id, "nba")
    if "error" not in result:
        _patch_overview(username, "nba", league_id, result)
    return result


def _patch_overview(username, sport, league_id, analysis):
    """Replace one league's lineup part of the stored overview."""
    filename = overview_file(sport, username)
    snapshot = load_overview_snapshot(username, sport) if filename else None
    leagues = ((snapshot or {}).get("lineup") or {}).get("leagues") or []
    entry = next((e for e in leagues if str(e.get("league_id")) == str(league_id)), None)
    if not entry or entry.get("skipped"):
        return
    entry.update(_overview_fields(analysis))
    leagues.sort(key=_overview_order)
    _write_data(filename, snapshot)
    _SNAPSHOT_CACHE[filename] = (time.time(), snapshot)


def get_user_drafts_api(username, sport="nfl", season="2026", seasons=None):
    user = sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    user_id = user["user_id"]
    
    if season == "all":
        all_drafts = []
        seen_dids = set()
        for yr in (seasons or ["2026", "2025", "2024"]):
            res = sleeper_api.get_drafts_for_user(user_id, sport, yr) or []
            for d in res:
                if d.get("draft_id") not in seen_dids:
                    seen_dids.add(d.get("draft_id"))
                    all_drafts.append(d)
        drafts = all_drafts
    else:
        drafts = sleeper_api.get_drafts_for_user(user_id, sport, season) or []
        
    if not drafts: return []
    
    result = []
    for d in drafts:
        result.append({
            "draft_id": d["draft_id"],
            "name": d.get("metadata", {}).get("name", "Unnamed Draft"),
            "status": d.get("status"),
            "league_id": d.get("league_id")
        })
    return result


# How many players the draft board carries. Thirty was fine as one long list
# and is not enough once the list can be filtered by position.
DRAFT_BOARD_SIZE = 60
DRAFT_BOARD_PER_POS = 10


def _draft_board(available, league_positions):
    """The best players overall, topped up so every position is worth filtering.

    Two passes on purpose. The head of the board has to be honest - the best
    picks, in order, whatever they play - so nothing is thinned out of it. But
    a filter that answers "SG" with two names is worse than no filter, and on
    an NBA board that is exactly what happens: Sleeper lists SG first for
    almost nobody, so a per-primary-position quota starves the very position a
    user goes looking for. The second pass therefore tops up by *eligibility*,
    which is the same key the filter uses.
    """
    board = available[:DRAFT_BOARD_SIZE]
    picked = {p["id"] for p in board}

    for pos in sorted(league_positions):
        have = sum(1 for p in board if pos in p["elig"])
        if have >= DRAFT_BOARD_PER_POS:
            continue
        for p in available:
            if have >= DRAFT_BOARD_PER_POS:
                break
            if p["id"] in picked or pos not in p["elig"]:
                continue
            picked.add(p["id"])
            board.append(p)
            have += 1

    board.sort(key=lambda p: -p["edge"])
    return board


def _edge_phrase(edge, pos, bar, unit="DVS"):
    """State a distance from replacement level in a direction that reads right.

    Late in a draft almost everything left is below the bar, and "-232 DVS über
    Ersatzniveau" is not a sentence.
    """
    if edge >= 0:
        return f"{_signed(edge)} {unit} über dem {pos}-Ersatzniveau ({bar:.0f})"
    return (f"{abs(edge):.0f} {unit} unter dem {pos}-Ersatzniveau ({bar:.0f}) — "
            f"mehr gibt das Board auf der Position nicht mehr her")


def _draft_recommendations(available, needs, levels):
    """Four picks, four different questions - each answered by its own number.

    The old set answered one question three times. "Best Player Available" and
    "Best Trade Asset" both ranked raw DVS, so the second card was usually the
    runner-up of the first; and "Best Team Fit" searched by `canonical_pos`,
    which is only a player's *first* fantasy position, so on a roster short at
    SG it skipped every SG-eligible forward on the board - Sleeper lists SG
    first for almost nobody - and landed on a fringe name a thousand DVS below
    it.

    All four now read off the same board and never repeat a player:

    - value, as dynasty edge over what the league replaces the position with
    - need, the best dynasty value at the position with the loudest hole
    - now, projected points over that position's starting bar this season
    - market, the trade value the asset would fetch
    """
    if not available:
        return []

    recs = []
    taken = set()

    def add(kind, title, player, reason):
        if not player or player["id"] in taken:
            return
        taken.add(player["id"])
        recs.append({"type": kind, "title": title, "player": player,
                     "reason": reason})

    def first(seq):
        return next((p for p in seq if p["id"] not in taken), None)

    bpa = first(sorted(available, key=lambda p: -p["edge"]))
    if bpa:
        add("bpa", "Best Player Available", bpa,
            f"Stärkstes Asset am Board: {bpa['dvs']} DVS, "
            f"{_edge_phrase(bpa['edge'], bpa['edge_pos'], bpa['replacement'])}. "
            f"Reiner Value-Pick, unabhängig von deinem Bedarf.")

    # Needs arrive sorted by severity, so the first one the board can still
    # serve is the loudest hole a pick could close.
    for need in needs or []:
        pos = need["pos"]
        fit = first(sorted((p for p in available if pos in p["elig"]),
                           key=lambda p: -p["dvs"]))
        if not fit:
            continue
        bar = ((levels or {}).get(pos) or {}).get("dvs") or 0
        # A position the lineup already covers is thin, not open. Calling it
        # "deine lauteste Lücke" over a full starting lineup is the kind of
        # overstatement that makes the whole card read as guesswork.
        lead = "Deine dünnste Position ist" if need.get("covered") else "Deine lauteste Lücke ist"
        add("fit", f"Bester {pos} für deinen Bedarf", fit,
            f"{lead} {pos} — {need['label']}. "
            f"{fit['name']} ist dort der beste verfügbare Spieler: "
            f"{_edge_phrase(round(fit['dvs'] - bar, 1), pos, bar)}.")
        break

    now = first(sorted(available, key=lambda p: -p["pts_edge"]))
    if now:
        bar = ((levels or {}).get(now["edge_pos"]) or {}).get("pts") or 0
        add("now", "Bester Sofort-Starter", now,
            f"Größter Gewinn für die kommende Saison: {now['pts']} projizierte "
            f"Punkte, "
            f"{_edge_phrase(now['pts_edge'], now['edge_pos'], bar, 'Punkte')}.")

    trade = first(sorted(available, key=lambda p: -p["trade_value"]))
    if trade:
        add("trade", "Best Trade Asset", trade,
            f"Marktwert statt Startelf: Trade Value {trade['trade_value']} — "
            f"{trade['name']} ist die Währung, mit der du später nachlegst.")

    return recs


def analyze_draft_api(username, draft_id, sport="nfl"):
    user = sleeper_api.get_user(username)
    if not user:
        return {"error": "User not found"}
    user_id = user["user_id"]

    draft = sleeper_api.get_draft(draft_id)
    if not draft:
        return {"error": "Draft not found"}

    settings = draft.get("settings") or {}
    metadata = draft.get("metadata") or {}
    draft_order = draft.get("draft_order") or {}
    league_id = draft.get("league_id")

    user_slot = draft_order.get(user_id)
    # Sleeper player_type: 0 = everyone, 1 = rookies only, 2 = veterans only.
    # Only the rookie case was handled before, so veteran drafts offered rookies
    # and all-player drafts offered the entire league's rosters.
    player_type = settings.get("player_type") or 0
    is_rookie_draft = player_type == 1

    picks = sleeper_api.get_draft_picks(draft_id)
    picked_player_ids = set()
    last_pick = None
    if picks:
        last_pick = picks[-1]
        for p in picks:
            pid = p.get("player_id")
            if pid is not None:
                picked_player_ids.add(str(pid))

    roster_positions = []
    scoring_settings = {}
    is_idp = False
    my_roster = None
    rosters = []
    num_teams = settings.get("teams") or 12
    rostered_ids = set()

    if league_id:
        league_info = sleeper_api.get_league(league_id) or {}
        roster_positions = league_info.get("roster_positions") or []
        scoring_settings = league_info.get("scoring_settings") or {}
        num_teams = league_info.get("total_rosters") or num_teams
        is_idp = any(pos in roster_positions for pos in ['LB', 'DB', 'DL', 'IDP_FLEX'])

        rosters = sleeper_api.get_rosters(league_id) or []
        my_roster = next((r for r in rosters if r.get("owner_id") == user_id), None)
        # Players already on a roster in this league are not available, no matter
        # what the draft's own pick list says.
        for r in rosters:
            for pid in (r.get("players") or []):
                rostered_ids.add(str(pid))

    players, college_data, stats, signals_by_pid, projs, weekly = _model_inputs(sport, scoring_settings)

    req = starter_requirements(roster_positions)
    levels = replacement_levels(rosters, players, stats, college_data,
                                signals_by_pid, req, num_teams, sport, projs=projs,
                                roster_positions=roster_positions)

    # During a startup draft Sleeper leaves the rosters empty until it finishes,
    # so the picks made so far are the only picture of the team. Combine both:
    # in a rookie draft the user has an existing roster *and* fresh picks.
    my_player_ids = list((my_roster or {}).get("players") or [])
    for p in (picks or []):
        if p.get("picked_by") == user_id and p.get("player_id"):
            pid = str(p["player_id"])
            if pid not in my_player_ids:
                my_player_ids.append(pid)

    needs = []
    my_squad = []
    if my_player_ids:
        for pid in my_player_ids:
            p = players.get(str(pid))
            if not p:
                continue
            my_squad.append(_player_entry(pid, p, stats, college_data,
                                          signals_by_pid.get(str(pid)), levels, projs=projs))
        needs = roster_needs(my_squad, roster_positions, levels)

    is_superflex = roster_positions.count('SUPER_FLEX') > 0
    # A mock draft, or a league that no longer exists, gives us no roster config.
    # Fall back to the sport's standard positions instead of an empty board.
    league_positions = set(lineup.positions_in_use(roster_positions))
    if not league_positions:
        league_positions = set(offensive_positions(sport))
        if sport == "nfl":
            league_positions |= {"DL", "LB", "DB"}

    available = []
    for pid, p in players.items():
        if pid in picked_player_ids or pid in rostered_ids:
            continue
        if not is_rosterable(p, sport):
            continue

        years_exp = p.get("years_exp") or 0
        if is_rookie_draft and years_exp > 0:
            continue
        if player_type == 2 and years_exp == 0:
            continue

        # Eligible for a slot this league actually starts (fantasy_positions,
        # so a cornerback matches a DB slot).
        if not (lineup.player_positions(p) & league_positions):
            continue

        p_stats = stats.get(str(pid), {})
        sig = signals_by_pid.get(str(pid))
        proj = projs.get(str(pid))
        rvs = calculate_rvs(p, p_stats, sig, proj)
        dvs = calculate_dvs(p, p_stats, college_data, sig, proj)
        pts = expected_points(p, p_stats, sig, proj)
        pos = canonical_pos(p, league_positions)

        trade_value = dvs
        try:
            age = int(p.get("age") or 25)
        except (ValueError, TypeError):
            age = 25

        if is_superflex and pos == "QB":
            trade_value *= 1.5   # Superflex makes QBs the scarcest asset there is
        if pos == "WR" and age <= 23:
            trade_value *= 1.2
        if pos == "RB" and age >= 27:
            trade_value *= 0.7

        elig = sorted(lineup.player_positions(p) & league_positions)
        dvs_edge, edge_pos = _best_edge(dvs, elig, levels, "dvs")
        pts_edge, _ = _best_edge(pts, elig, levels, "pts")

        available.append({
            "id": pid,
            "name": f"{p.get('first_name')} {p.get('last_name')}",
            "pos": pos,
            "elig": elig,
            "team": p.get("team") or "FA",
            "age": age,
            "status": p.get("status") or "Active",
            "rvs": rvs,
            "dvs": dvs,
            "pts": pts,
            "proj": proj,
            # Value above what this league can replace the position with. Raw
            # DVS is not comparable across positions - in an IDP league the DB
            # pool scores high across the board - so the board is ranked on the
            # edge and the raw numbers stay visible next to it.
            "edge": dvs_edge,
            "edge_pos": edge_pos,
            "pts_edge": pts_edge,
            "replacement": round((levels.get(edge_pos) or {}).get("dvs") or 0, 1),
            "trade_value": round(trade_value, 1),
            "is_rookie": years_exp == 0,
            "signals": sig["labels"] if sig else [],
            "injury": sig["injury"] if sig else None,
        })

    available.sort(key=lambda x: -x["edge"])

    top_recs = _draft_recommendations(available, needs, levels)

    board = _draft_board(available, league_positions)

    return {
        "metadata": {
            "name": metadata.get("name", "Unnamed Draft"),
            "status": draft.get("status"),
            "user_slot": user_slot,
            "is_rookie_draft": is_rookie_draft,
            "player_type": player_type,
            "teams": settings.get("teams"),
            "rounds": settings.get("rounds"),
        },
        "last_pick": last_pick,
        "roster_needs": needs,
        "top_recommendations": top_recs,
        "best_available": board,
        "positions": sorted(league_positions),
    }
