import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from checker.config_store import apply_site_layout, ensure_state, load_config, save_config
from checker.logic import (
    acknowledge,
    booking_window,
    collect_alerts,
    crawl_end,
    failure_should_send,
    forget_courts,
    format_weekdays,
    fresh_state,
    needs_state_save,
    in_sleep,
    failure_history_message,
    is_status_command,
    note_court_results,
    observed_slots,
    overlaps,
    parse_event_titles,
    record_alert_history,
    record_failure_history,
    retain_unreadable_open,
    render_alert,
    render_open_now,
    within_hours,
)
from checker.settings import apply_callback, apply_text, parse_court_address


class SleepTests(unittest.TestCase):
    def test_same_times_mean_no_sleep(self):
        now = datetime(2026, 11, 14, 3, 0, tzinfo=ZoneInfo("Asia/Seoul"))
        self.assertFalse(in_sleep(now, "02:00", "02:00"))

    def test_window_and_overnight(self):
        seoul = ZoneInfo("Asia/Seoul")
        self.assertTrue(in_sleep(datetime(2026, 11, 14, 2, 0, tzinfo=seoul), "02:00", "06:00"))
        self.assertFalse(in_sleep(datetime(2026, 11, 14, 6, 0, tzinfo=seoul), "02:00", "06:00"))
        self.assertTrue(in_sleep(datetime(2026, 11, 14, 23, 30, tzinfo=seoul), "23:00", "07:00"))
        self.assertTrue(in_sleep(datetime(2026, 11, 14, 1, 0, tzinfo=seoul), "23:00", "07:00"))
        self.assertFalse(in_sleep(datetime(2026, 11, 14, 12, 0, tzinfo=seoul), "23:00", "07:00"))


class CheckTimeTests(unittest.TestCase):
    def test_same_slots_still_save_when_time_changes(self):
        previous = fresh_state()
        previous["initialized"] = True
        previous["last_check"] = "2026-11-22 10:12:00"
        previous["slots"] = {"73|2026-11-23|20:00-22:00": False}
        current = json.loads(json.dumps(previous))
        current["last_check"] = "2026-11-22 10:13:04"
        self.assertTrue(needs_state_save(previous, current))

    def test_unchanged_state_does_not_save(self):
        previous = fresh_state()
        previous["last_check"] = "2026-11-22 10:12:00"
        self.assertFalse(needs_state_save(previous, json.loads(json.dumps(previous))))


class ParseTests(unittest.TestCase):
    def test_occupied_rest_and_cancelled(self):
        rest, ranges = parse_event_titles(
            [
                "[신청]18:00 ~ 20:00 클럽(홍*동)",
                "[취소]10:00 ~ 12:00 취소팀",
                "[휴관] 정기휴관",
            ]
        )
        self.assertTrue(rest)
        self.assertEqual(ranges, [("18:00", "20:00")])

    def test_overlap_edges(self):
        self.assertTrue(overlaps("18:00-20:00", "19:00", "21:00"))
        self.assertFalse(overlaps("18:00-20:00", "20:00", "22:00"))
        self.assertTrue(within_hours("18:00-20:00", "08:00", "22:00"))
        self.assertFalse(within_hours("06:00-08:00", "08:00", "22:00"))


