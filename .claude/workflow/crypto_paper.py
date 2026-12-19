#!/usr/bin/env python3
"""Crypto paper trading: sizing, fee-aware risk checks, order requests, and a trade ledger.

Standard library only. Paper only. This file never calls a broker. The broker call is made by
the agent through the Alpaca MCP tool, and the result is recorded here with `record`.
Stock code (paper_loop.py, paper_exec.py) is not touched by this file.

Rules (from trader/crypto_config.json):
  budget $100 total open exposure, $1 planned loss per trade, $2 daily loss limit,
  BTC/USD and ETH/USD only, long only, no margin, no shorts, no options.
  Fees are counted: a trade's planned loss = price loss at the stop + entry fee + exit fee.

Alpaca crypto has no bracket orders. Each entry is a market buy, and the protective stop is a
separate GTC stop-limit sell placed right after the fill (see stop_request).

    python3 crypto_paper.py size  --entry 47170 --stop 46900 [--target 47700]
    python3 crypto_paper.py check --proposal trader/crypto/proposal.json
    python3 crypto_paper.py summary
"""
import argparse, datetime as dt, hashlib, json, math, os, sys

ROOT = os.environ.get("TRADER_ROOT") or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
P = lambda *a: os.path.join(ROOT, "trader", "crypto", *a)

ALLOWED = ("BTC/USD", "ETH/USD")
DEFAULTS = {
    "paper": True, "broker": "alpaca", "symbols": list(ALLOWED),
    "budget_usd": 100.0, "max_loss_per_trade_usd": 1.0, "max_daily_loss_usd": 5.0,
    "max_trades_per_day": 10, "max_order_usd": 100.0,
    "taker_fee_rate": 0.0025,   # ASSUMPTION: 0.25% taker, verify against Alpaca's current crypto fee schedule
    "min_qty": 0.0001, "qty_step": 0.000001,
    "allow_margin": False, "allow_short": False, "allow_options": False,
}


def load(path, default):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)


def config():
    cfg = dict(DEFAULTS)
    cfg.update(load(P("config.json"), {}))
    return cfg


def floor_step(x, step):
    return math.floor(x / step + 1e-12) * step


def round_trip_loss(qty, entry, stop, fee):
    """Planned loss if the stop fills: price loss plus fee on the buy and on the sell."""
    return qty * (entry - stop) + fee * qty * entry + fee * qty * stop


def size_position(entry, stop, cfg, exposure_open=0.0, risk_open=0.0):
    """Largest qty whose planned loss (fees included) fits the per-trade limit, the budget, and
    the daily loss room left. Returns (qty, reasons_it_was_limited_by). qty 0 means no trade."""
    if not stop < entry:
        return 0.0, ["stop must be below entry for a long"]
    fee = cfg["taker_fee_rate"]
    per_share = (entry - stop) + fee * entry + fee * stop
    if per_share <= 0:
        return 0.0, ["non-positive risk per unit"]
    daily_room = float(cfg["max_daily_loss_usd"]) - risk_open
    limits = {
        "per_trade_loss": float(cfg["max_loss_per_trade_usd"]) / per_share,
        "budget": (float(cfg["budget_usd"]) - exposure_open) / entry,
        "max_order": float(cfg["max_order_usd"]) / entry,
        "daily_loss_room": daily_room / per_share,
    }
    qty_raw = min(limits.values())
    qty = floor_step(qty_raw, cfg["qty_step"])
    if qty < cfg["min_qty"]:
        return 0.0, ["size below the minimum order %s" % cfg["min_qty"]]
    binding = [k for k, v in limits.items() if v < qty_raw + 1e-12]
    return round(qty, 6), binding


