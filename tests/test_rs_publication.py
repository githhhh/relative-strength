import csv
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from rs_publication import (
    RATING_FIELDS, download_window, is_current, latest_completed_session,
    previous_market_session, publication_lag, should_generate, validate_and_manifest, validate_reference,
)

SESSION = date(2026, 12, 22)
STOCK_FIELDS = ("Ticker", "Industry", *RATING_FIELDS)
INDUSTRY_FIELDS = ("Industry", "Tickers", *RATING_FIELDS)


def csv_write(path, fields, rows):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        writer.writerows(rows)


def fixture(root, session=SESSION):
    root.mkdir(exist_ok=True)
    top = [("TOP", "Software", 90, 80, 70, 60)]
    bottom = [("LOW", "Software", 20, 30, 40, 50)]
    csv_write(root / "rs_stocks.csv", STOCK_FIELDS, top + bottom)
    csv_write(root / "rs_stocks_1.csv", STOCK_FIELDS, top)
    csv_write(root / "rs_stocks_2.csv", STOCK_FIELDS, bottom)
    csv_write(root / "rs_industries.csv", INDUSTRY_FIELDS,
              [("Software", "TOP,LOW", 90, 80, 70, 60)])
    rows = []
    for i in range(35):
        day = session - timedelta(days=34-i)
        rows.append(f"{day:%Y%m%d}T,0,1000,0,{10 + i//5},0")
    (root / "RSRATING.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")


