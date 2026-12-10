"""Collect live diesel data for the Kalshi diesel market-making project (run by GitHub Actions).

Every run writes data/snapshots/YYYY-MM-DD/HHMMZ.json and data/latest.json with:
  kalshi       open KXDIESELD (daily) and KXDIESELW (weekly) markets: strike, yes bid/ask, last price, volume
  futures      NY Harbor ULSD (heating oil) futures, front month, from Yahoo Finance's public chart data (delayed),
               plus RBOB gasoline and WTI crude for context
  fi_heatmap   GasBuddy Fuel Insights heat map data for each fuel type; diesel (fuel type 1, the dearest fuel) gives
               state diesel averages and their simple mean
  aaa          AAA's national average table (gasprices.aaa.com): current, yesterday, week, month and year-ago
               averages for every fuel, and the "Price as of" date. AAA's diesel average is what Kalshi settles on.
and appends one line per run to data/diesel_live.csv and data/aaa_diesel.csv, and keeps data/aaa_daily.csv:
one row per AAA date with the national diesel and regular averages (filled from both "Current" and "Yesterday").
Pages that draw their numbers with JavaScript are read with a headless browser, the way a person would see them.
The first runs also save the raw data each page loads (data/discovery/), so the parser can be fixed if a page
changes. Each source fails on its own; errors are listed in the snapshot. Read-only: no sign-ins, no trading.
"""
import datetime as dt
import json
import os
import re
import statistics
import time
import urllib.request

UTC = dt.timezone.utc
KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
FI_URL = "https://fuelinsights.gasbuddy.com/"
AAA_URL = "https://gasprices.aaa.com/"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1d&interval=5m"
DISC = "data/discovery"


def get_json(url, accept="application/json", tries=6):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(4 * (i + 1))
                continue
            raise
    raise RuntimeError("rate limited")


def fetch_kalshi(errors):
    out = []
    for s in ("KXDIESELD", "KXDIESELW"):
        try:
            cur = ""
            while True:
                d = get_json(f"{KALSHI}?series_ticker={s}&status=open&limit=1000" + (f"&cursor={cur}" if cur else ""))
                for m in d.get("markets", []):
                    out.append({k: m.get(k) for k in ("ticker", "event_ticker", "floor_strike", "yes_bid_dollars", "yes_ask_dollars",
                                                       "last_price_dollars", "volume_fp", "volume_24h_fp", "open_interest_fp",
                                                       "close_time", "open_time")})
                cur = d.get("cursor") or ""
                if not cur or not d.get("markets"):
                    break
        except Exception as e:
            errors.append(f"kalshi {s}: {e}")
    return out


def futures_yahoo(sym):
    last = None
    for host in ("query1", "query2"):
        try:
            d = get_json(YAHOO.replace("query1", host).format(sym=urllib.request.quote(sym)), tries=1)
            r = d["chart"]["result"][0]
            meta = r["meta"]
            return {"price": meta.get("regularMarketPrice"),
                    "price_time_utc": dt.datetime.fromtimestamp(meta["regularMarketTime"], UTC).isoformat() if meta.get("regularMarketTime") else None,
                    "prev_close": meta.get("chartPreviousClose") or meta.get("previousClose"), "via": "yahoo"}
        except Exception as e:
            last = e
    raise RuntimeError(f"yahoo: {last}")


def futures_cnbc(sym):
    d = get_json(tries=2, url="https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol?symbols="
                 + urllib.request.quote(sym) + "&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1")
    q = d["FormattedQuoteResult"]["FormattedQuote"][0]
    price = float(str(q.get("last")).replace(",", ""))
    return {"price": price, "price_time_utc": q.get("last_time"), "prev_close": q.get("previous_day_closing"), "via": "cnbc"}