def check_order(o, cfg, state, approvals):
    """Reasons an entry is blocked. Empty list means it may be sent. Pure function."""
    why = []
    if os.path.exists(P("HALT")):
        why.append("emergency stop is on (trader/crypto/HALT)")
    if cfg.get("paper") is not True or cfg.get("broker") != "alpaca":
        why.append("config must be paper=true, broker=alpaca")
    if cfg.get("allow_margin") or cfg.get("allow_short") or cfg.get("allow_options"):
        why.append("margin, shorts and options must stay off")
    if o.get("symbol") not in cfg["symbols"]:
        why.append("symbol %s is not in the crypto list %s" % (o.get("symbol"), cfg["symbols"]))
    if o.get("side") != "buy":
        why.append("only long entries; shorts are off")
    try:
        qty = float(o["qty"])
        entry = float(o["plan"]["entry"])
        stop = float(o["plan"]["stop"])
    except (KeyError, TypeError, ValueError):
        return why + ["missing or non-numeric qty, entry or stop"]
    if qty < cfg["min_qty"]:
        why.append("qty below minimum %s" % cfg["min_qty"])
    if not stop < entry:
        why.append("stop must be below entry (stop %.2f, entry %.2f)" % (stop, entry))
    if qty * entry > float(cfg["max_order_usd"]) + 1e-9:
        why.append("order $%.2f is over the $%s max order" % (qty * entry, cfg["max_order_usd"]))
    if state["trades_today"] >= int(cfg["max_trades_per_day"]):
        why.append("max trades per day (%s) already used" % cfg["max_trades_per_day"])
    if state["realized_net_today"] <= -float(cfg["max_daily_loss_usd"]):
        why.append("daily loss limit already reached (net %.2f)" % state["realized_net_today"])
    loss = round_trip_loss(qty, entry, stop, cfg["taker_fee_rate"]) if stop < entry else float("inf")
    if loss > float(cfg["max_loss_per_trade_usd"]) + 1e-9:
        why.append("planned loss incl. fees $%.2f is over the $%s per-trade limit" % (loss, cfg["max_loss_per_trade_usd"]))
    exposure = sum(p["cost"] for p in state["open"]) + qty * entry
    if exposure > float(cfg["budget_usd"]) + 1e-9:
        why.append("total exposure $%.2f is over the $%s budget" % (exposure, cfg["budget_usd"]))
    risk_open = sum(p["planned_loss"] for p in state["open"])
    used = risk_open + loss + max(0.0, -state["realized_net_today"])
    if used > float(cfg["max_daily_loss_usd"]) + 1e-9:
        why.append("daily loss use $%.2f (open risk + today's losses + this trade) is over the $%s limit"
                   % (used, cfg["max_daily_loss_usd"]))
    cid = client_id(o)
    if cid in state["sent"]:
        why.append("duplicate: already sent as %s" % cid)
    if cid not in approvals:
        why.append("no approval recorded for this order")
    return why


def client_id(o):
    raw = "|".join(str(o.get(k, "")) for k in ("symbol", "side", "qty")) + "|" + str(o.get("plan", {}).get("bar_time", ""))
    raw += "|" + str(o.get("plan", {}).get("stop", ""))
    return "cp-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def entry_request(o):
    """Exact arguments for the Alpaca crypto entry. Market buy, GTC (crypto allows gtc or ioc)."""
    return {"symbol": o["symbol"], "side": "buy", "qty": "%g" % float(o["qty"]), "type": "market",
            "time_in_force": "gtc", "client_order_id": client_id(o)}


def stop_request(o, fill_qty):
    """Protective stop, placed after the entry fills. Stop-limit sell, GTC, sized to the fill."""
    stop = float(o["plan"]["stop"])
    limit = round(stop * 0.995, 2)  # ASSUMPTION: 0.5% slippage allowance below the stop trigger
    return {"symbol": o["symbol"], "side": "sell", "qty": "%g" % fill_qty, "type": "stop_limit",
            "stop_price": "%.2f" % stop, "limit_price": "%.2f" % limit, "time_in_force": "gtc",
            "client_order_id": client_id(o) + "-stop"}


