"""
Paper market-making on Kalshi's WEEKLY diesel market (KXDIESELW), final day only.

Why it should work (backtest Oct 5 - Dec 7, 2026): the weekly settles on Monday's AAA national
diesel average - the same number as Monday's DAILY market (KXDIESELD) - and both close Sunday
23:59 ET. Once Monday's daily market opens (Sunday 8am ET), its finely spaced strikes price that
number almost exactly, while some buyers in the weekly still overpay. Offering Yes on the weekly a
few cents above the daily-implied price made +7 to +13c per contract, 8 of 9 weeks positive.
Bidding lost money, so this only offers. The daily market itself is NOT traded.

Rules:
  * Only while the weekly event's same-date daily market is open (Sunday 8am ET to close).
  * Fair value for weekly strike K = daily market's mid for "above K" (same strike, or interpolated
    between neighbouring daily strikes; beyond the daily ladder: 0.97 / 0.03).
  * Offer Yes at ceil((fair + MARGIN) * 100) / 100, never at or below the weekly's best bid.
  * A real weekly trade where the taker bought Yes ABOVE our offer is a paper fill:
    min(trade size, CLIP) contracts, up to POS_CAP per strike.
  * After settlement: + price per contract if the strike settled No, - (1 - price) if Yes,
    minus Kalshi's maker fee (assumed charged).

Read-only: uses Kalshi's public market data. Never signs in, never trades.
Run by fetch_diesel.py every collection cycle. Files in data/paper_weekly/:
  quotes.csv, fills.csv, pnl_by_event.csv, summary.md, state.json
"""
import csv
import json
import math
import os
import pathlib
import time
from datetime import datetime, timedelta, timezone

import urllib.request
import urllib.parse

API = "https://api.elections.kalshi.com/trade-api/v2"
MARGIN, CLIP, POS_CAP, MAKER_RATE = 0.03, 10, 100, 0.0175
QUOTE_MAX_AGE_MIN = 25          # collector runs every 15 min; older offers mean the bot was down
UA = "Mozilla/5.0 (X11; Linux x86_64) kalshi-diesel-paper"

DATA = pathlib.Path("data/paper_weekly")
QUOTE_COLS = ["ts", "event", "ticker", "strike", "fair", "daily_ref", "weekly_bid", "weekly_ask", "offer", "hours_to_close"]
FILL_COLS = ["trade_ts", "event", "ticker", "strike", "offer", "trade_price", "qty", "fee"]
PNL_COLS = ["event", "settled_ts", "aaa_value", "fills", "contracts", "pnl", "pnl_per_contract"]


# ----------------------------------------------------------------- helpers
def get(path, params=None):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except urllib.error.URLError:
            time.sleep(2 + attempt)
    raise RuntimeError(f"Kalshi API kept failing on {path}")


def paginate(path, key, params):
    cursor = None
    while True:
        p = dict(params, limit=1000)
        if cursor:
            p["cursor"] = cursor
        d = get(path, p)
        yield from d.get(key, [])
        cursor = d.get("cursor")
        if not cursor or not d.get(key):
            return


def price(m, field):
    v = m.get(f"{field}_dollars")
    if v not in (None, ""):
        return float(v)
    v = m.get(field)
    if v in (None, ""):
        return None
    v = float(v)
    return v / 100 if v > 1 else v


