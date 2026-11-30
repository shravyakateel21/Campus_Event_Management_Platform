"""Unit tests for the team-event rules in teams.py (no database needed).

Run from the project folder:   python -m unittest discover tests -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import teams  # noqa: E402


class TeamRuleTests(unittest.TestCase):
    def test_team_complete_at_the_minimum(self):
        self.assertFalse(teams.is_complete(2, 3))
        self.assertTrue(teams.is_complete(3, 3))
        self.assertTrue(teams.is_complete(4, 3))

    def test_event_needs_enough_complete_teams(self):
        ok, message = teams.event_status(5, 5)
        self.assertTrue(ok)
        ok, message = teams.event_status(2, 5)
        self.assertFalse(ok)
        self.assertIn("3 more complete teams are required", message)
        self.assertIn("1 more complete team is required", teams.event_status(4, 5)[1])

    def test_settings_validation(self):
        self.assertIsNone(teams.validate_settings(2, 4, 2))
        self.assertIsNotNone(teams.validate_settings(1, 4, 2))     # a team needs 2+ people
        self.assertIsNotNone(teams.validate_settings(5, 4, 2))     # min above max
        self.assertIsNotNone(teams.validate_settings(2, 4, 0))     # at least one team

    def test_join_codes(self):
        codes = {teams.make_code() for _ in range(200)}
        self.assertTrue(all(len(c) == 6 and not set(c) & set("01OI") for c in codes))


if __name__ == "__main__":
    unittest.main()