def futures_stooq(sym):
    req = urllib.request.Request(f"https://stooq.com/q/l/?s={sym}&f=sd2t2ohlcv&h&e=csv", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        lines = r.read().decode().strip().splitlines()
    row = dict(zip(lines[0].split(","), lines[1].split(",")))
    return {"price": float(row["Close"]), "price_time_utc": f"{row['Date']}T{row['Time']} (stooq local)", "prev_close": None, "via": "stooq"}


def fetch_futures(errors):
    out = {}
    for name, ysym, csym, ssym in (("ulsd", "HO=F", "@HO.1", "ho.f"), ("rbob", "RB=F", "@RB.1", "rb.f"), ("wti", "CL=F", "@CL.1", "cl.f")):
        errs = []
        for fn, sym in ((futures_yahoo, ysym), (futures_cnbc, csym), (futures_stooq, ssym)):
            try:
                out[name] = {"symbol": sym, **fn(sym)}
                break
            except Exception as e:
                errs.append(f"{fn.__name__}: {str(e)[:80]}")
        if name not in out:
            errors.append(f"futures {name}: " + "; ".join(errs))
    return out


def save_disc(name, obj):
    os.makedirs(DISC, exist_ok=True)
    p = os.path.join(DISC, name)
    if not os.path.exists(p) or os.path.getsize(p) < 200:
        with open(p, "w") as f:
            json.dump(obj, f)


def try_pick_diesel(pg):
    """Switch a page's fuel selector to diesel: a <select> option, or a clickable label."""
    for sel in pg.query_selector_all("select"):
        try:
            opts = sel.eval_on_selector_all("option", "os => os.map(o => [o.value, o.textContent.trim()])")
            hit = [v for v, t in opts if re.search(r"diesel", t, re.I)]
            if hit:
                sel.select_option(hit[0])
                return f"select option {hit[0]}"
        except Exception:
            pass
    for loc in ("text=/^\\s*Diesel\\s*$/i", "text=/diesel/i"):
        try:
            pg.click(loc, timeout=3000)
            return f"clicked {loc}"
        except Exception:
            pass
    return None


def state_prices(body):
    recs = body.get("PriceRecords") if isinstance(body, dict) else None
    if not recs:
        return None
    return [{"state": r.get("RegionName"), "price": r.get("Price"), "fuel": r.get("FuelType")} for r in recs if isinstance(r.get("Price"), (int, float))]


def fetch_gasbuddy(errors):
    fi = {"diesel_mean": None, "fuel_types_seen": [], "picked": None}
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        errors.append(f"gasbuddy: playwright missing: {e}")
        return fi
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context(user_agent=UA, viewport={"width": 1366, "height": 900})
        # ---- 1. Fuel Insights heat map, switched to diesel
        pg = ctx.new_page()
        caught = []

        def on_resp(r):
            try:
                if "json" in (r.headers.get("content-type") or "") and r.status == 200:
                    caught.append({"url": r.url, "body": r.json()})
            except Exception:
                pass
        pg.on("response", on_resp)
        try:
            pg.goto(FI_URL, wait_until="networkidle", timeout=60000)
            pg.wait_for_timeout(3000)
            fi["page_url"] = pg.url
            maps0 = [c["url"] for c in caught if "GetMapData" in c["url"]]
            if maps0:
                urls = {str(n): re.sub(r"fuelType=\d+", f"fuelType={n}", maps0[0]) for n in range(1, 9)}
                got = pg.evaluate("""async (urls) => { const out = {};
                    for (const [k, u] of Object.entries(urls)) {
                        try { const r = await fetch(u, {headers: {"Accept": "application/json"}}); out[k] = r.ok ? await r.json() : ("HTTP " + r.status); }
                        catch (e) { out[k] = "error " + e; } }
                    return out; }""", urls)
                fi["by_fuel_type"] = {}
                for k, body in got.items():
                    sp = state_prices(body) if isinstance(body, dict) else None
                    fi["by_fuel_type"][k] = ({"n": len(sp), "mean": round(statistics.mean(x["price"] for x in sp), 3)} if sp else str(body)[:60])
                    if sp:
                        fi.setdefault("_sp", {})[k] = sp
                # diesel is the dearest of the retail fuels by a wide margin; take the fuel type with the highest mean
                ok = {k: v for k, v in fi["by_fuel_type"].items() if isinstance(v, dict) and v["n"] >= 40}
                if ok:
                    k = max(ok, key=lambda k: ok[k]["mean"])
                    fi["diesel_fuel_type"] = k
                    fi["states"] = fi["_sp"][k]
                    fi["diesel_mean"] = ok[k]["mean"]
                    fi["source_url"] = urls.get(k)
                fi.pop("_sp", None)
            before = len(caught)
            fi["picked"] = try_pick_diesel(pg)
            pg.wait_for_timeout(8000)
            fi["page_text_head"] = re.sub(r"\s+", " ", pg.inner_text("body"))[:1200]
            fi["selects"] = [s.eval_on_selector_all("option", "os => os.map(o => o.textContent.trim())") for s in pg.query_selector_all("select")][:6]
            maps = [c for c in caught if "GetMapData" in c["url"]]
            for c in maps:
                m = re.search(r"fuelType=(\d+)", c["url"])
                fi["fuel_types_seen"].append(m.group(1) if m else "?")
            after = [c for c in caught[before:] if "GetMapData" in c["url"]]
            if fi["diesel_mean"] is None and fi["picked"] and after:
                sp = state_prices(after[-1]["body"])
                if sp:
                    fi["source_url"] = after[-1]["url"]
                    fi["states"] = sp
                    fi["diesel_mean"] = round(statistics.mean(s["price"] for s in sp), 3)
            save_disc("fi_heatmap_responses.json", [c for c in caught if "HeatMapShape" not in c["url"]])
        except Exception as e:
            errors.append(f"fi: {str(e)[:200]}")
        if fi["diesel_mean"] is None:
            errors.append("fi: no diesel state prices (see discovery file)")
        pg.close()
        b.close()
    return fi


AAA_JS = """() => [...document.querySelectorAll('table')].map(t =>
    [...t.querySelectorAll('tr')].map(r => [...r.querySelectorAll('th,td')].map(c => c.innerText.trim())))"""


def money(x):
    m = re.search(r"\$?\s*(\d+\.\d+)", x or "")
    return float(m.group(1)) if m else None


def parse_aaa(tables, text):
    """Find the national averages table: a header row naming Diesel, rows labelled 'Current Avg.' etc."""
    for rows in tables:
        hdr = next((r for r in rows if any(re.fullmatch(r"diesel", c, re.I) for c in r)), None)
        if not hdr:
            continue
        cols = [c.strip().lower() for c in hdr]
        out = {}
        for r in rows:
            if not r or r is hdr:
                continue
            label = r[0].lower()
            for key, pat in (("current", "current"), ("yesterday", "yesterday"), ("week_ago", "week"),
                             ("month_ago", "month"), ("year_ago", "year")):
                if pat in label:
                    vals = r[1:] if len(r) == len(cols) else r[-(len(cols) - 1):]
                    out[key] = {cols[i + 1]: money(v) for i, v in enumerate(vals) if i + 1 < len(cols)}
        if out.get("current", {}).get("diesel"):
            m = re.search(r"Price as of\s*(\d{1,2})/(\d{1,2})/(\d{2,4})", text or "")
            if m:
                mo, d, y = map(int, m.groups())
                out["as_of"] = dt.date(y + 2000 if y < 100 else y, mo, d).isoformat()
            return out
    return None


def fetch_aaa(errors):
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        errors.append(f"aaa: playwright missing: {e}")
        return None
    try:
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}).new_page()
            pg.goto(AAA_URL, wait_until="domcontentloaded", timeout=60000)
            try:
                pg.wait_for_selector("table", timeout=20000)
            except Exception:
                pass
            pg.wait_for_timeout(2000)
            tables, text = pg.evaluate(AAA_JS), pg.inner_text("body")
            res = parse_aaa(tables, text)
            if not res:
                os.makedirs(DISC, exist_ok=True)
                with open(os.path.join(DISC, "aaa_page.json"), "w") as f:
                    json.dump({"tables": tables, "text": text[:5000], "url": pg.url}, f)
                errors.append("aaa: national table not found (see data/discovery/aaa_page.json)")
            b.close()
            return res
    except Exception as e:
        errors.append(f"aaa: {str(e)[:200]}")
        return None


