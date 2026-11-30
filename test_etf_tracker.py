import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import broad_market as broad
import update_etf_tracker as tracker


PREV = "2026-11-25"
DAY = "2026-11-26"


class ETFTrackerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy = json.loads((Path(__file__).parent / "testdata" / "disclosure-samples.json").read_text(encoding="utf-8"))
        cls.closes = cls.legacy["etf_closes"]

    def test_legacy_units_and_same_day_market_value(self):
        cache = {"by_date": {d: self.legacy["by_date"][d] for d in (PREV, DAY)}}
        payload = broad.build_broad_payload(cache, self.closes)
        self.assertAlmostEqual(payload["total_latest"], 6812.1888, places=4)
        self.assertAlmostEqual(payload["total_change1"], 42.596, places=3)
        self.assertEqual(payload["observed_total"], 35)
        self.assertAlmostEqual(payload["groups"][-1]["details"][0]["shares"], 569.8745)
        self.assertAlmostEqual(payload["market_value_series"][-1], 13594.2968, places=4)

    def test_missing_close_withholds_market_value_only(self):
        closes = {**self.closes, "159915": {PREV: 2.205, f"{DAY}__qfq": 2.217}}
        cache = {"by_date": {d: self.legacy["by_date"][d] for d in (PREV, DAY)}}
        payload = broad.build_broad_payload(cache, closes)
        self.assertEqual(payload["end_date"], DAY)
        self.assertEqual(payload["market_value_date"], PREV)
        self.assertIsNone(payload["market_value_series"][-1])
        self.assertEqual(payload["pending"][-1]["missing_closes"], ["159915"])

    @patch.object(broad, "latest_closed_date", return_value=date(2026, 12, 10))
    def test_partial_snapshot_keeps_last_full_day_and_merges_next_update(self, _):
        # The date stays eligible for backfill after the eight-day refresh window.
        previous = self.legacy["by_date"][PREV]
        target = self.legacy["by_date"][DAY]
        sh = {code: row for code, row in target.items() if row["exchange"] == "SSE"}
        sz = {code: row for code, row in target.items() if row["exchange"] == "SZSE"}
        partial = {code: row for code, row in sz.items() if code != "159915"}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            path.write_text(json.dumps({"classification_version": 6, "by_date": {PREV: previous}}))
            with (
                patch.object(broad, "DATA_DIR", directory),
                patch.object(broad, "CACHE_PATH", path),
                patch.object(broad, "_sse_date", return_value=sh),
                patch.object(broad, "_szse_history", return_value=({DAY: partial}, [])),
            ):
                cache = broad.sync_broad_market(trading_dates=[DAY])
            payload = broad.build_broad_payload(cache, self.closes)
            self.assertEqual(payload["end_date"], PREV)
            self.assertEqual(payload["pending"][-1]["missing_shares"], ["159915"])
            self.assertEqual(payload["pending"][-1]["share_count"], 34)

            # Only the missing record arrives on the next update.
            with (
                patch.object(broad, "DATA_DIR", directory),
                patch.object(broad, "CACHE_PATH", path),
                patch.object(broad, "_sse_date", return_value={}),
                patch.object(broad, "_szse_history",
                             return_value=({DAY: {"159915": sz["159915"]}}, [])),
            ):
                cache = broad.sync_broad_market(trading_dates=[DAY])
            payload = broad.build_broad_payload(cache, self.closes)
            self.assertEqual(payload["end_date"], DAY)
            self.assertEqual(payload["pending"], [])

            # A later partial revision cannot overwrite a complete snapshot.
            sh["510300"] = {**sh["510300"], "shares_10k": 1}
            previous_sh = {code: row for code, row in previous.items() if row["exchange"] == "SSE"}
            previous_sz = {code: row for code, row in previous.items() if row["exchange"] == "SZSE"}
            with (
                patch.object(broad, "DATA_DIR", directory),
                patch.object(broad, "CACHE_PATH", path),
                patch.object(broad, "_sse_date", side_effect={PREV: previous_sh, DAY: sh}.__getitem__),
                patch.object(broad, "_szse_history", return_value=({PREV: previous_sz, DAY: partial}, [])),
            ):
                cache = broad.sync_broad_market(trading_dates=[DAY], force_full=True)
            payload = broad.build_broad_payload(cache, self.closes)
            self.assertAlmostEqual(payload["total_latest"], 6812.1888, places=4)
            self.assertEqual(payload["pending"][-1]["missing_shares"], ["159915"])


    def test_exchange_validates_date_and_duplicate_rows(self):
        row = {"SEC_CODE": "510300", "STAT_DATE": DAY, "TOT_VOL": "5610288.77"}
        with patch.object(broad, "_request_json", return_value={"result": [row, row]}):
            with self.assertRaisesRegex(ValueError, "重复"):
                broad._sse_date(DAY)
        with patch.object(broad, "_request_json", return_value={"result": [row]}):
            with self.assertRaisesRegex(ValueError, "日期"):
                broad._sse_date(PREV)

        with patch.object(broad, "_szse_window", return_value=[
            [PREV, "159915", "创业板ETF", "54886454936"],
            [DAY, "159915", "创业板ETF", "56987454936"],
            [DAY, "159915", "创业板ETF", "56987454936"],
        ]):
            result, failures = broad._szse_history(PREV, DAY)
        self.assertEqual(list(result), [PREV])
        self.assertAlmostEqual(result[PREV]["159915"]["shares_yi"], 548.86454936)
        self.assertEqual(result[PREV]["159915"]["raw_unit"], "份")
        self.assertEqual(failures[0][:2], [DAY, DAY])

    def test_daily_changes_are_recalculated_after_backfill(self):
        before = "2026-11-24"
        by_date = {day: self.legacy["by_date"][day] for day in (before, DAY)}
        calendar = [before, PREV, DAY]
        payload = broad.build_broad_payload({"by_date": by_date}, self.closes, calendar)
        self.assertIsNone(payload["total_series"][1])
        self.assertIsNone(payload["total_change1"])
        by_date[PREV] = self.legacy["by_date"][PREV]
        payload = broad.build_broad_payload({"by_date": by_date}, self.closes, calendar)
        self.assertIsNotNone(payload["total_changes"][1])
        self.assertAlmostEqual(payload["total_changes"][2], 42.596)


    def test_listed_funds_drive_market_value_coverage(self):
        days = ("2024-10-14", "2024-11-18")
        cache = {"by_date": {day: self.legacy["by_date"][day] for day in days}}
        payload = broad.build_broad_payload(cache, self.closes)
        self.assertEqual(payload["pending"], [])
        self.assertEqual(payload["market_value_date"], days[-1])
        self.assertTrue(all(value > 0 for value in payload["market_value_series"]))

    def test_core_payload_keeps_gaps_visible(self):
        dates = ["2026-11-24", PREV, DAY]
        cache = {
            "dates": dates,
            "start_date": dates[0],
            "end_date": dates[-1],
            "updated_at": DAY,
            "total_days": 3,
            "indices_data": {"sh000300": {dates[0]: 3900, DAY: 3901}},
            "etf_by_date": {dates[0]: {"510300": 548.1049}, DAY: {"510300": 561.0289}},
        }
        payload = tracker.build_frontend_payload(cache)
        self.assertEqual(payload["indices_series"]["sh000300"], [3900, None, 3901])
        self.assertEqual(payload["etf_series"]["510300"], [548.1049, None, 561.0289])

    def test_exchange_calendar_drives_a_new_day_when_tencent_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "core.json"
            path.write_text(json.dumps({
                "etf_by_date": {PREV: {item["code"]: 1 for item in tracker.ETFS_META}},
                "indices_data": {"sh000300": {PREV: 3900}},
            }))
            bad_response = Mock()
            bad_response.json.return_value = {"data": None}
            session = Mock()
            session.get.return_value = bad_response
            session_context = MagicMock()
            session_context.__enter__.return_value = session
            broad_cache = {"by_date": {}, "pending_rows": {DAY: {}}}
            with (
                patch.object(tracker, "DATA_DIR", directory),
                patch.object(tracker, "CACHE_PATH", path),
                patch.object(tracker, "START_DATE", "2026-11-01"),
                patch.object(tracker, "latest_closed_date", return_value=date(2026, 11, 26)),
                patch.object(tracker, "ALL_CODES", {"510300"}),
                patch.object(tracker, "load_exchange_calendar",
                             return_value=({"2026-11": [PREV, DAY]}, [])),
                patch.object(tracker.requests, "Session", return_value=session_context),
                patch.object(tracker, "sync_broad_market", return_value=broad_cache) as sync,
            ):
                cache = tracker.sync_data()
            self.assertEqual(sync.call_args.kwargs["trading_dates"], [PREV, DAY])
            self.assertEqual(cache["end_date"], PREV)
            self.assertEqual(cache["broad_market"]["pending"][-1]["date"], DAY)
            self.assertEqual(cache["broad_market"]["pending"][-1]["share_count"], 0)
            self.assertEqual(cache["quote_refresh_unavailable"]["etfs"], ["510300"])
            self.assertIn("沪深300指数", cache["quote_refresh_unavailable"]["indices"])


    def test_calendar_ignores_closed_dates_and_retains_cache_on_invalid_input(self):
        result = Mock()
        rows = [
            {"jyrq": f"2026-11-{day:02d}", "jybz": "1" if day in (25, 26) else "0"}
            for day in range(1, 31)
        ]
        result.json.side_effect = [{"data": rows}, {"data": rows[:-1]}]
        with patch.object(broad.requests, "get", return_value=result):
            months, errors = broad.load_exchange_calendar("2026-11-01", date(2026, 11, 26), {})
            self.assertEqual(months, {"2026-11": [PREV, DAY]})
            self.assertEqual(errors, [])
            retained, errors = broad.load_exchange_calendar("2026-11-01", date(2026, 11, 26), months)
        self.assertEqual(retained, months)
        self.assertEqual(errors, ["2026-11"])

    def test_core_audit_does_not_measure_single_day_flow_across_gap(self):
        before = "2026-11-24"
        records, _ = tracker._reconcile_single_fund(
            "510300", {before: 548.1049, DAY: 561.0289},
            {before: 3.9, DAY: 3.95}, [before, PREV, DAY]
        )
        self.assertEqual([record["trade_date"] for record in records], [before, DAY])
        self.assertIsNone(records[-1]["delta_adj_share"])
        self.assertIsNone(records[-1]["net_flow_yiyuan"])


    @patch.object(broad, "latest_closed_date", return_value=date(2026, 12, 10))
    def test_backfill_resumes_at_next_batch_without_starving_on_one_bad_day(self, _):
        old_days = ["2026-11-24", PREV, DAY]
        days = ["2026-12-09", *old_days]
        samples = self.legacy["by_date"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broad.json"
            path.write_text(json.dumps({"classification_version": 6,
                                        "by_date": {day: samples[day] for day in old_days}}))
            with (
                patch.object(broad, "DATA_DIR", directory),
                patch.object(broad, "CACHE_PATH", path),
                patch.object(broad, "HISTORY_BATCH_SIZE", 1),
                patch.object(broad, "_sse_date", return_value={}) as sh,
                patch.object(broad, "_szse_history", return_value=({}, [])),
            ):
                broad.sync_broad_market(force_full=True, trading_dates=days)
                self.assertEqual([call.args[0] for call in sh.call_args_list], ["2026-12-09", old_days[0]])
                sh.reset_mock()
                broad.sync_broad_market(trading_dates=days)
                self.assertEqual([call.args[0] for call in sh.call_args_list], ["2026-12-09", PREV])

    def test_generator_refuses_to_publish_older_dates(self):
        cache = {
            "updated_at": DAY,
            "start_date": PREV,
            "end_date": PREV,
            "dates": [],
            "total_days": 0,
            "indices_data": {},
            "broad_market": {"end_date": PREV, "market_value_date": PREV},
        }
        content = '    window.ETF_TRACKER_DATA = {"broad_market":{"end_date":"2026-11-26"}};\n'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "site.html"
            path.write_text(content)
            with patch.object(tracker, "HTML_OUT_PATH", path):
                with self.assertRaisesRegex(ValueError, "回退"):
                    tracker.generate_html(cache)
            self.assertEqual(path.read_text(), content)

    def test_quote_conflict_keeps_other_days_and_rejects_only_ambiguous_close(self):
        response = Mock()
        response.json.return_value = {"data": {"sh510300": {"day": [
            [PREV, "3.0", "3.8"],
            [DAY, "4.0", "4.1"],
            [DAY, "4.0", "4.2"],
        ]}}}
        session = Mock()
        session.get.return_value = response
        self.assertEqual(tracker._fetch_daily_bars(session, "sh510300", DAY), {PREV: 3.8})


    def test_audit_values_share_change_in_the_trade_dates_share_units(self):
        dates = ["2026-11-24", PREV, DAY]
        records, _ = tracker._reconcile_single_fund(
            "510300", dict(zip(dates, [100, 110, 220])),
            dict(zip(dates, [10, 10, 5])), dates
        )
        self.assertEqual(records[1]["delta_adj_share"], 20)
        self.assertEqual(records[1]["net_flow_yiyuan"], 100)
        self.assertEqual(records[2]["net_flow_yiyuan"], 0)

    @patch.object(broad, "latest_closed_date", return_value=date(2026, 12, 10))
    def test_recent_snapshot_survives_an_interrupted_history_batch(self, _):
        old_day, latest = "2026-11-26", "2026-12-09"
        rows = self.legacy["by_date"][DAY]
        sh = {code: row for code, row in rows.items() if row["exchange"] == "SSE"}
        sz = {code: row for code, row in rows.items() if row["exchange"] == "SZSE"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broad.json"
            with (
                patch.object(broad, "DATA_DIR", directory),
                patch.object(broad, "CACHE_PATH", path),
                patch.object(broad, "_sse_date", return_value=sh),
                patch.object(broad, "_szse_history", side_effect=[({latest: sz}, []), KeyboardInterrupt]),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    broad.sync_broad_market(trading_dates=[old_day, latest])
            replay = json.loads(path.read_text())
            self.assertEqual(replay["end_date"], latest)
            self.assertEqual(replay["history_queue"], [old_day])


if __name__ == "__main__":
    unittest.main()
