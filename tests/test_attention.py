"""
Tests for the optional attention check. No network and no exchange connection.

    python -m unittest discover -s tests -v
"""
import os
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest import mock

import requests

from gridtrader.trader import attention
from gridtrader.trader.attention import AttentionGuard, measure_attention
from gridtrader.trader.engine import CtaEngine  # must be imported before the strategies
from gridtrader.trader.strategies.futures_grid_long_short_strategy import FuturesGridLongShortStrategy
from gridtrader.trader.strategies.futures_grid_strategy import FuturesGridStrategy
from gridtrader.trader.strategies.spot_grid_strategy import SpotGridStrategy

STRATEGIES = (SpotGridStrategy, FuturesGridStrategy, FuturesGridLongShortStrategy)

# 7 days, the latest one is the day before yesterday
LATEST = datetime.now(timezone.utc).date() - timedelta(days=2)
QUIET = [30, 32, 28, 31, 29, 30, 31]
SPIKE = [30, 32, 28, 31, 29, 95, 30]


def series(values):
    first = LATEST - timedelta(days=len(values) - 1)
    return [{"date": str(first + timedelta(days=i)), "value": v} for i, v in enumerate(values)]


def reply(values=None, status=200, body=None, coin="bitcoin"):
    response = mock.Mock(status_code=status)
    if body is None:
        asset = {"class": "crypto", "identifier": coin, "name": coin.title()}
        body = {"success": True, "data": {"asset": asset, "kind": "mentions", "series": series(values)}, "meta": None}
    response.json.return_value = body
    return response


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class MeasureTest(unittest.TestCase):

    def test_two_latest_dates_against_the_five_days_before(self):
        self.assertEqual(measure_attention(series(SPIKE)), (95, 30.0, str(LATEST)))

    def test_the_latest_date_counts(self):
        self.assertEqual(measure_attention(series([30] * 6 + [70]))[0], 70)

    def test_a_missing_value_is_skipped(self):
        self.assertEqual(measure_attention(series([30, 30, None, 30, 30, 95, 30]))[:2], (95, 30.0))

    def test_order_of_points_does_not_matter(self):
        self.assertEqual(measure_attention(series(SPIKE)[::-1]), (95, 30.0, str(LATEST)))

    def test_too_short_history_is_no_answer(self):
        self.assertIsNone(measure_attention(series([30, 30, 30, 95])))
        self.assertIsNone(measure_attention([]))


class GuardTest(unittest.TestCase):

    def setUp(self):
        env = mock.patch.dict(os.environ, {"ASSETFEED_API_KEY": "test-key"})
        env.start()
        self.addCleanup(env.stop)
        get = mock.patch.object(attention.requests, "get", return_value=reply(SPIKE))
        self.get = get.start()
        self.addCleanup(get.stop)
        self.logs = []
        self.jobs = []
        self.clock = Clock()
        self.guard = AttentionGuard(clock=self.clock, run=self.jobs.append)

    def ask(self, coin="bitcoin", ratio=2.0, min_mentions=20):
        return self.guard.should_wait(coin, ratio, min_mentions, self.logs.append)

    def answer(self):
        while self.jobs:
            self.jobs.pop()()

    def test_off_by_default_and_no_request(self):
        self.assertFalse(self.ask(coin=""))
        self.assertFalse(self.ask(ratio=0.0))
        self.assertEqual(self.jobs, [])
        self.get.assert_not_called()

    def test_waits_for_the_first_answer_with_a_single_request(self):
        self.assertTrue(self.ask())
        self.assertTrue(self.ask())
        self.assertEqual(len(self.jobs), 1)

    def test_request(self):
        self.ask(coin=" Bitcoin ")
        self.answer()
        self.get.assert_called_once_with(
            "https://api.assetfeed.com/api/v2/get_chart_data",
            params={"class": "crypto", "identifier": "bitcoin", "kind": "mentions", "days": 7},
            headers={"Authorization": "Bearer test-key"},
            timeout=10,
        )

    def test_spike_waits_and_says_why_once(self):
        self.ask()
        self.answer()
        self.assertTrue(self.ask())
        self.assertTrue(self.ask())
        self.assertEqual(len(self.logs), 1)
        self.assertIn("95", self.logs[0])
        self.assertIn(str(LATEST), self.logs[0])
        self.assertIn("waits", self.logs[0])

    def test_usual_level_lets_the_grid_through(self):
        self.get.return_value = reply(QUIET)
        self.ask()
        self.answer()
        self.assertFalse(self.ask())

    def test_small_counts_are_not_a_spike(self):
        self.get.return_value = reply([1, 1, 1, 1, 1, 9, 2])
        self.ask()
        self.answer()
        self.assertFalse(self.ask(min_mentions=20))
        self.assertTrue(self.ask(min_mentions=5))

    def test_answer_is_reused_for_an_hour_then_refreshed(self):
        self.ask()
        self.answer()
        self.clock.now += 3599
        self.ask()
        self.assertEqual(self.jobs, [])
        self.clock.now += 1
        self.get.return_value = reply(QUIET)
        self.assertTrue(self.ask())
        self.answer()
        self.assertFalse(self.ask())
        self.assertEqual(self.get.call_count, 2)

    def test_changing_the_coin_asks_again(self):
        self.ask()
        self.answer()
        self.ask(coin="ethereum")
        self.assertEqual(len(self.jobs), 1)

    def assert_goes_on_without_the_check(self, reason):
        self.ask()
        self.answer()
        self.assertFalse(self.ask())
        self.assertFalse(self.ask())
        self.assertEqual(len(self.logs), 1)
        self.assertIn(reason, self.logs[0])
        self.assertNotIn("test-key", self.logs[0])
        self.assertEqual(self.jobs, [])

    def test_no_key(self):
        del os.environ["ASSETFEED_API_KEY"]
        self.assertFalse(self.ask())
        self.assertFalse(self.ask())
        self.assertEqual(self.jobs, [])
        self.get.assert_not_called()
        self.assertEqual(len(self.logs), 1)
        self.assertIn("ASSETFEED_API_KEY", self.logs[0])

    def test_error_reply(self):
        # documented: 422 with the reason when the asset has no data of the asked kind
        body = {"success": False, "error": {"message": "No mentions data for this asset."}}
        self.get.return_value = reply(status=422, body=body)
        self.assert_goes_on_without_the_check("HTTP 422")

    def test_error_reply_that_is_not_json(self):
        response = mock.Mock(status_code=502)
        response.json.side_effect = ValueError("no json")
        self.get.return_value = response
        self.assert_goes_on_without_the_check("502")

    def test_network_error(self):
        self.get.side_effect = requests.ConnectionError("boom")
        self.assert_goes_on_without_the_check("ConnectionError")

    def test_unexpected_body(self):
        self.get.return_value = reply(body={"success": True, "data": None})
        self.assert_goes_on_without_the_check("TypeError")

    def test_an_answer_about_another_coin_is_not_used(self):
        # the server searches by name when the text is not an exact coin
        self.get.return_value = reply(SPIKE, coin="some-other-coin")
        self.ask(coin="btcusdt")
        self.answer()
        self.assertFalse(self.ask(coin="btcusdt"))
        self.assertIn("some-other-coin", self.logs[0])

    def test_short_history(self):
        self.get.return_value = reply([30, 95])
        self.assert_goes_on_without_the_check("not enough history")

    def test_a_failed_check_is_asked_again_after_a_minute(self):
        self.get.return_value = reply(status=429, body={"success": False, "error": {"code": "rate_limited"}})
        self.ask()
        self.answer()
        self.assertFalse(self.ask())
        self.assertEqual(self.jobs, [])

        self.get.return_value = reply(SPIKE)
        self.clock.now += 61
        self.ask()
        self.answer()
        self.assertTrue(self.ask())

    def test_values_that_are_not_counts_are_skipped(self):
        for bad in (float("inf"), float("nan"), -5, "95", True, {}):
            with self.subTest(bad=bad):
                self.assertEqual(measure_attention(series([30, 30, 30, 30, 30, bad, 30])),
                                 (30, 30.0, str(LATEST)))


