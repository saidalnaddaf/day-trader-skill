"""Crypto engine safety paths. Synthetic broker data only; nothing is sent anywhere."""
import datetime as dt, importlib.util, os, unittest

SPEC = importlib.util.spec_from_file_location(
    "crypto_engine", os.path.join(os.path.dirname(__file__), "..", ".claude", "workflow", "crypto_engine.py"))
E = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(E)

NOW = dt.datetime(2026, 12, 19, 10, 0, tzinfo=dt.timezone.utc)
ENTRY_CID = "cpe_BTCUSD_4700000_4753600_202612190900"
STOP_CID = "cps_BTCUSD_4700000_4753600_202612190900"


def ord_(oid, cid, side, qty, price, status="filled", sym="BTC/USD", at="2026-12-19T09:00:00Z", otype="market"):
    return {"id": oid, "client_order_id": cid, "side": side, "symbol": sym, "asset_class": "crypto",
            "qty": str(qty), "filled_qty": str(qty) if status == "filled" else "0",
            "filled_avg_price": str(price) if status == "filled" else None, "status": status,
            "filled_at": at if status == "filled" else None, "created_at": at, "order_type": otype}


def pos(qty, sym="BTCUSD"):
    return [{"symbol": sym, "qty": str(qty), "qty_available": str(qty)}] if qty else []


