"""ZenStats: NBA and NFL data, availability, team stats, and PWA."""

import json
import logging
import math
import mimetypes
import os
import re
import unicodedata

from datetime import date, datetime
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from pathlib import Path
from urllib.parse import parse_qs, urlencode
from zoneinfo import ZoneInfo

import psycopg

from matchup_ranks import matchup_ranks
from injury_history import load_injury_history


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"


def database():
    return psycopg.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=5,
        sslmode="require",
    )


def respond(
    start,
    data,
    status="200 OK",
    content_type="application/json; charset=utf-8",
):
    body = (
        data
        if isinstance(data, bytes)
        else json.dumps(data, default=str).encode()
    )

    start(status, [
        ("Content-Type", content_type),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"),
    ])

    return [body]


def season_bounds(day):
    year = day.year if day.month >= 10 else day.year - 1

    return (
        date(year, 10, 1),
        date(year + 1, 7, 1),
    )


def summarize_teams(rows):
    averages = (
        ("rebounds", "own", "rebounds"),
        ("rebounds_allowed", "opponent", "rebounds"),
        ("assists", "own", "assists"),
        ("assists_allowed", "opponent", "assists"),
        ("turnovers", "own", "turnovers"),
        ("turnovers_forced", "opponent", "turnovers"),
        ("threes_made", "own", "threes_made"),
        ("threes_allowed", "opponent", "threes_made"),
    )

    shooting = (
        (
            "fg_pct",
            "own",
            "field_goals_made",
            "field_goals_attempted",
        ),
        (
            "fg_pct_allowed",
            "opponent",
            "field_goals_made",
            "field_goals_attempted",
        ),
        (
            "three_pct",
            "own",
            "threes_made",
            "threes_attempted",
        ),
        (
            "three_pct_allowed",
            "opponent",
            "threes_made",
            "threes_attempted",
        ),
        (
            "ft_pct",
            "own",
            "free_throws_made",
            "free_throws_attempted",
        ),
        (
            "ft_pct_allowed",
            "opponent",
            "free_throws_made",
            "free_throws_attempted",
        ),
    )

    grouped = {}

    for (
        team_id,
        name,
        abbreviation,
        scored,
        allowed,
        own,
        opponent,
    ) in rows:
        if (
            scored is None
            or allowed is None
            or scored == allowed
        ):
            continue

        if team_id not in grouped:
            grouped[team_id] = {
                "id": team_id,
                "name": name,
                "team": abbreviation,
                "games": 0,
                "wins": 0,
                "losses": 0,
                "_points": [],
                "_points_allowed": [],
                "_averages": {
                    key: []
                    for key, _, _ in averages
                },
                "_shooting": {
                    key: []
                    for key, _, _, _ in shooting
                },
            }

        item = grouped[team_id]

        sources = {
            "own": own or {},
            "opponent": opponent or {},
        }

        item["games"] += 1
        item["wins" if scored > allowed else "losses"] += 1
        item["_points"].append(float(scored))
        item["_points_allowed"].append(float(allowed))

        for key, side, field in averages:
            value = sources[side].get(field)

            if value is not None:
                item["_averages"][key].append(float(value))

        for key, side, made, attempted in shooting:
            source = sources[side]

            if (
                source.get(made) is not None
                and source.get(attempted) is not None
            ):
                item["_shooting"][key].append((
                    float(source[made]),
                    float(source[attempted]),
                ))

    for item in grouped.values():
        item["metric_games"] = {}

        for key in ("points", "points_allowed"):
            values = item.pop("_" + key)

            item[key] = (
                sum(values) / len(values)
                if values
                else None
            )

            item["metric_games"][key] = len(values)

        for key, values in item.pop("_averages").items():
            item[key] = (
                sum(values) / len(values)
                if values
                else None
            )

            item["metric_games"][key] = len(values)

        for key, values in item.pop("_shooting").items():
            attempts = sum(
                attempted
                for _, attempted in values
            )

            item[key] = (
                100 * sum(made for made, _ in values) / attempts
                if attempts
                else None
            )

            item["metric_games"][key] = len(values)

        item["box_games"] = (
            item["metric_games"]["rebounds"]
        )

        item["opponent_box_games"] = (
            item["metric_games"]["rebounds_allowed"]
        )

        item["threes_allowed_games"] = (
            item["metric_games"]["threes_allowed"]
        )

    return grouped


