"""訊號成效追蹤: 每個歷史訊號 (replay 去重後) 觸發後 5/10/20 日的實際表現、報酬風險比 (2R)、大盤多空、A/B/C 分級。

計算方式 (網頁「📊 訊號成效」顯示的就是這裡的結果):
- 進場 = 訊號日收盤 (卡馬吉/Minervini 還沒突破的「觀察」訊號也一樣用收盤，停損照程式規則)。
- 停損 = 和網頁、推播相同的規則 (notify.plan)。之後 20 個交易日內盤中碰到停損就出場；
  跳空開在停損外面時用開盤價出場 (比停損價更差)。
- 報酬一律「順著訊號方向」: 起漲策略 = 漲多少；起跌策略 = 跌多少 (放空的報酬)。
- 最大漲幅 / 最大跌幅 = 之後 20 天內最有利 / 最不利的盤中價格 (相對進場)。
- 20 日出場 = 有停損就算停損那天的報酬，沒停損就是第 20 天收盤；R = 出場報酬 ÷ 停損距離。
- 第一目標 = 進場上方 (放空是下方) 最近的前波高點 (近 250 日、左右各 5 根K棒的轉折高點)，
  報酬風險比 = (目標 - 進場) ÷ (進場 - 停損)。上方沒有前高 = 「新高區」，沒有目標。
- 分級 (只給起漲訊號): A = 站上 50 和 200 日線 + 放量突破 20 日高點；B = 站上 50 日線 + RS 前 20% + 法人支持；
  C = 站上 20 日線但還在 50 日線下。都不符合是「—」。歷史上沒有每天的法人資料，回測的 B 不含法人條件。
- 大盤 = 和網頁大盤卡片同一套規則 (加權、櫃買指數站上月線/50 日線 + 全市場站上 50 日線比例)。
門檻可在 config.json 的 "outcomes" 覆蓋，例如 {"outcomes": {"rr_min": 2.5, "grade": {"rs_min": 0.85}}}。
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

HORIZONS = (5, 10, 20)
DEFAULTS = {
    "rr_min": 2.0,            # 報酬風險比門檻
    "swing": 5,               # 轉折高/低點: 左右各幾根K棒
    "lookback": 250,          # 往前找幾天的前波高/低點
    "min_gap": 0.01,          # 目標至少離進場 1%
    "recent_days": 60,        # 網頁列出最近幾個交易日的訊號明細
    "grade": {"vol_mult": 1.5, "rs_min": 0.8, "insti_days": 2},
}
GROUPS = {"grade": ["A", "B", "C", "-"], "regime": ["bull", "neutral", "bear"], "rr": ["ok", "low", "none"]}


def cfg_of(cfg: dict | None) -> dict:
    c = (cfg or {}).get("outcomes", {}) if isinstance(cfg, dict) else {}
    out = {**DEFAULTS, **{k: v for k, v in c.items() if k != "grade"}}
    out["grade"] = {**DEFAULTS["grade"], **c.get("grade", {})}
    return out


def _f(x) -> float | None:
    try:
        x = float(x)
        return None if math.isnan(x) or math.isinf(x) else x
    except (TypeError, ValueError):
        return None


def _r(x, d=4):
    x = _f(x)
    return None if x is None else round(x, d)


# ----------------------------------------------------------------------------
# 前波高低點 (第一目標)
# ----------------------------------------------------------------------------
def swing_flags(H: np.ndarray, L: np.ndarray, w: int) -> tuple[np.ndarray, np.ndarray]:
    """第 k 根是不是左右各 w 根內的最高 / 最低點 (兩邊不足 w 根的不算)。"""
    n = len(H)
    hi = np.zeros(n, dtype=bool)
    lo = np.zeros(n, dtype=bool)
    if n > 2 * w:
        from numpy.lib.stride_tricks import sliding_window_view as swv
        mh = swv(H, 2 * w + 1).max(axis=1)
        ml = swv(L, 2 * w + 1).min(axis=1)
        hi[w:n - w] = H[w:n - w] >= mh
        lo[w:n - w] = L[w:n - w] <= ml
    return hi, lo


def levels_at(H, L, sh_idx, sl_idx, t: int, ref: float, c: dict, k: int = 3) -> tuple[list, list]:
    """第 t 天收盤後看得到的前波高點 (ref 上方，由近到遠) 與前波低點 (ref 下方)。只用到 t 以前的K棒。"""
    w, lb, gap = c["swing"], c["lookback"], c["min_gap"]
    lo_t, hi_t = t - lb, t - w                   # 轉折點右邊要有 w 根，所以最晚到 t-w
    a, b = np.searchsorted(sh_idx, lo_t), np.searchsorted(sh_idx, hi_t, side="right")
    hs = H[sh_idx[a:b]]
    res = sorted(set(round(float(x), 2) for x in hs if x > ref * (1 + gap)))[:k]
    a, b = np.searchsorted(sl_idx, lo_t), np.searchsorted(sl_idx, hi_t, side="right")
    ls = L[sl_idx[a:b]]
    sup = sorted(set(round(float(x), 2) for x in ls if x < ref * (1 - gap)), reverse=True)[:k]
    return res, sup


def stock_extra(df: pd.DataFrame, cfg: dict | None = None) -> dict:
    """今天的個股欄位: 前 20 日高點距離、上方前高 (最多 4 個)、下方前低 (最多 4 個)。網頁用來算第一目標和 R/R。"""
    c = cfg or DEFAULTS
    H, L, C = (df[k].astype(float).values for k in ("High", "Low", "Close"))
    n = len(C)
    t = n - 1
    hi20 = float(H[max(0, t - 20):t].max()) if t >= 1 else None
    shf, slf = swing_flags(H, L, c["swing"])
    # 參考價用收盤 (> 收盤 1% 的前高、< 收盤 1% 的前低)；網頁再依各策略的進場價挑「離進場 1% 以上」的第一個
    res, sup = levels_at(H, L, np.flatnonzero(shf), np.flatnonzero(slf), t, float(C[t]), c, k=4)
    return {"d_hi20": _r(C[t] / hi20 - 1) if hi20 else None, "res": res, "sup": sup}


# ----------------------------------------------------------------------------
# 分級
# ----------------------------------------------------------------------------
def insti_ok(trust_days, foreign_days, need: int) -> bool | None:
    if trust_days is None and foreign_days is None:
        return None
    return (trust_days or 0) >= need or (foreign_days or 0) >= need


def grade(x: dict, insti: bool | None, gc: dict) -> str:
    """x 要有 d_ma20 d_ma50 d_ma200 vol_x50 d_hi20 rs。insti=None (沒有法人資料) 時 B 不看法人條件。"""
    g = lambda k: _f(x.get(k))  # noqa: E731
    d20, d50, d200, vx, dh, rs = g("d_ma20"), g("d_ma50"), g("d_ma200"), g("vol_x50"), g("d_hi20"), g("rs")
    if d50 is not None and d50 > 0 and d200 is not None and d200 > 0 and (vx or 0) >= gc["vol_mult"] and dh is not None and dh > 0:
        return "A"
    if d50 is not None and d50 > 0 and (rs or 0) >= gc["rs_min"] and insti is not False:
        return "B"
    if d20 is not None and d20 > 0 and d50 is not None and d50 <= 0:
        return "C"
    return "-"


# ----------------------------------------------------------------------------
# 單一訊號的後續表現
# ----------------------------------------------------------------------------
def _plan(sid: str, row: dict, vol_mult: float, up: bool) -> tuple[float, float]:
    import notify
    entry, stop, trig = notify.plan(sid, row, vol_mult)
    c = row["close"]
    if not trig:                      # 卡馬吉/Minervini 還沒突破: 成效一律用收盤進場，停損照規則
        entry = c
    return entry, stop


class Stock:
    """一檔股票的陣列，回放時每個訊號共用 (轉折點只算一次)。"""

    def __init__(self, df: pd.DataFrame, cfg: dict):
        self.c = cfg
        self.dates = df.index
        self.O, self.H, self.L, self.C = (df[k].astype(float).values for k in ("Open", "High", "Low", "Close"))
        shf, slf = swing_flags(self.H, self.L, cfg["swing"])
        self.sh, self.sl = np.flatnonzero(shf), np.flatnonzero(slf)
        self.n = len(self.C)

    def event(self, t: int, sid: str, status: str, up: bool, srow: dict, rs, vol_mult: float) -> dict:
        O, H, L, C, n = self.O, self.H, self.L, self.C, self.n
        t = int(t)
        sgn = 1 if up else -1
        entry, stop = _plan(sid, srow, vol_mult, up)
        risk = sgn * (entry - stop) / entry if entry else None
        res, sup = levels_at(H, L, self.sh, self.sl, t, entry, self.c, k=1)
        target = (res[0] if res else None) if up else (sup[0] if sup else None)
        rr = sgn * (target - entry) / (sgn * (entry - stop)) if target is not None and risk and risk > 0 else None
        hi20 = float(H[max(0, t - 20):t].max()) if t >= 20 else None
        ev = {"date": self.dates[t], "sid": sid, "st": status, "up": up,
              "entry": round(float(entry), 2), "stop": round(float(stop), 2), "risk": _r(risk), "target": target, "rr": _r(rr, 2),
              "d_ma20": _r(srow.get("d_ma20")), "d_ma50": _r(srow.get("d_ma50")), "d_ma200": _r(srow.get("d_ma200")),
              "vol_x50": _r(srow.get("vol_x50"), 2), "d_hi20": _r(C[t] / hi20 - 1) if hi20 else None, "rs": _r(rs)}
        nf = min(20, n - 1 - t)
        ev["nf"] = nf
        for h in HORIZONS:
            ev[f"r{h}"] = _r(sgn * (C[t + h] / entry - 1)) if t + h < n else None
        if nf > 0:
            hh, ll, oo = H[t + 1:t + 1 + nf], L[t + 1:t + 1 + nf], O[t + 1:t + 1 + nf]
            ev["mfe"] = _r(hh.max() / entry - 1 if up else 1 - ll.min() / entry)
            ev["mae"] = _r(ll.min() / entry - 1 if up else 1 - hh.max() / entry)
            hit = np.flatnonzero(ll <= stop) if up else np.flatnonzero(hh >= stop)
            sd = int(hit[0]) + 1 if len(hit) else None
            if sd:
                px = min(oo[sd - 1], stop) if up else max(oo[sd - 1], stop)
                ev["exit"] = _r(sgn * (px / entry - 1))
            else:
                ev["exit"] = ev["r20"] if nf == 20 else None
            ev["sd"] = sd
            if target is not None:
                th = np.flatnonzero(hh >= target) if up else np.flatnonzero(ll <= target)
                td = int(th[0]) + 1 if len(th) else None
                ev["td"] = td
                ev["tgt"] = bool(td and (sd is None or td < sd)) if (td or sd or nf == 20) else None   # 同一天碰到兩個算停損
            else:
                ev["td"] = ev["tgt"] = None
        else:
            ev.update(mfe=None, mae=None, exit=None, sd=None, td=None, tgt=None)
        ev["rm"] = _r(ev["exit"] / risk, 2) if ev["exit"] is not None and risk and risk > 0 else None
        return ev


# ----------------------------------------------------------------------------
# 大盤多空 (每天)
# ----------------------------------------------------------------------------
def regime_series(data: dict[str, pd.DataFrame], index_close: dict[str, pd.Series] | None,
                  floor_price: float = 5, floor_turnover: float = 1e7) -> pd.Series:
    """和網頁 renderMarket() 相同: 指數站上月線/50 日線計分 + 可篩選股票站上 50 日線的比例。回傳 bull/neutral/bear。"""
    ref = max(data.values(), key=len).index
    above, valid = 0, 0
    for df in data.values():
        c = df["Close"].astype(float)
        v = df["Volume"].astype(float)
        ma50 = c.rolling(50, min_periods=50).mean()
        ok = (c >= floor_price) & ((c * v).rolling(20, min_periods=20).mean() >= floor_turnover) & ma50.notna()
        above = above + ((c > ma50) & ok).reindex(ref, fill_value=False).astype(int)
        valid = valid + ok.reindex(ref, fill_value=False).astype(int)
    a50 = (above / valid.where(valid > 0)).astype(float)
    score = pd.Series(0.0, index=ref)
    mx = 0
    for s in (index_close or {}).values():
        s = s.dropna().astype(float)
        if len(s) < 60:
            continue
        s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
        s = s[~s.index.duplicated(keep="last")]
        m20, m50 = s.rolling(20).mean(), s.rolling(50).mean()
        pts = ((s > m20).astype(int) + (s > m50).astype(int)).where(m50.notna())
        score = score.add(pts.reindex(ref).ffill(limit=3).fillna(0), fill_value=0)
        mx += 2
    if mx:
        reg = np.where((score >= mx - 1) & (a50 >= 0.5), "bull", np.where((score <= 1) & (a50 < 0.4), "bear", "neutral"))
    else:
        reg = np.where(a50 >= 0.6, "bull", np.where(a50 <= 0.4, "bear", "neutral"))
    out = pd.Series(reg, index=ref)
    return out.where(a50.notna(), None)


# ----------------------------------------------------------------------------
# 統計
# ----------------------------------------------------------------------------
def _stats(evs: list[dict]) -> dict | None:
    if not evs:
        return None
    out = {"n": len(evs)}
    for h in HORIZONS:
        v = [e[f"r{h}"] for e in evs if e.get(f"r{h}") is not None]
        out[f"n{h}"] = len(v)
        out[f"win{h}"] = _r(sum(x > 0 for x in v) / len(v), 3) if v else None
        out[f"avg{h}"] = _r(float(np.mean(v)), 4) if v else None
        out[f"med{h}"] = _r(float(np.median(v)), 4) if v else None
    done = [e for e in evs if e.get("nf") == 20]                # 已滿 20 個交易日
    out["n_done"] = len(done)
    if done:
        mean = lambda k: _r(float(np.mean([e[k] for e in done if e.get(k) is not None])) if any(e.get(k) is not None for e in done) else None)  # noqa: E731
        out["mfe"], out["mae"], out["exit"] = mean("mfe"), mean("mae"), mean("exit")
        rm = [e["rm"] for e in done if e.get("rm") is not None]
        out["rm"] = _r(float(np.mean(rm)), 2) if rm else None
        out["stop"] = _r(sum(e.get("sd") is not None for e in done) / len(done), 3)
        out["exit_win"] = _r(sum((e.get("exit") or 0) > 0 for e in done) / len(done), 3)
        wt = [e for e in done if e.get("target") is not None]
        out["n_tgt"] = len(wt)
        out["tgt"] = _r(sum(bool(e.get("tgt")) for e in wt) / len(wt), 3) if wt else None
    return out


def _key(e: dict, by: str, rr_min: float) -> str:
    if by == "grade":
        return e.get("grade") or "-"
    if by == "regime":
        return e.get("reg") or "neutral"
    rr = e.get("rr")
    return "none" if e.get("target") is None else "ok" if rr is not None and rr >= rr_min else "low"


def summarize(events: list[dict], last_day, cfg: dict, year_days: list | None = None) -> dict:
    """{period: {strategy: {"all": stats, "grade": {A: stats…}, "regime": {...}, "rr": {...}}}}，另附全部策略合計 (_up/_down)。"""
    periods = {"all": events}
    if year_days is not None and len(year_days):
        cut = year_days[0]
        periods["1y"] = [e for e in events if e["date"] >= cut]
    out = {}
    for pk, evs in periods.items():
        by_s: dict[str, list] = {}
        for e in evs:
            by_s.setdefault(e["sid"], []).append(e)
            by_s.setdefault("_up" if e["up"] else "_down", []).append(e)
        res = {}
        for sid, lst in by_s.items():
            row = {"all": _stats(lst)}
            for by, keys in GROUPS.items():
                if by == "grade" and not lst[0]["up"]:
                    continue
                g = {}
                for e in lst:
                    g.setdefault(_key(e, by, cfg["rr_min"]), []).append(e)
                row[by] = {k: _stats(g.get(k, [])) for k in keys}
            res[sid] = row
        out[pk] = res
    first = min((e["date"] for e in events), default=None)
    return {"periods": out, "from": first.strftime("%Y-%m-%d") if first is not None else None,
            "to": pd.Timestamp(last_day).strftime("%Y-%m-%d"), "n": len(events)}


REC_COLS = ["code", "d", "sid", "st", "g", "reg", "entry", "stop", "target", "rr", "risk",
            "r5", "r10", "r20", "mfe", "mae", "sd", "exit", "rm", "td", "nf"]


def recent(events: list[dict], days: list, names: dict) -> dict:
    """最近 N 個交易日的訊號明細 (欄位式存放)。"""
    keep = set(pd.Timestamp(d) for d in days)
    rows = []
    for e in events:
        if e["date"] in keep:
            rows.append([e["code"], e["date"].strftime("%Y-%m-%d"), e["sid"], e["st"], e.get("grade") if e["up"] else None,
                         e.get("reg"), e["entry"], e["stop"], e["target"], e["rr"], e["risk"],
                         e["r5"], e["r10"], e["r20"], e["mfe"], e["mae"], e["sd"], e["exit"], e["rm"], e.get("td"), e["nf"]])
    rows.sort(key=lambda r: (r[1], r[0], r[2]), reverse=True)
    codes = sorted({r[0] for r in rows})
    return {"cols": REC_COLS, "rows": rows, "names": {c: names.get(c, ["", ""]) for c in codes}}


def finalize(events: list[dict], data: dict, index_close: dict | None, cfg: dict, names: dict,
             insti: dict | None = None, insti_dates: list | None = None) -> dict:
    """events 來自 replay_all(events=True)。補上大盤、分級後回傳要寫到 docs/data/outcomes.json 的內容。"""
    import tw_data
    reg = regime_series(data, index_close)
    ref = reg.index
    gc = cfg["grade"]
    pos = {pd.Timestamp(d): k for k, d in enumerate(insti_dates or [])}
    for e in events:
        r = reg.get(e["date"]) if e["date"] in reg.index else None
        e["reg"] = r if isinstance(r, str) else None
        if e["up"]:
            ok = None
            k = pos.get(e["date"])
            it = (insti or {}).get(e["code"]) if k is not None else None
            if it:
                ok = insti_ok(tw_data.streak(it["trust"][:k + 1]), tw_data.streak(it["foreign"][:k + 1]), gc["insti_days"])
            e["grade"] = grade(e, ok, gc)
            e["g_insti"] = ok is not None
    last = ref[-1]
    year = list(ref[-250:])
    rec_days = list(ref[-cfg["recent_days"]:])
    reg_hist = {d.strftime("%Y-%m-%d"): v for d, v in reg.iloc[-cfg["recent_days"]:].items() if isinstance(v, str)}
    return {"date": last.strftime("%Y-%m-%d"), "cfg": cfg, "summary": summarize(events, last, cfg, year),
            "recent": recent(events, rec_days, names), "regime": reg_hist,
            "regime_today": reg.iloc[-1] if isinstance(reg.iloc[-1], str) else None}