def record_entry(state, o, fill, cfg):
    """Open a position from a real fill. Planned loss uses the filled quantity and fill price."""
    status = str((fill or {}).get("status", ""))
    filled = float((fill or {}).get("filled_qty") or 0)
    if status not in ("filled", "partially_filled") or filled <= 0:
        return None
    price = float((fill or {}).get("filled_avg_price") or o["plan"]["entry"])
    fee = round(filled * price * cfg["taker_fee_rate"], 4)
    pos = {"cid": client_id(o), "symbol": o["symbol"], "qty": filled, "entry": price,
           "stop": float(o["plan"]["stop"]), "target": o["plan"].get("target"),
           "cost": round(filled * price, 2), "entry_fee": fee,
           "planned_loss": round(round_trip_loss(filled, price, float(o["plan"]["stop"]), cfg["taker_fee_rate"]), 2),
           "opened_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    state["open"].append(pos)
    state["sent"][pos["cid"]] = fill
    state["trades_today"] += 1
    return pos


def close_position(state, cid, exit_price, exit_qty, reason, cfg):
    """Close (fully or partly) an open position at a real fill and append a round trip to the ledger."""
    pos = next((p for p in state["open"] if p["cid"] == cid), None)
    if pos is None:
        return {"closed": False, "reason": "no open position for %s" % cid}
    qty = min(float(exit_qty), pos["qty"])
    gross = round((exit_price - pos["entry"]) * qty, 4)
    exit_fee = round(qty * exit_price * cfg["taker_fee_rate"], 4)
    entry_fee = round(pos["entry_fee"] * qty / pos["qty"], 4)
    net = round(gross - exit_fee - entry_fee, 4)
    trade = {"cid": cid, "symbol": pos["symbol"], "qty": qty, "entry": pos["entry"], "exit": exit_price,
             "gross": gross, "fees": round(exit_fee + entry_fee, 4), "net": net, "reason": reason,
             "closed_at": dt.datetime.now(dt.timezone.utc).isoformat(), "date": dt.date.today().isoformat()}
    state["ledger"].append(trade)
    state["realized_net_today"] = round(state["realized_net_today"] + net, 4) if trade["date"] == dt.date.today().isoformat() else state["realized_net_today"]
    pos["qty"] = round(pos["qty"] - qty, 8)
    pos["entry_fee"] = round(pos["entry_fee"] - entry_fee, 4)
    pos["cost"] = round(pos["qty"] * pos["entry"], 2)
    pos["planned_loss"] = round(round_trip_loss(pos["qty"], pos["entry"], pos["stop"], cfg["taker_fee_rate"]), 2) if pos["qty"] > 0 else 0.0
    if pos["qty"] <= 1e-9:
        state["open"].remove(pos)
    return {"closed": True, "trade": trade}


def summary(state, start_budget):
    """Win rate, fees, P&L and portfolio performance from the ledger and open positions."""
    trades = state["ledger"]
    wins = [t for t in trades if t["net"] > 0]
    losses = [t for t in trades if t["net"] <= 0]
    realized = round(sum(t["net"] for t in trades), 2)
    fees = round(sum(t["fees"] for t in trades), 2)
    gross_w = sum(t["net"] for t in wins)
    gross_l = -sum(t["net"] for t in losses)
    return {
        "round_trips": len(trades),
        "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(100.0 * len(wins) / len(trades), 1) if trades else None,
        "realized_net_usd": realized,
        "fees_paid_usd": fees,
        "gross_pnl_usd": round(sum(t["gross"] for t in trades), 2),
        "profit_factor": round(gross_w / gross_l, 2) if gross_l > 0 else None,
        "open_positions": [{"symbol": p["symbol"], "qty": p["qty"], "entry": p["entry"], "cost": p["cost"]} for p in state["open"]],
        "open_cost_usd": round(sum(p["cost"] for p in state["open"]), 2),
        "starting_budget_usd": start_budget,
    }


def summary_with_marks(state, start_budget, marks):
    """marks: {symbol: last price}. Adds unrealized P&L and equity. Missing marks are reported, not guessed."""
    s = summary(state, start_budget)
    unreal, missing = 0.0, []
    for p in state["open"]:
        if p["symbol"] in marks:
            unreal += (marks[p["symbol"]] - p["entry"]) * p["qty"] - p["entry_fee"]
        else:
            missing.append(p["symbol"])
    s["unrealized_net_usd"] = round(unreal, 2)
    s["portfolio_equity_usd"] = round(start_budget + s["realized_net_usd"] + unreal, 2)
    s["return_pct"] = round(100.0 * (s["portfolio_equity_usd"] - start_budget) / start_budget, 2)
    s["marks_missing"] = missing
    s.pop("portfolio_equity_at_last_marks_usd", None)
    s.pop("note", None)
    return s


def empty_state():
    return {"open": [], "sent": {}, "ledger": [], "trades_today": 0, "realized_net_today": 0.0,
            "day": dt.date.today().isoformat()}


def load_state():
    st = load(P("state.json"), None) or empty_state()
    if st.get("day") != dt.date.today().isoformat():
        st["day"] = dt.date.today().isoformat()
        st["trades_today"] = 0
        st["realized_net_today"] = 0.0
    return st


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["size", "check", "summary"])
    ap.add_argument("--entry", type=float)
    ap.add_argument("--stop", type=float)
    ap.add_argument("--proposal")
    a = ap.parse_args()
    cfg = config()
    if a.cmd == "size":
        st = load_state()
        exp = sum(p["cost"] for p in st["open"])
        risk = sum(p["planned_loss"] for p in st["open"])
        qty, why = size_position(a.entry, a.stop, cfg, exp, risk)
        print(json.dumps({"qty": qty, "notional_usd": round(qty * a.entry, 2),
                          "planned_loss_incl_fees_usd": round(round_trip_loss(qty, a.entry, a.stop, cfg["taker_fee_rate"]), 4),
                          "limited_by": why}, indent=1))
    elif a.cmd == "check":
        prop = load(a.proposal, None)
        if prop is None:
            sys.exit("no proposal file")
        st = load_state()
        out = []
        for o in prop.get("orders", []):
            out.append({"symbol": o.get("symbol"), "client_order_id": client_id(o),
                        "blocked": check_order(o, cfg, st, load(P("approvals.json"), {}))})
        print(json.dumps(out, indent=1))
    else:
        st = load_state()
        print(json.dumps(summary(st, cfg["budget_usd"]), indent=1))


if __name__ == "__main__":
    main()
