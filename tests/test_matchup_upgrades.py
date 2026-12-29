"""Core regressions for the prospective results and injury history upgrades."""
import ast
import unittest
from pathlib import Path

from injury_history import attach_injury_history, load_injury_history

class Cursor:
    def __init__(self, result_sets):
        self.result_sets = iter(result_sets)
        self.rows = []
        self.calls = []
    def execute(self, sql, params):
        self.calls.append((sql, params))
        self.rows = next(self.result_sets)
    def fetchall(self):
        return self.rows
    def __iter__(self):
        return iter(self.rows)
    def __enter__(self):
        return self
    def __exit__(self,*args):
        pass

class Connection:
    def __init__(self, cursor):
        self._cursor=cursor
    def cursor(self):
        return self._cursor
    def __enter__(self):
        return self
    def __exit__(self,*args):
        pass

class TestMatchupUpgrades(unittest.TestCase):
    def test_out_history_only_same_team_and_deduplicated(self):
        players={1:{"id":1,"team_id":10},2:{"id":"2","team_id":"11"}}
        attach_injury_history(players,[(1,10,"100"),(1,10,"100"),(1,11,"101"),(9,10,"100"),(2,11,"101")])
        self.assertEqual(players[1]["injury_history"],{"team_id":"10","out_game_ids":["100"]})
        self.assertEqual(players[2]["injury_history"]["out_game_ids"],["101"])
    def test_sql_requires_explicit_out_and_final_game(self):
        for league,params in [("nba",(1,2,3)),("nfl",(1,2))]:
            cur=Cursor([[]])
            load_injury_history(cur,{},league,params)
            sql,args=cur.calls[0]
            self.assertEqual(args,params)
            self.assertIn("g.status = 'final'",sql)
            self.assertIn("'out'",sql)
            self.assertIn("NOT EXISTS",sql)
            self.assertIn("checked_at",sql)
            self.assertIn("current_team_id = a.team_id",sql)
    def test_results_final_only_and_preserve_null(self):
        source=ast.parse(Path(__file__).resolve().parents[1].joinpath("app.py").read_text())
        func=next(n for n in source.body if isinstance(n,ast.FunctionDef) and n.name=="player_look_results")
        compiled=compile(ast.Module(body=[func],type_ignores=[]),"app.py","exec")
        for league,keys in [("nba",["PTS","REB","AST","3PM"]),("nfl",["PASS_YDS","RUSH_YDS","REC_YDS","REC"])]:
            cur=Cursor([[("101","final"),("102","scheduled")],[("101","-123",0,5,None,7)]])
            ctx={"database":lambda:Connection(cur)}
            exec(compiled,ctx)
            result=ctx["player_look_results"](league,["101","102"])["games"]
            self.assertEqual(result["102"],{"status":"scheduled","players":{}})
            self.assertEqual(result["101"]["players"]["-123"],dict(zip(keys,[0.,5.,None,7.])))
            self.assertEqual(cur.calls[1][1],(["101"],))
            self.assertIn("g.status = 'final'",cur.calls[1][0])
            if league=="nba": self.assertIn("s.minutes > 0",cur.calls[1][0])

if __name__=="__main__":
    unittest.main()
