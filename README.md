# Kalshi diesel data

Data for a paper market-making experiment on Kalshi's daily (KXDIESELD) and weekly (KXDIESELW) diesel price markets,
which settle on AAA's national average diesel price.

Every 30 minutes, GitHub Actions runs `fetch_diesel.py` and saves:

- `data/latest.json` and `data/snapshots/<date>/<time>Z.json`: Kalshi diesel market prices, GasBuddy's live
  national diesel average, and AAA's posted national averages
- `data/gasbuddy_diesel.csv`: one line per run (time, GasBuddy diesel, AAA diesel, number of Kalshi markets)

Read-only: it uses public pages and Kalshi's public market data, and never signs in or trades.
