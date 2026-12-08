"""Collect live diesel data for the Kalshi diesel market-making project (run by GitHub Actions).

Every run writes data/snapshots/YYYY-MM-DD/HHMMZ.json and data/latest.json with:
  kalshi    open KXDIESELD (daily) and KXDIESELW (weekly) markets: strike, yes bid/ask, last price, volume
  gasbuddy  GasBuddy's live national diesel average (fuelinsights.gasbuddy.com), read with a headless browser
  aaa       AAA's posted national averages (gasprices.aaa.com), for checking against settlement
and appends one line per run to data/gasbuddy_diesel.csv (utc, gasbuddy diesel, aaa diesel).
Discovery: the first runs also save every JSON response the GasBuddy page loads (data/discovery/), so the
parser can be pointed at the right field if the page changes.
Each source fails on its own; errors are listed in the snapshot.
"""
import datetime as dt
import json
import os
import re
import time
import urllib.request

UTC = dt.timezone.utc
KALSHI = "https://api.elections.kalshi.com/trade-api/v2/markets"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
GB_URL = "https://fuelinsights.gasbuddy.com/"
AAA_URL = "https://gasprices.aaa.com/"


def get_json(url):
    for i in range(6):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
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


DIESEL_KEYS = re.compile(r"diesel", re.I)


def find_diesel(obj, path=""):
    """Yield (path, value) for numbers under keys/labels mentioning diesel, anywhere in a JSON response."""
    if isinstance(obj, dict):
        label = " ".join(str(v) for v in obj.values() if isinstance(v, str))
        for k, v in obj.items():
            p = f"{path}.{k}"
            if isinstance(v, (int, float)) and not isinstance(v, bool) and (DIESEL_KEYS.search(k) or DIESEL_KEYS.search(label) or DIESEL_KEYS.search(path)):
                if 1.0 < v < 15.0:
                    yield p, v
            else:
                yield from find_diesel(v, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from find_diesel(v, f"{path}[{i}]")


def fetch_gasbuddy(errors, discovery_dir):
    res = {"url": GB_URL, "diesel": None, "candidates": [], "page_text_matches": []}
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        errors.append(f"gasbuddy: playwright missing: {e}")
        return res
    saved = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(user_agent=UA, viewport={"width": 1280, "height": 900})

        def on_resp(r):
            try:
                if "json" in (r.headers.get("content-type") or "") and r.status == 200:
                    body = r.json()
                    saved.append({"url": r.url, "body": body})
            except Exception:
                pass
        pg.on("response", on_resp)
        try:
            pg.goto(GB_URL, wait_until="networkidle", timeout=60000)
            pg.wait_for_timeout(8000)
            # pick diesel if the page has a fuel selector
            for sel in ("text=Diesel", "text=DIESEL"):
                try:
                    pg.click(sel, timeout=3000)
                    pg.wait_for_timeout(5000)
                    break
                except Exception:
                    pass
            # probe the page's own data API for each fuel type (fuel codes are not documented)
            probes = []
            for n in range(1, 7):
                probes.append(f"/api/LiveAvg/?id=500000&countryID=500000&fuelType={n}")
                probes.append(f"/api/HeatMap/GetMapData?regionID=500000&subRegionType=4&fuelType={n}&timeType=1&masterRegionType=6&masterRegionIDForRanking=50000")
            probes.append("/api/LiveAvg/?id=500000&countryID=500000")
            res["api_probe"] = pg.evaluate("""async (urls) => {
                const out = {};
                for (const u of urls) {
                    try { const r = await fetch(u, {headers: {"Accept": "application/json"}}); out[u] = r.ok ? await r.json() : ("HTTP " + r.status); }
                    catch (e) { out[u] = "error " + e; }
                }
                return out; }""", probes)
            txt = pg.inner_text("body")
            for m in re.finditer(r"[Dd]iesel[^\n$]{0,60}\$?\s*(\d\.\d{2,3})", txt):
                res["page_text_matches"].append(m.group(0)[:100])
            res["page_text_head"] = txt[:1500]
        except Exception as e:
            errors.append(f"gasbuddy page: {e}")
        b.close()
    for s in saved:
        for path, v in find_diesel(s["body"]):
            res["candidates"].append({"url": s["url"][:200], "path": path[:200], "value": v})
    if discovery_dir is not None:
        os.makedirs(discovery_dir, exist_ok=True)
        with open(os.path.join(discovery_dir, "gasbuddy_responses.json"), "w") as f:
            json.dump(saved, f)
    # first guess: a candidate whose path mentions a US/national average, else the first page-text match
    nat = [c for c in res["candidates"] if re.search(r"us|national|country", c["path"] + c["url"], re.I)]
    if nat:
        res["diesel"] = nat[0]["value"]
    elif res["page_text_matches"]:
        res["diesel"] = float(re.search(r"(\d\.\d{2,3})", res["page_text_matches"][0]).group(1))
    if res["diesel"] is None:
        errors.append("gasbuddy: no diesel value found (see discovery file)")
    return res


def aaa_html():
    try:
        req = urllib.request.Request(AAA_URL, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=40) as r:
            return r.read().decode("utf-8", "replace"), "urllib"
    except Exception:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(user_agent=UA)
            pg.goto(AAA_URL, wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(4000)
            html = pg.content()
            b.close()
            return html, "browser"


def fetch_aaa(errors):
    res = {"url": AAA_URL, "diesel": None, "regular": None}
    try:
        html, res["via"] = aaa_html()
        # the "Current Avg." row of the national table: Regular, Mid-Grade, Premium, Diesel, E85
        m = re.search(r"Current Avg\.?</td>(.*?)</tr>", html, re.S)
        if m:
            vals = re.findall(r"\$(\d+\.\d+)", m.group(1))
            if len(vals) >= 4:
                res["regular"], res["diesel"] = float(vals[0]), float(vals[3])
        if res["diesel"] is None:
            errors.append("aaa: national table not found")
            res["html_head"] = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))[:800]
    except Exception as e:
        errors.append(f"aaa: {e}")
    return res


def main():
    now = dt.datetime.now(UTC)
    errors = []
    first = not os.path.exists("data/discovery/gasbuddy_responses.json")
    snap = {"generated_at_utc": now.isoformat(timespec="seconds"),
            "kalshi": fetch_kalshi(errors),
            "gasbuddy": fetch_gasbuddy(errors, "data/discovery" if first or now.minute < 30 and now.hour == 18 else None),
            "aaa": fetch_aaa(errors)}
    snap["errors"] = errors
    d = f"data/snapshots/{now:%Y-%m-%d}"
    os.makedirs(d, exist_ok=True)
    for p in (f"{d}/{now:%H%M}Z.json", "data/latest.json"):
        with open(p, "w") as f:
            json.dump(snap, f, indent=1)
    csv = "data/gasbuddy_diesel.csv"
    new = not os.path.exists(csv)
    with open(csv, "a") as f:
        if new:
            f.write("utc,gasbuddy_diesel,aaa_diesel,kalshi_markets\n")
        f.write(f"{now.isoformat(timespec='seconds')},{snap['gasbuddy']['diesel'] or ''},{snap['aaa']['diesel'] or ''},{len(snap['kalshi'])}\n")
    print(json.dumps({"gasbuddy": snap["gasbuddy"]["diesel"], "aaa": snap["aaa"]["diesel"], "kalshi_markets": len(snap["kalshi"]),
                      "candidates": snap["gasbuddy"]["candidates"][:10], "errors": errors}, indent=1))


if __name__ == "__main__":
    main()
