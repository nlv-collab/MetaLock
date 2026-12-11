# -*- coding: utf-8 -*-
"""Проверки MetaLock без обращения к живому Deadlock API.

Запуск: python -m unittest -v test_app
"""
import json
import os
import tempfile
import time
import unittest

import app


class TempApp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cache, self.old_config, self.old_fetch = app.CACHE_FILE, app.CONFIG_FILE, app.FETCH
        app.CACHE_FILE = os.path.join(self.tmp.name, "cache.json")
        app.CONFIG_FILE = os.path.join(self.tmp.name, "config.json")
        app.save(app.CONFIG_FILE, {"band": "phantom"})
        self.urls = []

    def tearDown(self):
        app.CACHE_FILE, app.CONFIG_FILE, app.FETCH = self.old_cache, self.old_config, self.old_fetch
        self.tmp.cleanup()

    def assets(self):
        return {
            "v": 5, "t": time.time(), "parts": {},
            "heroes": {"mina": 63, "abrams": 6},
            "hero_meta": {
                "63": {"id": 63, "name": "Mina", "popular": {}},
                "6": {"id": 6, "name": "Abrams", "popular": {}},
            },
            "items": {
                "968099481": {"name": "Extra Spirit", "t": 1, "c": "s"},
                "1998374645": {"name": "Mystic Burst", "t": 1, "c": "s"},
                "715762406": {"name": "Restorative Shot", "t": 1, "c": "w"},
            },
            "ability_names": {"193508101": "Rake"},
            "all_names": {"968099481": "Extra Spirit", "1998374645": "Mystic Burst",
                          "715762406": "Restorative Shot", "193508101": "Rake"},
        }

    def cache_with_assets(self):
        c = app.cache()
        c["assets"] = self.assets()
        app.save(app.CACHE_FILE, c)


class HelpersTest(TempApp):
    def test_stat_value(self):
        self.assertEqual(app.stat_value({"value": "630"}), 630.0)
        self.assertIsNone(app.stat_value("нет числа"))

    def test_id_query_keeps_digits(self):
        self.assertEqual(app.id_query([63, "6", "x"]), "63,6")

    def test_compact_props_reads_nested_values_and_skips_sentinels(self):
        props = {
            "BonusMoveSpeed": {"value": "2.0m"},
            "BonusClipSizePercent": {"value": "30"},
            "ChannelMoveSpeed": {"value": "-1"},
            "AbilityUnitTargetLimit": {"value": "1"},
            "Empty": {"value": "0"},
        }
        self.assertEqual(app.compact_props(props), {
            "BonusMoveSpeed": 2.0, "BonusClipSizePercent": 30.0, "AbilityUnitTargetLimit": 1.0,
        })

    def test_nearest_curve(self):
        curve = [{"t": 0}, {"t": 600}, {"t": 1200}]
        self.assertEqual(app.nearest_curve(curve, 640)["t"], 600)


class FlowTest(TempApp):
    def test_normalize_flow(self):
        a = self.assets()
        raw = {
            "nodes": [{"item_id": 968099481, "column": 0, "matches": 900, "players": 800,
                       "wins": 500, "losses": 400, "adjusted_win_rate": 0.555,
                       "avg_net_worth_at_buy": 1800}],
            "edges": [{"from_column": 0, "from_item_id": 968099481,
                       "to_item_id": 1998374645, "matches": 700}],
            "baseline": {"matches": 1000}, "reached_per_column": [1000, 900, 800, 700],
        }
        flow = app.normalize_flow(raw, a)
        n = flow["nodes"][0]
        self.assertEqual(n["name"], "Extra Spirit")
        self.assertEqual(n["wr"], 55.5)
        self.assertEqual(n["buy"], 1800)
        self.assertEqual(flow["edges"][0]["to_name"], "Mystic Burst")
        self.assertEqual(flow["reached"], [1000, 900, 800, 700])

    def test_flow_plan_locks_bought_item(self):
        self.cache_with_assets()

        def fake(url, data=None, headers=None):
            self.urls.append(url)
            return json.dumps({
                "nodes": [{"item_id": 1998374645, "column": 1, "matches": 500, "players": 400,
                           "wins": 260, "losses": 240, "adjusted_win_rate": 0.52}],
                "edges": [], "baseline": {"matches": 500}, "reached_per_column": [500, 450, 0, 0],
            })

        app.FETCH = fake
        out = app.flow_plan({"hero": "Mina", "band": "phantom",
                             "bought": [{"name": "Extra Spirit", "column": 0}]})
        self.assertEqual(out["hero"], "Mina")
        self.assertEqual(out["flow"]["locked"][0]["name"], "Extra Spirit")
        self.assertIn("locked_item_ids=968099481", self.urls[-1])
        self.assertIn("locked_columns=0", self.urls[-1])
        self.assertEqual(out["flow"]["nodes"][0]["name"], "Mystic Burst")


