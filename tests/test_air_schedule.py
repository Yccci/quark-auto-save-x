import unittest
from datetime import date

from app.sdk.air_schedule import air_weekdays_for_binding, decide_auto_schedule, infer_weekdays_from_dates, is_show_ended
from app.sdk.tmdb_naming import _binding_schedule


class AirScheduleTests(unittest.TestCase):
    def test_weekly_show_uses_one_weekday(self):
        monday = date(2026, 12, 7)
        self.assertEqual(monday.weekday(), 0)
        days = infer_weekdays_from_dates(["2026-12-07", "2026-12-14", "2026-11-30"])
        self.assertEqual(days, [1])

    def test_two_fixed_days_are_kept(self):
        days = infer_weekdays_from_dates(["2026-12-07", "2026-12-09", "2026-12-14"])
        self.assertEqual(days, [1, 3])

    def test_most_days_become_daily(self):
        days = infer_weekdays_from_dates([
            "2026-12-07",
            "2026-12-08",
            "2026-12-09",
            "2026-12-10",
            "2026-12-11",
        ])
        self.assertEqual(days, [1, 2, 3, 4, 5, 6, 7])

    def test_empty_dates(self):
        self.assertIsNone(infer_weekdays_from_dates([]))
        self.assertIsNone(infer_weekdays_from_dates([None, ""]))

    def test_ended_status(self):
        self.assertTrue(is_show_ended("Ended"))
        self.assertTrue(is_show_ended("已完结"))
        self.assertFalse(is_show_ended("Returning Series"))
        self.assertFalse(is_show_ended("本季终"))
        self.assertFalse(is_show_ended("已取消"))

    def test_auto_skips_before_air_day_and_runs_on_it(self):
        task = {"runweek": [1, 2, 3, 4, 5, 6, 7], "enddate": ""}
        monday = decide_auto_schedule(task, date(2026, 12, 7), "Returning Series", ["2026-12-07", "2026-12-14"])
        tuesday = decide_auto_schedule(task, date(2026, 12, 8), "Returning Series", ["2026-12-07", "2026-12-14"])
        self.assertTrue(monday["run"])
        self.assertEqual(monday["weekdays"], [1])
        self.assertFalse(tuesday["run"])
        self.assertEqual(tuesday["reason"], "任务不在执行周期内，跳过")

    def test_ended_show_does_not_run(self):
        task = {"runweek": [1, 2, 3, 4, 5, 6, 7]}
        decision = decide_auto_schedule(task, date(2026, 12, 7), "已完结", ["2026-12-07"])
        self.assertFalse(decision["run"])
        self.assertTrue(decision["ended"])
        self.assertEqual(decision["reason"], "节目已完结，跳过")

    def test_binding_weekdays_clear_when_ended(self):
        self.assertEqual(air_weekdays_for_binding("已完结", ["2026-12-07", "2026-12-14"]), [])
        self.assertEqual(air_weekdays_for_binding("Ended", ["2026-12-07"]), [])
        self.assertEqual(air_weekdays_for_binding("Returning Series", ["2026-12-07", "2026-12-09"]), [1, 3])
        self.assertIsNone(air_weekdays_for_binding("Returning Series", []))

    def test_empty_runweek_does_not_run(self):
        decision = decide_auto_schedule({"runweek": []}, date(2026, 12, 7), "", None)
        self.assertFalse(decision["run"])

    def test_without_air_dates_keeps_selected_weekdays(self):
        task = {"runweek": [1]}
        monday = decide_auto_schedule(task, date(2026, 12, 7), "", None)
        tuesday = decide_auto_schedule(task, date(2026, 12, 8), "", None)
        self.assertTrue(monday["run"])
        self.assertIsNone(monday["weekdays"])
        self.assertFalse(tuesday["run"])

    def test_binding_schedule_skips_episode_fetch_until_requested(self):
        class Service:
            def map_show_status_cn(self, status):
                return "连载中" if status == "Returning Series" else status

            def get_tv_show_episode_air_dates(self, tmdb_id, season_number):
                raise AssertionError("should not fetch episodes before the background request")

        details = {"status": "Returning Series", "seasons": [{"season_number": 1}]}
        pending = _binding_schedule(Service(), 1, "tv", details, fetch_dates=False)
        self.assertFalse(pending["show_ended"])
        self.assertIsNone(pending["air_weekdays"])

        class Dated(Service):
            def get_tv_show_episode_air_dates(self, tmdb_id, season_number):
                return [{"episode_number": 1, "air_date": "2026-12-07"}, {"episode_number": 2, "air_date": "2026-12-14"}]

        ready = _binding_schedule(Dated(), 1, "tv", details, fetch_dates=True)
        self.assertEqual(ready["air_weekdays"], [1])


if __name__ == "__main__":
    unittest.main()