def record_aaa(now, aaa):
    """One line per run, plus a one-row-per-date history built from Current and Yesterday."""
    p = "data/aaa_diesel.csv"
    new = not os.path.exists(p)
    cur = (aaa or {}).get("current", {})
    with open(p, "a") as f:
        if new:
            f.write("utc,aaa_as_of,diesel,regular,diesel_yesterday\n")
        f.write(f"{now.isoformat(timespec='seconds')},{(aaa or {}).get('as_of') or ''},{cur.get('diesel') or ''},"
                f"{cur.get('regular') or ''},{(aaa or {}).get('yesterday', {}).get('diesel') or ''}\n")
    if not aaa or not aaa.get("as_of"):
        return
    hist = "data/aaa_daily.csv"
    rows = {}
    if os.path.exists(hist):
        with open(hist) as f:
            next(f, None)
            for line in f:
                d, dsl, reg, src = (line.rstrip("\n").split(",") + ["", "", ""])[:4]
                rows[d] = (dsl, reg, src)
    day = dt.date.fromisoformat(aaa["as_of"])
    rows[day.isoformat()] = (str(cur.get("diesel") or ""), str(cur.get("regular") or ""), "current")
    y = aaa.get("yesterday", {})
    yd = (day - dt.timedelta(days=1)).isoformat()
    if y.get("diesel") and rows.get(yd, ("", "", ""))[2] != "current":
        rows[yd] = (str(y.get("diesel")), str(y.get("regular") or ""), "yesterday_row")
    with open(hist, "w") as f:
        f.write("date,diesel,regular,source\n")
        for d in sorted(rows):
            f.write(f"{d},{','.join(rows[d])}\n")


