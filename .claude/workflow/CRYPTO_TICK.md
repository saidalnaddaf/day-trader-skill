# Crypto paper tick (BTC/USD, ETH/USD)

Paper only. Alpaca paper account. Real-money trading is off. Every step below is a read, or an
action the engine's plan asks for. Nothing is sent that `crypto_engine.py plan` did not list.

Scratch folder: `$SCRATCH/crypto/` (new per tick). The broker is the source of truth. Nothing
is kept between ticks except the durable ledger note (see Ledger).

## 1. Read the broker (reads only)

1. `get_orders` with `asset_class: crypto`, `status: all`, `limit: 100` → save as `orders.json`
   (the `data.result` array).
2. `get_all_positions` → save as `positions.json`.
3. `get_account_info` → save as `account.json`.
4. `get_crypto_latest_quote` with `loc: us`, `symbols: BTC/USD,ETH/USD` → build
   `quotes.json` as `{"BTC/USD": <bid bp>, "ETH/USD": <bid bp>}`. Exits trigger on the bid.
5. `get_crypto_bars` for each symbol: `timeframe: 15Min`, `hours: 8`, `limit: 30`, one symbol
   per call → `bars.json` as `{"BTC/USD": [...], "ETH/USD": [...]}`, oldest first.
   If any read fails or is unreadable, stop. Do not act on partial data.

## 2. Plan

    python3 .claude/workflow/crypto_engine.py plan --orders orders.json --positions positions.json \
        --account account.json --quotes quotes.json --bars bars.json

Read the report: `halt`, `reasons`, `conflicts`, `managed_positions`, `actions`, `history`.

## 3. Act, in the order the plan lists

- **halt = true:** send nothing new. Existing exits still apply, and the report says which.
- `place_stop`: `place_crypto_order` with the listed `args`. Then `get_order_by_id` to confirm
  it is `new` or `accepted`. If it is rejected, stop and report.
- `take_profit`: run the steps in order.
  1. `cancel_order_by_id` on the stop.
  2. `get_order_by_id` on that stop. Continue only if its status is `canceled`. Otherwise HALT
     the run (do not place a sell) and report.
  3. `place_crypto_order` market sell with the listed `args`. Confirm with `get_order_by_id`.
- `enter`: `place_crypto_order` with the listed `args` (market buy, GTC). Once it fills, place
  the protective stop, one `place_crypto_order` stop_limit sell sized to the **filled** quantity
  (the broker holds it net of the base fee). Use the plan's stop and the same `cps_` id. If the
  stop is rejected, go to `halt` and close the position at market, then report.

After each action, re-run step 1 and step 2 before the next action. Each action changes the
state the plan was built from. Never send two actions from one plan.

## 4. Ledger

Each run that places, cancels or closes anything appends one line to the durable ledger note
(`crypto_paper_ledger`) with time, action, order ids, fills, the report's `history`, and the
halt state. Balance reads are not logged.

## Limits (never change here)

Budget $100. Loss per trade $1 including fees. Loss per day $5. At most 10 trades a day. One open
position at a time. Long only. No margin, shorts or options. Fee assumption 0.25% per side.
