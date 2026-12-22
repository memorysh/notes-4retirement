"""
個股提示 (籌碼與追價警示)：網頁「提示」欄、K 線圖上方、Telegram 推播共用同一份判斷。

  法人連買   trust_days / foreign_days   近 10 個交易日內，從最新一天往回數連續買超(+) / 賣超(-) 天數
  融資暴增   margin_chg / margin_pct / margin_x / margin_hot
             融資餘額單日增加 (張)、增加 / 前日餘額、增加 / 20 日均量；資料日見 tw_data.margin_date
  追價警示   gap      今天開盤跳空幅度 (開盤 / 昨收 - 1)
             lu       連續收漲停天數 (含今天；今天沒收漲停 = 0)
             lu_prev  昨天收漲停 (今天的訊號是漲停隔天出現的)
             nochase  明天開盤高於這個價就不追 (今天收盤 × (1 + gap_max))
  落後股     lag_of   同族群有好幾檔大漲、這檔還沒跟上 (sectors.laggards)

門檻可以在 config.json 加 "alerts": {...} 覆蓋，例如 {"alerts": {"gap_max": 0.04, "margin_min_lots": 500}}。
"""
from __future__ import annotations

import math

import pandas as pd

DEFAULTS = {
    "streak_min": 3,          # 法人連買/連賣幾天以上才列進提示
    "gap_max": 0.05,          # 開盤跳空超過 5% 不追 (今天跳空超過也標出來)
    "margin_min_lots": 200,   # 融資單日增加至少幾張
    "margin_pct": 0.10,       # 且增加 ≥ 前日融資餘額 10%
    "margin_x": 0.20,         # 或增加 ≥ 20 日均量 20% (實際資料跑幾天後再依結果調整)
}


def cfg_of(cfg: dict | None) -> dict:
    return {**DEFAULTS, **((cfg or {}).get("alerts") or {})}


def tick(px: float) -> float:
    """台股升降單位。"""
    return 0.01 if px < 10 else 0.05 if px < 50 else 0.1 if px < 100 else 0.5 if px < 500 else 1.0 if px < 1000 else 5.0


def limit_up_price(prev: float) -> float:
    """漲停價: 昨收 × 1.1 再往下取到升降單位。"""
    raw = prev * 1.1
    t = tick(raw)
    return math.floor(raw / t + 1e-6) * t


def _is_lu(prev: float, close: float, high: float) -> bool:
    """收漲停: 收盤 = 當天最高，且到了漲停價 (Yahoo 的還原股價會有小誤差，漲幅 ≥ 9.5% 也算)。"""
    if not (prev > 0 and close > 0):
        return False
    at_high = close >= high * 0.999
    lim = limit_up_price(prev)
    return at_high and (close >= lim - tick(lim) / 2 or close / prev - 1 >= 0.095)


def price_flags(df: pd.DataFrame, gap_max: float) -> dict:
    c, o, h = df["Close"].values, df["Open"].values, df["High"].values
    n = len(c)
    if n < 3:
        return {"gap": None, "lu": 0, "lu_prev": False, "nochase": None}
    lu = [_is_lu(float(c[i - 1]), float(c[i]), float(h[i])) for i in range(max(1, n - 10), n)]
    streak = 0
    for x in reversed(lu):
        if not x:
            break
        streak += 1
    return {
        "gap": round(float(o[-1]) / float(c[-2]) - 1, 4) if c[-2] > 0 else None,
        "lu": streak,
        "lu_prev": bool(lu[-2]) if len(lu) >= 2 else False,
        "nochase": round(float(c[-1]) * (1 + gap_max), 2),
    }


def margin_flags(mg: tuple | None, close: float, turnover20: float, a: dict) -> dict:
    """mg = (前日餘額, 今日餘額) 張。"""
    if not mg or mg[0] is None or mg[1] is None:
        return {"margin_chg": None, "margin_pct": None, "margin_x": None, "margin_hot": False}
    prev, bal = mg
    chg = bal - prev
    lots20 = turnover20 / close / 1000 if close else 0       # 20 日均量 (張)
    pct = chg / prev if prev > 0 else None
    x = chg / lots20 if lots20 else None
    hot = chg >= a["margin_min_lots"] and ((pct is not None and pct >= a["margin_pct"]) or (x is not None and x >= a["margin_x"]))
    return {"margin_chg": int(round(chg)), "margin_pct": None if pct is None else round(pct, 4),
            "margin_x": None if x is None else round(x, 3), "margin_hot": bool(hot)}


def _px(x: float) -> str:
    return f"{x:,.0f}" if x >= 1000 else f"{x:,.1f}" if x >= 100 else f"{x:,.2f}"


def tags(m: dict, a: dict, margin_date: str | None = None) -> list[str]:
    """推播用的短提示，順序: 追價警示 → 融資 → 法人 → 落後股。"""
    out = []
    lu = m.get("lu") or 0
    if lu >= 2:
        out.append(f"連{lu}漲停")
    elif lu == 1:
        out.append("漲停")
    if m.get("lu_prev") and lu < 2:
        out.append("昨漲停")
    g = m.get("gap")
    if g is not None and g >= a["gap_max"]:
        out.append(f"跳空+{g * 100:.0f}%")
    if m.get("margin_hot"):
        md = ""
        if margin_date:
            mm, dd = margin_date[5:7], margin_date[8:10]
            md = f"({int(mm)}/{int(dd)})"
        out.append(f"融資暴增+{m['margin_chg']:,}張{md}")
    for k, name in (("trust_days", "投信"), ("foreign_days", "外資")):
        v = m.get(k)
        if v is not None and abs(v) >= a["streak_min"]:
            out.append(f"{name}連{abs(v)}{'買' if v > 0 else '賣'}")
    if m.get("lag_of"):
        out.append(f"落後股({m['lag_of']})")
    return out


def nochase_text(m: dict) -> str:
    return f"開>{_px(m['nochase'])}不追" if m.get("nochase") else ""
