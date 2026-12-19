#!/usr/bin/env python3
"""Stateless crypto paper engine. Standard library only. Paper only. Never calls a broker itself.

Every run rebuilds its view from the broker's own data (orders, positions, account, quotes, bars),
so nothing critical lives only in a container. Managed trades carry their plan in the
client_order_id, so a restart reaches the same decisions:

    entry id  cpe_<SYMBOL>_<stop cents>_<target cents>_<yyyymmddHHMM>
    stop id   cps_<SYMBOL>_<stop cents>_<target cents>_<yyyymmddHHMM>

Orders without a cpe_/cps_ id are external. They are imported into history but never managed.

    python3 crypto_engine.py plan --orders o.json --positions p.json --account a.json \
        --quotes q.json --bars b.json [--now 2026-12-19T09:00:00Z]

`plan` prints a JSON report: halt status, conflicts, managed positions, realized and fee totals,
win rate, and the actions to take next (exact MCP arguments). It sends nothing. The agent runs
the actions through the Alpaca MCP tools, then the next run rediscovers them from the broker.
"""
import argparse, datetime as dt, json, math, os, sys

FEE = 0.0025            # ASSUMPTION: 0.25% taker. Verify against Alpaca's crypto fee schedule.
BUDGET = 100.0          # fixed by the user; not changed by this engine
MAX_LOSS_TRADE = 1.0
MAX_LOSS_DAY = 5.0
MAX_TRADES_DAY = 10
MAX_ORDER = 100.0
SYMBOLS = {"BTC/USD": "BTCUSD", "ETH/USD": "ETHUSD"}
QTY_STEP, MIN_QTY = 1e-6, 1e-4
LOOKBACK = 20           # breakout lookback in 15-minute bars
STOP_BARS = 5           # stop below the lowest low of the last 5 bars
COOLDOWN_MIN = 60       # no new entry in a symbol for this long after an exit
ENTRY_PREFIX, STOP_PREFIX = "cpe_", "cps_"


def parse_time(s):
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def floor_step(x, step=QTY_STEP):
    return math.floor(x / step + 1e-12) * step


def plan_id(kind, sym, stop, target, when):
    return "%s%s_%d_%d_%s" % (kind, sym, round(stop * 100), round(target * 100), when.strftime("%Y%m%d%H%M"))


# Positions opened before the plan-in-id format. Each legacy id is listed with its exact plan, so
# the live position stays managed. Any other unknown id is treated as external.
LEGACY = {"cp-ff183c8443b5b341": {"sym": "BTCUSD", "stop": 47000.0, "target": 47536.64}}


def legacy_plan(cid):
    if not isinstance(cid, str):
        return None
    for root, plan_ in LEGACY.items():
        if cid == root:
            return dict(plan_, kind="entry")
        if cid in (root + "-stop", root + "-stop2"):
            return dict(plan_, kind="stop")
    return None


def is_stop(o):
    cid = str(o.get("client_order_id", ""))
    info = parse_id(cid) or legacy_plan(cid)
    return bool(info) and info["kind"] == "stop"


def parse_id(cid):
    """Return {kind, sym, stop, target} for a managed id, else None."""
    if not isinstance(cid, str) or not (cid.startswith(ENTRY_PREFIX) or cid.startswith(STOP_PREFIX)):
        return None
    kind = "entry" if cid.startswith(ENTRY_PREFIX) else "stop"
    parts = cid[len(ENTRY_PREFIX if kind == "entry" else STOP_PREFIX):].split("_")
    if len(parts) != 4:
        return None
    try:
        return {"kind": kind, "sym": parts[0], "stop": int(parts[1]) / 100, "target": int(parts[2]) / 100}
    except ValueError:
        return None


def unwrap(raw):
    if isinstance(raw, dict) and "__unreadable__" in raw:
        raise ValueError(raw["__unreadable__"])
    if isinstance(raw, dict) and "data" in raw:
        raw = raw["data"]
    if isinstance(raw, dict) and "result" in raw:
        raw = raw["result"]
    if isinstance(raw, dict) and "error" in raw:
        raise ValueError("broker error: %s" % raw["error"].get("message"))
    return raw