def ts(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def fee(p, c):
    return math.ceil(MAKER_RATE * c * p * (1 - p) * 100) / 100


def read_csv(name):
    f = DATA / name
    if not f.exists():
        return []
    with f.open() as fh:
        return list(csv.DictReader(fh))


def append_csv(name, cols, rows):
    f = DATA / name
    new = not f.exists()
    with f.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerows(rows)


def date_code(event_ticker):
    return event_ticker.rsplit("-", 1)[-1]          # e.g. 26DEC14


# ----------------------------------------------------------------- steps
def daily_fair_fn(daily_markets):
    """Return f(K) -> fair P(AAA > K) from the daily ladder's mids."""
    pts = []
    for m in daily_markets:
        bid, ask, k = price(m, "yes_bid"), price(m, "yes_ask"), m.get("floor_strike")
        if k is None or bid is None or ask is None or ask <= 0:
            continue
        pts.append((float(k), (bid + ask) / 2))
    pts.sort()
    if len(pts) < 2:
        return None

    def f(K):
        if K <= pts[0][0]:
            return max(pts[0][1], 0.97) if K < pts[0][0] else pts[0][1]
        if K >= pts[-1][0]:
            return min(pts[-1][1], 0.03) if K > pts[-1][0] else pts[-1][1]
        for (k0, p0), (k1, p1) in zip(pts, pts[1:]):
            if k0 <= K <= k1:
                return p0 + (p1 - p0) * (K - k0) / (k1 - k0) if k1 > k0 else p0
    return f


def post_quotes(now, force=False):
    weekly = list(paginate("/markets", "markets", {"series_ticker": "KXDIESELW", "status": "open"}))
    daily = list(paginate("/markets", "markets", {"series_ticker": "KXDIESELD", "status": "open"}))
    by_wk, by_day = {}, {}
    for m in weekly:
        by_wk.setdefault(m["event_ticker"], []).append(m)
    for m in daily:
        by_day.setdefault(date_code(m["event_ticker"]), []).append(m)
    quotes = []
    for ev, ms in by_wk.items():
        same = by_day.get(date_code(ev))
        if not same and force and by_day:             # test mode only: borrow whichever daily ladder is open
            same = next(iter(by_day.values()))
        if not same:
            continue                                  # Monday's daily market not open yet: no quotes
        fair_of = daily_fair_fn(same or [])
        if fair_of is None:
            continue
        close = max(ts(m["close_time"]) for m in ms)
        for m in ms:
            K = m.get("floor_strike")
            if K is None:
                continue
            fair = min(max(fair_of(float(K)), 0.01), 0.99)
            wbid, wask = price(m, "yes_bid"), price(m, "yes_ask")
            offer = min(math.ceil((fair + MARGIN) * 100 - 1e-9) / 100, 0.99)
            if wbid is not None:
                offer = min(max(offer, round(wbid + 0.01, 2)), 0.99)
            if offer >= 0.99:
                continue                              # nothing sensible to offer
            quotes.append(dict(ts=now.isoformat(), event=ev, ticker=m["ticker"], strike=K, fair=round(fair, 4),
                               daily_ref=date_code(ev), weekly_bid=wbid, weekly_ask=wask, offer=offer,
                               hours_to_close=round((close - now).total_seconds() / 3600, 1)))
    append_csv("quotes.csv", QUOTE_COLS, quotes)
    return quotes


def check_fills(state, now):
    quotes = read_csv("quotes.csv")
    fills = read_csv("fills.csv")
    pos = {}
    for f in fills:
        pos[f["ticker"]] = pos.get(f["ticker"], 0) + float(f["qty"])
    by_tk = {}
    for q in quotes:
        by_tk.setdefault(q["ticker"], []).append(q)
    new = []
    for tk, qs in by_tk.items():
        qs.sort(key=lambda q: q["ts"])
        if ts(qs[-1]["ts"]) < now - timedelta(hours=6):
            continue                                   # long finished
        since = state["last_trade_ts"].get(tk, qs[0]["ts"])
        trades = sorted(paginate("/markets/trades", "trades", {"ticker": tk, "min_ts": int(ts(since).timestamp())}),
                        key=lambda t: t["created_time"])
        latest = since
        for t in trades:
            tt = t["created_time"]
            if tt <= since:
                continue
            latest = max(latest, tt)
            live = [q for q in qs if q["ts"] <= tt]
            if not live:
                continue
            q = live[-1]
            if (ts(tt) - ts(q["ts"])).total_seconds() / 60 > QUOTE_MAX_AGE_MIN:
                continue
            tp = price(t, "yes_price")
            if t.get("taker_side") != "yes" or tp is None or tp <= float(q["offer"]):
                continue
            have = pos.get(tk, 0)
            c = min(float(t.get("count_fp") or t.get("count") or 0), CLIP, POS_CAP - have)
            if c <= 0:
                continue
            pos[tk] = have + c
            px = float(q["offer"])
            new.append(dict(trade_ts=tt, event=q["event"], ticker=tk, strike=q["strike"], offer=px,
                            trade_price=tp, qty=c, fee=fee(px, c)))
        state["last_trade_ts"][tk] = latest
    append_csv("fills.csv", FILL_COLS, new)
    return new


def score_settled(now):
    fills = read_csv("fills.csv")
    done = {r["event"] for r in read_csv("pnl_by_event.csv")}
    rows = []
    for ev in sorted({f["event"] for f in fills} - done):
        ms = list(paginate("/markets", "markets", {"event_ticker": ev}))
        if not ms or any(m.get("result") not in ("yes", "no") for m in ms):
            continue                                   # not settled yet
        result = {m["ticker"]: m["result"] for m in ms}
        pnl = contracts = n = 0.0
        for f in fills:
            if f["event"] != ev:
                continue
            px, q = float(f["offer"]), float(f["qty"])
            pnl += q * (-(1 - px) if result.get(f["ticker"]) == "yes" else px) - float(f["fee"])
            contracts += q
            n += 1
        rows.append(dict(event=ev, settled_ts=now.isoformat(), aaa_value=ms[0].get("expiration_value"),
                         fills=int(n), contracts=contracts, pnl=round(pnl, 2),
                         pnl_per_contract=round(pnl / contracts, 4) if contracts else 0))
    append_csv("pnl_by_event.csv", PNL_COLS, rows)


def write_summary(now, quotes):
    pnl, fills = read_csv("pnl_by_event.csv"), read_csv("fills.csv")
    settled = {r["event"] for r in pnl}
    tot = sum(float(r["pnl"]) for r in pnl)
    ctr = sum(float(r["contracts"]) for r in pnl)
    L = ["# Weekly diesel paper market-making - scorecard", "",
         f"_Updated {now:%Y-%m-%d %H:%M} UTC. Paper only: nothing is traded. The daily diesel market is not traded._", "",
         f"Rules: on the weekly market's final day, while Monday's daily market is open, offer Yes at the "
         f"daily-implied price + {MARGIN*100:.0f}c (never at or below the weekly bid); up to {CLIP} contracts "
         f"per trade, {POS_CAP} per strike.", "",
         "## Settled weeks", "",
         f"**{len(pnl)} weeks, {ctr:.0f} contracts, P&L ${tot:.2f}" + (f" ({tot/ctr*100:.1f}c per contract)**" if ctr else "**"),
         f"Profitable weeks: {sum(float(r['pnl']) > 0 for r in pnl)} of {len(pnl)}", "",
         "Backtest expectation (Oct 5 - Dec 7): about +10c per contract, 8 of 9 weeks profitable, ~120 contracts a week.", "",
         "| week | AAA Monday | fills | contracts | P&L |", "|---|---|---|---|---|"]
    for r in pnl[-20:][::-1]:
        L.append(f"| {r['event']} | {r['aaa_value']} | {r['fills']} | {float(r['contracts']):.0f} | ${float(r['pnl']):.2f} |")
    L += ["", "## Open positions (settle on Monday's AAA value)", ""]
    open_f = [f for f in fills if f["event"] not in settled]
    if open_f:
        agg = {}
        for f in open_f:
            a = agg.setdefault((f["event"], f["strike"]), [0.0, 0.0])
            a[0] += float(f["qty"]); a[1] += float(f["qty"]) * float(f["offer"])
        L += ["| week | strike (above) | contracts sold | avg price |", "|---|---|---|---|"]
        for (ev, k), (q, notional) in sorted(agg.items()):
            L.append(f"| {ev} | {k} | {q:.0f} | {notional/q:.2f} |")
    else:
        L.append("None.")
    L += ["", "## Offers posted this run", ""]
    if quotes:
        L += ["| strike (above) | daily-implied fair | weekly bid / ask | our offer | hours to close |", "|---|---|---|---|---|"]
        for q in sorted(quotes, key=lambda q: float(q["strike"])):
            if q["fair"] < 0.02 or q["fair"] > 0.97:
                continue
            L.append(f"| {q['strike']} | {q['fair']:.2f} | {q['weekly_bid']} / {q['weekly_ask']} | {q['offer']:.2f} | {q['hours_to_close']} |")
    else:
        L.append("None - only on the weekly's final day, once Monday's daily market is open (Sunday 8am ET).")
    (DATA / "summary.md").write_text("\n".join(L) + "\n")


def main(force=False):
    DATA.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    sf = DATA / "state.json"
    state = json.loads(sf.read_text()) if sf.exists() else {}
    state.setdefault("last_trade_ts", {})
    quotes = post_quotes(now, force=force)
    new = check_fills(state, now)
    score_settled(now)
    write_summary(now, quotes)
    state["last_run"] = now.isoformat()
    sf.write_text(json.dumps(state, indent=1, sort_keys=True))
    return {"weekly_offers": len(quotes), "weekly_new_fills": len(new)}


if __name__ == "__main__":
    print(main(force=os.environ.get("FORCE_WINDOW") == "1"))
