"""
類股 / 自訂族群 的指數與起漲、起跌指標 (只算數值；門檻與判斷在網頁端)

每個族群 = 官方產業別 或 config.json 的 themes。成員只取網頁可篩選範圍內的股票
(股價、成交值過最低門檻)，至少 MIN_MEMBERS 檔才計算。

類股指數: 成員每日報酬的等權平均 (單日報酬截在 ±11%，避免壞資料)，起點 100。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

MIN_MEMBERS = 3
SERIES_DAYS = 160          # 給網頁畫圖的指數天數 (日期另存一份 sector_dates)


def _r(x, d=4):
    return None if x is None or not np.isfinite(x) else round(float(x), d)


def _groups(stocks: list[dict], themes: dict | None) -> dict[str, tuple[str, list[str]]]:
    """官方產業別 + config.json 的自訂題材 → {名稱: (類型, 代號清單)}"""
    by_code = {m["code"] for m in stocks}
    groups: dict[str, tuple[str, list[str]]] = {}
    for m in stocks:
        ind = m.get("industry") or "其他"
        groups.setdefault(ind, ("產業", []))[1].append(m["code"])
    for name, codes in (themes or {}).items():
        groups[name] = ("題材", [str(c) for c in codes if str(c) in by_code])
    return groups


def sector_stats(stocks: list[dict], data: dict[str, pd.DataFrame], themes: dict | None = None) -> list[dict]:
    if not stocks:
        return []
    ref = max(data.values(), key=len).index[-260:]
    close = pd.DataFrame({c: data[c]["Close"] for c in data}).reindex(ref)
    value = pd.DataFrame({c: data[c]["Close"] * data[c]["Volume"] for c in data}).reindex(ref)
    market_value = value.sum(axis=1, min_count=1)
    ret = close.pct_change(fill_method=None).clip(-0.11, 0.11)
    ma20 = close.rolling(20, min_periods=20).mean()
    ma50 = close.rolling(50, min_periods=50).mean()
    above20, above50 = close > ma20, close > ma50

    by_code = {m["code"]: m for m in stocks}
    groups = _groups(stocks, themes)

    out = []
    for name, (kind, codes) in groups.items():
        codes = [c for c in codes if c in close.columns]
        if len(codes) < MIN_MEMBERS:
            continue
        r = ret[codes].mean(axis=1, skipna=True).fillna(0.0)
        idx = 100 * (1 + r).cumprod()
        n = len(idx)

        def back(k):  # 指數 k 天前的值
            return float(idx.iloc[-1 - k]) if n > k else None

        def ma(k, shift=0):
            return float(idx.iloc[n - k - shift:n - shift].mean()) if n >= k + shift else None

        last = float(idx.iloc[-1])
        prev_mas = [ma(k, 1) for k in (5, 10, 20, 60)]
        share = value[codes].sum(axis=1, min_count=1) / market_value
        sh5, sh20 = float(share.iloc[-5:].mean()), float(share.iloc[-20:].mean())
        ms = [by_code[c] for c in codes]
        tr = [m.get("trust_lots") for m in ms if m.get("trust_lots") is not None]
        fo = [m.get("foreign_lots") for m in ms if m.get("foreign_lots") is not None]
        out.append({
            "name": name, "kind": kind, "n": len(codes), "codes": codes,
            "chg": _r(last / back(1) - 1),
            "ret5": _r(last / back(5) - 1), "ret20": _r(last / back(20) - 1), "ret60": _r(last / back(60) - 1),
            "ret20_prev": _r(back(5) / back(25) - 1) if back(25) else None,     # 5 天前的 20 日報酬 (RS 排名變化用)
            "ret60_prev": _r(back(5) / back(65) - 1) if back(65) else None,
            "d_ma20": _r(last / ma(20) - 1), "d_ma60": _r(last / ma(60) - 1),
            "hi20": bool(last >= float(idx.iloc[-21:-1].max())), "lo20": bool(last <= float(idx.iloc[-21:-1].min())),
            "hi60": bool(last >= float(idx.iloc[-61:-1].max())), "lo60": bool(last <= float(idx.iloc[-61:-1].min())),
            "ma_spread_prev": _r((max(prev_mas) - min(prev_mas)) / back(1)) if None not in prev_mas else None,
            "breadth20": _r(float(above20[codes].iloc[-1].mean())), "breadth20_prev": _r(float(above20[codes].iloc[-6].mean())),
            "breadth50": _r(float(above50[codes].iloc[-1].mean())), "breadth50_prev": _r(float(above50[codes].iloc[-6].mean())),
            "flow": _r(sh5 / sh20) if sh20 else None,                           # 成交值比重 5日/20日
            "share": _r(sh5, 5),
            "trust_lots": int(sum(tr)) if tr else None, "foreign_lots": int(sum(fo)) if fo else None,
            "trust_buyers": sum((m.get("trust_streak") or 0) >= 2 for m in ms),
            "trust_sellers": sum((m.get("trust_streak") or 0) <= -2 for m in ms),
            "series": [round(float(v), 2) for v in idx.iloc[-SERIES_DAYS:]],
        })
    out.sort(key=lambda g: -(g["ret20"] or -9))
    return out


def sector_dates(data: dict[str, pd.DataFrame]) -> list[str]:
    ref = max(data.values(), key=len).index[-260:]
    return [str(d.date()) for d in ref[-SERIES_DAYS:]]


# ======================================================================
# 類股輪動 (網頁「類股輪動」頁): 每個族群近 ROT_DAYS 天的
#   rr  相對強弱 (RS-Ratio)   類股指數 ÷ 全市場等權指數，取 10 日 / 30 日指數平均的比值 ×100
#                              > 100 = 近期比大盤強
#   rm  相對強弱動能 (RS-Momentum)  rr 和 5 天前相比 ×100；> 100 = 相對強弱正在變好
#       兩者畫成輪動圖: 領先 (強且變好) → 轉弱 → 落後 → 轉強，通常順時針繞圈
#   br  站上 20 日線的成員比例 (廣度)
#   sh  成交值占全市場的比例 (%)
#   up / dn  當天出現新的起漲 / 起跌訊號的成員檔數 (歷史回放，同一檔 5 天內重複只算第一次)
#   inst 近 10 日外資 + 投信買賣超 (億元)，舊欄位，今日精選等仍用它
#   inst_f / inst_t / inst_d  外資 / 投信 / 自營商 各自每天的買賣超 (億元)；那天沒有任何成員有資料 = null
#   inst_nb / inst_ns  每天三大法人合計「買超 / 賣超」的成員檔數 (看是少數幾檔還是整個族群在買)
#   三大法人合計、今天流入流出、連續幾天流入流出，由網頁從上面幾欄算 (可切換只看外資 + 投信)
# 全部用掃描時下載的歷史股價重算，所以第一天就有完整 20 天走勢，不用慢慢累積。
# 基準用「網頁可篩選股票的等權平均」而不是加權指數: 類股指數也是等權，
# 而且加權指數台積電比重很大，用它當基準時台積電一漲，所有類股都會看起來轉弱。
# ======================================================================
ROT_DAYS = 20
RS_FAST, RS_SLOW, MOM_LAG = 10, 30, 5


def rotation_stats(stocks: list[dict], data: dict[str, pd.DataFrame], themes: dict | None = None,
                   signals: dict | None = None, strategy_dir: dict | None = None,
                   insti: dict | None = None, insti_dates: list | None = None) -> dict:
    if not stocks:
        return {}
    ref = max(data.values(), key=len).index[-260:]
    close = pd.DataFrame({c: data[c]["Close"] for c in data}).reindex(ref)
    value = pd.DataFrame({c: data[c]["Close"] * data[c]["Volume"] for c in data}).reindex(ref)
    market_value = value.sum(axis=1, min_count=1)
    ret = close.pct_change(fill_method=None).clip(-0.11, 0.11)
    ma20 = close.rolling(20, min_periods=20).mean()
    above20 = (close > ma20).astype(float).where(ma20.notna() & close.notna())

    univ = [m["code"] for m in stocks if m["code"] in close.columns]
    bench = 100 * (1 + ret[univ].mean(axis=1, skipna=True).fillna(0.0)).cumprod()
    days = ref[-ROT_DAYS:]

    # 每天出現新訊號的股票 (CONT = 延續中的訊號，不算新的)
    sig_ok = bool(signals) and bool(strategy_dir)
    new_up: dict = {d: set() for d in days}
    new_dn: dict = {d: set() for d in days}
    for code, lst in (signals or {}).items():
        for ts, sid, st in lst:
            if st == "CONT" or ts not in new_up:
                continue
            (new_up if (strategy_dir or {}).get(sid) == "up" else new_dn)[ts].add(code)

    # 法人買賣超金額: 股數 × 當天收盤
    inst_days = [pd.Timestamp(d) for d in (insti_dates or [])]
    inst_close = close.reindex(inst_days) if inst_days else None

    out = []
    for name, (kind, codes) in _groups(stocks, themes).items():
        codes = [c for c in codes if c in close.columns]
        if len(codes) < MIN_MEMBERS:
            continue
        r = ret[codes].mean(axis=1, skipna=True).fillna(0.0)
        idx = 100 * (1 + r).cumprod()
        rs = idx / bench
        rr = 100 * rs.ewm(span=RS_FAST, adjust=False).mean() / rs.ewm(span=RS_SLOW, adjust=False).mean()
        rm = 100 * rr / rr.shift(MOM_LAG)
        br = above20[codes].mean(axis=1, skipna=True)
        sh = value[codes].sum(axis=1, min_count=1) / market_value * 100
        cs = set(codes)
        g = {
            "name": name, "kind": kind, "n": len(codes),
            "rr": [_r(v, 2) for v in rr.loc[days]], "rm": [_r(v, 2) for v in rm.loc[days]],
            "br": [_r(v, 3) for v in br.loc[days]], "sh": [_r(v, 3) for v in sh.loc[days]],
            "up": [len(cs & new_up[d]) for d in days] if sig_ok else None,
            "dn": [len(cs & new_dn[d]) for d in days] if sig_ok else None,
            "inst": None,
        }
        if insti and inst_days:
            nd = len(inst_days)
            tot = [0.0] * nd
            got = False
            part = {k: [0.0] * nd for k in ("foreign", "trust", "dealer")}     # 各法人買賣超金額
            has = {k: [False] * nd for k in part}                              # 那天有沒有任何成員有資料
            nb, ns = [0] * nd, [0] * nd
            for c in codes:
                it = insti.get(c)
                if not it:
                    continue
                for k, d in enumerate(inst_days):
                    px = inst_close.at[d, c] if d in inst_close.index else np.nan
                    if not np.isfinite(px):
                        continue
                    v = sum(x for x in (it["foreign"][k], it["trust"][k]) if x is not None)
                    tot[k] += v * px
                    got = True
                    v3, any3 = 0.0, False
                    for key in part:
                        x = (it.get(key) or [None] * nd)[k]
                        if x is None:
                            continue
                        part[key][k] += x * px
                        has[key][k] = any3 = True
                        v3 += x
                    if any3 and v3 > 0:
                        nb[k] += 1
                    elif any3 and v3 < 0:
                        ns[k] += 1
            if got:
                g["inst"] = [round(float(v) / 1e8, 2) for v in tot]
                for key, short in (("foreign", "f"), ("trust", "t"), ("dealer", "d")):
                    g["inst_" + short] = [round(float(v) / 1e8, 2) if has[key][k] else None for k, v in enumerate(part[key])]
                g["inst_nb"], g["inst_ns"] = nb, ns
        out.append(g)
    return {
        "dates": [str(d.date()) for d in days],
        "inst_dates": [str(pd.Timestamp(d).date()) for d in inst_days],
        "bench": "網頁可篩選股票等權平均", "sig_ok": sig_ok,
        "rs_fast": RS_FAST, "rs_slow": RS_SLOW, "mom_lag": MOM_LAG,
        "groups": out,
    }


# ======================================================================
# 同族群落後股 (網頁「同族群落後股」、Telegram 推播)
# 族群 (產業別或 config.json 題材) 裡近 LAG_DAYS 天有好幾檔大漲 (領漲股)，代表資金在輪動這個族群；
# 同族群裡還沒跟上 (這幾天沒收過漲停)、但沒在跌、站在月線附近、營收年增不差的股票列為落後股。
# 開盤就鎖漲停的領漲股通常買不到，落後股常常隔一兩天才發動。門檻可在 config.json 加 "laggards": {...} 覆蓋。
# ======================================================================
LAG_DEFAULTS = {
    "days": 3,              # 看近幾個交易日的漲幅
    "lead_ret": 0.15,       # 領漲股: 近 days 天漲 ≥ 15%，或連 2 根漲停
    "lead_min": 2,          # 族群至少幾檔領漲股
    "lead_share": 0.08,     # 且領漲股至少占族群 8% (大產業裡兩三檔大漲不算輪動)
    "lag_ratio": 0.5,       # 落後股: 漲幅 ≤ 領漲股中位數的一半
    "lag_floor": -0.03,     # 且沒有跌超過 3%
    "max_below_ma20": 0.05, # 且沒有跌破月線超過 5%
    "min_yoy": 0,           # 且最新月營收年增 ≥ 0% (沒有營收資料的照列，標成 —)
    "min_turnover": 3e7,    # 20 日均成交值至少 3000 萬
    "max_per_group": 6,     # 每個族群最多列幾檔
}
SKIP_GROUPS = {"其他"}


def laggards(stocks: list[dict], data: dict[str, pd.DataFrame], themes: dict | None = None, cfg: dict | None = None) -> dict:
    c = {**LAG_DEFAULTS, **(cfg or {})}
    k = int(c["days"])
    by = {m["code"]: m for m in stocks}
    from alerts import _is_lu    # 漲停判斷和提示欄一致
    ret, lu_k = {}, set()
    for code in by:
        d = data[code]
        cl = d["Close"]
        if len(cl) > k and cl.iloc[-1 - k] > 0:
            ret[code] = float(cl.iloc[-1] / cl.iloc[-1 - k] - 1)
            if any(_is_lu(float(cl.iloc[i - 1]), float(cl.iloc[i]), float(d["High"].iloc[i])) for i in range(len(cl) - k, len(cl))):
                lu_k.add(code)                       # 這幾天收過漲停的已經不算落後
    out = []
    for name, (kind, codes) in _groups(stocks, themes).items():
        codes = [x for x in codes if x in ret]
        if name in SKIP_GROUPS or len(codes) < MIN_MEMBERS:
            continue
        lead = [x for x in codes if ret[x] >= c["lead_ret"] or (by[x].get("lu") or 0) >= 2]
        if len(lead) < max(c["lead_min"], c["lead_share"] * len(codes)):
            continue
        med = float(np.median([ret[x] for x in lead]))
        lag = []
        for x in codes:
            m = by[x]
            if x in lead or x in lu_k:
                continue
            yoy = m.get("rev_yoy")
            if not (c["lag_floor"] <= ret[x] <= med * c["lag_ratio"]):
                continue
            if (m.get("d_ma20") is None or m["d_ma20"] < -c["max_below_ma20"]
                    or (m.get("turnover20") or 0) < c["min_turnover"]
                    or (yoy is not None and yoy < c["min_yoy"])):
                continue
            lag.append(x)
        if not lag:
            continue
        # 排序: 營收年增高的優先，再看 RS
        lag.sort(key=lambda x: (-(by[x].get("rev_yoy") if by[x].get("rev_yoy") is not None else -999), -(by[x].get("rs") or 0)))
        lag = lag[:int(c["max_per_group"])]
        lead.sort(key=lambda x: -ret[x])
        out.append({
            "name": name, "kind": kind, "n": len(codes), "lead_n": len(lead), "lead_med": _r(med),
            "leaders": [[x, by[x].get("name", ""), _r(ret[x])] for x in lead[:8]],
            "lag": [[x, by[x].get("name", ""), _r(ret[x]), by[x].get("rev_yoy")] for x in lag],
        })
    out.sort(key=lambda g: (-g["lead_n"] / g["n"], -g["lead_med"]))
    for g in out:                                   # 個股標記用第一個 (最熱的) 族群
        for x, *_ in g["lag"]:
            if not by[x].get("lag_of"):
                by[x]["lag_of"] = g["name"]
    return {"days": k, "params": c, "groups": out}
