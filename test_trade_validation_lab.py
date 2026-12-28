import itertools
import unittest
from dataclasses import replace
from trade_validation_lab import (Quote, State, Fill, Replay, Rejected,
                                  plan_trade, await_recorded_fill, route_fixture)


class TradeReplayTests(unittest.TestCase):
    def setUp(self):
        self.state = State(100, 1, True, 784, 10_000_000, {"silver": 784})
        self.quote = Quote(1, "silver", 100, sell=47646, demand=0)
        self.plan = plan_trade(self.state, self.quote, "sell", 784, 47646, 100)
        self.fill = Fill("a", 101, "sell", 1, "silver", 784, 47646, 784*47646)
        self.after = State(102, 1, True, 784, 10_000_000 + 784*47646, {})

    def test_historical_round(self):
        result = route_fixture()
        self.assertEqual(result["status"], "simulated")
        self.assertEqual(result["gross"], 34535984)
        self.assertEqual(result["crew_wages"], 4144317)
        self.assertEqual(result["net"], 30388285)
        self.assertEqual(result["ending_balance"], 215329149)

    def test_partial_stock_and_no_crew(self):
        self.assertEqual(route_fixture(100, 0, 0)["net"], 4405100)

    def test_zero_demand_not_cap(self):
        self.assertTrue(self.plan.demand_warning)
        self.assertEqual(self.plan.quantity, 784)
        self.assertEqual(Replay().reconcile(self.plan, self.fill, self.after), 784)

    def test_partial_confirmed_sale(self):
        actual = replace(self.fill, quantity=200, total=200*47646)
        after = replace(self.after, cargo={"silver":584}, credits=10_000_000+200*47646)
        self.assertEqual(Replay().reconcile(self.plan, actual, after), 200)

    def test_duplicate_event(self):
        replay = Replay()
        replay.reconcile(self.plan, self.fill, self.after)
        with self.assertRaises(Rejected):
            replay.reconcile(self.plan, self.fill, self.after)

    def test_station_mismatch(self):
        with self.assertRaises(Rejected):
            plan_trade(self.state, replace(self.quote, market=2), "sell", 784, 1, 100)
        with self.assertRaises(Rejected):
            Replay().reconcile(self.plan, replace(self.fill, market=2), self.after)

    def test_stale_and_remote(self):
        for state, quote in ((replace(self.state, time=1), self.quote),
                             (self.state, replace(self.quote, time=1)),
                             (self.state, replace(self.quote, source="inara"))):
            with self.assertRaises(Rejected):
                plan_trade(state, quote, "sell", 784, 1, 100)

    def test_wrong_item_overfill_price_and_delta(self):
        for fill, after in (
            (replace(self.fill, item="gold"), self.after),
            (replace(self.fill, quantity=785), self.after),
            (replace(self.fill, price=1, total=784), self.after),
            (self.fill, replace(self.after, cargo={"silver": 1})),
            (self.fill, replace(self.after, credits=0)),
            (self.fill, replace(self.after, time=100)),
        ):
            with self.assertRaises(Rejected):
                Replay().reconcile(self.plan, fill, after)

    def test_budget_and_capacity(self):
        state = State(100, 1, True, 784, 1500, {"gold":780})
        quote = Quote(1, "silver", 100, buy=100, stock=900)
        self.assertEqual(plan_trade(state, quote, "buy", 784, 100, 100, reserve=1200).quantity, 3)
        self.assertEqual(plan_trade(state, quote, "buy", 784, 100, 100).quantity, 4)
        self.assertEqual(plan_trade(state, quote, "buy", 784, 150, 100, reserve=1200).quantity, 2)

    def test_bounded_wait(self):
        with self.assertRaises(Rejected):
            await_recorded_fill(itertools.repeat(None), max_records=3)
        self.assertEqual(await_recorded_fill([None, self.fill]), self.fill)


if __name__ == "__main__":
    unittest.main()
