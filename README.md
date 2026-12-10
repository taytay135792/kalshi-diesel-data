# Kalshi diesel data

Data for a paper market-making experiment on Kalshi's daily (KXDIESELD) and weekly (KXDIESELW) diesel price markets,
which settle on AAA's national average diesel price.

Every 15 minutes, GitHub Actions runs `fetch_diesel.py` (a long-running job that repeats the collection;
GitHub's own 30-minute schedule was landing only every ~2 hours) and saves:

- `data/latest.json` and `data/snapshots/<date>/<time>Z.json`: Kalshi diesel market prices, wholesale diesel (ULSD),
  gasoline and crude futures prices (Yahoo Finance, falling back to CNBC or Stooq), and GasBuddy Fuel Insights state
  diesel averages
- `data/diesel_live.csv`: one line per run (time, ULSD futures price, simple average of state diesel prices,
  number of Kalshi markets)
- `data/aaa_daily.csv`: every settled daily (KXDIESELD) and weekly (KXDIESELW) event with the AAA national diesel
  average Kalshi settled it on (the market's `expiration_value`). AAA's own site shows a bot check to GitHub's
  servers, so AAA is not read directly.
- `data/discovery/`: raw page data saved on early runs, used to fix the parser if a page changes

Older files (`data/gasbuddy_diesel.csv`) are from the first setup runs and are no longer updated.

Read-only: it uses public pages and Kalshi's public market data, and never signs in or trades.
