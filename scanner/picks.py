"""今日精選: 把策略訊號、類股輪動、RS、籌碼、停損風險合成一個分數，每天挑出前幾名。

只從「今天符合任一起漲策略」的股票裡挑 (replay 的 today，預設參數)；同時有起跌訊號的直接排除。
大盤環境不列入 (刻意略過，不然空頭時幾乎每天都不推)。營收/EPS 還沒驗證完，暫不計分。
權重可以在 config.json 的 "picks" 覆蓋，例如 {"picks": {"max": 5, "w_strat": {"burst": 3}}}。
每天的結果存在 latest.json / history 的 "picks"，之後可以拿來驗證這套分數準不準。
"""
from __future__ import annotations

__version__ = "2027.01.02a"

import math

# 策略權重: 依 12/4～12/17 效益驗證 (樣本只有 10 個交易日，之後要重估)
W_STRAT = {"wein_up": 3.0, "burst": 3.0, "minervini": 2.5, "pocket": 1.0, "squeeze": 1.0, "maconv": 1.0, "qm": 0.5,
           "ignite": 1.0,   # 爆量守住再突破: 新策略，先給 1 分，等訊號成效累積再調
           "lubase": 1.0}   # 漲停打底突破: 次一/次二 1 分，主組合再加 LB_MAIN_BONUS (4 月起回測 20 日平均 +7.9%)
LB_MAIN_BONUS = 1.0
NAME = {"qm": "卡馬吉", "minervini": "Minervini", "wein_up": "Weinstein起漲", "pocket": "口袋支點",
        "burst": "Stockbee爆發", "squeeze": "TTM擠壓", "maconv": "均線糾結",
        "ignite": "爆量守住再突破", "lubase": "漲停打底突破"}
DOWN = ("wein_down", "min_fail", "parabolic", "tw_down")
QUAD = {"LEAD": "領先", "IMPR": "轉強", "WEAK": "轉弱", "LAG": "落後"}

DEFAULTS = {
    "max": 5,                 # 最多推幾檔
    "min_score": 4.0,         # 分數低於這個不推 (寧缺勿濫)
    "min_turnover": 5e7,      # 20 日均成交值下限 (元)
    "max_ext": 0.25,          # 離 20 日線超過這個比例算漲多，扣分
    "max_per_sector": 2,      # 同一產業最多幾檔，避免全押同一族群
    "max_stop_adr": 2.0,      # 停損距離超過幾個 ADR 就不推
}


def _f(x) -> float | None:
    try:
        x = float(x)
        return None if math.isnan(x) else x
    except (TypeError, ValueError):
        return None


def sector_info(rotation: dict) -> dict:
    """產業名稱 → {quad, from, br_up, flow_up, inst}；只看「產業」，不看自訂題材。"""
    out = {}
    for g in (rotation or {}).get("groups", []):
        if g.get("kind") != "產業":
            continue
        rr, rm, br, sh, inst = (g.get(k) or [] for k in ("rr", "rm", "br", "sh", "inst"))
        if not rr or not rm:
            continue

        def quad(k):
            x, y = rr[k], rm[k]
            return ("LEAD" if y >= 100 else "WEAK") if x >= 100 else ("IMPR" if y >= 100 else "LAG")
        q = quad(-1)
        prev = quad(-6) if len(rr) >= 6 else q
        lo = min(br[-10:]) if br else None
        sh5, sh20 = (sum(sh[-5:]) / 5, sum(sh) / len(sh)) if len(sh) >= 5 else (None, None)
        out[g["name"]] = {
            "quad": q, "from": prev if prev != q else None,
            "br": br[-1] if br else None,
            "br_up": br[-1] - lo if br and lo is not None else None,
            "flow": sh5 / sh20 if sh5 and sh20 else None,
            "inst3": sum(x for x in inst[-3:] if x is not None) if inst else None,
        }
    return out