class AlertTests(unittest.TestCase):
    def test_first_run_is_baseline(self):
        state = fresh_state()
        sent = collect_alerts(state, {"73|2026-11-20|18:00-20:00": True}, False, "2026-11-14")
        self.assertEqual(sent, [])
        self.assertTrue(state["initialized"])
        self.assertTrue(state["slots"]["73|2026-11-20|18:00-20:00"])

    def test_edge_and_repeat_and_reopen(self):
        state = fresh_state()
        state["initialized"] = True
        key = "73|2026-11-20|18:00-20:00"
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [key])
        self.assertEqual(state["last_alerts"], [key])
        acknowledge(state, sent)
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [])
        state["slots"][key] = False
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [key])
        self.assertEqual(state["last_alerts"], [key])
        record_alert_history(state, "2026-11-14 10:00:00")
        self.assertEqual(state["alert_history"][0]["keys"], [key])
        acknowledge(state, sent)
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [])
        self.assertEqual(state["last_alerts"], [])
        record_alert_history(state, "2026-11-14 10:01:00")
        self.assertEqual(len(state["alert_history"]), 1)
        collect_alerts(state, {key: False}, False, "2026-11-14")
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [key])
        self.assertEqual(state["last_alerts"], [key])

    def test_new_occupied_key_does_not_alert(self):
        state = fresh_state()
        state["initialized"] = True
        key = "73|2026-11-20|18:00-20:00"
        sent = collect_alerts(state, {key: False}, False, "2026-11-14")
        self.assertEqual(sent, [])
        self.assertFalse(state["slots"][key])

    def test_muted_new_open_key_is_queued(self):
        state = fresh_state()
        state["initialized"] = True
        key = "73|2026-11-20|18:00-20:00"
        sent = collect_alerts(state, {key: True}, True, "2026-11-14")
        self.assertEqual(sent, [])
        self.assertEqual(state["pending"], [key])
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [key])

    def test_alert_history_keeps_ten(self):
        state = fresh_state()
        for index in range(12):
            state["last_alerts"] = [f"73|2026-11-{20 + (index % 5)}|18:00-20:00"]
            record_alert_history(state, f"2026-11-14 10:{index:02d}:00")
        self.assertEqual(len(state["alert_history"]), 10)
        self.assertEqual(state["alert_history"][0]["at"], "2026-11-14 10:11:00")

    def test_muted_queues_until_later(self):
        state = fresh_state()
        state["initialized"] = True
        key = "73|2026-11-20|18:00-20:00"
        state["slots"][key] = False
        sent = collect_alerts(state, {key: True}, True, "2026-11-14")
        self.assertEqual(sent, [])
        self.assertEqual(state["last_alerts"], [key])
        self.assertIn(key, state["pending"])
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [key])
        acknowledge(state, sent)
        self.assertNotIn(key, state["pending"])

    def test_muted_reopen_is_queued_once(self):
        state = fresh_state()
        state["initialized"] = True
        key = "73|2026-11-20|18:00-20:00"
        state["slots"][key] = True
        collect_alerts(state, {key: False}, True, "2026-11-14")
        collect_alerts(state, {key: True}, True, "2026-11-14")
        self.assertEqual(state["pending"], [key])
        sent = collect_alerts(state, {key: False}, False, "2026-11-14")
        self.assertEqual(sent, [])

    def test_failed_send_can_retry(self):
        state = fresh_state()
        state["initialized"] = True
        key = "73|2026-11-20|18:00-20:00"
        state["slots"][key] = False
        sent = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent, [key])
        sent_again = collect_alerts(state, {key: True}, False, "2026-11-14")
        self.assertEqual(sent_again, [key])

    def test_message_groups_courts(self):
        config = {
            "watches": [
                {"id": 73, "name": "시민C https://example.test/73", "url": "https://example.test/73"},
                {"id": 47, "name": "3번", "url": "https://example.test/47"},
            ]
        }
        text = render_alert(
            config,
            [
                "47|2026-11-21|20:00-22:00",
                "73|2026-11-20|18:00-20:00",
                "73|2026-11-20|18:00-20:00",
            ],
        )
        self.assertIn("2026-11-20 (금)", text)
        self.assertIn("시민C 18:00-20:00", text)
        self.assertLess(text.index("2026-11-20 (금)"), text.index("시민C"))
        self.assertLess(text.index("시민C"), text.index("2026-11-21 (토)"))
        self.assertLess(text.index("2026-11-21 (토)"), text.index("3번"))
        self.assertTrue(text.endswith("먼저 예약될 수 있습니다"))
        self.assertNotIn("http", text)
        self.assertNotIn("example.test", text)

    def test_failure_notifies_after_five_consecutive_on_same_court(self):
        state = fresh_state()
        from checker.logic import acknowledge_failure, note_recovery

        for _ in range(4):
            note_court_results(state, ["66"], ["47"])
            self.assertFalse(failure_should_send(state, False))
        self.assertEqual(state["failure_streaks"], {"66": 4})
        note_court_results(state, ["66"], ["47"])
        self.assertEqual(state["failure_streaks"]["66"], 5)
        self.assertNotIn("47", state["failure_streaks"])
        self.assertFalse(failure_should_send(state, True))
        self.assertTrue(state["failure_pending"])
        self.assertTrue(failure_should_send(state, False))
        acknowledge_failure(state)
        note_court_results(state, ["66"], ["47"])
        self.assertFalse(failure_should_send(state, False))
        note_court_results(state, ["47"], ["66"])
        self.assertNotIn("66", state["failure_streaks"])
        self.assertEqual(state["failure_streaks"], {"47": 1})
        self.assertFalse(failure_should_send(state, False))
        note_recovery(state)
        self.assertEqual(state["failure_streaks"], {})
        for _ in range(5):
            note_court_results(state, ["66"], [])
        self.assertTrue(failure_should_send(state, False))

    def test_failure_history_groups_court_numbers(self):
        text = failure_history_message(
            [
                "테니스장(7번)(하드코트)",
                "테니스장(8번)(하드코트)",
                "실내테니스장 시민C코트",
            ]
        )
        self.assertEqual(text, "테니스장(7번, 8번), 실내테니스장 시민C코트를 읽지 못했습니다.")
        self.assertEqual(
            failure_history_message(["테니스장(7번)(하드코트)"]),
            "테니스장(7번)을 읽지 못했습니다.",
        )
        state = fresh_state()
        state["open_now"] = ["47|2026-11-24|20:00-22:00"]
        previous = ["66|2026-11-24|20:00-22:00", "47|2026-11-24|20:00-22:00"]
        retain_unreadable_open(state, previous, ["66"])
        self.assertEqual(
            state["open_now"],
            ["47|2026-11-24|20:00-22:00", "66|2026-11-24|20:00-22:00"],
        )

    def test_failure_history_keeps_each_attempt(self):
        state = fresh_state()
        message = "예약 화면을 읽지 못했습니다."
        record_failure_history(state, "2026-11-14 10:00:00", message)
        record_failure_history(state, "2026-11-14 10:01:00", message)
        self.assertEqual(state["alert_history"], [])
        self.assertEqual(len(state["error_history"]), 2)
        self.assertEqual(state["error_history"][0]["at"], "2026-11-14 10:01:00")
        self.assertEqual(state["error_history"][0]["error"], message)
        self.assertEqual(state["error_history"][1]["error"], message)
        state["last_alerts"] = ["73|2026-11-20|18:00-20:00"]
        record_alert_history(state, "2026-11-14 10:02:00")
        self.assertEqual(len(state["alert_history"]), 1)
        self.assertEqual(len(state["error_history"]), 2)

    def test_saved_error_rows_move_out_of_alert_history(self):
        state = ensure_state(
            {
                "alert_history": [
                    {"at": "2026-11-14 10:02:00", "keys": ["73|2026-11-20|18:00-20:00"]},
                    {"at": "2026-11-14 10:01:00", "error": "테니스장(7번)을 읽지 못했습니다."},
                ]
            }
        )
        self.assertEqual(len(state["alert_history"]), 1)
        self.assertEqual(state["alert_history"][0]["keys"], ["73|2026-11-20|18:00-20:00"])
        self.assertEqual(state["error_history"][0]["error"], "테니스장(7번)을 읽지 못했습니다.")

    def test_error_history_keeps_fifty(self):
        state = fresh_state()
        for index in range(55):
            record_failure_history(state, f"2026-11-14 10:{index:02d}:00", "테니스장(7번)을 읽지 못했습니다.")
        self.assertEqual(len(state["error_history"]), 50)
        self.assertEqual(state["error_history"][0]["at"], "2026-11-14 10:54:00")
        self.assertEqual(state["alert_history"], [])


