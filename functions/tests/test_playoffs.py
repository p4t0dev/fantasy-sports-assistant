import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import api_core  # noqa: E402
import playoffs  # noqa: E402

# A 6-team bracket with byes for seeds 1 and 2 - the shape of most of the
# user's leagues (IDP SF Dynasty, week 15 of 2026, nothing played yet).
WINNERS_6 = [
    {"m": 1, "r": 1, "l": None, "w": None, "t1": 4, "t2": 2},
    {"m": 2, "r": 1, "l": None, "w": None, "t1": 3, "t2": 1},
    {"m": 3, "r": 2, "l": None, "w": None, "t1": 7, "t2": None, "t2_from": {"w": 1}},
    {"m": 4, "r": 2, "l": None, "w": None, "t1": 5, "t2": None, "t2_from": {"w": 2}},
    {"p": 5, "m": 5, "r": 2, "l": None, "w": None, "t1": None, "t2": None,
     "t2_from": {"l": 2}, "t1_from": {"l": 1}},
    {"p": 1, "m": 6, "r": 3, "l": None, "w": None, "t1": None, "t2": None,
     "t2_from": {"w": 4}, "t1_from": {"w": 3}},
    {"p": 3, "m": 7, "r": 3, "l": None, "w": None, "t1": None, "t2": None,
     "t2_from": {"l": 4}, "t1_from": {"l": 3}},
]
LOSERS_4 = [
    {"m": 1, "r": 1, "l": None, "w": None, "t1": 10, "t2": 9},
    {"m": 2, "r": 1, "l": None, "w": None, "t1": 6, "t2": 8},
    {"m": 3, "p": 1, "r": 2, "l": None, "w": None, "t1": None, "t2": None,
     "t2_from": {"w": 2}, "t1_from": {"w": 1}},
    {"m": 4, "p": 3, "r": 2, "l": None, "w": None, "t1": None, "t2": None,
     "t2_from": {"l": 2}, "t1_from": {"l": 1}},
]


def league(**settings):
    base = {"playoff_week_start": 15, "playoff_teams": 6, "playoff_round_type": 0,
            "playoff_type": 0}
    return {"league_id": "x", "status": "post_season", "total_rosters": 10,
            "settings": {**base, **settings}}


def played(bracket, m, w, l):
    """The bracket after match `m` went to `w`, the way Sleeper fills it in."""
    out = [dict(x) for x in bracket]
    for x in out:
        if x["m"] == m:
            x["w"], x["l"] = w, l
    for x in out:
        for side in ("t1", "t2"):
            src = x.get(f"{side}_from") or {}
            for outcome, k in src.items():
                if k == m:
                    x[side] = w if outcome == "w" else l
    return out


class WeeksTest(unittest.TestCase):

    def test_rounds_follow_the_playoff_teams(self):
        self.assertEqual(playoffs.playoff_rounds({"playoff_teams": 6}), 3)
        self.assertEqual(playoffs.playoff_rounds({"playoff_teams": 8}), 3)
        self.assertEqual(playoffs.playoff_rounds({"playoff_teams": 4}), 2)
        self.assertEqual(playoffs.playoff_rounds({}), 0)

    def test_week_per_round_and_final_week(self):
        s = league()["settings"]
        self.assertEqual(playoffs.round_weeks(s, 3), {1: [15], 2: [16], 3: [17]})
        self.assertEqual(playoffs.final_week(s), 17)
        self.assertEqual(playoffs.round_weeks({**s, "playoff_round_type": 2}, 2),
                         {1: [15, 16], 2: [17, 18]})
        self.assertIsNone(playoffs.final_week({"playoff_week_start": 0}))

    def test_postseason_starts_with_the_status_or_the_week(self):
        self.assertTrue(playoffs.in_playoffs(league(), 15))
        regular = {**league(), "status": "in_season"}
        self.assertFalse(playoffs.in_playoffs(regular, 14))
        self.assertTrue(playoffs.in_playoffs(regular, 15))
        self.assertFalse(playoffs.in_playoffs({**league(), "status": "complete"}, 15))