class SessionTests(unittest.TestCase):
    def test_winter_summer_schedule(self):
        for timestamp, expected in [
            ("2026-12-22T22:17:00+00:00", date(2026,12,22)),
            ("2026-07-07T22:17:00+00:00", date(2026,7,7)),
        ]:
            self.assertEqual(latest_completed_session(datetime.fromisoformat(timestamp)), expected)

    def test_holiday_weekend_and_early_close(self):
        for timestamp, expected in [
            ("2026-07-03T22:17:00+00:00", date(2026,7,2)),
            ("2026-12-26T22:17:00+00:00", date(2026,12,24)),
            ("2026-11-27T17:59:00+00:00", date(2026,11,25)),
            ("2026-11-27T18:01:00+00:00", date(2026,11,27)),
            ("2026-12-21T20:59:00+00:00", date(2026,12,18)),
        ]:
            with self.subTest(timestamp=timestamp):
                self.assertEqual(latest_completed_session(datetime.fromisoformat(timestamp)), expected)

    def test_exclusive_end_and_current_candle(self):
        self.assertEqual(download_window(SESSION)[1], date(2026,12,23))
        def candles(day, close=100):
            return [{"datetime": datetime.combine(day, datetime.min.time(), timezone.utc).timestamp(), "close": close}]
        self.assertTrue(is_current(candles(SESSION), SESSION))
        self.assertFalse(is_current(candles(SESSION-timedelta(days=1)), SESSION))
        self.assertFalse(is_current(candles(SESSION+timedelta(days=1)), SESSION))
        self.assertFalse(is_current(candles(SESSION, float("nan")), SESSION))
        self.assertFalse(is_current([], SESSION))

    def test_reference_validation_diagnoses_stale_and_short_histories(self):
        def history(last, count):
            return [{"datetime": datetime.combine(last-timedelta(days=count-1-i),
                                                  datetime.min.time(), timezone.utc).timestamp(),
                     "close": 100+i} for i in range(count)]
        validate_reference(history(SESSION, 252), SESSION, "SPY")
        with self.assertRaisesRegex(ValueError, "latest=2026-12-21, candles=252"):
            validate_reference(history(SESSION-timedelta(days=1), 252), SESSION, "SPY")
        with self.assertRaisesRegex(ValueError, "latest=2026-12-22, candles=251"):
            validate_reference(history(SESSION, 251), SESSION, "SPY")
        with self.assertRaisesRegex(ValueError, "latest=None, candles=0"):
            validate_reference([], SESSION, "SPY")

    def test_lag_counts_trading_sessions_not_calendar_days(self):
        monday_after_holiday = date(2026, 7, 6)
        self.assertEqual(previous_market_session(monday_after_holiday), date(2026, 7, 2))
        self.assertEqual(publication_lag(date(2026, 7, 2), monday_after_holiday), 1)
        self.assertEqual(publication_lag(monday_after_holiday, monday_after_holiday), 0)
        for invalid in (date(2026, 7, 1), date(2026, 7, 3), date(2026, 7, 7)):
            with self.assertRaisesRegex(ValueError, "outside the allowed window"):
                publication_lag(invalid, monday_after_holiday)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name) / "output"
        self.baseline = Path(self.tmp.name) / "baseline"
        fixture(self.output)
        fixture(self.baseline)

    def test_valid_bundle_and_idempotence(self):
        self.assertTrue(should_generate(self.baseline, SESSION))
        meta = validate_and_manifest(self.output, SESSION, self.baseline)
        self.assertEqual(meta["market_session"], SESSION.isoformat())
        self.assertEqual(meta["expected_market_session"], SESSION.isoformat())
        self.assertEqual(meta["lag_sessions"], 0)
        self.assertEqual(meta["stock_count"], 2)
        self.assertEqual(meta["industry_count"], 1)
        self.assertFalse(should_generate(self.output, SESSION))
        self.assertTrue(should_generate(self.output, SESSION+timedelta(days=1)))
        with self.assertRaises(ValueError):
            should_generate(self.output, SESSION-timedelta(days=1))

    def test_delayed_manifest_records_actual_session_and_refuses_duplicate(self):
        prior = previous_market_session(SESSION)
        fixture(self.output, prior)
        meta = validate_and_manifest(self.output, prior, self.baseline, expected_session=SESSION)
        self.assertEqual(meta["market_session"], prior.isoformat())
        self.assertEqual(meta["expected_market_session"], SESSION.isoformat())
        self.assertEqual(meta["lag_sessions"], 1)
        self.assertFalse(should_generate(self.output, prior))
        self.assertTrue(should_generate(self.output, SESSION))
        with self.assertRaisesRegex(ValueError, "already published"):
            validate_and_manifest(self.output, prior, self.output, expected_session=SESSION)
        # A correct date in the CSV cannot authorize an out-of-window publication.
        with self.assertRaisesRegex(ValueError, "outside the allowed window"):
            validate_and_manifest(self.output, previous_market_session(prior), self.baseline,
                                  expected_session=SESSION)

    def test_coverage_drop_is_not_published(self):
        csv_write(self.baseline / "rs_stocks.csv", ("Ticker",), [("A",), ("B",), ("C",)])
        with self.assertRaisesRegex(ValueError, "coverage"):
            validate_and_manifest(self.output, SESSION, self.baseline)
        self.assertFalse((self.output / "rs_meta.json").exists())

    def test_mixed_split_rejected(self):
        csv_write(self.output / "rs_stocks_2.csv", STOCK_FIELDS,
                  [("OTHER", "Software", 20, 30, 40, 50)])
        with self.assertRaisesRegex(ValueError, "split"):
            validate_and_manifest(self.output, SESSION, self.baseline)
        self.assertFalse((self.output / "rs_meta.json").exists())

    def test_wrong_industry_membership_rejected(self):
        csv_write(self.output / "rs_industries.csv", INDUSTRY_FIELDS,
                  [("Software", "TOP,MISSING", 90, 80, 70, 60)])
        with self.assertRaisesRegex(ValueError, "membership"):
            validate_and_manifest(self.output, SESSION, self.baseline)

    def test_stale_anchor_rejected(self):
        with self.assertRaisesRegex(ValueError, "dates/anchors"):
            validate_and_manifest(self.output, SESSION+timedelta(days=1), self.baseline)

    def test_missing_anchor_rejected(self):
        (self.output / "RSRATING.csv").unlink()
        with self.assertRaises(FileNotFoundError):
            validate_and_manifest(self.output, SESSION, self.baseline)
        self.assertFalse((self.output / "rs_meta.json").exists())


