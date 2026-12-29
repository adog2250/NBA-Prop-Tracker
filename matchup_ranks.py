"""Aggregate opponent production by listed position from saved box scores."""

from collections import defaultdict
from decimal import Decimal
from functools import lru_cache
from time import monotonic

NBA = {
    "PTS": "s.points", "REB": "s.rebounds", "AST": "s.assists",
    "3PM": "s.threes_made", "STL": "s.steals", "BLK": "s.blocks",
    "PR": "s.points+s.rebounds", "PA": "s.points+s.assists",
    "RA": "s.rebounds+s.assists", "PRA": "s.points+s.rebounds+s.assists",
}
NFL = {
    "PASS_YDS": "s.passing_yards", "PASS_TD": "s.passing_touchdowns",
    "PASS_CMP": "s.passing_completions",
    "RUSH_YDS": "s.rushing_yards", "RUSH_ATT": "s.rushing_attempts",
    "RUSH_TD": "s.rushing_touchdowns",
    "PASS_RUSH_YDS": "s.passing_yards+s.rushing_yards",
    "REC_YDS": "s.receiving_yards", "REC": "s.receptions", "TGTS": "s.targets",
    "TOUCHDOWNS": "s.rushing_touchdowns+s.receiving_touchdowns",
    "FGM": "s.field_goals_made", "FGA": "s.field_goals_attempted",
    "XPM": "s.extra_points_made", "XPA": "s.extra_points_attempted",
}

# All identifiers and SQL expressions below are fixed, never supplied by a request.
NBA_POS = """
    CASE
      WHEN UPPER(TRIM(SPLIT_PART(COALESCE(to_jsonb(p)->>'listed_position',''), '/', 1))) = 'POINT GUARD' THEN 'PG'
      WHEN UPPER(TRIM(SPLIT_PART(COALESCE(to_jsonb(p)->>'listed_position',''), '/', 1))) = 'SHOOTING GUARD' THEN 'SG'
      WHEN UPPER(TRIM(SPLIT_PART(COALESCE(to_jsonb(p)->>'listed_position',''), '/', 1))) = 'SMALL FORWARD' THEN 'SF'
      WHEN UPPER(TRIM(SPLIT_PART(COALESCE(to_jsonb(p)->>'listed_position',''), '/', 1))) = 'POWER FORWARD' THEN 'PF'
      WHEN UPPER(TRIM(SPLIT_PART(COALESCE(to_jsonb(p)->>'listed_position',''), '/', 1))) = 'CENTER' THEN 'C'
      ELSE SUBSTRING(UPPER(TRIM(COALESCE(to_jsonb(p)->>'listed_position',''))) FROM '^(PG|SG|SF|PF|C)($|[^A-Z])')
    END
"""
NFL_POS = "CASE WHEN UPPER(TRIM(p.position))='PK' THEN 'K' ELSE UPPER(TRIM(p.position)) END"


@lru_cache(maxsize=2)
def rank_query(league):
    if league == "nba":
        stats, position = NBA, NBA_POS
        games, boxes, players = "games", "player_game_stats", "players"
        filters = """g.game_date >= %s AND g.game_date < %s AND g.game_date <= %s
            AND g.id::text !~ '^006[0-9]{7}$' AND s.minutes > 0"""
        valid = "'PG','SG','SF','PF','C'"
    elif league == "nfl":
        stats, position = NFL, NFL_POS
        games, boxes, players = (
            "public.nfl_games", "public.nfl_player_game_stats",
            "public.nfl_players",
        )
        filters = "g.season = %s AND g.season_type = 2 AND g.starts_at < %s"
        valid = "'QB','RB','FB','WR','TE','K'"
    else:
        raise ValueError("Unknown league")
    columns = ", ".join(
        f'CASE WHEN COUNT({expr})=COUNT(*) THEN SUM({expr}) END AS v{i}' for i, expr in enumerate(stats.values())
    )
    summaries = ", ".join(
        f'AVG(v{i}), COUNT(v{i})' for i in range(len(stats))
    )
    return f"""
        WITH game_totals AS (
            SELECT CASE WHEN s.team_id=g.home_team_id THEN g.away_team_id
                        ELSE g.home_team_id END AS defense_id,
                   g.id AS game_id, {position} AS position, {columns}
            FROM {boxes} s
            JOIN {games} g ON g.id=s.game_id
            JOIN {players} p ON p.id=s.player_id
            WHERE g.status='final' AND {filters}
              AND s.team_id IN (g.home_team_id,g.away_team_id)
            GROUP BY 1,2,3
        )
        SELECT defense_id::text, position, {summaries}
        FROM game_totals WHERE position IN ({valid})
        GROUP BY 1,2
    """