class ReleaseTest(TempApp):
    def test_version_compare(self):
        self.assertGreater(app.version_key("v2.10.0"), app.version_key("2.9.9"))
        self.assertEqual(app.version_key("v2.1"), app.version_key("2.1.0"))

    def test_new_release_has_notes(self):
        def fake(url, data=None, headers=None):
            self.urls.append(url)
            return json.dumps({
                "tag_name": "v9.2.0", "name": "MetaLock 9.2",
                "html_url": "https://github.com/nlv-collab/MetaLock/releases/tag/v9.2.0",
                "published_at": "2026-12-10T10:00:00Z",
                "body": "Новая линия.\nИсправлен разбор матча.",
            })

        app.FETCH = fake
        out = app.release_info(force=True)
        self.assertTrue(out["has_update"])
        self.assertEqual(out["latest"], "v9.2.0")
        self.assertIn("Исправлен разбор", out["notes"])
        self.assertEqual(out["url"], "https://github.com/nlv-collab/MetaLock/releases/tag/v9.2.0")


class MatchTest(TempApp):
    def test_death_rows_are_objects_and_abilities_filtered(self):
        self.cache_with_assets()
        match = {"match_info": {
            "duration_s": 1000, "winning_team": 0, "match_mode": "Normal",
            "players": [
                {"account_id": 111, "player_slot": 0, "hero_id": 63, "team": 0,
                 "kills": 3, "deaths": 2, "assists": 4, "net_worth": 12000, "assigned_lane": 1,
                 "items": [
                     {"game_time_s": 5, "item_id": 193508101},
                     {"game_time_s": 19, "item_id": 715762406},
                 ],
                 "stats": [{"time_stamp_s": 300, "net_worth": 3000, "player_damage": 1000,
                            "kills": 1, "deaths": 1, "assists": 1}],
                 "death_details": [{"game_time_s": 100, "killer_player_slot": 1},
                                   {"game_time_s": 500, "killer_player_slot": 1}]},
                {"account_id": 222, "player_slot": 1, "hero_id": 6, "team": 1,
                 "items": [], "stats": [], "death_details": []},
            ]}}

        def fake(url, data=None, headers=None):
            self.urls.append(url)
            if "/v1/matches/" in url:
                return json.dumps(match)
            if "player-performance-curve" in url:
                return "[]"
            raise AssertionError("неожиданный запрос: " + url)

        app.FETCH = fake
        out = app.match_report({"match_id": "123", "account_id": "111", "band": "phantom"})
        self.assertEqual(out["kills"], 3)
        self.assertEqual(out["deaths"], 2)
        self.assertIsInstance(out["death_rows"], list)
        self.assertEqual(len(out["death_rows"]), 2)
        self.assertEqual(out["death_rows"][0]["killer"], "Abrams")
        self.assertEqual([x["name"] for x in out["items"]], ["Restorative Shot"])


class GameDataTest(unittest.TestCase):
    def test_local_data_is_valid(self):
        path = os.path.join(app.HERE, "data.json")
        with open(path, "r", encoding="utf-8") as f:
            data = app.convert_game_data(json.load(f))
        self.assertTrue(data["H"])
        self.assertTrue(data["I"])
        for hero in data["H"]:
            for path in hero["ps"]:
                self.assertGreaterEqual(len(path["c"]), 1)
                for iid in path["c"]:
                    self.assertIn(iid, data["I"])
        for damage in ("gun", "spirit", "melee"):
            for phase in ("lane", "mid", "late"):
                self.assertIn(phase, data["BASE"][damage])
                for iid in data["BASE"][damage][phase]:
                    self.assertIn(iid, data["I"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
