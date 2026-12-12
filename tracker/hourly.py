"""One-shot summary of the last completed hour, for a scheduled check.

  python -m tracker.hourly              # the last full clock hour
  python -m tracker.hourly --hours 3    # catch up after missed checks

First line is NEW_RUNS=<n>. The rest is a ready-to-post message: one block per trade run
(direction, size, price range, still running or not, position now) and the whole-book line.
"""
import argparse, json, os, time
from datetime import datetime
from zoneinfo import ZoneInfo
from .engine import Engine, dex_of
from .run import info, discover, HERE
from .replay import fills_since

STILL_RUNNING_S = 600


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=1)
    ap.add_argument("--tz", default="America/New_York")
    ap.add_argument("--min-usd", type=float, default=50000, help="smallest run that counts as a trade run in an hourly check")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    a = ap.parse_args()
    cfg = json.load(open(a.config)); cfg["wallets"] = {k.lower(): v for k, v in cfg["wallets"].items()}
    if cfg.get("auto_discover_subaccounts"): cfg["wallets"].update(discover(cfg))
    now = time.time(); end = now - now % 3600; start = end - a.hours * 3600
    eng = Engine(cfg); eng.ready = True
    dexes = [d.get("name") if d else "" for d in info({"type": "perpDexs"})]
    books = {w: [(d, info({"type": "clearinghouseState", "user": w, **({"dex": d} if d else {})})) for d in dexes] for w in cfg["wallets"]}
    for w, st in books.items(): eng.on_positions(w, st)
    fills = {w: fills_since(w, int(start * 1000)) for w in cfg["wallets"]}
    ev = sorted(((f["time"], w, f) for w, fs in fills.items() for f in fs), key=lambda e: e[0])
    for ts, w, f in ev:
        if ts < end * 1000: eng.on_fill(w, f, live=True)
    runs = json.loads(json.dumps(eng.runs))
    for ts, w, f in ev:                       # fills after the hour only tell us whether a run is still going
        if ts >= end * 1000: eng.on_fill(w, f, live=True)
    last = {k: r["last"] for k, r in eng.runs.items()}
    for w, st in books.items(): eng.on_positions(w, st)   # exchange truth, not the fill-derived estimate
    for w in cfg["wallets"]:
        need = {""} | {d for d, s in books[w] if s.get("assetPositions")} | {dex_of(f["coin"]) for f in fills[w]}
        if not fills[w] and need == {""} and not books[w][0][1].get("assetPositions"): continue
        for d in need:
            eng.on_open_orders(w, d, info({"type": "frontendOpenOrders", "user": w, **({"dex": d} if d else {})}))
    t = eng.t; blocks = []; minor = []
    for key, r in sorted(runs.items(), key=lambda kv: -kv[1]["ntl"]):
        ag = eng.agg(r["coin"])
        flat_now = abs(ag["szi"]) * (ag["mark"] or r["last_px"]) < t["dust_usd"]
        if r["ntl"] < a.min_usd and not r["liq"]:   # a slow drip still shows up, as one line
            if r["ntl"] >= t["dust_usd"]:
                minor.append(f"{'bought' if (r['kind'] == 'build') == (r['side'] == 'long') else 'sold'} ${r['ntl'] / 1000:.0f}K {r['coin']}")
            continue
        eng.out = []; eng.run_alert(key, r, now); al = eng.out[0]
        going = now - last.get(key, r["last"]) < STILL_RUNNING_S
        status = ("Status: still filling as of this check" if going else "Status: no fills in the last 10 minutes, run looks finished")
        status += "; position is flat." if flat_now else "; position is still open."
        blocks.append("*" + al["title"] + "*\n" + "\n".join([al["lines"][0], status] + [l for l in al["lines"][1:] if not l.startswith("Whole book")]))
    z = ZoneInfo(a.tz); f = lambda s: datetime.fromtimestamp(s, z).strftime("%-I:%M %p")
    win = f"{f(start)} to {f(end)} {datetime.fromtimestamp(end, z).strftime('%Z, %b %-d')}"
    print(f"NEW_RUNS={len(blocks)}")
    if blocks:
        print(f"*{eng.name} hourly check, {win}: {len(blocks)} trade run{'s' if len(blocks) != 1 else ''}*\n")
        print("\n\n".join(blocks))
        if minor: print("\nSmaller activity: " + ", ".join(minor) + ".")
        print("\n" + eng.book_line())
    else:
        print(f"{eng.name} hourly check, {win}: no new trade runs of ${a.min_usd / 1000:.0f}K or more. "
              + ("Smaller activity: " + ", ".join(minor) + ". " if minor else "") + eng.book_line())


if __name__ == "__main__":
    main()
