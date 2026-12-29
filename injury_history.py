"""Historical teammate absences using explicit stored game injury reports."""

NBA_SQL = """
    SELECT a.player_id, a.team_id, a.game_id
    FROM game_player_availability a
    JOIN games g ON g.id = a.game_id
    JOIN players p ON p.id = a.player_id AND p.current_team_id = a.team_id
    WHERE p.is_active = TRUE
      AND a.team_id IN (g.home_team_id, g.away_team_id)
      AND g.status = 'final'
      AND g.game_date >= %s AND g.game_date < %s AND g.game_date <= %s
      AND g.id::text !~ '^006[0-9]{7}$'
      AND LOWER(TRIM(COALESCE(a.injury_status, ''))) IN ('o', 'out', 'ir', 'injured reserve')
      AND (a.checked_at AT TIME ZONE 'America/Chicago')::date = g.game_date
      AND EXISTS (
          SELECT 1 FROM player_game_stats t
          WHERE t.game_id = a.game_id AND t.team_id = a.team_id AND t.minutes > 0
      )
      AND NOT EXISTS (
          SELECT 1 FROM player_game_stats s
          WHERE s.game_id = a.game_id AND s.player_id = a.player_id AND s.minutes > 0
      )
    ORDER BY g.game_date DESC, g.id DESC
"""
NFL_SQL = """
    SELECT a.player_id, a.team_id, a.game_id
    FROM public.nfl_player_availability a
    JOIN public.nfl_games g ON g.id = a.game_id
    JOIN public.nfl_players p ON p.id = a.player_id AND p.current_team_id = a.team_id
    WHERE p.is_active = TRUE
      AND a.team_id IN (g.home_team_id, g.away_team_id)
      AND g.status = 'final' AND g.season_type = 2
      AND g.season = %s AND g.starts_at < %s
      AND (
          LOWER(TRIM(COALESCE(a.injury_status, ''))) IN ('o', 'out', 'ir', 'injured reserve')
          OR LOWER(TRIM(COALESCE(a.roster_status, ''))) IN ('o', 'out', 'ir', 'injured reserve')
      )
      AND a.checked_at >= g.starts_at - INTERVAL '72 hours'
      AND a.checked_at <= g.starts_at
      AND EXISTS (
          SELECT 1 FROM public.nfl_player_game_stats t
          WHERE t.game_id = a.game_id AND t.team_id = a.team_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.nfl_player_game_stats s
          WHERE s.game_id = a.game_id AND s.player_id = a.player_id
      )
    ORDER BY g.starts_at DESC, g.id DESC
"""


def attach_injury_history(players, rows):
    """Attach explicit same-team Out/IR records without conflicting appearances."""
    by_id = {str(player['id']): player for player in players.values()}
    for pid, team_id, game_id in rows:
        player = by_id.get(str(pid))
        if player is None or str(player['team_id']) != str(team_id):
            continue
        history = player.setdefault('injury_history', {'team_id': str(team_id), 'out_game_ids': []})
        if str(game_id) not in history['out_game_ids']:
            history['out_game_ids'].append(str(game_id))


def load_injury_history(cur, players, league, parameters):
    if league not in ('nba', 'nfl'):
        raise ValueError('Unknown injury history league')
    cur.execute(NBA_SQL if league == 'nba' else NFL_SQL, parameters)
    attach_injury_history(players, cur.fetchall())