class DownloadPreflightTests(unittest.TestCase):
    def test_stale_reference_stops_before_stock_batches(self):
        import contextlib
        import importlib.util
        import io
        import sys
        import types
        from unittest.mock import Mock, patch
        import pandas as pd

        # Import the downloader with a stub NASDAQ response and no network I/O.
        fake_yf = types.ModuleType("yfinance")
        fields = ["Open", "High", "Low", "Close", "Volume"]
        dates = pd.bdate_range(end=SESSION-timedelta(days=1), periods=252)
        frame = pd.DataFrame(100.0, index=dates, columns=pd.MultiIndex.from_product([fields, ["SPY"]]))
        fake_yf.download = Mock(return_value=frame)
        fake_requests = types.ModuleType("requests")
        fake_requests.get = Mock(return_value=Mock(text="Header\n"))
        spec = importlib.util.spec_from_file_location("rs_data_fixture", Path(__file__).resolve().parents[1]/"rs_data.py")
        downloader = importlib.util.module_from_spec(spec)
        import builtins
        real_open = builtins.open
        def fixture_open(filename, *args, **kwargs):
            if str(filename).endswith("data_persist/ticker_info.json"):
                return io.StringIO("{}")
            return real_open(filename, *args, **kwargs)
        with patch.dict(sys.modules, {"yfinance": fake_yf, "requests": fake_requests}), patch.object(builtins, "open", fixture_open), contextlib.redirect_stdout(io.StringIO()):
            spec.loader.exec_module(downloader)
            downloader.sleep = Mock()
            with self.assertRaisesRegex(ValueError, "latest=2026-12-21, candles=252"):
                downloader.load_prices_from_yahoo([{"ticker": "SPY"}, {"ticker": "ABC"}], market_session=SESSION)
        self.assertEqual(fake_yf.download.call_count, 3)
        for call in fake_yf.download.call_args_list:
            self.assertEqual(call.kwargs["tickers"], ["SPY"])
            self.assertEqual(call.kwargs["end"], SESSION+timedelta(days=1))
            self.assertFalse(call.kwargs["threads"])
        # A transient stale response may recover, but only to the expected session.
        fresh = frame.copy()
        fresh.index = pd.bdate_range(end=SESSION, periods=252)
        fake_yf.download.reset_mock()
        fake_yf.download.side_effect = [frame, fresh]
        with contextlib.redirect_stdout(io.StringIO()):
            start, end = download_window(SESSION)
            result = downloader.download_verified_reference("SPY", start, end, SESSION)
        self.assertEqual(fake_yf.download.call_count, 2)
        self.assertTrue(is_current(result["SPY"], SESSION))

        # Yahoo may include the latest date as a placeholder with no close.
        stale_with_placeholder = frame.copy()
        stale_with_placeholder.loc[pd.Timestamp(SESSION)] = float("nan")
        fake_yf.download.reset_mock()
        fake_yf.download.side_effect = [stale_with_placeholder] * 3 + [frame]
        with contextlib.redirect_stdout(io.StringIO()):
            selected, result = downloader.select_yahoo_reference(SESSION)
        self.assertEqual(selected, previous_market_session(SESSION))
        self.assertTrue(is_current(result["SPY"], selected))
        self.assertEqual(fake_yf.download.call_count, 4)
        self.assertEqual(fake_yf.download.call_args.kwargs["end"], selected+timedelta(days=1))
        self.assertEqual(fake_yf.download.call_args.kwargs["start"], download_window(selected)[0])

        # A valid current session is always preferred.
        fake_yf.download.reset_mock()
        fake_yf.download.side_effect = [fresh]
        with contextlib.redirect_stdout(io.StringIO()):
            selected, result = downloader.select_yahoo_reference(SESSION)
        self.assertEqual(selected, SESSION)
        self.assertEqual(fake_yf.download.call_count, 1)

        # Older data and unknown provider failures must not silently trigger fallback.
        older = frame.copy()
        older.index = pd.bdate_range(end=SESSION-timedelta(days=2), periods=252)
        for response, error_type in [(older, ValueError), (RuntimeError("network"), RuntimeError)]:
            fake_yf.download.reset_mock()
            fake_yf.download.side_effect = [response] * 3
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(error_type):
                downloader.select_yahoo_reference(SESSION)
            self.assertEqual(fake_yf.download.call_count, 3)