def main():
    now = dt.datetime.now(UTC)
    errors = []
    fi = fetch_gasbuddy(errors)
    aaa = fetch_aaa(errors)
    snap = {"generated_at_utc": now.isoformat(timespec="seconds"),
            "kalshi": fetch_kalshi(errors), "futures": fetch_futures(errors),
            "fi_heatmap": fi, "aaa": aaa, "errors": errors}
    d = f"data/snapshots/{now:%Y-%m-%d}"
    os.makedirs(d, exist_ok=True)
    for p in (f"{d}/{now:%H%M}Z.json", "data/latest.json"):
        with open(p, "w") as f:
            json.dump(snap, f, indent=1)
    csv = "data/diesel_live.csv"
    new = not os.path.exists(csv)
    fu = snap["futures"].get("ulsd") or {}
    with open(csv, "a") as f:
        if new:
            f.write("utc,ulsd_futures,ulsd_time_utc,fi_state_diesel_mean,kalshi_markets\n")
        f.write(f"{now.isoformat(timespec='seconds')},{fu.get('price') or ''},{fu.get('price_time_utc') or ''},{fi['diesel_mean'] or ''},{len(snap['kalshi'])}\n")
    record_aaa(now, aaa)
    print(json.dumps({"aaa_diesel": (aaa or {}).get("current", {}).get("diesel"), "aaa_as_of": (aaa or {}).get("as_of"),
                      "ulsd": fu.get("price"), "fi_diesel_mean": fi["diesel_mean"], "fi_diesel_fuel_type": fi.get("diesel_fuel_type"),
                      "kalshi_markets": len(snap["kalshi"]), "errors": errors}, indent=1))


if __name__ == "__main__":
    main()
