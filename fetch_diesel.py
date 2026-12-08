"""Collect live diesel data for the Kalshi diesel market-making project (run by GitHub Actions).

Every run writes data/snapshots/YYYY-MM-DD/HHMMZ.json and data/latest.json with:
  kalshi       open KXDIESELD (daily) and KXDIESELW (weekly) markets: strike, yes bid/ask, last price, volume
  futures      NY Harbor ULSD (heating oil) futures, front month, from Yahoo Finance's public chart data (delayed),
               plus RBOB gasoline and WTI crude for context
  fi_heatmap   GasBuddy Fuel Insights heat map switched to Diesel: state diesel averages and their simple mean
  gb_usa       gasbuddy.com's state price page switched to Diesel, if it offers that
and appends one line per run to data/diesel_live.csv.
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
GB_USA = "https://www.gasbuddy.com/usa"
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
    gb = {"diesel_values": [], "picked": None, "diesel_mean": None}
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        errors.append(f"gasbuddy: playwright missing: {e}")
        return fi, gb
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
                urls = {n: re.sub(r"fuelType=\d+", f"fuelType={n}", maps0[0]) for n in range(1, 9)}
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
                    fi["source_url"] = urls[int(k)] if int(k) in urls else urls.get(k)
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
        # ---- 2. gasbuddy.com state averages, switched to diesel
        pg = ctx.new_page()
        caught2 = []

        def on_resp2(r):
            try:
                ct = r.headers.get("content-type") or ""
                if "json" in ct and r.status == 200 and ("graphql" in r.url or "api" in r.url):
                    caught2.append({"url": r.url, "body": r.json()})
            except Exception:
                pass
        pg.on("response", on_resp2)
        try:
            pg.goto(GB_USA, wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(6000)
            gb["page_url"] = pg.url
            gb["title"] = pg.title()
            try:
                gb["switch_html"] = pg.evaluate("""() => { const el = [...document.querySelectorAll('*')].find(e => e.childElementCount < 6 && /Switch to/.test(e.textContent || '') && (e.textContent || '').length < 200);
                    return el ? el.outerHTML.slice(0, 3000) : null; }""")
            except Exception:
                pass
            gb["picked"] = try_pick_diesel(pg)
            if not gb["picked"] or "Diesel" not in pg.title():
                pg.goto(GB_USA + "?fuel=4", wait_until="domcontentloaded", timeout=60000)
                pg.wait_for_timeout(5000)
                gb["page_url"] = pg.url
                gb["title"] = pg.title()
                gb["picked"] = (gb["picked"] or "") + " url ?fuel=4"
            pg.wait_for_timeout(6000)
            txt = pg.inner_text("body")
            gb["page_text_head"] = re.sub(r"\s+", " ", txt)[:1500]
            gb["links_fuel"] = sorted(set(a for a in pg.eval_on_selector_all("a", "as => as.map(a => a.href)") if re.search(r"diesel|fuel", a, re.I)))[:30]
            gb["diesel_values"] = [m.group(0)[:80] for m in re.finditer(r"[Dd]iesel[^\n$]{0,40}\$?\s*\d\.\d{2,3}", txt)][:20]
            rows = re.findall(r"\n([A-Z][A-Za-z .]+)\n(\d\.\d{3})\n([+-]\d\.\d{3})", txt)
            gb["states"] = [{"state": a.strip(), "price": float(b), "change": float(c)} for a, b, c in rows]
            gb["is_diesel"] = bool(re.search(r"diesel", gb.get("title", "") + txt[:3000], re.I))
            if gb["states"] and gb["is_diesel"]:
                gb["diesel_mean"] = round(statistics.mean(x["price"] for x in gb["states"]), 3)
            save_disc("gb_usa.json", {"text": txt[:20000], "responses": caught2[:20]})
        except Exception as e:
            errors.append(f"gb_usa: {str(e)[:200]}")
        b.close()
    return fi, gb


def main():
    now = dt.datetime.now(UTC)
    errors = []
    fi, gb = fetch_gasbuddy(errors)
    snap = {"generated_at_utc": now.isoformat(timespec="seconds"),
            "kalshi": fetch_kalshi(errors), "futures": fetch_futures(errors),
            "fi_heatmap": fi, "gb_usa": gb, "errors": errors}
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
            f.write("utc,ulsd_futures,ulsd_time_utc,fi_state_diesel_mean,gb_state_diesel_mean,kalshi_markets\n")
        f.write(f"{now.isoformat(timespec='seconds')},{fu.get('price') or ''},{fu.get('price_time_utc') or ''},{fi['diesel_mean'] or ''},{gb.get('diesel_mean') or ''},{len(snap['kalshi'])}\n")
    print(json.dumps({"ulsd": fu.get("price"), "fi_diesel_mean": fi["diesel_mean"], "fi_picked": fi["picked"], "gb_picked": gb["picked"],
                      "gb_diesel": gb["diesel_values"][:3], "kalshi_markets": len(snap["kalshi"]), "errors": errors}, indent=1))


if __name__ == "__main__":
    main()