def score(m: dict, sids: list[str], sec: dict | None, stop_pct: float | None, cfg: dict) -> tuple[float, list[str], list[str]]:
    """回傳 (分數, 加分理由, 扣分/注意)。"""
    w = {**W_STRAT, **cfg.get("w_strat", {})}
    s, why, warn = 0.0, [], []

    # 1. 策略訊號
    s += sum(w.get(x, 0) for x in sids)
    if len(sids) >= 2:
        s += 1.5
    lbt = 0
    if "lubase" in sids:
        import notify
        lbt = notify.lb_tier(m)
        s += LB_MAIN_BONUS if lbt == 1 else 0
    why.append("＋".join(NAME[x] + (f"({notify.LB_TIER[lbt]})" if x == "lubase" and lbt else "") for x in sids)
               + ("（共振）" if len(sids) >= 2 else ""))

    # 2. 類股輪動
    if sec and m.get("industry") not in ("其他", ""):     # 「其他」是雜項，不算類股輪動
        q = sec["quad"]
        if q == "IMPR":
            s += 2.0 + (0.5 if sec["from"] == "LAG" else 0)
            why.append(f"{m.get('industry')}轉強" + ("（剛從落後翻上）" if sec["from"] == "LAG" else ""))
        elif q == "LEAD":
            s += 1.5
            why.append(f"{m.get('industry')}領先")
        elif q == "LAG":
            s -= 1.0
            warn.append("類股仍落後")
        if (sec.get("br_up") or 0) >= 0.2 and (sec.get("br") or 0) >= 0.4:
            s += 1.0
            why.append(f"類股廣度回升到 {sec['br'] * 100:.0f}%")
        if (sec.get("flow") or 0) >= 1.2:
            s += 0.5
            why.append("類股成交值占比放大")

    # 3. 相對強度
    rs = _f(m.get("rs")) or 0
    if rs >= 0.8:
        s += min(2.0, (rs - 0.8) / 0.1)
        if rs >= 0.9:
            why.append(f"RS {rs * 100:.0f}")

    # 4. 籌碼
    ts, fs = m.get("trust_streak"), m.get("foreign_streak")
    if ts is not None:
        if ts >= 3:
            s += 1.5
            why.append(f"投信連 {ts} 買")
        elif ts >= 1:
            s += 0.5
        elif ts <= -3:
            s -= 1.0
            warn.append(f"投信連 {-ts} 賣")
    if fs is not None and fs >= 3:
        s += 0.5
        why.append(f"外資連 {fs} 買")
    if (ts or 0) > 0 and (fs or 0) > 0:
        s += 0.5
        why.append("外資投信同買")
    elif (ts or 0) >= 3 and (fs or 0) <= -3:
        warn.append("外資連賣、跟投信反向")

    # 5. 位置與風險
    ext = _f(m.get("d_ma20"))
    if ext is not None and ext > cfg["max_ext"]:
        s -= 1.0
        warn.append(f"離 20 日線 +{ext * 100:.0f}%，漲多")
    adr = _f(m.get("adr")) or 0
    if stop_pct is not None and adr and sids and sids[0] != "lubase":    # 漲停打底是固定 -15% 停損，不算太寬
        if abs(stop_pct) > adr:
            s -= 0.5
            warn.append("停損略寬")
    hi = _f(m.get("from_52w_high"))
    if hi is not None and hi > -0.1:
        s += 0.5
        why.append("接近 52 週高點")
    return round(s, 2), why, warn


def daily_picks(stocks: list[dict], today: dict, rotation: dict, cfg: dict | None = None) -> list[dict]:
    import notify   # 停損規則和推播、網頁一致
    cfg = {**DEFAULTS, **(cfg or {})}
    by = {m["code"]: m for m in stocks}
    hits: dict[str, list[str]] = {}
    for sid, codes in (today or {}).items():
        for c in codes:
            if c in by and notify.active(sid, by[c]):      # 爆量守住再突破只算觸發那天
                hits.setdefault(c, []).append(sid)
    secs = sector_info(rotation)
    cand = []
    for c, sids in hits.items():
        if any(x in DOWN for x in sids):
            continue
        up = [x for x in notify.UP if x in sids]
        m = by[c]
        if not up or (_f(m.get("turnover20")) or 0) < cfg["min_turnover"]:
            continue
        entry, stop, trig = notify.plan(up[0], m, float(cfg.get("vol_mult", 1.5)))
        pct = (stop / entry - 1) * 100 if entry else None
        adr = _f(m.get("adr")) or 0
        if pct is not None and adr and abs(pct) > cfg["max_stop_adr"] * adr and up[0] != "lubase":   # 停損離進場太遠，不推 (漲停打底固定 -15% 除外)
            continue
        sc, why, warn = score(m, up, secs.get(m.get("industry")), pct, cfg)
        cand.append({"code": c, "name": m.get("name", ""), "industry": m.get("industry", ""), "score": sc,
                     "strats": up, "why": why, "warn": warn, "close": m["close"],
                     "entry": round(entry, 2), "stop": round(stop, 2), "stop_pct": round(pct, 2) if pct is not None else None,
                     "triggered": trig, "rs": m.get("rs")})
    cand.sort(key=lambda x: (-x["score"], -(x["rs"] or 0)))
    out, per = [], {}
    for x in cand:
        if x["score"] < cfg["min_score"] or len(out) >= cfg["max"]:
            break
        if per.get(x["industry"], 0) >= cfg["max_per_sector"]:
            continue
        per[x["industry"]] = per.get(x["industry"], 0) + 1
        out.append(x)
    return out