class StandingTest(unittest.TestCase):

    def test_first_round_is_a_title_race(self):
        s = playoffs.standing(league(), 4, WINNERS_6, LOSERS_4, 15)
        self.assertTrue(s["alive"])
        self.assertTrue(s["playing"])
        self.assertEqual(s["stakes"], "title")
        self.assertEqual(s["round_name"], "Viertelfinale")
        self.assertEqual(s["weeks"], [15, 16, 17])

    def test_a_bye_is_alive_but_not_playing(self):
        s = playoffs.standing(league(), 5, WINNERS_6, LOSERS_4, 15)
        self.assertTrue(s["alive"])
        self.assertFalse(s["playing"])
        self.assertEqual(s["next_week"], 16)
        self.assertIn("Freilos, weiter in W16", s["label"])
        self.assertEqual(playoffs.horizon([15, 16, 17], s), [0, 1, 1])

    def test_a_first_round_loser_plays_for_fifth(self):
        after = played(WINNERS_6, 1, 2, 4)
        s = playoffs.standing(league(), 4, after, LOSERS_4, 16)
        self.assertTrue(s["alive"])
        self.assertEqual(s["stakes"], "place")
        self.assertEqual(s["label"], "Spiel um Platz 5")
        self.assertEqual(s["weeks"], [16])

    def test_out_once_every_match_is_played(self):
        after = played(played(WINNERS_6, 1, 2, 4), 5, 1, 4)
        s = playoffs.standing(league(), 4, after, LOSERS_4, 17)
        self.assertFalse(s["alive"])
        self.assertEqual(s["final_place"], 6)
        self.assertIsNone(playoffs.horizon([17], s))

    def test_the_champion(self):
        b = played(played(played(WINNERS_6, 1, 4, 2), 3, 4, 7), 4, 5, 3)
        b = played(b, 6, 4, 5)
        s = playoffs.standing(league(), 4, b, LOSERS_4, 18)
        self.assertEqual(s["label"], "Meister 🏆")

    def test_toilet_bowl_until_the_bottom_is_escaped(self):
        # playoff_type 0: the roster with fewer points is `w` and advances.
        s = playoffs.standing(league(), 10, WINNERS_6, LOSERS_4, 15)
        self.assertEqual(s["bracket"], "losers")
        self.assertEqual(s["stakes"], "toilet")
        self.assertIn("Toilet Bowl", s["label"])
        escaped = playoffs.standing(league(), 10, WINNERS_6, played(LOSERS_4, 1, 9, 10), 16)
        self.assertEqual(escaped["stakes"], "place")
        self.assertEqual(escaped["label"], "Spiel um Platz 7")  # 7th vs 8th of 10

    def test_last_place_in_a_toilet_bowl(self):
        b = played(played(played(LOSERS_4, 1, 9, 10), 2, 6, 8), 3, 6, 9)
        self.assertEqual(playoffs.standing(league(), 6, WINNERS_6, b, 17)["final_place"], 10)
        self.assertEqual(playoffs.standing(league(), 9, WINNERS_6, b, 17)["final_place"], 9)

    def test_consolation_bracket(self):
        s = playoffs.standing(league(playoff_type=1), 10, WINNERS_6, LOSERS_4, 15)
        self.assertEqual(s["stakes"], "consolation")
        self.assertTrue(s["label"].startswith("Trostrunde"))

    def test_not_in_any_bracket(self):
        s = playoffs.standing(league(), 30, WINNERS_6, LOSERS_4, 15)
        self.assertFalse(s["alive"])
        self.assertEqual(s["label"], "Nicht in den Playoffs")


class UnseatedRoundTest(unittest.TestCase):
    """8-team brackets (Wheely Fun, RFL): round 2 has no `from` until round 1 is in."""

    BRACKET = (
        [{"m": i, "r": 1, "l": None, "w": None, "t1": 2 * i - 1, "t2": 2 * i} for i in range(1, 5)]
        + [{"m": i, "r": 2, "l": None, "w": None, "t1": None, "t2": None} for i in range(5, 9)]
        + [{"p": 1, "m": 9, "r": 3, "l": None, "w": None, "t1": None, "t2": None,
            "t1_from": {"w": 5}, "t2_from": {"w": 6}},
           {"p": 3, "m": 10, "r": 3, "l": None, "w": None, "t1": None, "t2": None,
            "t1_from": {"l": 5}, "t2_from": {"l": 6}}]
    )

    def test_every_round_counts_before_round_one_is_played(self):
        s = playoffs.standing(league(playoff_teams=8), 1, self.BRACKET, [], 15)
        self.assertEqual(s["weeks"], [15, 16, 17])
        self.assertEqual(s["stakes"], "title")

    def test_a_seat_left_empty_after_our_match_is_not_ours(self):
        b = [dict(x) for x in self.BRACKET]
        b[0].update(w=2, l=1)
        s = playoffs.standing(league(playoff_teams=8), 1, b, [], 16)
        self.assertFalse(s["alive"])


class LeagueWindowTest(unittest.TestCase):

    WEEKLY = {"weeks": [15, 16, 17, 18]}

    def test_weeks_after_the_final_are_cut(self):
        weekly, weights = api_core.league_window(self.WEEKLY, league())
        self.assertEqual(weekly["weeks"], [15, 16, 17])
        self.assertIsNone(weights)

    def test_a_bye_weighs_nothing(self):
        s = playoffs.standing(league(), 5, WINNERS_6, LOSERS_4, 15)
        weekly, weights = api_core.league_window(self.WEEKLY, league(), s)
        self.assertEqual(weekly["weeks"], [15, 16, 17])
        self.assertEqual(weights, [0, 1, 1])

    def test_a_league_without_playoffs_keeps_the_window(self):
        chopped = {"settings": {"type": 3, "playoff_week_start": 0}}
        weekly, _ = api_core.league_window(self.WEEKLY, chopped)
        self.assertEqual(weekly["weeks"], [15, 16, 17, 18])

    def test_skip_reasons(self):
        self.assertIsNone(api_core._playoff_skip(None))
        self.assertEqual(api_core._playoff_skip({"alive": False, "playing": False}), "eliminated")
        self.assertEqual(api_core._playoff_skip({"alive": True, "playing": False}), "playoff_bye")
        self.assertIsNone(api_core._playoff_skip({"alive": True, "playing": True}))


if __name__ == "__main__":
    unittest.main()
