"""Replay a wallet set's recent fills through the engine to see the alerts it would have sent.

  python -m tracker.replay --hours 24
Uses fill history only, so entry prices, resting orders and stops are absent from the output.
"""
import argparse, json, os, time
from .engine import Engine
from .run import info, HERE
from . import notify


def fills_since(wallet, start_ms):
    out, cur = [], start_ms
    while True:
        page = info({"type": "userFillsByTime", "user": wallet, "startTime": cur, "aggregateByTime": False})
        if not page: break
        out += page
        if len(page) < 2000: break
        cur = page[-1]["time"] + 1
    return out


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--config", default=os.path.join(HERE, "config.json")); a = ap.parse_args()
    cfg = json.load(open(a.config)); cfg["wallets"] = {k.lower(): v for k, v in cfg["wallets"].items()}
    eng = Engine(cfg); eng.ready = True
    start = int((time.time() - a.hours * 3600) * 1000)
    ev = sorted(((f["time"], w, f) for w in cfg["wallets"] for f in fills_since(w, start)), key=lambda e: e[0])
    print(f"{len(ev)} fills across {len(cfg['wallets'])} wallets in the last {a.hours:g}h")
    n, clock = 0, (ev[0][0] / 1000 if ev else 0)
    for ts, w, f in ev + [(int(time.time() * 1000) + 3600_000, None, None)]:
        while clock < ts / 1000:          # advance the clock in 5s steps, like the live loop
            for al in eng.tick(clock):
                n += 1; print(time.strftime("\n[%m-%d %H:%M UTC]", time.gmtime(clock))); print(notify.render(al, bold=""))
            clock += 5 if ts / 1000 - clock < 600 else 60
        if f: eng.on_fill(w, f, live=True)
    print(f"\n{n} alerts from {len(ev)} fills")


if __name__ == "__main__":
    main()