def team_stats(cur, first, last, day):
    cur.execute(
        """
        WITH sides AS (
            SELECT
                id,
                home_team_id AS team_id,
                away_team_id AS opponent_id,
                home_score AS scored,
                away_score AS allowed
            FROM games
            WHERE status = 'final'
              AND game_date >= %s
              AND game_date < %s
              AND game_date <= %s

            UNION ALL

            SELECT
                id,
                away_team_id AS team_id,
                home_team_id AS opponent_id,
                away_score AS scored,
                home_score AS allowed
            FROM games
            WHERE status = 'final'
              AND game_date >= %s
              AND game_date < %s
              AND game_date <= %s
        )
        SELECT
            x.team_id,
            t.name,
            t.abbreviation,
            x.scored,
            x.allowed,
            to_jsonb(s),
            to_jsonb(o)
        FROM sides x
        JOIN teams t ON t.id = x.team_id
        LEFT JOIN team_game_stats s
          ON s.game_id = x.id::text
         AND s.team_id = x.team_id
        LEFT JOIN team_game_stats o
          ON o.game_id = x.id::text
         AND o.team_id = x.opponent_id
        """,
        (first, last, day, first, last, day),
    )

    return summarize_teams(cur.fetchall())


LOG_SELECT = """
    SELECT
        s.player_id,
        g.id,
        g.game_date,
        s.team_id,
        g.home_team_id,
        ht.abbreviation,
        at.abbreviation,
        s.minutes,
        s.points,
        s.rebounds,
        s.assists,
        s.threes_made,
        s.steals,
        s.blocks,
        (to_jsonb(s)->>'threes_attempted')::integer,
        g.updated_at,
        to_jsonb(s)
    FROM player_game_stats s
    JOIN games g ON g.id = s.game_id
    JOIN teams ht ON ht.id = g.home_team_id
    JOIN teams at ON at.id = g.away_team_id
    JOIN players p ON p.id = s.player_id
"""


def make_log(row):
    (
        pid,
        gid,
        game_date,
        team_id,
        home_id,
        home,
        away,
        mins,
        pts,
        reb,
        ast,
        threes,
        stl,
        blk,
        attempts,
        stamp,
        raw,
    ) = row

    if mins is None or float(mins) <= 0:
        return None

    raw = raw or {}

    return {
        "id": str(gid),
        "team_id": str(team_id),
        "date": game_date.isoformat(),
        "home": team_id == home_id,
        "opp": away if team_id == home_id else home,
        "home_team": home,
        "away_team": away,
        "MIN": float(mins),
        "PTS": pts,
        "REB": reb,
        "AST": ast,
        "3PM": threes,
        "3PA": attempts,
        "STL": stl,
        "BLK": blk,
        "TOV": raw.get("turnovers"),
        "FGM": raw.get("field_goals_made"),
        "FGA": raw.get("field_goals_attempted"),
        "FTM": raw.get("free_throws_made"),
        "FTA": raw.get("free_throws_attempted"),
        "PF": raw.get("personal_fouls"),
        "OREB": raw.get("offensive_rebounds"),
        "DREB": raw.get("defensive_rebounds"),
    }


def attach_availability(players, rows):
    latest = None

    for (
        gid,
        pid,
        tid,
        status,
        description,
        starter,
        source,
        checked,
    ) in rows:
        player = players.get(pid)

        if player is None or player["team_id"] != tid:
            continue

        player["availability"][str(gid)] = {
            "injury_status": status,
            "injury_description": description,
            "is_starter": starter,
            "starter_source": source,
            "checked_at": checked,
        }

        if checked and (
            latest is None or checked > latest
        ):
            latest = checked

    return latest


