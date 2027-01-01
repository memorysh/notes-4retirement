"""
歷史回放: 用「整條序列一次算」的方式，算出每檔股票過去每一天的指標，
再用各策略的預設參數判斷哪些天出現訊號。

- 指標定義與 breakout_scanner.metrics() / extra_metrics() 完全相同 (含四捨五入位數)，
  test 會拿「截到某天的資料」逐一比對，確保沒有用到未來資料。
- 策略判斷與 docs/index.html 的 STRATS 相同 (預設參數)；網頁會拿 replay_today 自動比對。
- 籌碼面需要每天的法人資料，歷史上沒有，所以不回放；台股常見起跌的「投信連賣」也略過。
"""
from __future__ import annotations

__version__ = "2027.01.02a"

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view as swv

# 策略預設參數 (要和 docs/index.html 的 STRATS 預設值一致；卡馬吉另外讀 config.json)
DEFAULTS = {
    "minervini": dict(from_low=0.3, from_high=0.25, ma200_slope=0.0, rs_top=0.3, contraction=0.8, pivot_near=0.05, vol_mult=1.5),
    "wein_up": dict(max_ext=0.1, max_base=0.45, min_slope=0.0, prev_flat=0.03, vol_mult=2.0),
    "pocket": dict(pp=1.0, ma_near=0.03, min_chg=0.005, rs_top=0.5),
    "burst": dict(min_chg=0.04, max_range=0.035, vol_mult=1.2),
    "squeeze": dict(min_days=5, min_mom=0.0, min_chg=0.0),
    "maconv": dict(max_spread=0.03, min_body=0.03, vol_mult=2.0),
    "ignite": dict(max_days=60, hold_v=2.5, min_days=5, trig_vm=2.0, trig_ret=0.03),
    # 漲停打底突破: 共同條件 = 收漲停、季線上且季線 10 天變化 >= min_slope、收過前 60 日高
    # 主 = 前 60 天高低差 <= rng_a 且 5/20/60 日線差距 <= spread_a；次一 = 高低差 <= rng_b；次二 = 前 60 天漲停 <= lu_c 次
    "lubase": dict(min_slope=-0.005, rng_a=0.40, spread_a=0.10, rng_b=0.60, lu_c=2, tier_max=3),
    "wein_down": dict(max_ext=0.1, max_base=0.45, max_slope=0.0, prev_flat=-0.03, vol_mult=1.0),
    "min_fail": dict(was_up=0.5, max_below=0.08, max_days=5, max_slope=0.0, vol_mult=1.0),
    "parabolic": dict(min_runup=0.5, first_only=1),
    "tw_down": dict(min_black=0.03, vol_mult=1.5, sell_days=3),
}
LIQ = dict(min_price=10.0, min_turnover=5e7)
STRATEGY_DIR = {"qm": "up", "minervini": "up", "wein_up": "up", "pocket": "up", "burst": "up", "squeeze": "up",
                "maconv": "up", "ignite": "up", "lubase": "up", "wein_down": "down", "min_fail": "down", "parabolic": "down", "tw_down": "down"}
DEDUP_DAYS = 5          # 同一檔同一策略，5 個交易日內重複出現只算第一次


def _rnd(s: pd.Series, d: int) -> pd.Series:
    return s.round(d)


