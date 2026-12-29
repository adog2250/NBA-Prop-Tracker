"""Regression tests for final-game windows and rank coverage."""
import sqlite3
import unittest
from unittest.mock import patch

import matchup_ranks as m

class RecentRanksTest(unittest.TestCase):
    def test_season_unchanged_and_recent_only_complete_samples(self):
        rows=[("A","PG",11,5),("B","PG",21,5),("C","PG",21,5),("D","PG",100,4)]
        last5=m.compile_ranks(rows,{"PTS":"s.points"},4,last_five=True)
        self.assertEqual(last5["B"]["PG"]["PTS"]["rank"],1)
        self.assertEqual(last5["C"]["PG"]["PTS"]["rank"],1)
        self.assertEqual(last5["A"]["PG"]["PTS"]["rank"],3)
        self.assertEqual(last5["A"]["PG"]["PTS"]["teams"],3)
        self.assertNotIn("D",last5)
        season=m.compile_ranks(rows,{"PTS":"s.points"},4)
        self.assertEqual(season["D"]["PG"]["PTS"]["rank"],1)
        self.assertEqual(season["B"]["PG"]["PTS"]["rank"],2)

    def test_window_uses_each_defenses_last_five_final_games(self):
        db=sqlite3.connect(":memory:")
        # Run the actual CTE with only dialect-specific position/cast/filter
        # expressions adapted for SQLite. PostgreSQL uses the production SQL.
        db.executescript("""
          CREATE TABLE games(id INTEGER, home_team_id TEXT, away_team_id TEXT,
                game_date TEXT, status TEXT);
          CREATE TABLE players(id INTEGER, position TEXT);
          CREATE TABLE player_game_stats(game_id INTEGER, team_id TEXT,
                player_id INTEGER, minutes INTEGER, points INTEGER);
          INSERT INTO players VALUES (1,'PG'),(2,'PG'),(3,'PG');
        """)
        for i in range(1,9):
            db.execute("INSERT INTO games VALUES (?,?,?,?,?)",
                    (i,"A","B",f"2026-12-{i:02d}","final" if i<=7 else "scheduled"))
            # For A, B's 1st two games are deliberately huge. A's fifth most
            # recent game is #3; it has two players, total 3 points.
            db.execute("INSERT INTO player_game_stats VALUES (?,?,?,?,?)",
                       (i,"B",1,20,1000 if i<=2 else i-1))
            db.execute("INSERT INTO player_game_stats VALUES (?,?,?,?,?)",
                       (i,"B",2,20,1))
            db.execute("INSERT INTO player_game_stats VALUES (?,?,?,?,?)",
                       (i,"A",3,20,i*10))
        # C has played more recently than A/B; per-team windows differ.
        for i in range(10,16):
            db.execute("INSERT INTO games VALUES (?,?,?,?,?)",
                       (i,"C","D",f"2026-12-{i:02d}","final"))
            db.execute("INSERT INTO player_game_stats VALUES (?,?,?,?,?)",
                       (i,"D",1,20,i))
        # #7 is latest, but #4 has a missing value. No older game may
        # replace it. A's total for #4 should be null, sample four.
        with patch.object(m,"NBA",{"PTS":"s.points"}),patch.object(m,"NBA_POS","p.position"):
            m.recent_rank_query.cache_clear()
            query=m.recent_rank_query("nba").replace("%s","?").replace(
                "AND g.id::text !~ '^006[0-9]{7}$'","").replace("defense_id::text","defense_id")
            args=("2026-10-01","2027-07-01","2026-12-29")
            results={r[0]:r[2:] for r in db.execute(query,args)}
            self.assertEqual(results["A"],(5.0,5))
            self.assertEqual(results["B"],(50.0,5))
            self.assertEqual(results["C"],(13.0,5))
            db.execute("UPDATE player_game_stats SET points=NULL WHERE game_id=4 AND team_id='B' AND player_id=1")
            results={r[0]:r[2:] for r in db.execute(query,args)}
            self.assertEqual(results["A"][1],4)
            db.execute("DELETE FROM player_game_stats WHERE game_id=4 AND team_id='B'")
            results={r[0]:r[2:] for r in db.execute(query,args)}
            self.assertEqual(results["A"][1],4)
            m.recent_rank_query.cache_clear()

    def test_window_cache_is_separate(self):
        class Cursor:
            calls=0
            def execute(self, query, params):
                self.calls+=1
            def fetchall(self):
                return []
        c=Cursor()
        m._cache.clear()
        m.matchup_ranks(c,"nba",(1,2,3))
        m.matchup_ranks(c,"nba",(1,2,3),last_five=True)
        m.matchup_ranks(c,"nba",(1,2,3))
        m.matchup_ranks(c,"nba",(1,2,3),last_five=True)
        self.assertEqual(c.calls,2)
        m._cache.clear()

if __name__=="__main__":
    unittest.main()
