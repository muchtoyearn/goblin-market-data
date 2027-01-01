"""Turns one trader's raw Hyperliquid activity (all wallets) into a few plain-English alerts.

Pure logic, no network. Feed it fills, position snapshots, open orders and TWAP states;
call tick(now) to collect alerts. Fills in one market and direction are merged into a
"run" (a scale-in, a TWAP, a scale-out) and reported as one trade, not order by order.
"""
import time

FLAT = 1e-12


def usd(x):
    a = abs(x)
    s = "-" if x < 0 else ""
    if a >= 1e9: return f"{s}${a/1e9:.2f}B"
    if a >= 1e6: return f"{s}${a/1e6:.2f}M"
    if a >= 1e3: return f"{s}${a/1e3:.0f}K"
    return f"{s}${a:.0f}"


def px(p):
    if p is None: return "?"
    a = abs(p)
    if a >= 10000: return f"${p:,.0f}"
    if a >= 100: return f"${p:,.2f}"
    if a >= 1: return f"${p:,.3f}"
    return f"${p:.5g}"


def qty(s):
    a = abs(s)
    if a >= 1e6: return f"{a/1e6:.2f}M"
    if a >= 1000: return f"{a:,.0f}"
    if a >= 1: return f"{a:,.2f}".rstrip("0").rstrip(".")
    return f"{a:.4g}"


def dur(sec):
    sec = int(max(sec, 0))
    if sec < 90: return f"{sec}s"
    m = sec // 60
    if m < 90: return f"{m}m"
    h, m = divmod(m, 60)
    if h < 48: return f"{h}h {m:02d}m"
    return f"{h//24}d {h%24}h"


def is_spot(coin):
    return coin.startswith("@") or "/" in coin


def dex_of(coin):
    return coin.split(":", 1)[0] if ":" in coin else ""