class CalendarTests(unittest.TestCase):
    def test_grey_rest_and_weekday_filters(self):
        config = {
            "lookahead_days": 2,
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekdays": [4],
                    "slots": ["18:00-20:00", "06:00-08:00"],
                }
            ],
        }
        friday = date(2026, 11, 13)
        calendars = {
            "73": {
                "2026-11-13": {"grey": False, "rest": False, "ranges": [("18:00", "20:00")]},
                "2026-11-14": {"grey": True, "rest": False, "ranges": []},
            }
        }
        observed = observed_slots(config, calendars, friday)
        self.assertFalse(observed["73|2026-11-13|18:00-20:00"])
        self.assertTrue(observed["73|2026-11-13|06:00-08:00"])
        self.assertNotIn("73|2026-11-14|18:00-20:00", observed)

    def test_missing_day_is_not_treated_as_open(self):
        config = {
            "lookahead_days": 1,
            "watches": [
                {
                    "id": 47,
                    "enabled": True,
                    "open": "08:00",
                    "close": "22:00",
                    "weekdays": [5],
                    "slots": ["18:00-20:00"],
                }
            ],
        }
        self.assertEqual(observed_slots(config, {"47": {}}, date(2026, 11, 14)), {})

    def test_weekday_and_weekend_slots_differ(self):
        friday = date(2026, 11, 20)
        saturday = date(2026, 11, 21)
        config = {
            "booking_groups": [{"courts": [73], "after_days": 0, "days": 2}],
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekday_slots": ["20:00-22:00"],
                    "weekend_slots": ["08:00-10:00"],
                }
            ],
        }
        calendars = {"73": _open_days(friday, saturday)}
        observed = observed_slots(config, calendars, friday)
        self.assertTrue(observed["73|2026-11-20|20:00-22:00"])
        self.assertNotIn("73|2026-11-20|08:00-10:00", observed)
        self.assertTrue(observed["73|2026-11-21|08:00-10:00"])
        self.assertNotIn("73|2026-11-21|20:00-22:00", observed)

    def test_stadium_sunday_evening_is_not_bookable(self):
        saturday = date(2026, 11, 21)
        sunday = date(2026, 11, 22)
        config = {
            "booking_groups": [
                {"id": "stadium", "courts": [73], "after_days": 0, "days": 2},
                {"id": "sapryang", "courts": [47], "after_days": 0, "days": 2},
            ],
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekday_slots": [],
                    "weekend_slots": ["18:00-20:00", "20:00-22:00"],
                    "extras": [
                        {"weekdays": [6], "dates": [], "slots": ["18:00-20:00", "20:00-22:00"], "replace": False},
                    ],
                },
                {
                    "id": 47,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekday_slots": [],
                    "saturday_slots": ["18:00-20:00"],
                    "sunday_slots": ["18:00-20:00", "20:00-22:00"],
                },
            ],
        }
        calendars = {
            "73": _open_days(saturday, sunday),
            "47": _open_days(saturday, sunday),
        }
        observed = observed_slots(config, calendars, saturday)
        self.assertTrue(observed["73|2026-11-21|18:00-20:00"])
        self.assertTrue(observed["73|2026-11-21|20:00-22:00"])
        self.assertNotIn("73|2026-11-22|18:00-20:00", observed)
        self.assertNotIn("73|2026-11-22|20:00-22:00", observed)
        self.assertTrue(observed["47|2026-11-22|18:00-20:00"])
        self.assertNotIn("47|2026-11-21|20:00-22:00", observed)

    def test_empty_closed_slots_keep_sunday_evening(self):
        sunday = date(2026, 11, 22)
        config = {
            "booking_groups": [
                {
                    "id": "stadium",
                    "courts": [73],
                    "after_days": 0,
                    "days": 1,
                    "closed_slots": [],
                }
            ],
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekday_slots": [],
                    "sunday_slots": ["20:00-22:00"],
                    "saturday_slots": [],
                }
            ],
        }
        observed = observed_slots(config, {"73": _open_days(sunday, sunday)}, sunday)
        self.assertTrue(observed["73|2026-11-22|20:00-22:00"])

    def test_old_sunday_closed_slot_is_replaced(self):
        sunday = date(2026, 11, 22)
        config = {
            "booking_groups": [
                {
                    "id": "stadium",
                    "courts": [73],
                    "after_days": 0,
                    "days": 1,
                    "closed_slots": [{"weekdays": [6], "slots": ["20:00-22:00"]}],
                }
            ],
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekday_slots": [],
                    "sunday_slots": ["18:00-20:00", "20:00-22:00"],
                    "saturday_slots": [],
                }
            ],
        }
        observed = observed_slots(config, {"73": _open_days(sunday, sunday)}, sunday)
        self.assertNotIn("73|2026-11-22|18:00-20:00", observed)
        self.assertNotIn("73|2026-11-22|20:00-22:00", observed)

    def test_extra_slots_add_and_replace(self):
        friday = date(2026, 11, 20)
        wednesday = date(2026, 11, 18)
        config = {
            "booking_groups": [{"courts": [73], "after_days": 0, "days": 5}],
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekday_slots": ["20:00-22:00"],
                    "weekend_slots": [],
                    "extras": [
                        {
                            "weekdays": [2],
                            "dates": [],
                            "slots": ["18:00-20:00"],
                            "replace": False,
                        },
                        {
                            "weekdays": [],
                            "dates": ["2026-11-20"],
                            "slots": ["10:00-12:00"],
                            "replace": True,
                        },
                    ],
                }
            ],
        }
        calendars = {"73": _open_days(wednesday, friday)}
        observed = observed_slots(config, calendars, wednesday)
        self.assertTrue(observed["73|2026-11-18|20:00-22:00"])
        self.assertTrue(observed["73|2026-11-18|18:00-20:00"])
        self.assertTrue(observed["73|2026-11-20|10:00-12:00"])
        self.assertNotIn("73|2026-11-20|20:00-22:00", observed)

    def test_booking_groups_limit_each_court(self):
        today = date(2026, 11, 15)
        config = {
            "booking_groups": [
                {"id": "stadium", "courts": [73], "after_days": 2, "days": 14},
                {"id": "sapryang", "courts": [47, 64, 66, 67], "after_days": 1, "days": 15},
            ],
            "watches": [
                {
                    "id": 73,
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekdays": list(range(7)),
                    "slots": ["20:00-22:00"],
                },
                {
                    "id": 47,
                    "enabled": True,
                    "open": "08:00",
                    "close": "22:00",
                    "weekdays": list(range(7)),
                    "slots": ["20:00-22:00"],
                },
            ],
        }
        calendars = {
            "73": _open_days(date(2026, 11, 15), date(2026, 12, 5)),
            "47": _open_days(date(2026, 11, 15), date(2026, 12, 5)),
        }
        observed = observed_slots(config, calendars, today)
        self.assertEqual(booking_window(config, 73, today), (date(2026, 11, 17), date(2026, 11, 30)))
        self.assertEqual(booking_window(config, 47, today), (date(2026, 11, 16), date(2026, 11, 30)))
        self.assertEqual(crawl_end(config, today), date(2026, 11, 30))
        self.assertNotIn("73|2026-11-16|20:00-22:00", observed)
        self.assertTrue(observed["73|2026-11-17|20:00-22:00"])
        self.assertTrue(observed["73|2026-11-30|20:00-22:00"])
        self.assertNotIn("73|2026-12-01|20:00-22:00", observed)
        self.assertNotIn("47|2026-11-15|20:00-22:00", observed)
        self.assertTrue(observed["47|2026-11-16|20:00-22:00"])
        self.assertTrue(observed["47|2026-11-30|20:00-22:00"])
        self.assertNotIn("47|2026-12-01|20:00-22:00", observed)

    def test_release_trims_last_day_before_open(self):
        today = date(2026, 11, 26)
        seoul = ZoneInfo("Asia/Seoul")
        config = {
            "booking_groups": [
                {
                    "id": "sapryang",
                    "courts": [47],
                    "after_days": 1,
                    "days": 30,
                    "release": "09:00",
                }
            ],
            "watches": [
                {
                    "id": 47,
                    "enabled": True,
                    "open": "08:00",
                    "close": "22:00",
                    "weekdays": list(range(7)),
                    "slots": ["20:00-22:00"],
                }
            ],
        }
        before = datetime(2026, 11, 26, 8, 59, tzinfo=seoul)
        after = datetime(2026, 11, 26, 9, 0, tzinfo=seoul)
        self.assertEqual(
            booking_window(config, 47, today, before),
            (date(2026, 11, 27), date(2026, 12, 25)),
        )
        self.assertEqual(
            booking_window(config, 47, today, after),
            (date(2026, 11, 27), date(2026, 12, 26)),
        )
        self.assertEqual(crawl_end(config, today, before), date(2026, 12, 25))
        self.assertEqual(crawl_end(config, today, after), date(2026, 12, 26))
        calendars = {"47": _open_days(date(2026, 11, 26), date(2026, 12, 26))}
        early = observed_slots(config, calendars, today, before)
        late = observed_slots(config, calendars, today, after)
        self.assertNotIn("47|2026-12-26|20:00-22:00", early)
        self.assertTrue(late["47|2026-12-26|20:00-22:00"])

    def test_empty_release_keeps_full_window(self):
        today = date(2026, 11, 26)
        seoul = ZoneInfo("Asia/Seoul")
        now = datetime(2026, 11, 26, 8, 0, tzinfo=seoul)
        config = {
            "booking_groups": [
                {"courts": [47], "after_days": 1, "days": 30, "release": ""}
            ]
        }
        self.assertEqual(
            booking_window(config, 47, today, now),
            (date(2026, 11, 27), date(2026, 12, 26)),
        )

    def test_status_command_is_exact(self):
        self.assertTrue(is_status_command("", "확인"))
        self.assertTrue(is_status_command("확인", ""))
        self.assertTrue(is_status_command("", "체크"))
        self.assertTrue(is_status_command("체크", ""))
        self.assertFalse(is_status_command("", "체크요"))
        self.assertFalse(is_status_command("지금 빈 시간", "지금 빈 시간이 없습니다."))
        self.assertFalse(is_status_command("코트 감시 실패", "예약 화면을 읽지 못했습니다. 다음 검사에서 다시 확인합니다."))
        text = render_open_now(
            {"watches": [{"id": 73, "name": "시민C"}]},
            ["73|2026-11-17|20:00-22:00"],
        )
        self.assertTrue(text.startswith("지금 빈 시간"))
        self.assertIn("2026-11-17 (화)", text)
        self.assertIn("시민C 20:00-22:00", text)
        self.assertLess(text.index("2026-11-17 (화)"), text.index("시민C"))
        self.assertNotIn("http", text)