def fills_from_orders(orders):
    """Filled crypto orders in time order. Buys receive qty net of the base-currency fee,
    as Alpaca reports it, so the lot quantity equals what the broker holds."""
    out = []
    for o in orders:
        if o.get("asset_class", "crypto") != "crypto" or o.get("status") != "filled":
            continue
        q, p = float(o.get("filled_qty") or 0), float(o.get("filled_avg_price") or 0)
        if q <= 0 or p <= 0:
            continue
        out.append({"id": o["id"], "cid": o.get("client_order_id", ""), "sym": o["symbol"].replace("/", ""),
                    "side": o["side"], "qty": q, "price": p, "at": o.get("filled_at") or o.get("created_at"),
                    "managed": bool(parse_id(o.get("client_order_id")) or legacy_plan(o.get("client_order_id")))})
    out.sort(key=lambda f: (f["at"], f["id"]))
    return out


def fifo_ledger(fills):
    """FIFO lots per symbol. Each sell order becomes one closed trade. Buy-side fees are already in
    the quantity received; sell-side fees are charged in USD on the proceeds."""
    lots, closed = {}, []
    for f in fills:
        sym = f["sym"]
        if f["side"] == "buy":
            recv = f["qty"] * (1 - FEE)
            lots.setdefault(sym, []).append({"qty": recv, "qty0": recv, "unit": f["qty"] * f["price"] / recv,
                                             "buy_fee": f["qty"] * f["price"] * FEE, "at": f["at"]})
            continue
        left, cost, sold, buy_fee_used = f["qty"], 0.0, 0.0, 0.0
        for lot in lots.get(sym, []):
            if left <= 1e-12:
                break
            take = min(lot["qty"], left)
            cost += take * lot["unit"]
            buy_fee_used += lot["buy_fee"] * take / lot["qty0"]
            lot["qty"] -= take
            left -= take
            sold += take
        lots[sym] = [l for l in lots.get(sym, []) if l["qty"] > 1e-12]
        if sold <= 0:
            continue
        proceeds = sold * f["price"]
        fee = FEE * proceeds
        net = proceeds - fee - cost
        closed.append({"order_id": f["id"], "cid": f["cid"], "sym": sym, "qty": round(sold, 8),
                       "entry_cost": round(cost, 4), "proceeds": round(proceeds, 4), "fee": round(fee, 4),
                       "buy_fee": round(buy_fee_used, 4), "total_fees": round(fee + buy_fee_used, 4),
                       "net": round(net, 4), "at": f["at"], "managed": f["managed"]})
    open_lots = {s: [dict(l) for l in v] for s, v in lots.items() if v}
    buy_fees = sum(f["qty"] * f["price"] * FEE for f in fills if f["side"] == "buy")
    return closed, open_lots, round(buy_fees, 4)


def stats(closed):
    wins = [c for c in closed if c["net"] > 0]
    losses = [c for c in closed if c["net"] <= 0]
    gw, gl = sum(c["net"] for c in wins), -sum(c["net"] for c in losses)
    return {"round_trips": len(closed), "wins": len(wins), "losses": len(losses),
            "win_rate_pct": round(100.0 * len(wins) / len(closed), 1) if closed else None,
            "realized_net_usd": round(sum(c["net"] for c in closed), 2),
            "fees_usd": round(sum(c["total_fees"] for c in closed), 2),
            "fees_sell_side_usd": round(sum(c["fee"] for c in closed), 2),
            "fees_buy_side_usd": round(sum(c["buy_fee"] for c in closed), 2),
            "profit_factor": round(gw / gl, 2) if gl > 0 else None}


def last_bar_breakout(bars, cfg):
    """Long breakout on closed 15-minute bars: last close above the prior LOOKBACK highs. Returns
    entry (last close), stop (lowest low of last STOP_BARS bars), or None."""
    if not bars or len(bars) < LOOKBACK + 2:
        return None
    closed = bars[:-1]               # the newest bar may still be forming
    last = closed[-1]
    prior = closed[-(LOOKBACK + 1):-1]
    if not last["c"] > max(b["h"] for b in prior):
        return None
    stop = min(b["l"] for b in closed[-STOP_BARS:])
    entry = last["c"]
    if not stop < entry:
        return None
    return {"entry": entry, "stop": stop, "bar_time": last["t"]}


def size(entry, stop, equity_room_usd, loss_room_usd):
    """Largest qty whose planned loss incl. entry and exit fees fits the loss room and the order cap."""
    per_unit = (entry - stop) + FEE * entry + FEE * stop
    if per_unit <= 0:
        return 0.0, "non-positive risk per unit"
    limits = {"per_trade_loss": min(MAX_LOSS_TRADE, loss_room_usd) / per_unit,
              "budget": equity_room_usd / entry, "max_order": MAX_ORDER / entry}
    qty = floor_step(min(limits.values()))
    if qty < MIN_QTY:
        return 0.0, "below minimum size"
    return round(qty, 6), ",".join(k for k, v in limits.items() if v <= min(limits.values()) + 1e-12)