class EntryPointTests(unittest.TestCase):
    def test_already_published_delayed_session_skips_bulk_download(self):
        import contextlib
        import importlib.util
        import io
        import os
        import sys
        import types
        from unittest.mock import Mock, patch
        previous_session = previous_market_session(SESSION)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            baseline = root / "baseline"
            fixture(baseline, previous_session)
            validate_and_manifest(baseline, previous_session, None, expected_session=SESSION)
            output = root / "output"
            output.mkdir()
            (output / "rs_meta.json").write_text("stale marker")
            fake_data = types.ModuleType("rs_data")
            fake_data.API_KEY = ""
            fake_data.DATA_SOURCE = "YAHOO"
            fake_data.select_yahoo_reference = Mock(return_value=(previous_session, {}))
            fake_data.main = Mock()
            fake_ranking = types.ModuleType("rs_ranking")
            fake_ranking.main = Mock()
            spec = importlib.util.spec_from_file_location("entry_fixture", Path(__file__).resolve().parents[1]/"relative-strength.py")
            entry = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(entry)
            entry.__file__ = str(root / "relative-strength.py")
            entry.latest_completed_session = lambda: SESSION
            with patch.dict(sys.modules, {"rs_data": fake_data, "rs_ranking": fake_ranking}), patch.dict(os.environ, {"RS_PREVIOUS_OUTPUT": str(baseline)}), patch.object(sys, "argv", ["relative-strength.py", "true"]), contextlib.redirect_stdout(io.StringIO()):
                entry.main()
            fake_data.select_yahoo_reference.assert_called_once_with(SESSION)
            fake_data.main.assert_not_called()
            fake_ranking.main.assert_not_called()
            self.assertFalse((output / "rs_meta.json").exists())


class RankingIntegrationTests(unittest.TestCase):
    def test_ranking_bundle_uses_reference_session_and_excludes_stale_stock(self):
        import contextlib
        import importlib.util
        import io
        import math
        import sys
        import types
        from unittest.mock import patch
        # Import these before temporarily replacing the network-dependent rs_data module.
        import numpy
        import pandas
        import scipy.stats
        import yaml

        def candles(growth, end=SESSION):
            return [
                {"close": 100 * math.exp(growth * i / 300), "volume": 1000,
                 "datetime": datetime.combine(end-timedelta(days=299-i),
                                               datetime.min.time(), timezone.utc).timestamp()}
                for i in range(300)
            ]
        data = {"SPY":{"candles": candles(0.1), "industry":"Reference", "sector":"Reference"}}
        for i in range(220):
            data[f"S{i:03}"] = {"candles": candles(0.002*i),
                               "industry": f"Industry{i%10}", "sector":"Sector"}
        data["STALE"] = {"candles":candles(0.3, SESSION-timedelta(days=1)),
                         "industry":"Industry0", "sector":"Sector"}
        configs = {"REFERENCE_TICKER":"SPY", "MIN_PERCENTILE":0, "USE_ALL_LISTED_STOCKS":True,
                   "SP500":True,"SP400":True,"SP600":True,"NQ100":True}
        fake_data = types.ModuleType("rs_data")
        fake_data.TD_API = ""
        fake_data.cfg = configs.get
        fake_data.read_json = lambda name: data if "price_history" in str(name) else {}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"rs_data":fake_data}):
            root = Path(tmp)
            (root/"output").mkdir()
            spec = importlib.util.spec_from_file_location("ranking_fixture", Path(__file__).resolve().parents[1]/"rs_ranking.py")
            ranking = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(ranking)
            ranking.DIR = str(root)
            with contextlib.redirect_stdout(io.StringIO()):
                ranking.rankings(SESSION)
            meta = validate_and_manifest(root/"output", SESSION, None)
            self.assertEqual(meta["stock_count"],221)
            self.assertEqual(meta["industry_count"],10)
            self.assertNotIn("STALE", (root/"output"/"rs_stocks.csv").read_text())
            with self.assertRaisesRegex(ValueError,"Reference"):
                ranking.rankings(SESSION+timedelta(days=1))


if __name__ == "__main__":
    unittest.main()
