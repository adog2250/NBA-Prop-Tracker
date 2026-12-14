"""ZenStats: NBA and NFL data, availability, team stats, and PWA."""

import json
import logging
import mimetypes
import os

from datetime import date, datetime
from time import monotonic
from urllib.request import Request, urlopen
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import psycopg

from matchup_ranks import matchup_ranks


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
        "updated_at": updated,
        "availability_updated_at": availability_updated,
    }


_scoreboard_cache = {}


def scoreboard_finals(league):
    """Check the same scoreboard feed as the collectors between full syncs."""
    key = "football/nfl" if league == "nfl" else "basketball/nba"
    today = datetime.now(ZoneInfo("America/Chicago")).date()
    cache_key = (key, today)
    now = monotonic()
    expires, previous = _scoreboard_cache.get(cache_key, (0, frozenset()))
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
        finished = set(previous)
        for event in payload.get("events", []):
            status = (event.get("status") or {}).get("type") or {}
            if status.get("completed") is True and (
                status.get("state") == "post"
                or str(status.get("name") or "").startswith("STATUS_FINAL")
            ):
                finished.add(str(event["id"]))
        finals = frozenset(finished)
        for old_key in list(_scoreboard_cache):
            if old_key[0] == key and old_key != cache_key:
                _scoreboard_cache.pop(old_key, None)
        _scoreboard_cache[cache_key] = (now + 55, finals)
        return finals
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
    finished = set(game_ids).intersection(saved_finals | scoreboard_finals(league))
    return {
        "records": records,
        "checked_at": updated.isoformat() if updated else None,
        "finished_game_ids": sorted(finished),
    }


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