def dashboard(day):
    first, last = season_bounds(day)
    history_first = date(first.year - 1, 10, 1)
    updated = None

    with database() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                g.id,
                ht.id,
                ht.abbreviation,
                at.id,
                at.abbreviation,
                g.status
            FROM games g
            JOIN teams ht ON ht.id = g.home_team_id
            JOIN teams at ON at.id = g.away_team_id
            WHERE g.game_date = %s
            ORDER BY g.id
            """,
            (day,),
        )

        games = [
            dict(zip(
                (
                    "id",
                    "home_id",
                    "home",
                    "away_id",
                    "away",
                    "status",
                ),
                row,
            ))
            for row in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT
                p.id,
                p.full_name,
                p.current_team_id,
                t.abbreviation,
                to_jsonb(p)->>'listed_position',
                to_jsonb(p)->>'listed_height',
                to_jsonb(p)->>'listed_weight'
            FROM players p
            LEFT JOIN teams t ON t.id = p.current_team_id
            WHERE p.is_active = TRUE
            ORDER BY p.full_name
            """
        )

        players = {
            row[0]: {
                "id": row[0],
                "name": row[1],
                "team_id": row[2],
                "team": row[3] or "",
                "position": row[4],
                "height": row[5],
                "weight": row[6],
                "logs": [],
                "h2h_logs": [],
                "availability": {},
            }
            for row in cur.fetchall()
        }

        cur.execute(
            LOG_SELECT + """
            WHERE p.is_active = TRUE
              AND g.status = 'final'
              AND g.game_date >= %s
              AND g.game_date < %s
              AND g.game_date <= %s
            ORDER BY g.game_date DESC, g.id DESC
            """,
            (first, last, day),
        )

        for row in cur.fetchall():
            log = make_log(row)

            if row[0] not in players or log is None:
                continue

            players[row[0]]["logs"].append(log)
            stamp = row[15]

            if stamp and (
                updated is None or stamp > updated
            ):
                updated = stamp

        cur.execute(
            """
            WITH targets AS (
                SELECT
                    home_team_id AS team_id,
                    away_team_id AS opponent_id
                FROM games
                WHERE game_date = %s

                UNION

                SELECT
                    away_team_id AS team_id,
                    home_team_id AS opponent_id
                FROM games
                WHERE game_date = %s
            )
            """ + LOG_SELECT + """
            WHERE p.is_active = TRUE
              AND g.status = 'final'
              AND g.game_date >= %s
              AND g.game_date < %s
              AND s.team_id IN (
                  g.home_team_id,
                  g.away_team_id
              )
              AND EXISTS (
                  SELECT 1
                  FROM targets target
                  WHERE target.team_id = p.current_team_id
                    AND target.opponent_id = CASE
                        WHEN s.team_id = g.home_team_id
                        THEN g.away_team_id
                        ELSE g.home_team_id
                    END
              )
            ORDER BY g.game_date DESC, g.id DESC
            """,
            (day, day, history_first, first),
        )

        for row in cur.fetchall():
            log = make_log(row)

            if row[0] in players and log is not None:
                players[row[0]]["h2h_logs"].append(log)

        teams = team_stats(cur, first, last, day)
        try:
            with conn.transaction():
                defense_ranks = matchup_ranks(cur, "nba", (first, last, day))
        except psycopg.Error:
            logging.exception("Could not load matchup ranks")
            defense_ranks = {}
        try:
            with conn.transaction():
                defense_ranks_last5 = matchup_ranks(cur, "nba", (first, last, day), last_five=True)
        except psycopg.Error:
            logging.exception("Could not load recent matchup ranks")
            defense_ranks_last5 = {}
        availability_updated = None

        if games:
            cur.execute(
                """
                SELECT
                    game_id,
                    player_id,
                    team_id,
                    injury_status,
                    to_jsonb(game_player_availability)->>'injury_description',
                    is_starter,
                    starter_source,
                    checked_at
                FROM game_player_availability
                WHERE game_id = ANY(%s::text[])
                """,
                ([str(g["id"]) for g in games],),
            )

            availability_updated = attach_availability(
                players,
                cur.fetchall(),
            )

            try:
                with conn.transaction():
                    load_injury_history(cur, players, "nba", (first, last, day))
            except psycopg.Error:
                logging.exception("Could not load historical injury reports")

    return {
        "date": day.isoformat(),
        "season": f"{first.year}–{last.year % 100:02d}",
        "h2h_seasons": (
            f"{history_first.year}–{first.year % 100:02d} + "
            f"{first.year}–{last.year % 100:02d}"
        ),
        "games": games,
        "players": list(players.values()),
        "team_stats": teams,
        "defense_ranks": defense_ranks,
        "defense_ranks_last5": defense_ranks_last5,
        "updated_at": updated,
        "availability_updated_at": availability_updated,
    }


_scoreboard_cache = {}