class Engine:
    def __init__(self, cfg, state=None):
        self.cfg = cfg
        self.t = cfg["thresholds"]
        self.name = cfg["entity"]
        self.wallets = dict(cfg["wallets"])
        s = state or {}
        self.pos = {}            # wallet -> coin -> {szi, entry, mark, upnl, lev, liq}
        self.orders = {}         # wallet -> dex -> [order]
        self.twaps = {}          # wallet -> dex -> {id: state}
        self.runs = s.get("runs", {})                # "coin|kind|side" -> run
        self.seen = dict.fromkeys(s.get("seen", []))  # recent fill ids
        self.last_fill = s.get("last_fill", {})      # wallet -> ms
        self.ladders = s.get("ladders", {})          # "coin|side" -> {ntl, lo, hi, ts, first_seen}
        self.trig = s.get("trig", {})                # coin -> {sig, ts}
        self.known_twaps = s.get("known_twaps", {})  # id -> state
        self.checkin_day = s.get("checkin_day")
        self.pos_alerted = s.get("pos_alerted", {})  # coin -> szi at the last alert
        self.have_pos = set()
        self.last_px = {}
        self.twap_gone = {}
        self.ready = False        # set once every wallet has reported and the fill backlog is loaded
        self.twap_ready = False
        self.out = []

    # ---------------------------------------------------------------- state
    def state(self):
        return {"runs": self.runs, "seen": list(self.seen)[-6000:], "last_fill": self.last_fill,
                "ladders": self.ladders, "trig": self.trig, "known_twaps": self.known_twaps,
                "checkin_day": self.checkin_day, "pos_alerted": self.pos_alerted, "saved": time.time()}

    # ----------------------------------------------------------- aggregates
    def agg(self, coin):
        szi = val = upnl = ent_w = ent_sz = 0.0
        mark = lev = None
        legs = []
        for w, book in self.pos.items():
            p = book.get(coin)
            if not p or abs(p["szi"]) < FLAT: continue
            szi += p["szi"]; upnl += p.get("upnl") or 0.0
            mark = p.get("mark") or mark
            lev = p.get("lev") or lev
            if p.get("entry"):
                ent_w += p["entry"] * abs(p["szi"]); ent_sz += abs(p["szi"])
            legs.append((w, p))
        if mark is None:
            mark = self.last_px.get(coin)
        mixed = len({p["szi"] > 0 for _, p in legs}) > 1
        return {"szi": szi, "ntl": abs(szi) * (mark or 0), "mark": mark, "upnl": upnl,
                "entry": (ent_w / ent_sz) if ent_sz and not mixed else None, "lev": lev,
                "legs": legs, "mixed": mixed}

    def book(self):
        coins = {c for b in self.pos.values() for c in b}
        rows = [(c, self.agg(c)) for c in coins]
        return sorted([(c, a) for c, a in rows if a["ntl"] >= self.t["dust_usd"]], key=lambda r: -r[1]["ntl"])

    def book_line(self):
        rows = self.book()
        if not rows: return "Whole book: flat."
        L = [(c, a) for c, a in rows if a["szi"] > 0]
        S = [(c, a) for c, a in rows if a["szi"] < 0]
        f = lambda rs: ", ".join(f"{c} {usd(a['ntl'])}" for c, a in rs[:5]) + (f" +{len(rs)-5} more" if len(rs) > 5 else "")
        lt, st = sum(a["ntl"] for _, a in L), sum(a["ntl"] for _, a in S)
        net = lt - st
        lean = "roughly balanced" if abs(net) < 0.15 * max(lt + st, 1) else ("net long " + usd(net) if net > 0 else "net short " + usd(-net))
        parts = []
        if L: parts.append(f"long {usd(lt)} ({f(L)})")
        if S: parts.append(f"short {usd(st)} ({f(S)})")
        return f"Whole book: {' vs '.join(parts)}; {lean}."

    # --------------------------------------------------------------- inputs
    def on_positions(self, wallet, states):
        """states: [(dex, clearinghouseState)] covering every dex for this wallet."""
        book = {}
        for _dex, st in states:
            for ap in st.get("assetPositions", []):
                p = ap["position"]; szi = float(p["szi"])
                if abs(szi) < FLAT: continue
                book[p["coin"]] = {"szi": szi, "entry": float(p["entryPx"] or 0) or None,
                                   "mark": abs(float(p["positionValue"])) / abs(szi),
                                   "upnl": float(p["unrealizedPnl"]), "lev": (p.get("leverage") or {}).get("value"),
                                   "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None}
        self.pos[wallet] = book
        self.have_pos.add(wallet)

    def mark_ready(self, cold):
        """Call once all wallets have reported. On a cold start today's book is the baseline."""
        if cold:
            self.pos_alerted = {c: a["szi"] for c, a in self.book()}
        self.ready = True

    def on_open_orders(self, wallet, dex, orders):
        self.orders.setdefault(wallet, {})[dex] = orders

    def on_twaps(self, wallet, dex, states):
        self.twaps.setdefault(wallet, {})[dex] = {str(i): s for i, s in states}

    def on_fill(self, wallet, f, now=None, live=True):
        coin = f["coin"]
        if is_spot(coin) and not self.cfg.get("include_spot"): return
        fid = f"{wallet[:8]}:{f.get('tid')}:{f.get('oid')}:{f.get('time')}:{f.get('sz')}"
        if fid in self.seen: return
        self.seen[fid] = None
        ts = f["time"] / 1000.0
        self.last_fill[wallet] = max(self.last_fill.get(wallet, 0), f["time"])
        p, sz = float(f["px"]), float(f["sz"])
        self.last_px[coin] = p
        d = f.get("dir", "")
        buy = f["side"] == "B"
        start = float(f.get("startPosition") or 0)
        before = self.agg(coin)["szi"] - self.pos.get(wallet, {}).get(coin, {}).get("szi", 0.0) + start
        # keep the fill-derived position current until the next exchange snapshot
        after_w = start + (sz if buy else -sz)
        if live or wallet not in self.have_pos:
            book = self.pos.setdefault(wallet, {})
            old = book.get(coin, {})
            if abs(after_w) < FLAT: book.pop(coin, None)
            else: book[coin] = {**old, "szi": after_w, "mark": p, "entry": old.get("entry"), "upnl": old.get("upnl"), "lev": old.get("lev")}
        if not live: return
        liq = bool(f.get("liquidation")) or d.startswith("Liquidated")
        if d.startswith("Open"): kind, side = "build", ("long" if buy else "short")
        elif d.startswith("Close") or liq or "Deleverag" in d: kind, side = "cut", ("short" if buy else "long")
        elif ">" in d: kind, side = "build", ("long" if buy else "short")
        else: kind, side = ("build" if (start >= 0) == buy or abs(start) < FLAT else "cut"), None
        if side is None: side = ("long" if buy else "short") if kind == "build" else ("short" if buy else "long")
        key = f"{coin}|{kind}|{side}"
        r = self.runs.get(key)
        if not r:
            r = self.runs[key] = {"coin": coin, "kind": kind, "side": side, "start": ts, "last": ts, "sz": 0.0, "ntl": 0.0,
                                  "lo": p, "hi": p, "first_px": p, "last_px": p, "n": 0, "maker": 0.0, "twap": 0.0,
                                  "pnl": 0.0, "wallets": [], "before": before, "alerted_ntl": 0.0, "alerted_sz": 0.0,
                                  "last_alert": 0, "n_alerts": 0, "flip": False, "liq": False}
        r["last"] = max(r["last"], ts); r["start"] = min(r["start"], ts)
        r["sz"] += sz; r["ntl"] += sz * p; r["n"] += 1
        r["lo"] = min(r["lo"], p); r["hi"] = max(r["hi"], p); r["last_px"] = p
        if not f.get("crossed"): r["maker"] += sz * p
        if f.get("twapId"): r["twap"] += sz * p
        r["pnl"] += float(f.get("closedPnl") or 0)
        if wallet not in r["wallets"]: r["wallets"].append(wallet)
        if ">" in d: r["flip"] = True
        if liq: r["liq"] = True

    # ------------------------------------------------------------- context
    def working_orders(self, coin):
        """Resting (non-trigger) orders and trigger orders for one coin, across wallets."""
        rest = {"B": [], "A": []}; trig = []
        for w, by_dex in self.orders.items():
            for o in by_dex.get(dex_of(coin), []):
                if o["coin"] != coin: continue
                if o.get("isTrigger"): trig.append(o)
                else: rest[o["side"]].append(o)
        return rest, trig

    @staticmethod
    def ladder(orders):
        if not orders: return None
        pxs = [float(o["limitPx"]) for o in orders]; szs = [float(o["sz"]) for o in orders]
        ntl = sum(p * s for p, s in zip(pxs, szs)); tot = sum(szs)
        return {"n": len(orders), "sz": tot, "ntl": ntl, "lo": min(pxs), "hi": max(pxs), "avg": ntl / tot if tot else 0,
                "ro": sum(s for o, s in zip(orders, szs) if o.get("reduceOnly")) / tot if tot else 0}

    def ladder_text(self, coin, side, lad, szi):
        verb = "buy" if side == "B" else "sell"
        if abs(szi) * (lad["avg"] or 0) < self.t["dust_usd"]: why = "to open a " + ("long" if side == "B" else "short")
        elif (szi > 0) == (side == "B"): why = "to add to the " + ("long" if szi > 0 else "short")
        else: why = "to take the " + ("long" if szi > 0 else "short") + " off"
        rng = px(lad["lo"]) if lad["n"] == 1 or lad["lo"] == lad["hi"] else f"{px(lad['lo'])} to {px(lad['hi'])} (avg {px(lad['avg'])})"
        return f"{lad['n']} resting {verb} order{'s' if lad['n'] != 1 else ''}, {usd(lad['ntl'])} at {rng}, {why}"

    def trig_text(self, trig, szi):
        out = []
        for o in sorted(trig, key=lambda o: float(o["triggerPx"]))[:6]:
            ot = (o.get("orderType") or "").lower()
            label = "stop" if "stop" in ot else ("take-profit" if "take" in ot else "trigger")
            if not o.get("reduceOnly") and not o.get("isPositionTpsl"): label += " entry"
            out.append(f"{label} {'buy' if o['side'] == 'B' else 'sell'} at {px(float(o['triggerPx']))}")
        return "; ".join(out)

    def context(self, coin, run=None):
        a = self.agg(coin); lines = []
        if abs(a["szi"]) * (a["mark"] or 0) < self.t["dust_usd"]:
            lines.append(f"Position now: flat in {coin}.")
        else:
            d = "LONG" if a["szi"] > 0 else "SHORT"
            s = f"Position now: {d} {qty(a['szi'])} {coin} ({usd(a['ntl'])})"
            if a["entry"]: s += f", avg entry {px(a['entry'])}"
            if a["lev"]: s += f", {a['lev']}x"
            if a["upnl"] and a["entry"]: s += f", open P&L {usd(a['upnl'])}"
            if a["mixed"]: s += " (net of opposite positions in different wallets)"
            lines.append(s + ".")
        rest, trig = self.working_orders(coin)
        work = [self.ladder_text(coin, sd, self.ladder(rest[sd]), a["szi"]) for sd in ("B", "A") if rest[sd]]
        if work: lines.append("Still working: " + "; ".join(work) + ".")
        if trig: lines.append("Stops/targets: " + self.trig_text(trig, a["szi"]) + ".")
        tw = [s for by in self.twaps.values() for d in by.values() for s in d.values() if s.get("coin") == coin]
        for s in tw:
            left = float(s["sz"]) - float(s.get("executedSz") or 0)
            lines.append(f"TWAP still running: {'buying' if s['side'] == 'B' else 'selling'} {qty(left)} more {coin} over the rest of {s['minutes']} min.")
        m = a["mark"]; ref = a["entry"] or (run["ntl"] / run["sz"] if run and run["sz"] else None)
        if m and ref and abs(a["szi"]) > FLAT:
            diff = (m / ref - 1) * 100
            long = a["szi"] > 0
            better = (diff < 0) == long
            what = "his average entry" if a["entry"] else "this run's average"
            lines.append(f"To mirror: mark {px(m)} is {abs(diff):.1f}% {'below' if diff < 0 else 'above'} {what}, "
                         f"so a {'long' if long else 'short'} here gets a {'better' if better else 'worse'} price than his.")
        return lines

    # --------------------------------------------------------------- alerts
    def emit(self, kind, coin, title, lines, now):
        self.out.append({"kind": kind, "coin": coin, "title": title, "lines": lines, "ts": now})

    def run_alert(self, key, r, now, final=False):
        coin, side = r["coin"], r["side"]
        a = self.agg(coin)
        flat_now = abs(a["szi"]) * (a["mark"] or r["last_px"]) < self.t["dust_usd"]
        from_flat = abs(r["before"]) * r["first_px"] < self.t["dust_usd"]
        avg = r["ntl"] / r["sz"]
        maker = r["maker"] / r["ntl"]; twap = r["twap"] / r["ntl"]
        if r["kind"] == "build":
            verb = "FLIPPED TO" if r["flip"] else ("OPENING" if from_flat else "ADDING TO")
            title = f"{self.name} {verb} {side.upper()} {coin}"
            act = "Bought" if side == "long" else "Sold"
        else:
            verb = "LIQUIDATED ON" if r["liq"] else ("CLOSED" if flat_now else "REDUCING")
            title = f"{self.name} {verb} {side.upper()} {coin}"
            act = "Sold" if side == "long" else "Bought back"
        if r["n"] > 3 and abs(r["last_px"] / r["first_px"] - 1) > 0.004:
            title += f": {usd(r['ntl'])} from {px(r['first_px'])} {'down' if r['last_px'] < r['first_px'] else 'up'} to {px(r['last_px'])}"
        else:
            title += f": {usd(r['ntl'])} near {px(r['ntl'] / r['sz'])}"
        if final and r["n_alerts"]: title += " (run finished)"
        elif r["n_alerts"]: title += " (update)"
        style = "TWAP" if twap > 0.5 else ("resting limit orders, scaling in passively" if maker >= 0.8 and r["kind"] == "build"
                 else "resting limit orders" if maker >= 0.8 else "market orders, paying up" if maker <= 0.3 else "a mix of limit and market orders")
        rng = px(avg) if r["lo"] == r["hi"] else f"between {px(r['lo'])} and {px(r['hi'])}, avg {px(avg)}"
        path = ""
        if r["n"] > 3 and abs(r["last_px"] / r["first_px"] - 1) > 0.004:
            path = f" Started near {px(r['first_px'])}, latest {px(r['last_px'])}."
        lines = [f"{act} {qty(r['sz'])} {coin} ({usd(r['ntl'])}) {rng}, over {dur(r['last'] - r['start'])} in {r['n']} fills via {style}.{path}"]
        if r["kind"] == "build" and not from_flat and not r["flip"]:
            prev_entry = None
            # was he adding at a better or worse price than the position he already had?
            if a["entry"] and abs(a["szi"]) > r["sz"] + FLAT:
                prev_sz = abs(a["szi"]) - r["sz"]
                prev_entry = (a["entry"] * abs(a["szi"]) - avg * r["sz"]) / prev_sz
            if prev_entry and prev_entry > 0:
                winning = (avg > prev_entry) == (side == "long")
                lines.append(f"Read: adding to a {'winner' if winning else 'loser'}. The earlier {qty(prev_sz)} was entered near {px(prev_entry)}; "
                             + ("he is pressing as it moves his way." if winning else "he is averaging in as it moves against him."))
        if r["kind"] == "cut":
            cut_pct = min(100.0, 100 * r["sz"] / abs(r["before"])) if abs(r["before"]) > FLAT else 100.0
            lines.append(f"Read: {'took off' if not flat_now else 'closed'} about {cut_pct:.0f}% of the {side}"
                         f"{' at a profit of ' + usd(r['pnl']) if r['pnl'] > 0 else ' at a loss of ' + usd(-r['pnl']) if r['pnl'] < 0 else ''}.")
        lines += self.context(coin, r)
        if len(r["wallets"]) > 1 or (r["wallets"] and self.wallets.get(r["wallets"][0]) != "main"):
            lines.append("Wallets: " + ", ".join(self.wallets.get(w, w[:8]) for w in r["wallets"]) + ".")
        lines.append(self.book_line())
        self.emit("trade", coin, title, lines, now)
        r["alerted_ntl"], r["alerted_sz"], r["last_alert"] = r["ntl"], r["sz"], now
        r["n_alerts"] += 1
        self.pos_alerted[coin] = a["szi"]

    def tick(self, now=None):
        now = now or time.time(); t = self.t
        # 1) trade runs
        for key in list(self.runs):
            r = self.runs[key]
            a = self.agg(r["coin"])
            flat_now = abs(a["szi"]) * (a["mark"] or r["last_px"]) < t["dust_usd"]
            from_flat = abs(r["before"]) * r["first_px"] < t["dust_usd"]
            since = r["ntl"] - r["alerted_ntl"]
            age, idle = now - r["start"], now - r["last"]
            notable = from_flat or r["flip"] or r["liq"] or (r["kind"] == "cut" and flat_now)
            thr = t["first_new_usd"] if notable else t["first_usd"]
            if not r["n_alerts"]:
                if r["ntl"] >= thr and (age >= t["debounce_s"] or r["ntl"] >= t["big_usd"] or r["liq"]
                                        or (r["kind"] == "cut" and flat_now and idle >= 15)):
                    self.run_alert(key, r, now)
            elif since >= t["step_usd"] and now - r["last_alert"] >= t["update_min_s"]:
                self.run_alert(key, r, now)
            elif r["kind"] == "cut" and flat_now and since >= t["dust_usd"] and idle >= 15:
                self.run_alert(key, r, now)
            if idle >= t["idle_close_s"]:
                since = r["ntl"] - r["alerted_ntl"]
                if r["n_alerts"] and since >= min(max(0.1 * r["alerted_ntl"], t["first_new_usd"]), t["first_usd"]):
                    self.run_alert(key, r, now, final=True)
                elif not r["n_alerts"] and r["ntl"] >= thr:
                    self.run_alert(key, r, now, final=True)
                if r["n_alerts"]:   # a small unreported tail is absorbed, not re-reported as drift
                    self.pos_alerted[r["coin"]] = self.agg(r["coin"])["szi"]
                del self.runs[key]
        # 2) resting-order ladders and stop/target changes
        coins = {o["coin"] for by in self.orders.values() for os_ in by.values() for o in os_}
        live_keys = set()
        for coin in coins:
            if is_spot(coin) and not self.cfg.get("include_spot"): continue
            rest, trig = self.working_orders(coin); a = self.agg(coin)
            for sd in ("B", "A"):
                lad = self.ladder(rest[sd])
                if not lad or lad["ntl"] < t["ladder_min_usd"]: continue
                k = f"{coin}|{sd}"; live_keys.add(k)
                st = self.ladders.setdefault(k, {"first_seen": now, "ts": 0, "ntl": 0, "lo": 0, "hi": 0})
                if st.get("gone"): st.pop("gone"); st["first_seen"] = now
                if now - st["first_seen"] < t["ladder_stable_s"]: continue
                changed = (not st["ts"] or abs(lad["ntl"] / st["ntl"] - 1) >= 0.5
                           or abs(lad["lo"] / st["lo"] - 1) >= 0.015 or abs(lad["hi"] / st["hi"] - 1) >= 0.015)
                if changed and now - st["ts"] >= t["ladder_min_s"]:
                    verb = "BIDDING" if sd == "B" else "OFFERING"
                    title = f"{self.name} {verb} {coin}: {usd(lad['ntl'])} " + (f"at {px(lad['lo'])}" if lad["lo"] == lad["hi"] else f"from {px(lad['lo'])} to {px(lad['hi'])}")
                    lines = ["Orders placed, not filled yet: " + self.ladder_text(coin, sd, lad, a["szi"]) + "."]
                    if a["mark"]:
                        edge = lad["hi"] if sd == "B" else lad["lo"]
                        lines.append(f"Nearest order is {abs(edge / a['mark'] - 1) * 100:.1f}% {'below' if edge < a['mark'] else 'above'} the mark ({px(a['mark'])}).")
                    lines += [l for l in self.context(coin) if not l.startswith("Still working")]
                    lines.append(self.book_line())
                    self.emit("orders", coin, title, lines, now)
                    st.update(ts=now, ntl=lad["ntl"], lo=lad["lo"], hi=lad["hi"], szi=a["szi"])
        for coin in coins | set(self.trig):
            if is_spot(coin) and not self.cfg.get("include_spot"): continue
            _rest, trig = self.working_orders(coin); a = self.agg(coin)
            sig = sorted([o["side"], o["triggerPx"], bool(o.get("reduceOnly"))] for o in trig)
            st = self.trig.get(coin)
            if st is None:
                # orders that already existed when we started are the baseline, not news
                st = self.trig[coin] = {"sig": [] if self.ready else sig, "ts": 0, "pending": sig, "since": now}
            if sig != st["pending"]: st["pending"], st["since"] = sig, now
            if sig != st["sig"] and now - st["since"] >= t["ladder_stable_s"]:
                if sig and now - st["ts"] >= t["ladder_min_s"] and abs(a["szi"]) * (a["mark"] or 0) >= t["first_usd"]:
                    self.emit("stops", coin, f"{self.name} set stops/targets on {coin}",
                              ["Stops/targets: " + self.trig_text(trig, a["szi"]) + "."] + self.context(coin)[:1] + [self.book_line()], now)
                    st["ts"] = now
                st["sig"] = sig
            if not sig and not st["sig"]: del self.trig[coin]
        for k, st in list(self.ladders.items()):
            if k in live_keys: continue
            if not st.get("gone"): st["gone"] = now; continue
            if now - st["gone"] < t["ladder_stable_s"]: continue
            if st.get("ts"):
                coin, sd = k.split("|"); a = self.agg(coin)
                moved = abs(a["szi"] - st.get("szi", a["szi"])) * (a["mark"] or 0)
                if moved < 0.3 * st["ntl"]:
                    self.emit("orders", coin, f"{self.name} PULLED {'bids' if sd == 'B' else 'offers'} on {coin}",
                              [f"The {usd(st['ntl'])} of resting {'buy' if sd == 'B' else 'sell'} orders from {px(st['lo'])} to {px(st['hi'])} is gone and mostly did not fill."]
                              + self.context(coin)[:1], now)
            del self.ladders[k]
        # 3) TWAPs
        live = {}
        for w, by in self.twaps.items():
            for d in by.values():
                for i, s in d.items(): live[i] = (w, s)
        for i, (w, s) in live.items():
            if i in self.known_twaps:
                self.known_twaps[i] = s; continue
            self.known_twaps[i] = s
            coin = s["coin"]
            if is_spot(coin) and not self.cfg.get("include_spot"): continue
            m = self.agg(coin)["mark"] or self.last_px.get(coin)
            sz = float(s["sz"]); mins = s["minutes"]; done = float(s.get("executedSz") or 0)
            start = s.get("timestamp", now * 1000) / 1000
            left_min = max(0, mins - (now - start) / 60)
            est = f" (about {usd(sz * m)}, {usd(sz * m / max(mins, 1))} a minute)" if m else ""
            lines = [f"{'Buying' if s['side'] == 'B' else 'Selling'} {qty(sz)} {coin}{est} evenly over {mins} min"
                     f"{', reduce-only' if s.get('reduceOnly') else ''}. {qty(done)} done, about {left_min:.0f} min left.",
                     "Expect a steady stream of small fills; one summary follows when it ends."]
            lines += self.context(coin)[:1] + [self.book_line()]
            self.emit("twap", coin, f"{self.name} started a TWAP: {'BUY' if s['side'] == 'B' else 'SELL'} {coin} over {mins} min", lines, now)
        for i in [i for i in self.known_twaps if i not in live]:
            if not self.twap_ready: break
            if now - self.twap_gone.setdefault(i, now) < 45: continue
            self.twap_gone.pop(i, None)
            s = self.known_twaps.pop(i)
            done, sz = float(s.get("executedSz") or 0), float(s["sz"])
            avg = float(s.get("executedNtl") or 0) / done if done else None
            if is_spot(s["coin"]) and not self.cfg.get("include_spot"): continue
            self.emit("twap", s["coin"], f"{self.name} TWAP ended: {s['coin']}",
                      [f"Last seen {qty(done)} of {qty(sz)} {'bought' if s['side'] == 'B' else 'sold'} ({100 * done / sz:.0f}%)"
                       + (f" at avg {px(avg)}" if avg else "") + "."] + self.context(s["coin"])[:1], now)
        for i in [i for i in self.twap_gone if i in live]: self.twap_gone.pop(i)
        # 4) position moved with no fills seen (safety net after a gap in the feed)
        for coin, a in self.book() + [(c, self.agg(c)) for c in list(self.pos_alerted) if abs(self.agg(c)["szi"]) < FLAT]:
            base = self.pos_alerted.get(coin, 0.0)
            m = a["mark"] or self.last_px.get(coin) or 0
            active = any(r["coin"] == coin for r in self.runs.values())
            if active or not self.ready: continue
            if abs(a["szi"] - base) * m >= t["first_usd"]:
                d = a["szi"] - base
                self.emit("trade", coin, f"{self.name} position change in {coin}",
                          [f"Net position moved by {'+' if d > 0 else '-'}{qty(d)} {coin} ({usd(abs(d) * m)}) since the last alert, through small trades or a gap in the feed."]
                          + self.context(coin) + [self.book_line()], now)
                self.pos_alerted[coin] = a["szi"]
            elif abs(a["szi"]) < FLAT:
                self.pos_alerted.pop(coin, None)
        out, self.out = self.out, []
        return out

    # ------------------------------------------------------------ summaries
    def snapshot_alert(self, now, title=None):
        rows = self.book()
        lines = [self.book_line()]
        for c, a in rows[:12]:
            s = f"{'LONG' if a['szi'] > 0 else 'SHORT'} {c} {usd(a['ntl'])}"
            if a["entry"]: s += f", entry {px(a['entry'])}, mark {px(a['mark'])}, P&L {usd(a['upnl'])}"
            ws = ", ".join(self.wallets.get(w, w[:8]) for w, _ in a["legs"])
            lines.append(f"- {s} [{ws}]")
        lines.append(f"Watching {len(self.wallets)} wallets: " + ", ".join(self.wallets.values()) + ".")
        return {"kind": "status", "coin": "", "title": title or f"{self.name} tracker check-in", "lines": lines, "ts": now}