@lru_cache(maxsize=2)
def recent_rank_query(league):
    """Select each defense's five latest final games before aggregating positions.

    A team bye, postponed game, missing box score, or absent position may not
    cause an older sixth game to enter the window.
    """
    if league == "nba":
        stats, position = NBA, NBA_POS
        games, boxes, players = "games", "player_game_stats", "players"
        date_col = "g.game_date"
        filters = """g.game_date >= %s AND g.game_date < %s AND g.game_date <= %s
            AND g.id::text !~ '^006[0-9]{7}$'"""
        played = "AND s.minutes > 0"
        valid = "'PG','SG','SF','PF','C'"
    elif league == "nfl":
        stats, position = NFL, NFL_POS
        games, boxes, players = (
            "public.nfl_games", "public.nfl_player_game_stats",
            "public.nfl_players",
        )
        date_col = "g.starts_at"
        filters = "g.season = %s AND g.season_type = 2 AND g.starts_at < %s"
        played = ""
        valid = "'QB','RB','FB','WR','TE','K'"
    else:
        raise ValueError("Unknown league")
    columns = ", ".join(
        f'CASE WHEN COUNT({expr})=COUNT(*) THEN SUM({expr}) END AS v{i}'
        for i, expr in enumerate(stats.values())
    )
    summaries = ", ".join(f'AVG(v{i}), COUNT(v{i})' for i in range(len(stats)))
    return f"""
        WITH final_games AS (
            SELECT g.id AS game_id, g.home_team_id, g.away_team_id,
                   {date_col} AS game_time
            FROM {games} g
            WHERE g.status='final' AND {filters}
        ),
        sides AS (
            SELECT game_id, home_team_id AS defense_id,
                   away_team_id AS opponent_id, game_time FROM final_games
            UNION ALL
            SELECT game_id, away_team_id AS defense_id,
                   home_team_id AS opponent_id, game_time FROM final_games
        ),
        numbered AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY defense_id ORDER BY game_time DESC, game_id DESC
            ) AS recent_number
            FROM sides
        ),
        game_totals AS (
            SELECT r.defense_id, r.game_id, {position} AS position, {columns}
            FROM numbered r
            JOIN {boxes} s ON s.game_id=r.game_id AND s.team_id=r.opponent_id
            JOIN {players} p ON p.id=s.player_id
            WHERE r.recent_number <= 5 {played}
            GROUP BY 1,2,3
        )
        SELECT defense_id::text, position, {summaries}
        FROM game_totals WHERE position IN ({valid})
        GROUP BY 1,2
    """


def compile_ranks(rows, stats, league_size, *, last_five=False):
    pools = defaultdict(list)
    for defense, position, *metrics in rows:
        for key, mean, sample in zip(stats, metrics[::2], metrics[1::2]):
            if mean is not None and sample and (not last_five or sample == 5):
                rounded = Decimal(str(mean)).quantize(Decimal("0.01"))
                pools[position, key].append((rounded, defense, sample))
    result = defaultdict(dict)
    for (position, key), pool in pools.items():
        pool.sort(reverse=True)
        complete = len(pool) == league_size
        previous, rank = None, 0
        for index, (mean, defense, sample) in enumerate(pool, 1):
            if mean != previous:
                rank, previous = index, mean
            result[defense].setdefault(position, {})[key] = {
                "rank": rank if complete or last_five else None,
                "teams": len(pool),
                "league_size": league_size,
                "per_game": float(mean),
                "games": sample,
            }
    return dict(result)


_cache = {}


def matchup_ranks(cur, league, params, *, last_five=False):
    key = league, params, last_five
    now = monotonic()
    cached = _cache.get(key)
    if cached and now - cached[0] < 300:
        return cached[1]
    cur.execute(recent_rank_query(league) if last_five else rank_query(league), params)
    result = compile_ranks(
        cur.fetchall(), NBA if league == "nba" else NFL,
        30 if league == "nba" else 32,
        last_five=last_five,
    )
    # Keep at most one date/season per league and window.
    for old in list(_cache):
        if old[0] == league and old[2] == last_five:
            _cache.pop(old, None)
    _cache[key] = now, result
    return result
