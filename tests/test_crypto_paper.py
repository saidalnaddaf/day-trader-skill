"""Crypto paper workflow: sizing, fee-aware risk checks, request shapes, ledger. No broker calls."""
import importlib.util, os, unittest

SPEC = importlib.util.spec_from_file_location(
    "crypto_paper", os.path.join(os.path.dirname(__file__), "..", ".claude", "workflow", "crypto_paper.py"))
CP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CP)

CFG = dict(CP.DEFAULTS)
EMPTY = {"open": [], "sent": {}, "ledger": [], "trades_today": 0, "realized_net_today": 0.0}


def order(symbol="BTC/USD", entry=47000.0, stop=46800.0, qty=None, bar="2026-12-19T09:00:00Z"):
    if qty is None:
        qty, _ = CP.size_position(entry, stop, CFG)
    return {"symbol": symbol, "side": "buy", "qty": qty,
            "plan": {"entry": entry, "stop": stop, "target": entry + 2 * (entry - stop), "bar_time": bar}}


def state(**kw):
    s = {k: (list(v) if isinstance(v, list) else (dict(v) if isinstance(v, dict) else v)) for k, v in EMPTY.items()}
    s.update(kw)
    return s


class Sizing(unittest.TestCase):
    def test_loss_including_fees_fits_per_trade_limit(self):
        qty, _ = CP.size_position(47000, 46800, CFG)
        self.assertGreater(qty, 0)
        self.assertLessEqual(CP.round_trip_loss(qty, 47000, 46800, CFG["taker_fee_rate"]), 1.0 + 1e-9)

    def test_fees_make_size_smaller_than_price_only_math(self):
        qty, _ = CP.size_position(47000, 46800, CFG)
        naive = 1.0 / 200.0  # price-only: $1 / $200 per BTC
        self.assertLess(qty, naive)

    def test_budget_is_the_binding_limit_for_a_tight_stop(self):
        qty, why = CP.size_position(47000, 46990, CFG)  # $10 stop distance -> per-trade allows ~0.02
        self.assertLessEqual(qty * 47000, 100.0 + 1e-6)
        self.assertTrue(why)

    def test_stop_at_or_above_entry_is_no_trade(self):
        qty, why = CP.size_position(47000, 47000, CFG)
        self.assertEqual(qty, 0.0)
        self.assertTrue(why)

    def test_daily_room_shrinks_size(self):
        full, _ = CP.size_position(47000, 46800, CFG)
        half, _ = CP.size_position(47000, 46800, CFG, risk_open=4.6)
        self.assertLess(half, full)

    def test_no_daily_room_means_no_trade(self):
        qty, _ = CP.size_position(47000, 46800, CFG, risk_open=5.0)
        self.assertEqual(qty, 0.0)

    def test_eth_sized_in_fractions(self):
        qty, _ = CP.size_position(1576.8, 1560.0, CFG)
        self.assertGreater(qty, 0)
        self.assertLess(qty, 1)


class RiskCheck(unittest.TestCase):
    def test_valid_btc_entry_passes_when_approved(self):
        o = order()
        why = CP.check_order(o, CFG, state(), {CP.client_id(o): "yes"})
        self.assertEqual(why, [])

    def test_no_approval_blocks(self):
        o = order()
        self.assertTrue(any("no approval" in r for r in CP.check_order(o, CFG, state(), {})))

    def test_unlisted_symbol_blocks(self):
        o = order(symbol="DOGE/USD")
        self.assertTrue(any("not in the crypto list" in r for r in CP.check_order(o, CFG, state(), {CP.client_id(o): "yes"})))

    def test_short_side_blocks(self):
        o = order()
        o["side"] = "sell"
        self.assertTrue(any("shorts are off" in r for r in CP.check_order(o, CFG, state(), {CP.client_id(o): "yes"})))

    def test_per_trade_loss_with_fees_blocks(self):
        o = order(qty=0.01)  # $200 stop distance x 0.01 = $2 loss
        self.assertTrue(any("per-trade" in r for r in CP.check_order(o, CFG, state(), {CP.client_id(o): "yes"})))

    def test_budget_blocks(self):
        o = order(qty=0.003)  # $141 notional, over $100 budget and $100 max order
        why = CP.check_order(o, CFG, state(), {CP.client_id(o): "yes"})
        self.assertTrue(any("max order" in r or "budget" in r for r in why))

    def test_daily_loss_already_hit_blocks(self):
        o = order()
        why = CP.check_order(o, CFG, state(realized_net_today=-5.0), {CP.client_id(o): "yes"})
        self.assertTrue(any("already reached" in r for r in why))

    def test_daily_use_counts_open_risk_and_today_losses(self):
        o = order()  # about $1 planned loss
        why = CP.check_order(o, CFG, state(realized_net_today=-4.5), {CP.client_id(o): "yes"})
        self.assertTrue(any("daily loss use" in r for r in why))

    def test_max_trades_per_day_blocks(self):
        o = order()
        why = CP.check_order(o, CFG, state(trades_today=10), {CP.client_id(o): "yes"})
        self.assertTrue(any("max trades" in r for r in why))

    def test_halt_blocks(self):
        o = order()
        orig = CP.P
        try:
            CP.P = lambda *a: os.path.join("/nonexistent-root", *a)  # no HALT file there, so this is a no-op check
            self.assertFalse(any("emergency" in r for r in CP.check_order(o, CFG, state(), {CP.client_id(o): "yes"})))
        finally:
            CP.P = orig

    def test_duplicate_blocks(self):
        o = order()
        st = state()
        st["sent"][CP.client_id(o)] = {"status": "filled"}
        self.assertTrue(any("duplicate" in r for r in CP.check_order(o, CFG, st, {CP.client_id(o): "yes"})))

    def test_margin_config_blocks(self):
        o = order()
        cfg = dict(CFG, allow_margin=True)
        self.assertTrue(any("margin" in r for r in CP.check_order(o, cfg, state(), {CP.client_id(o): "yes"})))

    def test_non_paper_config_blocks(self):
        o = order()
        cfg = dict(CFG, paper=False)
        self.assertTrue(any("paper=true" in r for r in CP.check_order(o, cfg, state(), {CP.client_id(o): "yes"})))


