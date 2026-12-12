"""Live runner: one websocket to Hyperliquid, all of the trader's wallets, alerts out.

  python -m tracker.run --dry-run --minutes 10      # print alerts, send nothing
  python -m tracker.run --until <epoch> --state state.json
"""
import argparse, asyncio, json, os, sys, time, urllib.request
import websockets
from .engine import Engine, dex_of
from . import notify

WS = "wss://api.hyperliquid.xyz/ws"
API = "https://api.hyperliquid.xyz/info"
HERE = os.path.dirname(__file__)


def info(body):
    req = urllib.request.Request(API, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def discover(cfg):
    """Sub-accounts are provable on-chain: add any the master has that we do not list yet."""
    new = {}
    try:
        for s in info({"type": "subAccounts", "user": cfg["master"]}) or []:
            a = s["subAccountUser"].lower()
            if a not in cfg["wallets"]: new[a] = "sub " + s["name"]
    except Exception as e:
        print(f"sub-account lookup failed: {type(e).__name__}", file=sys.stderr)
    return new


class Runner:
    def __init__(self, cfg, state_path, dry):
        self.cfg, self.state_path, self.dry = cfg, state_path, dry
        st = None
        if state_path and os.path.exists(state_path):
            try: st = json.load(open(state_path))
            except Exception: st = None
        # Saved state under 6h old: pick up where the last run stopped and report what happened in the gap.
        # Older than that the fill backlog may not reach back far enough, so re-baseline instead.
        self.cold = not st or time.time() - st.get("saved", 0) > 6 * 3600
        self.eng = Engine(cfg, None if self.cold else st)
        self.fills_loaded, self.twaps_loaded, self.orders_loaded = set(), set(), set()
        self.dexes = {""} | {dex_of(s["coin"]) for s in self.eng.known_twaps.values()}
        self.subbed = set()
        self.ws = None
        self.sent = 0

    async def sub(self, s):
        k = json.dumps(s, sort_keys=True)
        if k in self.subbed: return
        self.subbed.add(k)
        await self.ws.send(json.dumps({"method": "subscribe", "subscription": s}))

    async def sub_wallet(self, w):
        await self.sub({"type": "userFills", "user": w})
        await self.sub({"type": "allDexsClearinghouseState", "user": w})
        for d in sorted(self.dexes): await self.sub_dex(w, d)

    async def sub_dex(self, w, d):
        extra = {"dex": d} if d else {}
        await self.sub({"type": "openOrders", "user": w, **extra})
        await self.sub({"type": "twapStates", "user": w, **extra})

    async def need_dex(self, d):
        if d in self.dexes: return
        self.dexes.add(d)
        for w in self.eng.wallets: await self.sub_dex(w, d)

    async def handle(self, m):
        ch, d = m.get("channel"), m.get("data")
        eng = self.eng
        if ch == "userFills":
            w = d["user"].lower(); fills = sorted(d.get("fills", []), key=lambda f: f["time"])
            if d.get("isSnapshot"):
                cut = eng.last_fill.get(w) if not self.cold else None
                for f in fills:  # after a hand-over or reconnect, anything newer than what we saw is live
                    eng.on_fill(w, f, live=cut is not None and f["time"] >= cut)
                if fills: eng.last_fill[w] = max(eng.last_fill.get(w, 0), fills[-1]["time"])
                else: eng.last_fill.setdefault(w, int(time.time() * 1000))
                self.fills_loaded.add(w)
            else:
                for f in fills:
                    eng.on_fill(w, f, live=True)
                    await self.need_dex(dex_of(f["coin"]))
        elif ch == "allDexsClearinghouseState":
            w = d["user"].lower()
            eng.on_positions(w, d["clearinghouseStates"])
            for dex, st in d["clearinghouseStates"]:
                if st.get("assetPositions"): await self.need_dex(dex)
        elif ch == "openOrders":
            w = d["user"].lower(); eng.on_open_orders(w, d.get("dex", ""), d.get("orders", []))
            self.orders_loaded.add((w, d.get("dex", "")))
        elif ch == "twapStates":
            w = d["user"].lower(); eng.on_twaps(w, d.get("dex", ""), d.get("states", []))
            self.twaps_loaded.add((w, d.get("dex", "")))
        elif ch == "error":
            print("ws error:", str(d)[:200], file=sys.stderr, flush=True)

    def ready(self):
        ws_ = set(self.eng.wallets)
        return (ws_ <= self.fills_loaded and ws_ <= self.eng.have_pos
                and all((w, d) in self.orders_loaded and (w, d) in self.twaps_loaded for w in ws_ for d in self.dexes))

    def deliver(self, alerts):
        for a in alerts:
            notify.send(a, self.dry); self.sent += 1

    def save(self):
        if not self.state_path: return
        tmp = self.state_path + ".tmp"
        json.dump(self.eng.state(), open(tmp, "w"))
        os.replace(tmp, self.state_path)

    async def session(self, until):
        self.subbed.clear(); self.fills_loaded.clear(); self.orders_loaded.clear(); self.twaps_loaded.clear()
        async with websockets.connect(WS, max_size=None, ping_interval=None, open_timeout=20) as ws:
            self.ws = ws
            for w in self.eng.wallets: await self.sub_wallet(w)
            last_ping = last_tick = last_save = last_disc = last_msg = time.time()
            while time.time() < until:
                try:
                    await self.handle(json.loads(await asyncio.wait_for(ws.recv(), 2)))
                    last_msg = time.time()
                except asyncio.TimeoutError:
                    pass
                now = time.time()
                if now - last_msg > 90:   # positions push every few seconds, so silence means a dead socket
                    raise ConnectionError("feed went silent")
                if now - last_ping > 30:
                    await ws.send(json.dumps({"method": "ping"})); last_ping = now
                if not self.eng.ready and self.ready():
                    self.eng.mark_ready(self.cold); self.eng.twap_ready = True
                    if self.cold:
                        self.deliver([self.eng.snapshot_alert(now, f"{self.eng.name} tracker is live")])
                        self.eng.checkin_day = time.strftime("%Y-%m-%d", time.gmtime(now))
                    self.cold = False
                    print(f"ready: {len(self.eng.wallets)} wallets, dexes {sorted(self.dexes)}", flush=True)
                if self.eng.ready and now - last_tick >= 5:
                    last_tick = now
                    self.deliver(self.eng.tick(now))
                    day, hr = time.strftime("%Y-%m-%d", time.gmtime(now)), time.gmtime(now).tm_hour
                    if self.eng.checkin_day != day and hr >= self.cfg.get("daily_checkin_utc_hour", 13):
                        self.eng.checkin_day = day
                        self.deliver([self.eng.snapshot_alert(now, f"{self.eng.name} daily check-in (tracker is running)")])
                if now - last_save > 60:
                    self.save(); last_save = now
                if self.cfg.get("auto_discover_subaccounts") and now - last_disc > 1800:
                    last_disc = now
                    new = await asyncio.to_thread(discover, self.cfg)
                    for a, label in new.items():
                        self.cfg["wallets"][a] = self.eng.wallets[a] = label
                        await self.sub_wallet(a)
                        self.deliver([{"kind": "status", "coin": "", "title": f"{self.eng.name} opened a new sub-account: {label}",
                                       "lines": [f"Now also watching {a}."], "ts": now}])

    async def run(self, until):
        if self.cfg.get("auto_discover_subaccounts"):
            for a, label in discover(self.cfg).items():
                self.cfg["wallets"][a] = self.eng.wallets[a] = label
        back = 2
        while time.time() < until:
            try:
                await self.session(until)
            except Exception as e:
                print(f"feed dropped ({type(e).__name__}: {str(e)[:120]}); reconnecting in {back}s", file=sys.stderr, flush=True)
                self.save()
                await asyncio.sleep(back); back = min(back * 2, 60)
            else:
                back = 2
        self.save()
        print(f"done: {self.sent} alerts sent", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--state", default="")
    ap.add_argument("--until", type=float, default=0)
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    cfg["wallets"] = {k.lower(): v for k, v in cfg["wallets"].items()}
    until = a.until or (time.time() + a.minutes * 60 if a.minutes else float("inf"))
    if not a.dry_run and not any(os.environ.get(k, "").strip() for k in ("TRACKER_SLACK_WEBHOOK", "TRACKER_DISCORD_WEBHOOK", "TRACKER_SMTP_HOST")):
        print("No delivery channel is set (TRACKER_SLACK_WEBHOOK, TRACKER_DISCORD_WEBHOOK or SMTP). Nothing to do.")
        return
    asyncio.run(Runner(cfg, a.state, a.dry_run).run(until))


if __name__ == "__main__":
    main()
