import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from tracker.engine import Engine

CFG = json.load(open(os.path.join(os.path.dirname(__file__), "..", "tracker", "config.json")))
CFG["wallets"] = {"0xmain": "main", "0xsub": "sub a"}
T0 = 1_800_000_000.0


def eng(state=None):
    e = Engine(json.loads(json.dumps(CFG)), state); e.ready = True; e.twap_ready = True
    return e


def fill(t, coin, side, px, sz, start, d, tid, crossed=False, pnl=0.0, twap=None):
    return {"coin": coin, "px": str(px), "sz": str(sz), "side": side, "time": int(t * 1000), "startPosition": str(start),
            "dir": d, "closedPnl": str(pnl), "oid": tid, "tid": tid, "crossed": crossed, "twapId": twap}


def pos(coin, szi, entry, mark):
    return [("", {"assetPositions": [{"position": {"coin": coin, "szi": str(szi), "entryPx": str(entry),
            "positionValue": str(abs(szi) * mark), "unrealizedPnl": "0", "leverage": {"value": 5}, "liquidationPx": None}}]})]


def order(coin, side, px, sz, **kw):
    return {"coin": coin, "side": side, "limitPx": str(px), "sz": str(sz), "isTrigger": False, "triggerPx": "0.0",
            "reduceOnly": False, "orderType": "Limit", **kw}


def drain(e, t0, t1, step=5):
    out, t = [], t0
    while t <= t1:
        out += e.tick(t); t += step
    return out


def test_many_small_fills_become_one_alert():
    e = eng(); p = 0.0
    for i in range(400):  # 400 clips of 0.05 BTC between 42k and 40k = ~$820K
        px = 42000 - i * 5
        e.on_fill("0xmain", fill(T0 + i * 3, "BTC", "B", px, 0.05, p, "Open Long", i)); p += 0.05
    al = drain(e, T0, T0 + 1300)
    assert len(al) == 1, [a["title"] for a in al]
    assert al[0]["title"].startswith("mk4 OPENING LONG BTC") and "down to $40,005" in al[0]["title"]
    assert "400 fills" in al[0]["lines"][0] and "scaling in passively" in al[0]["lines"][0]


def test_update_then_finish_and_no_spam():
    e = eng(); p = 0.0; al = []
    for i in range(2000):  # steady $5K clips, one every 4s for ~2.2h = $10M
        t = T0 + i * 4
        e.on_fill("0xmain", fill(t, "ETH", "A", 2000, 2.5, p, "Open Short", i)); p -= 2.5
        al += e.tick(t)
    al += drain(e, T0 + 8000, T0 + 9400)
    titles = [a["title"] for a in al]
    assert titles[0].startswith("mk4 OPENING SHORT ETH")
    assert all("(update)" in x for x in titles[1:-1]) and "(run finished)" in titles[-1]
    assert len(al) <= 16, len(al)   # 2000 fills, at most one update per 10 minutes


def test_dust_is_silent():
    e = eng()
    e.on_fill("0xmain", fill(T0, "SOL", "B", 60, 100, 0, "Open Long", 1))   # $6K
    assert drain(e, T0, T0 + 1500) == []


def test_close_reports_pnl_and_flat():
    e = eng(); e.on_positions("0xmain", pos("XMR", -1000, 330, 320)); e.mark_ready(True)
    e.on_fill("0xmain", fill(T0, "XMR", "B", 320, 1000, -1000, "Close Short", 1, crossed=True, pnl=10000))
    e.on_positions("0xmain", [("", {"assetPositions": []})])
    al = drain(e, T0, T0 + 60)
    assert len(al) == 1 and al[0]["title"].startswith("mk4 CLOSED SHORT XMR")
    txt = "\n".join(al[0]["lines"])
    assert "profit of $10K" in txt and "flat in XMR" in txt and "market orders" in txt


def test_wallets_are_aggregated():
    e = eng()
    e.on_positions("0xmain", pos("ETH", -1000, 2000, 2000)); e.on_positions("0xsub", pos("ETH", -500, 2100, 2000)); e.mark_ready(True)
    a = e.agg("ETH")
    assert a["szi"] == -1500 and abs(a["entry"] - 2033.33) < 0.01
    e.on_fill("0xsub", fill(T0, "ETH", "A", 2000, 100, -500, "Open Short", 1))
    al = drain(e, T0, T0 + 90)
    assert al and al[0]["title"].startswith("mk4 ADDING TO SHORT ETH") and any("sub a" in l for l in al[0]["lines"])
    assert e.runs["ETH|build|short"]["before"] == -1500