def plan(orders, positions, account, quotes, bars, now):
    fills = fills_from_orders(orders)
    closed, open_lots, buy_fees = fifo_ledger(fills)
    today = now.date()
    closed_today = [c for c in closed if parse_time(c["at"]).date() == today]
    managed_closed_today = [c for c in closed_today if c["managed"]]
    loss_used_today = -sum(c["net"] for c in closed_today if c["net"] < 0)  # realized losses today
    trades_today = sum(1 for f in fills if f["managed"] and f["side"] == "buy"
                       and parse_time(f["at"]).date() == today)

    open_orders = [o for o in orders if o.get("status") in ("new", "accepted", "pending_new", "partially_filled",
                                                              "held", "pending_cancel", "pending_replace")]
    pos_by_sym = {p["symbol"]: float(p["qty"]) for p in positions if float(p.get("qty", 0)) > 0}
    avail_by_sym = {p["symbol"]: float(p.get("qty_available", p["qty"])) for p in positions if float(p.get("qty", 0)) > 0}

    report = {"now": now.isoformat(), "halt": False, "reasons": [], "conflicts": [], "actions": [],
              "managed_positions": [], "external_positions": []}

    def halt(msg):
        report["halt"] = True
        report["reasons"].append(msg)

    # Reconcile positions with the broker's open orders and with managed intent.
    for sym_slash, sym in SYMBOLS.items():
        held = pos_by_sym.get(sym, 0.0)
        sells = [o for o in open_orders if o["symbol"].replace("/", "") == sym and o["side"] == "sell"]
        stops = [o for o in sells if is_stop(o)]
        others = [o for o in sells if o not in stops]
        if others:
            report["conflicts"].append({"symbol": sym, "issue": "non-managed open sell orders", "orders": [o["id"] for o in others]})
            halt("%s has open sell orders this engine did not place" % sym)
        if len(stops) > 1:
            report["conflicts"].append({"symbol": sym, "issue": "more than one protective stop", "orders": [o["id"] for o in stops]})
            halt("%s has duplicate protective stops" % sym)
        if held > 0 and not stops and not others:
            report["conflicts"].append({"symbol": sym, "issue": "position with no protective stop"})
        if any(o["symbol"].replace("/", "") == sym and o["side"] == "buy" for o in open_orders):
            halt("%s has an open buy order; wait for it to settle" % sym)

    # Managed positions: the plan lives in the entry id of the most recent managed buy.
    for sym_slash, sym in SYMBOLS.items():
        held = pos_by_sym.get(sym, 0.0)
        if held <= 0:
            continue
        entry_fills = [f for f in fills if f["sym"] == sym and f["managed"] and f["side"] == "buy"]
        if not entry_fills:
            report["external_positions"].append({"symbol": sym, "qty": held, "note": "not opened by this engine; left alone"})
            continue
        last_entry = entry_fills[-1]
        ids = [o for o in orders if o.get("id") == last_entry["id"]]
        cid0 = ids[0].get("client_order_id") if ids else None
        plan_info = parse_id(cid0) or legacy_plan(cid0) if ids else None
        if not plan_info:
            halt("%s position cannot be matched to a plan" % sym)
            continue
        target, stop_px = plan_info["target"], plan_info["stop"]
        mark = quotes.get(sym_slash)  # BID: what a market sell would receive. Exits trigger on bid.
        stops = [o for o in open_orders if o["symbol"].replace("/", "") == sym and o["side"] == "sell" and is_stop(o)]
        rec = {"symbol": sym, "qty": held, "held": held, "available": avail_by_sym.get(sym, held), "stop": stop_px,
               "target": target, "mark": mark, "stop_order": stops[0]["id"] if stops else None}
        report["managed_positions"].append(rec)
        if mark is None:
            halt("no live price for %s; nothing is changed" % sym)
            continue
        if not stops:
            report["actions"].append({"kind": "place_stop", "symbol": sym, "reason": "position has no stop",
                                      "tool": "place_crypto_order", "args": {
                                          "symbol": sym_slash, "side": "sell", "qty": "%g" % rec["held"],
                                          "type": "stop_limit", "stop_price": "%.2f" % stop_px,
                                          "limit_price": "%.2f" % round(stop_px * 0.995, 2), "time_in_force": "gtc",
                                          "client_order_id": plan_id("cps_", sym, stop_px, target, parse_time(last_entry["at"]))}})
        elif mark >= target and not report["conflicts"]:
            report["actions"].append({"kind": "take_profit", "symbol": sym, "reason": "mark %.2f >= target %.2f" % (mark, target),
                                      "steps": [{"tool": "cancel_order_by_id", "args": {"order_id": stops[0]["id"]}},
                                                {"tool": "verify_cancelled", "order_id": stops[0]["id"]},
                                                {"tool": "place_crypto_order", "args": {
                                                    "symbol": sym_slash, "side": "sell", "qty": "%g" % rec["held"],
                                                    "type": "market", "time_in_force": "gtc",
                                                    "client_order_id": "cpx_" + sym + "_" + str(round(target * 100))}}]})

    # New entries only when nothing is open, halts are clear, and every limit has room.
    if not report["halt"] and not report["managed_positions"] and not report["conflicts"]:
        equity_cost = sum(l["qty"] * l["unit"] for lots in open_lots.values() for l in lots)
        equity_room = BUDGET - equity_cost
        loss_room = MAX_LOSS_DAY - loss_used_today
        if trades_today >= MAX_TRADES_DAY:
            report["reasons"].append("max trades per day reached")
        elif loss_room <= 0:
            report["reasons"].append("daily loss limit reached")
        else:
            for sym_slash, sym in SYMBOLS.items():
                cooldown = [c for c in managed_closed_today if c["sym"] == sym
                            and (now - parse_time(c["at"])).total_seconds() < COOLDOWN_MIN * 60]
                if cooldown:
                    continue
                signal = last_bar_breakout(bars.get(sym_slash), {})
                if not signal:
                    continue
                qty, why = size(signal["entry"], signal["stop"], equity_room, loss_room)
                if qty <= 0:
                    report["reasons"].append("%s signal but size is zero: %s" % (sym, why))
                    continue
                target = signal["entry"] + 2 * (signal["entry"] - signal["stop"])
                cid = plan_id("cpe_", sym, signal["stop"], target, now)
                report["actions"].append({"kind": "enter", "symbol": sym_slash, "reason": "breakout above %d-bar high" % LOOKBACK,
                                          "entry": signal["entry"], "stop": round(signal["stop"], 2),
                                          "target": round(target, 2), "limited_by": why,
                                          "tool": "place_crypto_order", "args": {
                                              "symbol": sym_slash, "side": "buy", "qty": "%g" % qty,
                                              "type": "market", "time_in_force": "gtc", "client_order_id": cid}})
                break  # one new position at a time
    elif report["halt"]:
        report["reasons"].append("halted: no new entries, existing exits still apply")

    report["fills"] = len(fills)
    report["history"] = stats(closed)
    report["history"]["buy_fees_in_quantity_usd"] = buy_fees
    report["history"]["external_trades"] = sum(1 for c in closed if not c["managed"])
    report["history_managed_only"] = stats([c for c in closed if c["managed"]])
    report["closed_trades"] = closed
    report["account_cash"] = account.get("cash") if isinstance(account, dict) else None
    report["daily"] = {"trades_today": trades_today, "realized_loss_today": round(loss_used_today, 2),
                       "loss_limit": MAX_LOSS_DAY, "budget": BUDGET}
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["plan"])
    ap.add_argument("--orders", required=True)
    ap.add_argument("--positions", required=True)
    ap.add_argument("--account", required=True)
    ap.add_argument("--quotes", required=True, help="{'BTC/USD': last_price, ...}")
    ap.add_argument("--bars", required=True, help="{'BTC/USD': [{t,o,h,l,c,v}, ...]} 15-minute bars, oldest first")
    ap.add_argument("--now", default=None)
    a = ap.parse_args()
    now = parse_time(a.now) if a.now else dt.datetime.now(dt.timezone.utc)
    load = lambda p: json.load(open(p))
    try:
        orders = unwrap(load(a.orders))
        positions = unwrap(load(a.positions))
        account = unwrap(load(a.account))
        if not isinstance(orders, list) or not isinstance(positions, list):
            raise ValueError("orders or positions is not a list")
    except (OSError, ValueError, KeyError, TypeError) as e:
        print(json.dumps({"halt": True, "reasons": ["broker data unreadable: %s" % e], "actions": []}, indent=1))
        sys.exit(0)
    rep = plan(orders, positions, account if isinstance(account, dict) else {}, load(a.quotes), load(a.bars), now)
    print(json.dumps(rep, indent=1))


if __name__ == "__main__":
    main()