class StrategyTest(unittest.TestCase):

    def make(self, strategy_class, **setting):
        engine = mock.Mock(spec=CtaEngine)
        engine.main_engine = mock.Mock()
        engine.main_engine.get_account.return_value = mock.Mock(available=1000000.0)
        engine.send_order.side_effect = lambda *args: [f"order{engine.send_order.call_count}"]
        base = {"upper_price": 200.0, "bottom_price": 100.0, "grid_number": 10, "order_volume": 1.0}
        strategy = strategy_class(engine, "test", "btcusdt.BINANCE", {**base, **setting})
        strategy.contract_data = mock.Mock(pricetick=Decimal("0.01"))
        strategy.inited = strategy.trading = True
        strategy.attention_guard = mock.Mock()
        strategy.attention_guard.should_wait.return_value = True
        return strategy, engine

    def tick(self, strategy):
        strategy.on_tick(mock.Mock(bid_price_1=150.0))

    def test_new_grid_waits(self):
        for strategy_class in STRATEGIES:
            with self.subTest(strategy_class.__name__):
                strategy, engine = self.make(strategy_class, attention_coin="bitcoin")
                self.tick(strategy)
                engine.send_order.assert_not_called()
                strategy.attention_guard.should_wait.assert_called_once_with(
                    "bitcoin", 2.0, 20, strategy.write_log)

                strategy.attention_guard.should_wait.return_value = False
                self.tick(strategy)
                self.assertEqual(engine.send_order.call_count, 10)

    def test_grid_with_orders_is_left_alone(self):
        for strategy_class in STRATEGIES:
            with self.subTest(strategy_class.__name__):
                strategy, engine = self.make(strategy_class, attention_coin="bitcoin")
                strategy.long_orders_dict["open"] = 140.0
                self.tick(strategy)
                strategy.attention_guard.should_wait.assert_not_called()
                self.assertEqual(engine.send_order.call_count, 5)
                engine.cancel_order.assert_not_called()

    def test_not_asked_before_the_strategy_is_started(self):
        for strategy_class in STRATEGIES:
            with self.subTest(strategy_class.__name__):
                strategy, _ = self.make(strategy_class, attention_coin="bitcoin")
                strategy.trading = False
                self.tick(strategy)
                strategy.attention_guard.should_wait.assert_not_called()

    def test_default_setting_trades_without_any_request(self):
        for strategy_class in STRATEGIES:
            with self.subTest(strategy_class.__name__):
                strategy, engine = self.make(strategy_class)
                strategy.attention_guard = AttentionGuard(run=mock.Mock(side_effect=AssertionError))
                self.tick(strategy)
                self.assertEqual(engine.send_order.call_count, 10)

    def test_parameters_are_editable(self):
        for strategy_class in STRATEGIES:
            with self.subTest(strategy_class.__name__):
                strategy, _ = self.make(strategy_class)
                parameters = strategy.get_parameters()
                self.assertEqual(
                    [parameters[k] for k in ("attention_coin", "attention_ratio", "attention_min_mentions")],
                    ["", 2.0, 20])


if __name__ == "__main__":
    unittest.main()
