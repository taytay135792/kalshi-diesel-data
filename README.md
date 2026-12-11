# Kalshi diesel data

Data and a paper market-making test for Kalshi's diesel price markets, which settle on AAA's national average
diesel price.

**Daily market (KXDIESELD): not traded.** Its prices pin down the next AAA settlement to within about a quarter of
a cent from the moment it opens (8am ET), and quoting against its takers lost money on every test day. Its
prices are still collected: they are the fair value for the weekly test below.

**Weekly market (KXDIESELW): paper test of its final day.** The weekly settles on Monday's AAA value, the same
number as Monday's daily market, and both close Sunday 23:59 ET. `paper_diesel_weekly.py` (called on every
collection run) offers Yes on the weekly at the daily-implied price + 3c once Monday's daily market opens,
counts real trades above the offer as paper fills, and scores them at settlement. Scorecard:
`data/paper_weekly/summary.md`. Backtest (Oct 5 - Dec 7, 2026): about +10c per contract, 8 of 9 weeks
profitable. Bidding lost money, so it only offers.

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