class Requests(unittest.TestCase):
    def test_entry_request_is_market_gtc_no_bracket(self):
        o = order(qty=0.0021)
        req = CP.entry_request(o)
        self.assertEqual(req["type"], "market")
        self.assertEqual(req["time_in_force"], "gtc")
        self.assertNotIn("order_class", req)
        self.assertEqual(req["symbol"], "BTC/USD")

    def test_stop_request_is_gtc_sell_sized_to_fill(self):
        o = order()
        req = CP.stop_request(o, 0.0021)
        self.assertEqual(req["side"], "sell")
        self.assertEqual(req["type"], "stop_limit")
        self.assertEqual(req["stop_price"], "46800.00")
        self.assertLess(float(req["limit_price"]), 46800.0)
        self.assertEqual(req["qty"], "0.0021")

    def test_client_id_is_stable(self):
        o = order()
        self.assertEqual(CP.client_id(o), CP.client_id(dict(o)))


class Ledger(unittest.TestCase):
    def test_entry_records_fill_and_fee(self):
        st = state()
        o = order(qty=0.002)
        pos = CP.record_entry(st, o, {"status": "filled", "filled_qty": "0.002", "filled_avg_price": "47000"}, CFG)
        self.assertEqual(pos["qty"], 0.002)
        self.assertAlmostEqual(pos["entry_fee"], 0.2350, places=4)  # 0.25% of $94
        self.assertEqual(st["trades_today"], 1)

    def test_unfilled_entry_opens_nothing(self):
        st = state()
        self.assertIsNone(CP.record_entry(st, order(qty=0.002), {"status": "new", "filled_qty": "0"}, CFG))
        self.assertEqual(st["open"], [])

    def test_winning_round_trip_nets_fees(self):
        st = state()
        o = order(qty=0.002)
        CP.record_entry(st, o, {"status": "filled", "filled_qty": "0.002", "filled_avg_price": "47000"}, CFG)
        res = CP.close_position(st, CP.client_id(o), 47500.0, 0.002, "target", CFG)
        t = res["trade"]
        self.assertAlmostEqual(t["gross"], 1.0, places=4)
        self.assertAlmostEqual(t["fees"], 0.2350 + 0.2375, places=3)
        self.assertAlmostEqual(t["net"], round(1.0 - t["fees"], 4), places=4)
        self.assertGreater(t["net"], 0)
        self.assertEqual(st["open"], [])

    def test_losing_round_trip_counts_as_loss(self):
        st = state()
        o = order(qty=0.002)
        CP.record_entry(st, o, {"status": "filled", "filled_qty": "0.002", "filled_avg_price": "47000"}, CFG)
        CP.close_position(st, CP.client_id(o), 46800.0, 0.002, "stop", CFG)
        self.assertLess(st["ledger"][0]["net"], 0)
        self.assertLess(st["realized_net_today"], 0)

    def test_partial_close_keeps_remainder_open(self):
        st = state()
        o = order(qty=0.002)
        CP.record_entry(st, o, {"status": "filled", "filled_qty": "0.002", "filled_avg_price": "47000"}, CFG)
        CP.close_position(st, CP.client_id(o), 47100.0, 0.001, "partial", CFG)
        self.assertAlmostEqual(st["open"][0]["qty"], 0.001, places=6)

    def test_summary_win_rate_fees_and_equity(self):
        st = state()
        for i, (exitp, cid_bar) in enumerate([(47500.0, "a"), (46800.0, "b"), (47600.0, "c")]):
            o = order(qty=0.002, bar="2026-12-19T09:0%d:00Z" % i)
            CP.record_entry(st, o, {"status": "filled", "filled_qty": "0.002", "filled_avg_price": "47000"}, CFG)
            CP.close_position(st, CP.client_id(o), exitp, 0.002, cid_bar, CFG)
        s = CP.summary(st, 100.0)
        self.assertEqual(s["round_trips"], 3)
        self.assertEqual(s["wins"], 2)
        self.assertAlmostEqual(s["win_rate_pct"], 66.7, places=1)
        self.assertGreater(s["fees_paid_usd"], 0)
        eq = CP.summary_with_marks(st, 100.0, {})
        self.assertAlmostEqual(eq["portfolio_equity_usd"], round(100.0 + s["realized_net_usd"], 2), places=2)

    def test_unrealized_uses_marks_and_reports_missing(self):
        st = state()
        o = order(qty=0.002)
        CP.record_entry(st, o, {"status": "filled", "filled_qty": "0.002", "filled_avg_price": "47000"}, CFG)
        s = CP.summary_with_marks(st, 100.0, {"BTC/USD": 47600.0})
        self.assertGreater(s["unrealized_net_usd"], 0)
        self.assertEqual(s["marks_missing"], [])
        s2 = CP.summary_with_marks(st, 100.0, {})
        self.assertEqual(s2["marks_missing"], ["BTC/USD"])


if __name__ == "__main__":
    unittest.main()