def stock_series(df: pd.DataFrame, base_max: int = 40, prior_lookback: int = 63) -> pd.DataFrame:
    """回傳與 metrics()+extra_metrics() 同名的欄位，每一列 = 那天收盤後的值 (已四捨五入成網頁看到的位數)。"""
    c, o, h, l, v = (df[k].astype(float) for k in ("Close", "Open", "High", "Low", "Volume"))
    n = len(df)
    out = pd.DataFrame(index=df.index)
    ma = {k: c.rolling(k, min_periods=k).mean() for k in (5, 10, 20, 50, 60, 150, 200)}

    # ---------- metrics() ----------
    out["close"] = _rnd(c, 2)
    out["turnover20"] = (c * v).rolling(20, min_periods=20).mean().round(0)
    hl = h / l
    out["adr"] = _rnd((hl.rolling(20, min_periods=20).mean() - 1) * 100, 2)
    vol50 = v.shift(1).rolling(50, min_periods=50).mean()
    out["ma_ok"] = (c > ma[20]) & (ma[10] >= ma[20])
    out["vol_x"] = _rnd(v / vol50, 2)
    out["vol_dryup"] = _rnd(v.shift(1).rolling(5).mean() / vol50, 2)
    out["low_today"] = _rnd(l, 2)
    out["low3"] = _rnd(l.rolling(3, min_periods=3).min(), 2)
    for k, lag in (("ret_1m", 21), ("ret_3m", 63), ("ret_6m", 126)):
        out[k] = _rnd(c / c.shift(lag) - 1, 4)

    # 卡馬吉盤整區 (向量化): 每天看「昨天以前 base_max 天」的視窗，t >= 130 時視窗長度固定 = base_max
    H, L, C = h.values, l.values, c.values
    HL = H / L
    adr20 = ((hl.rolling(20, min_periods=20).mean() - 1) * 100).values
    pivot = np.full(n, np.nan); base_low = np.full(n, np.nan); base_days = np.full(n, np.nan)
    prior = np.full(n, np.nan); contr = np.full(n, np.nan); hlow = np.zeros(n, dtype=bool)
    W = base_max
    if n > 130 and n > W:
        T = np.arange(130, n)                            # 要算的日子
        Hw = swv(H[:-1], W)[T - W]                       # 視窗 t-W .. t-1
        Lw = swv(L[:-1], W)[T - W]
        hp = Hw.argmax(axis=1)                           # 第一個最高點的位置
        bs = T - W + hp
        blen = W - hp
        col = np.arange(W)[None, :]
        piv = Hw.max(axis=1)
        blow = np.where(col >= hp[:, None], Lw, np.inf).min(axis=1)
        rm = pd.Series(L).rolling(prior_lookback + 1, min_periods=1).min().values   # min(L[j-63..j])
        prior_v = piv / rm[bs] - 1
        cs = np.concatenate([[0.0], np.cumsum(HL)])      # 區間平均 = (cs[b]-cs[a])/(b-a)
        recent = ((cs[T] - cs[T - 5]) / 5 - 1) * 100
        e_len = np.minimum(np.maximum(3, blen // 2), blen)
        early = np.where(e_len >= 3, ((cs[bs + e_len] - cs[bs]) / np.maximum(e_len, 1) - 1) * 100, adr20[T])
        contr_v = np.where(early > 0, recent / np.where(early > 0, early, 1), 1.0)
        half = blen // 2
        rel = col - hp[:, None]                          # 在盤整區裡的相對位置
        first = np.where((rel >= 0) & (rel < half[:, None]), Lw, np.inf).min(axis=1)
        second = np.where(rel >= half[:, None], Lw, np.inf).min(axis=1)
        hlow_v = (half >= 2) & (second >= first)
        pivot[T], base_low[T], base_days[T] = piv, blow, blen
        prior[T], contr[T], hlow[T] = prior_v, contr_v, hlow_v
    out["pivot"] = np.round(pivot, 2)
    out["base_days"] = base_days
    out["depth"] = np.round((pivot - base_low) / pivot, 4)
    out["prior_gain"] = np.round(prior, 4)
    out["contraction"] = np.round(contr, 2)
    out["higher_lows"] = hlow
    out["dist"] = np.round(pivot / C - 1, 4)
    out["valid_qm"] = np.arange(n) >= 130

    # ---------- extra_metrics() ----------
    out["chg"] = _rnd(c / c.shift(1) - 1, 4)
    out["body"] = _rnd(c / o - 1, 4)
    vol20 = v.shift(1).rolling(20, min_periods=20).mean()
    out["vol_x20"] = _rnd(v / vol20, 2)
    out["vol_up"] = v > v.shift(1)
    out["high_today"] = _rnd(h, 2)
    out["high3"] = _rnd(h.rolling(3, min_periods=3).max(), 2)
    below = c < ma[50]
    grp = (~below).cumsum()
    out["below50_days"] = below.groupby(grp).cumsum().where(np.arange(n) >= 59)
    for k in (10, 20, 50, 60, 150, 200):
        out[f"d_ma{k}"] = _rnd(c / ma[k] - 1, 4)
    out["ma50_gt_150"] = (ma[50] > ma[150]).where(ma[150].notna())
    out["ma150_gt_200"] = (ma[150] > ma[200]).where(ma[200].notna())
    out["ma200_slope"] = _rnd(ma[200] / ma[200].shift(22) - 1, 4)
    out["ma50_slope"] = _rnd(ma[50] / ma[50].shift(10) - 1, 4)
    out["from_52w_low"] = _rnd(c / l.rolling(250, min_periods=1).min() - 1, 4)
    out["from_52w_high"] = _rnd(c / h.rolling(250, min_periods=1).max() - 1, 4)
    rh = h.shift(1).rolling(100, min_periods=100).max()
    rl = l.shift(1).rolling(100, min_periods=100).min()
    ok192 = np.arange(n) >= 191
    out["rng100_hi"] = _rnd(rh, 2).where(ok192)
    out["rng100_lo"] = _rnd(rl, 2).where(ok192)
    out["rng100_depth"] = _rnd((rh - rl) / rh, 4).where(ok192)
    out["d_rng100_hi"] = _rnd(c / rh - 1, 4).where(ok192)
    out["d_rng100_lo"] = _rnd(c / rl - 1, 4).where(ok192)
    out["ma150_slope"] = _rnd(ma[150] / ma[150].shift(20) - 1, 4).where(ok192)
    out["ma150_slope_prev"] = _rnd(ma[150].shift(20) / ma[150].shift(40) - 1, 4).where(ok192)
    out["vol_x50"] = _rnd(v / vol50, 2)
    # 口袋支點: 前 10 天的「下跌日」最大量 (第一天跟自己的開盤比，和 extra_metrics 相同)
    dn_shift = (c < c.shift(1)).values
    dn_first = (c < o).values
    V = v.values
    pp = np.full(n, np.nan)
    if n > 11:
        vw = swv(V[:-1], 10)                     # 視窗結束於 t-1，對應 t = 10..n-1
        f = swv(dn_shift[:-1], 10).copy()
        f[:, 0] = swv(dn_first[:-1], 10)[:, 0]
        mx = np.where(f, vw, 0).max(axis=1)
        vt = V[10:]
        pp[10:] = np.where(mx > 0, np.round(vt / np.where(mx > 0, mx, 1), 2), 99.0)
    out["pp_vol_ratio"] = pp
    rngs = (h - l) / c.shift(1)
    out["nr7_prev"] = (rngs.shift(1) <= rngs.shift(1).rolling(7).min()).where(np.arange(n) > 9)
    out["range5_prev"] = _rnd(rngs.shift(1).rolling(5).mean(), 4)
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    sq = (2 * c.rolling(20).std(ddof=0) < 1.5 * tr.rolling(20).mean())
    ok30 = np.arange(n) >= 29
    out["sq_now"] = sq.where(ok30)
    out["sq_prev"] = sq.shift(1).where(ok30)
    out["sq_days"] = sq.shift(1).astype(float).rolling(10).sum().where(ok30)
    mid = (h.rolling(20).max() + l.rolling(20).min()) / 2
    out["sq_mom"] = _rnd(c / ((mid + ma[20]) / 2) - 1, 4).where(ok30)
    pm = pd.concat([ma[k].shift(1) for k in (5, 10, 20, 60)], axis=1)
    ok62 = np.arange(n) >= 61
    out["ma_spread_prev"] = _rnd((pm.max(axis=1) - pm.min(axis=1)) / c.shift(1), 4).where(ok62)
    out["above_all_ma"] = (c > pd.concat([ma[k] for k in (5, 10, 20, 60)], axis=1).max(axis=1)).where(ok62)
    out["runup10"] = _rnd(c.shift(1) / l.shift(2).rolling(10).min() - 1, 4)
    brk = c < l.shift(1)
    out["break_prev_low"] = brk
    nb = (c >= l.shift(1)).astype(float)
    out["first_break"] = brk & (nb.shift(1).rolling(5).sum() == 5)
    ok64 = np.arange(n) >= 63
    out["death_cross"] = ((ma[5] < ma[20]) & (ma[5].shift(3) >= ma[20].shift(3))).where(ok64)
    out["break_low20"] = (c < l.shift(1).rolling(20).min()).where(ok64)
    import breakout_scanner as bs   # 爆量守住再突破: 逐日狀態機，和 extra_metrics 共用同一個函式
    it = bs.ignite_track(h.values, l.values, c.values, v.values)
    for k in ("ign_days", "ign_low", "ign_hi", "ign_hold_vx", "ign_vx"):
        out[k] = it[k]
    out["ign_trig"] = it["ign_trig"]
    lb = bs.lubase_track(h.values, l.values, c.values)      # 漲停打底突破: 和 extra_metrics 共用同一個函式
    for k, x in lb.items():
        out[k] = x
    return out


def rs_frame(data: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """每天的 RS 百分位 (1M/3M/6M 漲幅在當天全市場排名，取三者最大)，與 rs_table() 相同。"""
    # 報酬用各股自己的交易日往回數 (和 rs_table 的 iloc 一樣)，再對齊日期做橫向排名
    keep = {c: d["Close"] for c, d in data.items() if len(d) >= 127}
    ranks = []
    for lag in (21, 63, 126):
        r = pd.DataFrame({c: s / s.shift(lag) - 1 for c, s in keep.items()})
        ranks.append(r.rank(axis=1, pct=True))
    return pd.concat(ranks).groupby(level=0).max().round(4)


def strategy_signals(s: pd.DataFrame, rs: pd.Series, qm: dict) -> dict[str, pd.Series]:
    """回傳 {策略: 每天是否成立 (bool Series)}；卡馬吉另外回傳 qm_status (TRIGGERED/WATCH)。"""
    D = DEFAULTS
    g = lambda k: s[k]  # noqa: E731
    liq = (g("close") >= LIQ["min_price"]) & (g("turnover20") >= LIQ["min_turnover"])
    b = lambda k: s[k].fillna(False).astype(bool)  # noqa: E731
    out = {}

    def pivot_ok(cfg):
        trig = (g("close") > g("pivot")) & (g("vol_x").fillna(0) >= cfg["vol_mult"])
        watch = (g("dist") >= 0) & (g("dist") <= cfg["pivot_near"]) & (g("contraction") <= cfg["contraction"])
        return trig, watch

    # 卡馬吉 (參數來自 config.json)
    trig, watch = pivot_ok(qm)
    qm_liq = (g("close") >= qm["min_price"]) & (g("turnover20") >= qm["min_turnover"])
    qm_ok = (qm_liq & b("valid_qm") & (g("adr") >= qm["min_adr"]) & (g("base_days") >= qm["base_min"])
             & (g("depth") <= qm["max_depth"]) & (g("prior_gain") >= qm["prior_move"]) & b("ma_ok")
             & (trig | watch) & (rs >= 1 - qm["rs_top"]))
    out["qm"] = qm_ok
    out["_qm_trig"] = qm_ok & trig

    c = D["minervini"]; trig, watch = pivot_ok(c)
    out["minervini"] = (liq & (pd.concat([g("d_ma150").fillna(-1), g("d_ma200").fillna(-1)], axis=1).min(axis=1) >= 0)
                        & b("ma150_gt_200") & (g("ma200_slope") >= c["ma200_slope"]) & b("ma50_gt_150") & (g("d_ma50") >= 0)
                        & (g("from_52w_low") >= c["from_low"]) & (g("from_52w_high") >= -c["from_high"])
                        & (rs >= 1 - c["rs_top"]) & (trig | watch))
    out["_minervini_trig"] = out["minervini"] & trig

    c = D["wein_up"]
    out["wein_up"] = (liq & (g("chg") > 0) & (g("d_rng100_hi") >= 0) & (g("d_rng100_hi") <= c["max_ext"])
                      & (g("rng100_depth") <= c["max_base"]) & (g("ma150_slope") >= c["min_slope"])
                      & (g("ma150_slope_prev") <= c["prev_flat"]) & (g("vol_x50") >= c["vol_mult"]))
    c = D["pocket"]
    near = pd.concat([g("d_ma10").abs().fillna(9), g("d_ma50").abs().fillna(9)], axis=1).min(axis=1)
    out["pocket"] = (liq & (g("chg") >= c["min_chg"]) & (g("pp_vol_ratio") >= c["pp"]) & (near <= c["ma_near"])
                     & (g("d_ma50") >= 0) & (rs >= 1 - c["rs_top"]))
    c = D["burst"]
    out["burst"] = (liq & (g("chg") >= c["min_chg"]) & b("vol_up") & (g("vol_x20") >= c["vol_mult"])
                    & (b("nr7_prev") | (g("range5_prev") <= c["max_range"])))
    c = D["squeeze"]
    out["squeeze"] = (liq & (g("sq_days") >= c["min_days"]) & (s["sq_now"] == False) & s["sq_now"].notna()  # noqa: E712
                      & (g("sq_mom") >= c["min_mom"]) & (g("chg") >= c["min_chg"]))
    c = D["maconv"]
    out["maconv"] = (liq & (g("ma_spread_prev") <= c["max_spread"]) & b("above_all_ma")
                     & (g("body") >= c["min_body"]) & (g("vol_x20") >= c["vol_mult"]))
    c = D["ignite"]   # 觀察 = 點火後守住且守住期量能夠；觸發 = 帶量收過點火後高點。成效只算觸發那天
    out["ignite"] = (liq & g("ign_days").notna() & (g("ign_days") <= c["max_days"]) & (g("ign_hold_vx") >= c["hold_v"]))
    out["_ignite_trig"] = (out["ignite"] & (g("ign_days") >= c["min_days"]) & (g("close") > g("ign_hi"))
                           & (g("ign_vx") >= c["trig_vm"]) & (g("chg") >= c["trig_ret"]))
    out["_ignite_event"] = out["_ignite_trig"]
    c = D["lubase"]   # 狀態 LU1 = 主組合、LU2 = 次一、LU3 = 次二 (互斥，符合主的就不算次)
    tier = lubase_tier(s, c)
    out["lubase"] = liq & (tier > 0) & (tier <= c["tier_max"])
    out["_lubase_status"] = tier.map({1: "LU1", 2: "LU2", 3: "LU3"})
    c = D["wein_down"]
    out["wein_down"] = (liq & (g("chg") < 0) & (g("d_rng100_lo") <= 0) & (g("d_rng100_lo") >= -c["max_ext"])
                        & (g("rng100_depth") <= c["max_base"]) & (g("ma150_slope") <= c["max_slope"])
                        & (g("ma150_slope_prev") >= c["prev_flat"]) & (g("vol_x50") >= c["vol_mult"]))
    c = D["min_fail"]
    out["min_fail"] = (liq & (g("chg") < 0) & (g("from_52w_low") >= c["was_up"]) & (g("d_ma50") <= 0)
                       & (g("d_ma50") >= -c["max_below"]) & ((g("below50_days") <= c["max_days"]) | g("below50_days").isna())
                       & (g("ma50_slope") <= c["max_slope"]) & (g("vol_x20") >= c["vol_mult"]))
    c = D["parabolic"]
    out["parabolic"] = liq & (g("runup10") >= c["min_runup"]) & b("first_break" if c["first_only"] >= 1 else "break_prev_low")
    c = D["tw_down"]
    black = (g("body").fillna(0) <= -c["min_black"]) & (g("vol_x20").fillna(0) >= c["vol_mult"]) & b("break_low20")
    out["tw_down"] = liq & (g("chg") < 0) & (g("d_ma60") <= 0) & (b("death_cross") | black)
    return out


def lubase_tier(s: pd.DataFrame, c: dict) -> pd.Series:
    """漲停打底突破分級: 1 主、2 次一、3 次二、0 不符合 (流動性另外判斷)。同網頁 lbTier()。"""
    g = lambda k: s[k]  # noqa: E731
    base = (s["lb_lu"].fillna(False).astype(bool) & (g("d_ma60") > 0) & (g("lb_slope60") >= c["min_slope"])
            & (g("lb_d_hi60") > 0))
    a = base & (g("lb_rng60") <= c["rng_a"]) & (g("lb_spread") <= c["spread_a"])
    b = base & ~a & (g("lb_rng60") <= c["rng_b"])
    cc = base & ~a & ~b & (g("lb_lu60") <= c["lu_c"])
    return pd.Series(np.select([a, b, cc], [1, 2, 3], 0), index=s.index)


def dedup(flags: pd.Series, days: int = DEDUP_DAYS) -> pd.Series:
    """只留「前 days 個交易日都沒出現」的那一天。"""
    f = flags.fillna(False).astype(bool)
    prev = f.shift(1, fill_value=False).astype(float).rolling(days, min_periods=1).sum()
    return f & (prev == 0)


def replay_all(data: dict[str, pd.DataFrame], qm_params: dict, codes: list[str] | None = None,
               base_max: int = 40, prior_lookback: int = 63, events: dict | None = None) -> dict:
    """回傳 {code: [(date, strategy, status), ...]}（已去重），以及 today: {strategy: [codes]}（未去重，供網頁比對）。
    events = outcomes 的設定 (outcomes.cfg_of) 時，另外回傳 events: 每個去重訊號的進場/停損/目標與後續 5/10/20 日表現。"""
    rs_all = rs_frame(data)
    sigs: dict[str, list] = {}
    evs: list[dict] = []
    today: dict[str, list] = {k: [] for k in STRATEGY_DIR}
    last_day = max(d.index[-1] for d in data.values())
    if events is not None:
        import outcomes
        vm = {"qm": float(qm_params.get("vol_mult", 1.5)), "minervini": DEFAULTS["minervini"]["vol_mult"]}
    for code in (codes or list(data)):
        df = data[code]
        if len(df) < 130:
            continue
        s = stock_series(df, base_max, prior_lookback)
        rs = rs_all[code].reindex(df.index) if code in rs_all.columns else pd.Series(np.nan, index=df.index)
        flags = strategy_signals(s, rs, qm_params)
        rows = []
        so = outcomes.Stock(df, events) if events is not None else None
        for sid in STRATEGY_DIR:
            f = flags[sid].fillna(False).astype(bool)
            if df.index[-1] == last_day and bool(f.iloc[-1]):
                today[sid].append(code)
            ev_f = flags.get(f"_{sid}_event")       # 有 _event 的策略 (ignite) 只把觸發那天當訊號，觀察期不算
            d = dedup(f if ev_f is None else ev_f.fillna(False).astype(bool))
            trig = flags.get(f"_{sid}_trig")
            stf = flags.get(f"_{sid}_status")       # 有 _status 的策略 (lubase) 直接用它當狀態 (分級)
            for t in np.flatnonzero(d.values):
                st = (stf.iloc[t] if stf is not None else
                      ("TRIGGERED" if bool(trig.iloc[t]) else "WATCH") if trig is not None else ("UP" if STRATEGY_DIR[sid] == "up" else "DOWN"))
                rows.append((df.index[t], sid, st))
                if so is not None:
                    try:
                        srow = {k: (None if pd.isna(v) else v) for k, v in s.iloc[t].items()}
                        ev = so.event(t, sid, st, STRATEGY_DIR[sid] == "up", srow, rs.iloc[t], vm.get(sid, 1.5))
                        ev["code"] = code
                        evs.append(ev)
                    except Exception:  # noqa: BLE001  單一訊號算不出來就略過，不影響回放
                        pass
        if rows:
            sigs[code] = sorted(rows)
    out = {"signals": sigs, "today": today, "last_day": last_day}
    if events is not None:
        out["events"] = evs
    return out


LB_TIER_NAME = {"LU1": "主", "LU2": "次一", "LU3": "次二"}


def lubase_holds(data: dict[str, pd.DataFrame], signals: dict, last_day, names: dict | None = None) -> list[dict]:
    """漲停打底突破的出場提醒: 近期訊號 (回放去重後) 假設訊號日收盤買進，照 breakout_scanner.lubase_exit 的規則
    算到最後一天，列出「還在持有」和「今天要出場」的。訊號當天 (還沒持有) 不列。"""
    import breakout_scanner as bs
    out = []
    names = names or {}
    for code, rows in (signals or {}).items():
        df = data.get(code)
        if df is None or df.index[-1] != last_day:
            continue
        lbs = [(d, st) for d, sid, st in rows if sid == "lubase" and st != "CONT"]
        if not lbs:
            continue
        o, h, l, c = (df[k].values for k in ("Open", "High", "Low", "Close"))
        n = len(df)
        first = n - 1 - bs.LB_EXIT["max_days"]               # 超過最多持有天數的訊號一定已經出場
        for d, st in lbs:
            if d not in df.index:
                continue
            i = int(df.index.get_loc(d))
            if i < first or i >= n - 1:
                continue
            r = bs.lubase_exit(o, h, l, c, i)
            if r["done"] and r["exit_i"] != n - 1:
                continue                                   # 之前就出場了
            nm = names.get(code) or ["", ""]
            out.append({"code": code, "name": nm[0], "d": d.strftime("%Y-%m-%d"), "tier": LB_TIER_NAME.get(st, ""),
                        "entry": r["entry"], "stop": r["stop"], "days": r["days"], "ret": r["ret"], "peak": r["peak"],
                        "run": r["run"], "ma": r["ma"], "close": round(float(c[-1]), 2),
                        "exit": r["why"] if r["done"] else None})
    out.sort(key=lambda x: (x["exit"] is None, x["d"], x["code"]))
    return out
