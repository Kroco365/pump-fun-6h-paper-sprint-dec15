# Pump.fun 6H Paper Sprint (Dec 15) — dip-recovery bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/Kroco365/pump-fun-6h-paper-sprint-dec15/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/Kroco365/pump-fun-6h-paper-sprint-dec15/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic paper-trading bot for the make.fun `pumpfun-replay`
template (`pumpfun-forward-6h`), written in plain Python (`main.py`,
no dependencies). It reads the harness protocol on stdin — a hello,
then one batch of TradeEvent / CreateEvent / CompleteEvent records per
slot, with marks, fills and the account — and answers each batch with
orders. Orders fill two slots after the decision, so sizes keep a
margin under the 1%-of-real-reserves order cap.

## Strategy

Hot, liquid coins only, bought on a confirmed dip recovery:

- The coin is still young (created within 350 slots) but already busy:
  at least 55 trades, and 10–40 SOL of real reserves.
- It has run to at least 2x its launch price, pulled back 12–45% from
  that peak, and bounced at least 8% off the trough.
- Buyers dominate the last 600 slots of flow (at least 55% of SOL
  volume, at least 3 distinct buyers).
- One buy per coin, never averaging down; size is the smaller of
  0.40 SOL and 0.8% of real reserves.
- Exits: +35% take-profit, −18% stop-loss, an 8% trailing stop once
  the position has been up 8%, or a 500-slot time stop. Oversized
  exits sell in cap-sized pieces across batches, with a short cooldown
  after a rejected sell so a coin whose real reserves have collapsed
  does not spam orders.
- Equity guard: after 25 coins traded, if paper equity falls below
  9.25 SOL the bot stops opening new positions rather than digging a
  deeper hole (a prize needs net PnL above zero).

The bot is a pure function of its input stream — no clock, no
randomness, no network — so two runs produce identical action logs.

## Running

The grader runs `main.py` with Python 3.13 and speaks
newline-delimited JSON over stdin/stdout. There is nothing to install
and no configuration; paper money only, no real funds are traded.