def bars_breakout():
    # 22 closed 15-min bars with highs at 100, last closed bar closes above them; newest bar forming
    rows = [{"t": "2026-12-19T0%d:%02d:00Z" % (6 + i // 4, (i % 4) * 15), "o": 99, "h": 100, "l": 98, "c": 99.5} for i in range(21)]
    rows.append({"t": "2026-12-19T09:30:00Z", "o": 99.5, "h": 103, "l": 99.4, "c": 102.5})
    rows.append({"t": "2026-12-19T09:45:00Z", "o": 102.5, "h": 102.6, "l": 102.4, "c": 102.5})
    return {"BTC/USD": rows, "ETH/USD": []}


def run(orders, positions, quotes=None, bars=None, now=NOW, cash="99999"):
    return E.plan(orders, positions, {"cash": cash}, quotes or {"BTC/USD": 47000.0, "ETH/USD": 1500.0},
                  bars or {"BTC/USD": [], "ETH/USD": []}, now)


def managed_entry_orders(stop_status="new", extra=()):
    o = [ord_("e1", ENTRY_CID, "buy", 0.002, 47200.0, at="2026-12-19T09:00:00Z")]
    o.append(ord_("s1", STOP_CID, "sell", 0.0019, 0, status=stop_status, otype="stop_limit"))
    return o + list(extra)


class Recognition(unittest.TestCase):
    def test_plan_id_round_trips(self):
        cid = E.plan_id("cpe_", "BTCUSD", 47000.0, 47536.64, NOW)
        p = E.parse_id(cid)
        self.assertEqual((p["sym"], p["stop"], p["target"]), ("BTCUSD", 47000.0, 47536.64))

    def test_legacy_position_stays_managed(self):
        rep = run([ord_("x", "cp-ff183c8443b5b341", "buy", 0.002119, 47132.02, at="2026-12-19T08:40:00Z"),
                   ord_("y", "cp-ff183c8443b5b341-stop2", "sell", 0.002113702, 0, status="new", otype="stop_limit")],
                  pos(0.002113702), quotes={"BTC/USD": 47106.0})
        self.assertEqual(len(rep["managed_positions"]), 1)
        self.assertEqual(rep["managed_positions"][0]["stop"], 47000.0)
        self.assertEqual(rep["actions"], [])
        self.assertFalse(rep["halt"])

    def test_unknown_id_is_external_and_left_alone(self):
        rep = run([ord_("x", "manual-123", "buy", 0.001, 47000.0, at="2026-12-19T09:00:00Z")], pos(0.001))
        self.assertEqual(rep["external_positions"][0]["symbol"], "BTCUSD")
        self.assertEqual(rep["actions"], [])
        self.assertFalse(rep["halt"])


class Exits(unittest.TestCase):
    def test_naked_position_gets_stop_for_full_held_qty(self):
        rep = run([ord_("e1", ENTRY_CID, "buy", 0.002, 47200.0, at="2026-12-19T09:00:00Z")], pos(0.002))
        acts = [a for a in rep["actions"] if a["kind"] == "place_stop"]
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["args"]["qty"], "0.002")
        self.assertEqual(acts[0]["args"]["stop_price"], "47000.00")
        self.assertTrue(acts[0]["args"]["client_order_id"].startswith("cps_BTCUSD_4700000_4753600"))
        self.assertTrue(rep["conflicts"])

    def test_take_profit_cancels_stop_then_sells_full_qty(self):
        rep = run(managed_entry_orders(), pos(0.002), quotes={"BTC/USD": 47600.0})
        tp = [a for a in rep["actions"] if a["kind"] == "take_profit"]
        self.assertEqual(len(tp), 1)
        steps = tp[0]["steps"]
        self.assertEqual(steps[0]["tool"], "cancel_order_by_id")
        self.assertEqual(steps[1]["tool"], "verify_cancelled")
        self.assertEqual(steps[2]["args"]["qty"], "0.002")
        self.assertEqual(steps[2]["args"]["type"], "market")

    def test_no_take_profit_below_target(self):
        rep = run(managed_entry_orders(), pos(0.002), quotes={"BTC/USD": 47400.0})
        self.assertEqual([a for a in rep["actions"] if a["kind"] == "take_profit"], [])

    def test_buy_side_fee_is_attributed_to_the_round_trip(self):
        orders = [ord_("e1", ENTRY_CID, "buy", 0.002, 47200.0, at="2026-12-19T09:00:00Z"),
                  ord_("s1", STOP_CID, "sell", 0.002, 46990.0, at="2026-12-19T09:30:00Z")]
        t = run(orders, [])["closed_trades"][0]
        self.assertAlmostEqual(t["buy_fee"], 0.002 * 47200.0 * E.FEE, places=4)
        self.assertAlmostEqual(t["fee"], 0.002 * (1 - E.FEE) * 46990.0 * E.FEE, places=4)
        self.assertAlmostEqual(t["total_fees"], t["fee"] + t["buy_fee"], places=4)

    def test_stop_filled_closes_trade_in_history(self):
        orders = [ord_("e1", ENTRY_CID, "buy", 0.002, 47200.0, at="2026-12-19T09:00:00Z"),
                  ord_("s1", STOP_CID, "sell", 0.002, 46990.0, at="2026-12-19T09:30:00Z")]
        rep = run(orders, [])
        self.assertEqual(rep["history_managed_only"]["round_trips"], 1)
        self.assertLess(rep["history_managed_only"]["realized_net_usd"], 0)
        self.assertEqual(rep["managed_positions"], [])


class Conflicts(unittest.TestCase):
    def test_foreign_open_sell_halts(self):
        orders = managed_entry_orders() + [ord_("m", "manual-sell", "sell", 0.001, 0, status="new", otype="limit")]
        rep = run(orders, pos(0.002))
        self.assertTrue(rep["halt"])
        self.assertTrue(any("did not place" in r for r in rep["reasons"]))

    def test_duplicate_stops_halt(self):
        orders = managed_entry_orders() + [ord_("s2", STOP_CID + "x", "sell", 0.001, 0, status="new", otype="stop_limit")]
        rep = run(orders, pos(0.002))
        self.assertTrue(rep["halt"])
        self.assertTrue(any("duplicate protective stops" in r for r in rep["reasons"]))

    def test_open_buy_halts_new_work(self):
        orders = [ord_("b", "cpe_ETHUSD_150000_160000_202612190900", "buy", 0.1, 0, status="new", sym="ETH/USD", otype="market")]
        rep = run(orders, [], bars=bars_breakout())
        self.assertTrue(rep["halt"])
        self.assertEqual([a for a in rep["actions"] if a["kind"] == "enter"], [])

    def test_missing_price_changes_nothing(self):
        rep = run(managed_entry_orders(), pos(0.002), quotes={"ETH/USD": 1500.0})
        self.assertTrue(rep["halt"])
        self.assertEqual(rep["actions"], [])

    def test_unreadable_broker_data_is_refused(self):
        with self.assertRaises(ValueError):
            E.unwrap({"__unreadable__": "timeout"})
        with self.assertRaises(ValueError):
            E.unwrap({"error": {"message": "rate limited"}})


class Entries(unittest.TestCase):
    def test_breakout_produces_one_sized_entry_with_plan_id(self):
        rep = run([], [], bars=bars_breakout())
        ent = [a for a in rep["actions"] if a["kind"] == "enter"]
        self.assertEqual(len(ent), 1)
        a = ent[0]
        self.assertEqual(a["symbol"], "BTC/USD")
        self.assertLess(a["stop"], a["entry"])
        self.assertAlmostEqual(a["target"], a["entry"] + 2 * (a["entry"] - a["stop"]), places=1)
        self.assertTrue(a["args"]["client_order_id"].startswith("cpe_BTCUSD_"))
        self.assertLessEqual(float(a["args"]["qty"]) * a["entry"], 100.0)
        loss = float(a["args"]["qty"]) * (a["entry"] - a["stop"]) + E.FEE * float(a["args"]["qty"]) * (a["entry"] + a["stop"])
        self.assertLessEqual(loss, 1.0 + 1e-9)

    def test_no_breakout_no_entry(self):
        rep = run([], [], bars={"BTC/USD": [{"t": "x", "o": 1, "h": 1, "l": 1, "c": 1}] * 30, "ETH/USD": []})
        self.assertEqual(rep["actions"], [])

    def test_max_trades_per_day_blocks_entry(self):
        orders = []
        for i in range(1, E.MAX_TRADES_DAY + 1):
            t_buy = "2026-12-19T%02d:00:00Z" % i
            t_sell = "2026-12-19T%02d:30:00Z" % i
            orders.append(ord_("t%d" % i, "cpe_BTCUSD_4600000_4700000_20261219%02d00" % i, "buy", 0.001, 46000.0, at=t_buy))
            orders.append(ord_("u%d" % i, "cps_BTCUSD_4600000_4700000_20261219%02d00" % i, "sell", 0.001, 46100.0, at=t_sell))
        rep = run(orders, [], bars=bars_breakout())
        self.assertEqual([a for a in rep["actions"] if a["kind"] == "enter"], [])
        self.assertIn("max trades per day reached", rep["reasons"])

    def test_ninth_trade_of_ten_is_still_allowed(self):
        orders = []
        for i in range(1, E.MAX_TRADES_DAY):
            orders.append(ord_("t%d" % i, "cpe_BTCUSD_4600000_4700000_20261219%02d00" % i, "buy", 0.001, 46000.0,
                               at="2026-12-19T%02d:00:00Z" % i))
            orders.append(ord_("u%d" % i, "cps_BTCUSD_4600000_4700000_20261219%02d00" % i, "sell", 0.001, 46100.0,
                               at="2026-12-19T%02d:30:00Z" % i))
        rep = run(orders, [], bars=bars_breakout(), now=dt.datetime(2026, 12, 19, 11, 0, tzinfo=dt.timezone.utc))
        self.assertEqual(rep["daily"]["trades_today"], E.MAX_TRADES_DAY - 1)
        self.assertEqual(len([a for a in rep["actions"] if a["kind"] == "enter"]), 1)

    def test_daily_loss_limit_blocks_entry(self):
        orders = [ord_("e1", ENTRY_CID, "buy", 0.02, 47000.0, at="2026-12-19T08:00:00Z"),
                  ord_("s1", STOP_CID, "sell", 0.02, 46000.0, at="2026-12-19T08:30:00Z")]
        rep = run(orders, [], bars=bars_breakout())
        self.assertGreater(rep["daily"]["realized_loss_today"], 0)
        self.assertEqual([a for a in rep["actions"] if a["kind"] == "enter"], [])

    def test_cooldown_after_exit_blocks_reentry(self):
        orders = [ord_("e1", ENTRY_CID, "buy", 0.002, 47200.0, at="2026-12-19T09:00:00Z"),
                  ord_("s1", STOP_CID, "sell", 0.002, 47300.0, at="2026-12-19T09:40:00Z")]
        rep = run(orders, [], bars=bars_breakout(), now=dt.datetime(2026, 12, 19, 9, 50, tzinfo=dt.timezone.utc))
        self.assertEqual([a for a in rep["actions"] if a["kind"] == "enter"], [])


if __name__ == "__main__":
    unittest.main()