def _open_days(start: date, end: date) -> dict:
    days = {}
    current = start
    while current <= end:
        days[current.isoformat()] = {"grey": False, "rest": False, "ranges": []}
        current += timedelta(days=1)
    return days


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "alerts_enabled": True,
            "lookahead_days": 14,
            "sleep": {"start": "02:00", "end": "06:00"},
            "presets": [
                {
                    "id": "eve",
                    "label": "평일 저녁",
                    "weekdays": [0, 1, 2, 3, 4],
                    "slots": ["18:00-20:00", "20:00-22:00"],
                }
            ],
            "watches": [
                {
                    "id": 73,
                    "name": "시민C",
                    "enabled": True,
                    "open": "06:00",
                    "close": "22:00",
                    "weekdays": [0, 1, 2, 3, 4],
                    "slots": ["18:00-20:00"],
                }
            ],
        }
        self.state = fresh_state()

    def test_other_actions_are_absolute(self):
        text, _markup, changed, test = apply_callback(self.config, self.state, "ce:73:0")
        self.assertTrue(changed)
        self.assertFalse(test)
        self.assertFalse(self.config["watches"][0]["enabled"])
        apply_callback(self.config, self.state, "ce:73:0")
        self.assertFalse(self.config["watches"][0]["enabled"])
        self.assertIn("껐습니다", text)

    def test_slot_preset_sleep_and_days(self):
        apply_callback(self.config, self.state, "ts:73:20:1")
        self.assertIn("20:00-22:00", self.config["watches"][0]["slots"])
        apply_callback(self.config, self.state, "ps:73:eve")
        self.assertEqual(self.config["watches"][0]["slots"], ["18:00-20:00", "20:00-22:00"])
        self.assertEqual(self.config["watches"][0]["weekdays"], [0, 1, 2, 3, 4])
        apply_callback(self.config, self.state, "ss:2307")
        self.assertEqual(self.config["sleep"], {"start": "23:00", "end": "07:00"})
        apply_text(self.config, self.state, "00:30-08:15")
        self.assertIsNone(self.state["awaiting"])
        apply_callback(self.config, self.state, "ss:ask")
        text, _markup, changed, _test = apply_text(self.config, self.state, "23:30 07:10")
        self.assertTrue(changed)
        self.assertEqual(self.config["sleep"]["start"], "23:30")
        self.assertIn("23:30-07:10", text)
        apply_callback(self.config, self.state, "dy:7")
        self.assertEqual(self.config["lookahead_days"], 7)
        apply_callback(self.config, self.state, "al:0")
        self.assertFalse(self.config["alerts_enabled"])
        self.assertEqual(format_weekdays([0, 1, 2, 3, 4]), "평일")

    def test_address_can_be_added_changed_and_removed(self):
        self.assertEqual(
            parse_court_address("https://www.yssisul.or.kr/rent/#/80/rent/step1"),
            (80, "https://www.yssisul.or.kr/rent/#/80/rent/step1"),
        )
        self.assertEqual(parse_court_address("80")[0], 80)
        self.state["slots"]["73|2026-11-20|18:00-20:00"] = True
        self.state["open_now"] = ["73|2026-11-20|18:00-20:00"]
        apply_callback(self.config, self.state, "uu:73")
        text, _markup, changed, _test = apply_text(
            self.config,
            self.state,
            "https://www.yssisul.or.kr/rent/#/80/rent/step1",
        )
        self.assertTrue(changed)
        self.assertEqual(self.config["watches"][0]["id"], 80)
        self.assertIn("/80/", self.config["watches"][0]["url"])
        self.assertIn("저장했습니다", text)
        self.assertEqual(self.state["slots"], {})
        apply_callback(self.config, self.state, "ua")
        text, _markup, changed, _test = apply_text(self.config, self.state, "47")
        self.assertTrue(changed)
        self.assertEqual(self.config["watches"][1]["id"], 47)
        self.assertIn("추가했습니다", text)
        apply_text(self.config, self.state, "47")
        forget_courts(self.state, set())
        apply_callback(self.config, self.state, "ud:47")
        self.assertEqual([watch["id"] for watch in self.config["watches"]], [80])

    def test_yaml_keeps_clock_strings(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.yaml"
            save_config(path, self.config)
            loaded = load_config(path)
            saved = path.read_text(encoding="utf-8")
        self.assertEqual(loaded["sleep"]["start"], "02:00")
        self.assertIn('"02:00"', saved)
        self.assertIsInstance(loaded["watches"][0]["id"], int)
        self.assertEqual(loaded["watches"][0]["slots"], ["18:00-20:00"])


class SiteLayoutTest(unittest.TestCase):
    def test_splits_indoor_outdoor_and_keeps_existing_slots(self):
        indoor_slots = ["18:00-20:00", "20:00-22:00"]
        sunday = ["10:00-12:00", "18:00-20:00"]
        config = {
            "booking_groups": [
                {
                    "id": "stadium",
                    "name": "양산종합운동장",
                    "courts": [73],
                    "after_days": 2,
                    "days": 29,
                    "closed_slots": [{"weekdays": [6], "slots": ["20:00-22:00"]}],
                },
                {"id": "sapryang", "name": "삽량체육공원", "courts": [47, 64], "after_days": 1, "days": 30, "open": "06:00"},
            ],
            "watches": [
                {
                    "id": 73,
                    "name": "실내테니스장 시민C코트",
                    "weekday_slots": indoor_slots,
                    "sunday_slots": sunday,
                    "extras": [],
                }
            ],
        }
        self.assertTrue(apply_site_layout(config))
        self.assertEqual(
            [group["id"] for group in config["booking_groups"]],
            ["stadium", "stadium-out", "sapryang"],
        )
        self.assertEqual(config["booking_groups"][0]["name"], "양산종합운동장 실내")
        self.assertEqual(config["booking_groups"][0]["courts"], [73])
        self.assertEqual(config["booking_groups"][0]["after_days"], 2)
        self.assertEqual(config["booking_groups"][0]["closed_slots"][0]["slots"], ["20:00-22:00"])
        outdoor = config["booking_groups"][1]
        self.assertEqual(outdoor["name"], "양산종합운동장 실외")
        self.assertEqual(outdoor["courts"], [74])
        self.assertEqual(outdoor["after_days"], 1)
        self.assertEqual(outdoor["days"], 30)
        self.assertEqual(outdoor["closed_slots"], [])
        self.assertEqual(config["booking_groups"][2]["name"], "삽량 실외")
        self.assertEqual(config["booking_groups"][2]["open"], "06:00")
        added = config["watches"][1]
        self.assertEqual(added["id"], 74)
        self.assertEqual(added["weekday_slots"], ["06:00-08:00", "20:00-22:00"])
        self.assertEqual(added["sunday_slots"], [])
        self.assertEqual(config["watches"][0]["weekday_slots"], indoor_slots)
        self.assertEqual(config["watches"][0]["sunday_slots"], sunday)
        added["weekday_slots"] = ["08:00-10:00"]
        self.assertFalse(apply_site_layout(config))
        self.assertEqual(added["weekday_slots"], ["08:00-10:00"])

    def test_morning_slot_is_added_to_the_initial_outdoor_watch_only(self):
        config = {
            "booking_groups": [
                {"id": "stadium-out", "name": "양산종합운동장 실외", "courts": [74]},
            ],
            "watches": [
                {"id": 74, "weekday_slots": ["20:00-22:00"], "saturday_slots": [], "sunday_slots": [], "slots": ["20:00-22:00"]},
                {"id": 75, "weekday_slots": ["20:00-22:00"], "saturday_slots": [], "sunday_slots": []},
            ],
        }
        self.assertTrue(apply_site_layout(config))
        self.assertEqual(config["watches"][0]["weekday_slots"], ["06:00-08:00", "20:00-22:00"])
        self.assertEqual(config["watches"][1]["weekday_slots"], ["20:00-22:00"])
        config["watches"][0]["weekday_slots"] = ["18:00-20:00", "20:00-22:00"]
        self.assertFalse(apply_site_layout(config))
        self.assertEqual(config["watches"][0]["weekday_slots"], ["18:00-20:00", "20:00-22:00"])


if __name__ == "__main__":
    unittest.main()
