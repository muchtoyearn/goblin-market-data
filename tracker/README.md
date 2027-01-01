# Trader tracker

Watches every wallet belonging to one Hyperliquid trader and sends a short, plain-English alert when he
builds, cuts, closes or flips a position, parks a ladder of resting orders, sets stops, or starts a TWAP.
Hundreds of small fills are merged into one message per trade, for example:

    mk4 ADDING TO SHORT XMR: $990K from $325.99 down to $318.63 (run finished)
    Sold 3,068 XMR ($990K) between $317.16 and $327.69, avg $322.61, over 4h 00m in 2176 fills via resting limit orders, scaling in passively.
    Position now: SHORT 5,282 XMR ($1.68M), avg entry $325.78, 5x.
    To mirror: mark $318.63 is 2.2% below his average entry, so a short here gets a worse price than his.
    Whole book: long $9.70M (xyz:GOOGL $4.87M, VVV $4.84M) vs short $11.06M (AAVE $4.50M, ETH $3.91M, ...); roughly balanced.

## How it works

- `config.json` lists the trader's wallets (main account plus sub-accounts) and the alert thresholds.
  New sub-accounts of the main account are found and added automatically every 30 minutes.
- `run.py` holds one websocket to Hyperliquid for all wallets: fills, positions on every dex (including
  HIP-3 markets such as `xyz:`), open orders and TWAPs.
- `engine.py` merges fills into runs per coin and direction across all wallets and decides when a run is
  worth a message: first alert after 60 seconds once it passes $150K ($50K for a brand-new position, a close,
  a flip or a liquidation), an update at most every 10 minutes per extra $500K, and a wrap-up when he stops
  for 20 minutes. Resting-order ladders over $250K alert once they have sat for 60 seconds.
- `notify.py` posts to Slack and/or Discord webhooks and optionally sends email over SMTP.
- A status message with the full book goes out once a day at 13:00 UTC, so silence means no trades, not a dead tracker.

## Run it

    python -m tracker.run --dry-run --minutes 10     # print alerts, send nothing
    python -m tracker.replay --hours 24              # alerts the last 24h of fills would have produced
    python -m tracker.hourly                         # one summary of the last full clock hour, for a scheduled check
    python -m pytest tests/test_tracker_engine.py

Hosting is `.github/workflows/trader-tracker.yml`. It needs at least one repository secret:
`SLACK_TRACKER_WEBHOOK` (Slack incoming webhook), `DISCORD_TRACKER_WEBHOOK`, or the four
`TRACKER_SMTP_HOST` / `TRACKER_SMTP_USER` / `TRACKER_SMTP_PASS` / `TRACKER_EMAIL_TO` values. With none set the job exits immediately.
Workflow logs are public, so they record only that an alert was sent, never its content.

## Limits

- Alerts describe what has already filled or been placed. They arrive within about a minute of a trade starting, not before it.
- Wallets outside this main account and its sub-accounts are not covered; none have been identified.
- Spot trades are ignored unless `include_spot` is set to true.