def test_ladder_alert_needs_stability_and_reports_pull():
    e = eng(); e.mark_ready(True)
    lad = [order("BTC", "B", 42000 - i * 250, 1.0) for i in range(9)]   # $369K of bids 42k -> 40k
    e.on_open_orders("0xmain", "", lad)
    assert e.tick(T0) == [] and e.tick(T0 + 30) == []          # not yet stable
    al = e.tick(T0 + 61)
    assert len(al) == 1 and al[0]["title"] == "mk4 BIDDING BTC: $369K from $40,000 to $42,000"
    assert "to open a long" in al[0]["lines"][0]
    assert drain(e, T0 + 65, T0 + 2000) == []                  # unchanged ladder never repeats
    e.on_open_orders("0xmain", "", [])
    al = drain(e, T0 + 2005, T0 + 2200)
    assert len(al) == 1 and "PULLED bids" in al[0]["title"]


def test_flickering_quote_is_silent():
    e = eng(); e.mark_ready(True); al = []
    for i in range(60):   # a $300K quote that is replaced every 10s at a new price
        e.on_open_orders("0xmain", "", [order("BTC", "A", 42000 + i, 7.2)] if i % 2 == 0 else [])
        al += e.tick(T0 + i * 10)
    assert al == []


def test_twap_start_and_end():
    e = eng(); e.on_positions("0xmain", pos("NEAR", 100000, 2.35, 3.0)); e.mark_ready(True)
    s = {"coin": "NEAR", "side": "A", "sz": "1993024.4", "executedSz": "0.0", "executedNtl": "0.0", "minutes": 60,
         "reduceOnly": False, "timestamp": int(T0 * 1000)}
    e.on_twaps("0xmain", "", [[77, s]])
    al = e.tick(T0 + 5)
    assert len(al) == 1 and al[0]["title"] == "mk4 started a TWAP: SELL NEAR over 60 min" and "$5.98M" in al[0]["lines"][0]
    assert e.tick(T0 + 10) == []
    e.on_twaps("0xmain", "", [[77, {**s, "executedSz": "82356.0", "executedNtl": "247068.0"}]]); e.tick(T0 + 20)
    e.on_twaps("0xmain", "", [])
    al = drain(e, T0 + 25, T0 + 120)
    assert len(al) == 1 and "TWAP ended" in al[0]["title"] and "(4%)" in al[0]["lines"][0]


def test_state_survives_handover_without_duplicates():
    e = eng(); p = 0.0
    for i in range(50):
        e.on_fill("0xmain", fill(T0 + i, "BTC", "B", 42000, 0.1, p, "Open Long", i)); p += 0.1
    assert len(drain(e, T0, T0 + 120)) == 1
    st = json.loads(json.dumps(e.state()))
    e2 = eng(st)
    for i in range(50):   # the new process sees the same fills again in its snapshot
        e2.on_fill("0xmain", fill(T0 + i, "BTC", "B", 42000, 0.1, i * 0.1, "Open Long", i))
    assert e2.runs["BTC|build|long"]["n"] == 50
    assert drain(e2, T0 + 125, T0 + 600) == []


def test_position_drift_is_reported_once():
    e = eng(); e.on_positions("0xmain", pos("AAVE", -1000, 90, 90)); e.mark_ready(True)
    assert e.tick(T0) == []
    e.on_positions("0xmain", pos("AAVE", -5000, 90, 90))      # +$360K short with no fills seen
    al = e.tick(T0 + 5)
    assert len(al) == 1 and "position change in AAVE" in al[0]["title"]
    assert e.tick(T0 + 10) == []


def test_spot_ignored():
    e = eng()
    e.on_fill("0xmain", fill(T0, "@107", "B", 30, 100000, 0, "Buy", 1))
    e.on_fill("0xmain", fill(T0, "PURR/USDC", "B", 0.1, 9e6, 0, "Buy", 2))
    assert drain(e, T0, T0 + 1500) == []