def scoreboard_games(league):
    """Check the collectors' scoreboard for finals and confirmed start times."""
    key = "football/nfl" if league == "nfl" else "basketball/nba"
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    cache_key = (key, today)
    now = monotonic()
    expires, previous = _scoreboard_cache.get(cache_key, (0, (frozenset(), {})))
    if now < expires:
        return previous
    # Match the established collectors' day and month query formats.
    days = today.strftime("%Y%m" if league == "nfl" else "%Y%m%d")
    limit = 1000 if league == "nfl" else 100
    request = Request(
        f"https://site.api.espn.com/apis/site/v2/sports/{key}/scoreboard?dates={days}&limit={limit}",
        headers={"Accept": "application/json", "User-Agent": "ZenStats scoreboard"},
    )
    try:
        with urlopen(request, timeout=2.5) as response:
            payload = json.load(response)
        finished = set(previous[0])
        times = dict(previous[1])
        for event in payload.get("events", []):
            gid = str(event.get("id") or "")
            if not gid.isascii() or not gid.isdigit():
                continue
            status = (event.get("status") or {}).get("type") or {}
            competition = next(iter(event.get("competitions") or []), {})
            source_time = competition.get("date") or event.get("date")
            stamp = odds_start(source_time)
            if (competition.get("timeValid") is False or status.get("name") in
                    {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED", "STATUS_TBD"}):
                times[gid] = None
            elif stamp:
                times[gid] = stamp.isoformat()
            if status.get("completed") is True and (
                status.get("state") == "post"
                or str(status.get("name") or "").startswith("STATUS_FINAL")
            ):
                finished.add(gid)
        snapshot = (frozenset(finished), times)
        for old_key in list(_scoreboard_cache):
            if old_key[0] == key and old_key != cache_key:
                _scoreboard_cache.pop(old_key, None)
        _scoreboard_cache[cache_key] = (now + 55, snapshot)
        return snapshot
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Keep known finals and let the saved database status be the fallback.
        _scoreboard_cache[cache_key] = (now + 20, previous)
        return previous


def availability_snapshot(league, game_ids):
    nfl = league == "nfl"
    statement = (
        """SELECT game_id, player_id, team_id, injury_status, roster_status,
                  injury_description, is_starter, starter_source, checked_at
           FROM public.nfl_player_availability WHERE game_id = ANY(%s::text[])"""
        if nfl else
        """SELECT game_id, player_id, team_id, injury_status, NULL,
                  to_jsonb(game_player_availability)->>'injury_description', is_starter, starter_source, checked_at
           FROM game_player_availability WHERE game_id = ANY(%s::text[])"""
    )
    blocked = {
        "out", "doubtful", "injured reserve", "suspended", "pup",
        "nfi", "practice squad",
    }
    records = []
    updated = None
    with database() as conn, conn.cursor() as cur:
        cur.execute(statement, (game_ids,))
        for game, player, team, injury, roster, description, starter, source, checked in cur:
            unavailable = any(
                str(x or "").strip().lower() in blocked for x in (injury, roster)
            )
            records.append({
                "game_id": str(game), "player_id": str(player), "team_id": str(team),
                "injury_status": injury, "roster_status": roster,
                "injury_description": description,
                "is_starter": starter is True and not unavailable,
                "starter_source": source,
                "checked_at": checked.isoformat() if checked else None,
                "is_available": not unavailable,
            })
            if checked and (updated is None or checked > updated):
                updated = checked
        games_table = "public.nfl_games" if nfl else "games"
        cur.execute(
            f"SELECT id::text FROM {games_table} WHERE id::text = ANY(%s::text[]) AND status = 'final'",
            (game_ids,),
        )
        saved_finals = {row[0] for row in cur}
    live_finals, starts = scoreboard_games(league)
    finished = set(game_ids).intersection(saved_finals | live_finals)
    return {
        "records": records,
        "checked_at": updated.isoformat() if updated else None,
        "finished_game_ids": sorted(finished),
        "game_start_times": {gid: starts[gid] for gid in game_ids if gid in starts},
    }


# FanDuel-only pregame quotes. The upstream key never leaves Render.
ODDS_SPORTS = {"nba": "basketball_nba", "nfl": "americanfootball_nfl"}
ODDS_MARKETS = {
    "nba": dict(PTS="points", REB="rebounds", AST="assists", PR="points_rebounds",
                PA="points_assists", RA="rebounds_assists", PRA="points_rebounds_assists",
                STL="steals", BLK="blocks", TOV="turnovers", FGM="field_goals",
                FTM="frees_made", FTA="frees_attempts", **{"3PM": "threes"}),
    "nfl": dict(PASS_YDS="pass_yds", PASS_TD="pass_tds", PASS_ATT="pass_attempts",
                PASS_CMP="pass_completions", INT="pass_interceptions", PASS_RUSH_YDS="pass_rush_yds",
                RUSH_ATT="rush_attempts", RUSH_YDS="rush_yds", RUSH_TD="rush_tds",
                REC="receptions", REC_YDS="reception_yds", REC_TD="reception_tds",
                TOUCHDOWNS="rush_reception_tds", FGM="field_goals", XPM="pats",
                TACKLES="tackles_assists", SACKS="sacks", DEF_INT="defensive_interceptions"),
}
ODDS_TEAMS = {
    "nba": dict(zip(
        "ATL BOS BKN CHA CHI CLE DAL DEN DET GSW HOU IND LAC LAL MEM MIA MIL MIN NOP NYK OKC ORL PHI PHX POR SAC SAS TOR UTA WAS".split(),
        "Hawks Celtics Nets Hornets Bulls Cavaliers Mavericks Nuggets Pistons Warriors Rockets Pacers Clippers Lakers Grizzlies Heat Bucks Timberwolves Pelicans Knicks Thunder Magic 76ers Suns Trail-Blazers Kings Spurs Raptors Jazz Wizards".split(),
    )),
    "nfl": dict(zip(
        "ARI ATL BAL BUF CAR CHI CIN CLE DAL DEN DET GB HOU IND JAX KC LAC LAR LV MIA MIN NE NO NYG NYJ PHI PIT SEA SF TB TEN WAS".split(),
        "Cardinals Falcons Ravens Bills Panthers Bears Bengals Browns Cowboys Broncos Lions Packers Texans Colts Jaguars Chiefs Chargers Rams Raiders Dolphins Vikings Patriots Saints Giants Jets Eagles Steelers Seahawks 49ers Buccaneers Titans Commanders".split(),
    )),
}
ODDS_ALIASES = {"GS": "GSW", "NY": "NYK", "NOH": "NOP", "NO": "NOP", "SA": "SAS",
                "UTAH": "UTA", "WSH": "WAS", "PHO": "PHX", "BK": "BKN", "BRK": "BKN",
                "JAC": "JAX", "LA": "LAR", "OAK": "LV"}
odds_cache = {}
odds_lock = Lock()
odds_retry_after = 0


def odds_team(league, code):
    code = str(code or "").upper()
    if code not in ODDS_TEAMS[league]:
        code = ODDS_ALIASES.get(code, code)
    return ODDS_TEAMS[league].get(code, "").replace("-", " ").lower()


def odds_name(name):
    raw = unicodedata.normalize("NFKD", str(name or "")).lower()
    return "".join(c for c in raw if c.isascii() and c.isalnum())


def odds_start(value):
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else None
    except (TypeError, ValueError):
        return None


def odds_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def provider_odds(league, markets, event_id=None):
    global odds_retry_after
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if not key:
        return None, "not_configured"
    cache_key = (league, markets, event_id)
    # Share quotes across the matchup board and individual player lookups.
    with odds_lock:
        now = monotonic()
        cached = odds_cache.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
        if now < odds_retry_after:
            return None, "feed_limit"
        # Request only markets missing from the per-market cache.
        bundle = event_id is not None and "," in markets
        missing = markets.split(",")
        warm = []
        warm_expires = []
        if bundle:
            for market in markets.split(","):
                row = odds_cache.get((league, market, event_id))
                if row and row[0] > now and row[1][1] == "ok":
                    warm.append(row[1][0])
                    warm_expires.append(row[0])
                    missing.remove(market)
            if not missing:
                return merge_odds_event(event_id, warm), "ok"
        endpoint = "/odds" if event_id is None else f"/events/{event_id}/odds"
        params = urlencode({"apiKey": key, "bookmakers": "fanduel", "markets": ",".join(missing),
                            "oddsFormat": "american", "dateFormat": "iso"})
        try:
            req = Request(f"https://api.the-odds-api.com/v4/sports/{ODDS_SPORTS[league]}{endpoint}?{params}",
                          headers={"Accept": "application/json"})
            with urlopen(req, timeout=5) as upstream:
                payload = json.load(upstream)
                if str(upstream.headers.get("x-requests-remaining", "")).strip() == "0":
                    odds_retry_after = now + 3600
            result, ttl = (payload, "ok"), 900
        except HTTPError as exc:
            result, ttl = (None, "feed_limit" if exc.code in (401, 403, 429) else "unavailable"), 120
            if exc.code in (401, 403, 429):
                odds_retry_after = now + 900
        except (OSError, ValueError):
            result, ttl = (None, "unavailable"), 120
        expires = monotonic() + ttl
        if bundle and result[1] == "ok" and isinstance(payload, dict) and payload.get("id") == event_id:
            book = fanduel_book(payload)
            for market in missing:
                rows = [m for m in book.get("markets", []) if m.get("key") == market]
                sub = {**payload, "bookmakers": [{**book, "markets": rows}] if book else []}
                put_odds_cache((league, market, event_id), expires, (sub, "ok"))
            result = (merge_odds_event(event_id, [payload, *warm]), "ok")
            expires = min([expires, *warm_expires])
        put_odds_cache(cache_key, expires, result)
        return result


def put_odds_cache(key, expires, value):
    if len(odds_cache) >= 512 and key not in odds_cache:
        odds_cache.pop(min(odds_cache, key=lambda k: odds_cache[k][0]))
    odds_cache[key] = (expires, value)


def merge_odds_event(event_id, events):
    base = next((event for event in events if isinstance(event, dict)
                 and event.get("id") == event_id), {})
    markets = []
    book_stamp = None
    for event in events:
        if not isinstance(event, dict) or event.get("id") != event_id:
            continue
        book = fanduel_book(event)
        if book and book.get("last_update"):
            book_stamp = book["last_update"]
        markets.extend({**m, "last_update": m.get("last_update") or book.get("last_update")}
                       for m in book.get("markets", []))
    return {**base, "bookmakers": [{"key": "fanduel", "markets": markets, "last_update": book_stamp}]}


def usable_prop_pair(rows):
    if (len(rows) != 2 or {r.get("name") for r in rows} != {"Over", "Under"}
            or not all(odds_number(r.get("price")) and odds_number(r.get("point")) for r in rows)
            or rows[0]["point"] != rows[1]["point"]):
        return None
    return {"line": rows[0]["point"], **{r["name"].lower(): r["price"] for r in rows}}



def odds_match(league, game):
    home, away, when, status = game
    now = datetime.now(ZoneInfo("America/Chicago"))
    if str(status or "").lower() in {"final", "status_final", "canceled", "cancelled", "postponed"}:
        return None, "not_listed"
    if league == "nfl":
        start = odds_start(when)
        if not start or start <= now or (start - now).total_seconds() > 8 * 86400:
            return None, "not_listed"
    elif when != now.date():
        return None, "not_listed"
    home, away = odds_team(league, home), odds_team(league, away)
    if not home or not away:
        return None, "not_listed"
    board, state = provider_odds(league, "h2h,spreads,totals")
    if state != "ok":
        return None, state
    matches = []
    for row in board if isinstance(board, list) else []:
        start = odds_start(row.get("commence_time"))
        if not start or start <= now:
            continue
        if not (str(row.get("home_team", "")).lower().endswith(" " + home)
                and str(row.get("away_team", "")).lower().endswith(" " + away)):
            continue
        if league == "nfl" and abs((start - odds_start(when)).total_seconds()) > 6 * 3600:
            continue
        if league == "nba":
            # Late West Coast tipoffs can fall after midnight Central.
            dates = {start.astimezone(ZoneInfo("America/Chicago")).date(),
                     start.astimezone(ZoneInfo("America/Los_Angeles")).date()}
            if when not in dates:
                continue
        matches.append(row)
    return (matches[0], "ok") if len(matches) == 1 else (None, "not_listed")


def fanduel_book(event):
    return next((b for b in event.get("bookmakers", []) if b.get("key") == "fanduel"), {})


def game_quote(event):
    book = fanduel_book(event)
    quotes = {}
    candidates = {
        "h2h": {event.get("away_team"), event.get("home_team")},
        "spreads": {event.get("away_team"), event.get("home_team")},
        "totals": {"Over", "Under"},
    }
    for m in book.get("markets", []):
        key = m.get("key")
        if key not in candidates:
            continue
        rows = m.get("outcomes", [])
        if (not all(isinstance(r, dict) for r in rows) or len(rows) != 2
                or {r.get("name") for r in rows} != candidates[key]
                or not all(odds_number(r.get("price")) and
                           (key == "h2h" or odds_number(r.get("point"))) for r in rows)):
            continue
        if key == "totals" and rows[0]["point"] != rows[1]["point"]:
            continue
        if key == "spreads" and rows[0]["point"] != -rows[1]["point"]:
            continue
        quotes[key] = [{"side": ("over" if r["name"] == "Over" else "under") if key == "totals"
                       else ("home" if r["name"] == event["home_team"] else "away"),
                       "price": r["price"], "line": r.get("point")} for r in rows]
    return {"status": "ok" if quotes else "not_listed", "quotes": quotes, "updated": book.get("last_update")}


def prop_quote(league, event, metric, name):
    market_key = "player_" + ODDS_MARKETS[league][metric]
    event_id = str(event.get("id", ""))
    if not re.fullmatch(r"[0-9a-f]{32}", event_id):
        return {"status": "not_listed"}
    result, state = provider_odds(league, market_key, event_id)
    if state != "ok":
        return {"status": state}
    if not isinstance(result, dict) or result.get("id") != event_id:
        return {"status": "unavailable"}
    start = odds_start(result.get("commence_time"))
    if not start or start <= datetime.now(ZoneInfo("UTC")):
        return {"status": "not_listed"}
    book = fanduel_book(result)
    for market in book.get("markets", []):
        if market.get("key") != market_key:
            continue
        matches = [r for r in market.get("outcomes", [])
                   if odds_name(r.get("description")) == odds_name(name)]
        pair = usable_prop_pair(matches)
        if pair:
            return {"status": "ok", **pair,
                    "updated": market.get("last_update") or book.get("last_update")}
    return {"status": "not_listed"}


def prop_board(league, event):
    event_id = str(event.get("id", ""))
    if not re.fullmatch(r"[0-9a-f]{32}", event_id):
        return {"status": "not_listed"}
    stat_by_market = {"player_" + market: stat for stat, market in ODDS_MARKETS[league].items()}
    result, state = provider_odds(league, ",".join(sorted(stat_by_market)), event_id)
    if state != "ok":
        return {"status": state}
    if not isinstance(result, dict) or result.get("id") != event_id:
        return {"status": "unavailable"}
    start = odds_start(result.get("commence_time"))
    if not start or start <= datetime.now(ZoneInfo("UTC")):
        return {"status": "not_listed"}
    book = fanduel_book(result)
    players = {}
    seen = set()
    for market in book.get("markets", []):
        metric = stat_by_market.get(market.get("key"))
        if not metric or metric in seen:
            continue
        seen.add(metric)
        by_name = {}
        for row in market.get("outcomes", []):
            name = str(row.get("description") or "").strip()
            if len(name) > 120 or not odds_name(name):
                continue
            by_name.setdefault(name, []).append(row)
        updated = market.get("last_update") or book.get("last_update")
        for name, rows in by_name.items():
            pair = usable_prop_pair(rows)
            if pair:
                entry = players.setdefault(odds_name(name), {"name": name, "props": []})
                entry["props"].append({"stat": metric, **pair, "updated": updated})
    if not players:
        return {"status": "not_listed"}
    rows = sorted(players.values(), key=lambda row: row["name"].casefold())
    return {"status": "ok", "players": rows}


def odds_route(params):
    league = params.get("sport", [""])[0]
    gid = params.get("game", [""])[0]
    pid = params.get("player", [""])[0]
    metric = params.get("stat", [""])[0]
    board = params.get("board", [""])[0]
    if (board not in {"", "props"} or (board and (pid or metric)) or league not in ODDS_SPORTS or not re.fullmatch(r"[0-9]{1,18}", gid) or
            bool(pid) != bool(metric) or (pid and
            (not re.fullmatch(r"-?[0-9]{1,18}", pid) or metric not in ODDS_MARKETS[league]))):
        return {"status": "invalid"}
    if not os.environ.get("ODDS_API_KEY", "").strip():
        return {"status": "not_configured"}
    nfl = league == "nfl"
    tables = ("public.nfl_games", "public.nfl_teams", "public.nfl_players") if nfl else ("games", "teams", "players")
    col = "starts_at" if nfl else "game_date"
    name_col = "name" if nfl else "full_name"
    with database() as conn, conn.cursor() as cur:
        cur.execute(f"""SELECT ht.abbreviation, at.abbreviation, g.{col}, g.status
                       FROM {tables[0]} g JOIN {tables[1]} ht ON ht.id=g.home_team_id
                       JOIN {tables[1]} at ON at.id=g.away_team_id WHERE g.id::text=%s""", (gid,))
        game = cur.fetchone()
        if not game:
            return {"status": "not_listed"}
        if pid:
            cur.execute(f"""SELECT p.{name_col} FROM {tables[2]} p JOIN {tables[0]} g ON g.id::text=%s
                         WHERE p.id::text=%s AND p.current_team_id IN (g.home_team_id,g.away_team_id)""", (gid, pid))
            player = cur.fetchone()
            if not player:
                return {"status": "not_listed"}
    event, state = odds_match(league, game)
    if not event:
        return {"status": state}
    if board == "props":
        return {**prop_board(league, event), "game": game_quote(event)}
    return prop_quote(league, event, metric, player[0]) if pid else game_quote(event)


def player_look_results(league, game_ids):
    """Return only saved final box-score metrics for requested game IDs."""
    nfl = league == "nfl"
    games = "public.nfl_games" if nfl else "games"
    stats = "public.nfl_player_game_stats" if nfl else "player_game_stats"
    fields = (("PASS_YDS", "RUSH_YDS", "REC_YDS", "REC") if nfl else ("PTS", "REB", "AST", "3PM"))
    columns = ("s.passing_yards, s.rushing_yards, s.receiving_yards, s.receptions" if nfl else "s.points, s.rebounds, s.assists, s.threes_made")
    played = "" if nfl else " AND s.minutes > 0"
    result = {}
    with database() as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id::text, status FROM {games} WHERE id::text = ANY(%s::text[])", (game_ids,))
        for gid, status in cur:
            result[str(gid)] = {"status": str(status or "").lower(), "players": {}}
        finals = [gid for gid, row in result.items() if row["status"] == "final"]
        if finals:
            cur.execute(f"""SELECT s.game_id::text, s.player_id::text, {columns}
                            FROM {stats} s JOIN {games} g ON g.id = s.game_id
                            WHERE s.game_id::text = ANY(%s::text[]) AND g.status = 'final'{played}""", (finals,))
            for gid, pid, *values in cur:
                result[str(gid)]["players"][str(pid)] = {key: float(value) if value is not None else None for key, value in zip(fields, values)}
    return {"games": result}


def app(environ, start_response):
    path = environ.get("PATH_INFO", "/")

    if environ.get("REQUEST_METHOD", "GET") != "GET":
        return respond(
            start_response,
            {"error": "Method not allowed"},
            "405 Method Not Allowed",
        )

    files = {
        "/": "index.html",
        "/manifest.webmanifest": "manifest.webmanifest",
        "/service-worker.js": "service-worker.js",
        "/icon-192.png": "icon-192.png",
        "/icon-512.png": "icon-512.png",
        "/apple-touch-icon.png": "apple-touch-icon.png",
    }

    if path in files:
        file = STATIC / files[path]

        types = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".webmanifest": "application/manifest+json",
        }

        if file.is_file():
            content_type = types.get(
                file.suffix,
                mimetypes.guess_type(str(file))[0]
                or "application/octet-stream",
            )

            return respond(
                start_response,
                file.read_bytes(),
                content_type=content_type,
            )

    try:
        if path == "/health":
            with database() as conn, conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM teams")
                total = cur.fetchone()[0]

            return respond(start_response, {
                "status": "online",
                "database": "connected",
                "teams_in_database": total,
            })

        if path == "/api/fanduel":
            try:
                params = parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=4)
            except ValueError:
                return respond(start_response, {"status": "invalid"}, "400 Bad Request")
            return respond(start_response, odds_route(params))

        if path == "/api/player-look-results":
            try:
                params = parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=4)
            except ValueError:
                return respond(start_response, {"error": "Invalid games"}, "400 Bad Request")
            league = params.get("sport", [""])[0]
            game_ids = list(dict.fromkeys(params.get("ids", [""])[0].split(",")))
            if (league not in {"nba", "nfl"} or len(game_ids) > 32
                    or any(not (1 <= len(x) <= 20 and x.isascii() and x.isdigit()) for x in game_ids)):
                return respond(start_response, {"error": "Invalid games"}, "400 Bad Request")
            return respond(start_response, player_look_results(league, game_ids))

        if path == "/api/availability":
            params = parse_qs(environ.get("QUERY_STRING", ""), max_num_fields=4)
            league = params.get("sport", [""])[0]
            game_ids = list(dict.fromkeys(params.get("ids", [""])[0].split(",")))
            if (
                league not in {"nba", "nfl"} or len(game_ids) > 32
                or any(not (1 <= len(x) <= 20 and x.isascii() and x.isdigit())
                       for x in game_ids)
            ):
                return respond(start_response, {"error": "Invalid games"}, "400 Bad Request")
            return respond(start_response, availability_snapshot(league, game_ids))

        if path in {
            "/api/dashboard",
            "/api/nfl/dashboard",
        }:
            value = parse_qs(
                environ.get("QUERY_STRING", "")
            ).get("date", [None])[0]

            try:
                day = (
                    date.fromisoformat(value)
                    if value
                    else datetime.now(
                        ZoneInfo("America/Chicago")
                    ).date()
                )

            except ValueError:
                return respond(
                    start_response,
                    {"error": "Invalid date"},
                    "400 Bad Request",
                )

            if path == "/api/nfl/dashboard":
                from nfl_api import nfl_dashboard
                result = nfl_dashboard(day)
            else:
                result = dashboard(day)
                warm = _scoreboard_cache.get(("basketball/nba", day))
                if warm:
                    starts = warm[1][1]
                    for game in result["games"]:
                        gid = str(game["id"])
                        if gid in starts:
                            game["starts_at"] = starts[gid]

            return respond(
                start_response,
                result,
            )

    except Exception:
        logging.exception("ZenStats request failed")

        return respond(
            start_response,
            {
                "error":
                    "Saved sports data is temporarily unavailable. "
                    "Try again shortly."
            },
            "503 Service Unavailable",
        )

    return respond(
        start_response,
        {"error": "Not found"},
        "404 Not Found",
    )


application = app
