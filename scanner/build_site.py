#!/usr/bin/env python3
"""
GitHub Actions 每日執行: 掃描全市場 → 產生 docs/data/*.json 給 GitHub Pages 靜態網頁讀取

輸出:
  docs/data/latest.json            今日結果 (同 history/YYYYMMDD.json)
  docs/data/history/YYYYMMDD.json  每日結果存檔
  docs/data/index.json             可選日期清單
  docs/data/fundamentals.json      近幾個月營收、近幾季財報 EPS (每天併入最新一期，缺的從觀測站補)
  docs/data/outcomes.json          訊號成效: 3 年歷史訊號觸發後 5/10/20 日報酬、停損、2R、大盤、分級 (scanner/outcomes.py)
  docs/data/outcome_events.csv.gz  訊號成效的逐筆明細 (每筆訊號一行，給組合分析用；沒有這個檔或星期五才更新)
  charts 分支 <code>.json          近 1 年日K、近 3 年週K + 均線、法人、營收/EPS (每天覆蓋)

環境變數:
  FORCE=1   非交易日 (最新K棒不是今天) 也照樣輸出
"""
from __future__ import annotations

__version__ = "2027.01.02a"   # 程式版本: 日期 + 當天第幾版 (a, b, c…)，每次改這個檔就更新

import datetime as dt
import json
import os
import shutil
import sys
from dataclasses import asdict, fields
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import breakout_scanner as bs  # noqa: E402
import tw_data  # noqa: E402
import sectors  # noqa: E402
import replay  # noqa: E402
import notify  # noqa: E402
import picks  # noqa: E402
import alerts  # noqa: E402
import outcomes  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DATA = os.path.join(ROOT, "docs", "data")
TZ = ZoneInfo("Asia/Taipei")
MIN_VALID = int(os.getenv("MIN_VALID", 300))
FLOOR_PRICE = 5            # 網頁可篩選範圍的最低股價
FLOOR_TURNOVER = 1e7       # 網頁可篩選範圍的最低 20 日均成交值 (1000 萬)
INSTI_DAYS = 10             # 抓近幾個交易日的法人買賣超 (K 線圖下方顯示 10 日；策略用的連買天數、5日買超仍只看最近 5 天)
STRAT_DAYS = 5              # 策略欄位 (trust_streak、trust5_pct…) 只用最近幾天，維持原本的篩選結果
CHART_DIR = os.getenv("CHART_DIR", os.path.join(ROOT, "chart_out"))   # 全部個股 K 線圖 (推到 charts 分支)
FULL_DAYS = 20             # 最近幾天的歷史保留全部股票指標 (網頁可改條件)            # 每天最多產生幾檔 K 線圖 (其餘連到 TradingView)   # 有效下載檔數低於此值視為 Yahoo 被擋，不覆蓋結果


def load_params() -> tuple[bs.Params, dict]:
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    p = bs.Params()
    for fld in fields(bs.Params):
        if fld.name in cfg:
            setattr(p, fld.name, type(getattr(p, fld.name))(cfg[fld.name]))
    return p, cfg


SIG_SHORT = {"qm": "卡", "minervini": "M", "wein_up": "W↑", "pocket": "口", "burst": "爆", "squeeze": "擠",
             "maconv": "糾", "ignite": "火", "lubase": "漲停", "wein_down": "W↓", "min_fail": "破50", "parabolic": "拋", "tw_down": "跌"}


COMBO_TDM = (16, 30)    # 組合標記: 台股常見起跌出現 16～30 個交易日後，同一檔出現 Minervini (3 年 413 筆，20 日勝率 55%、平均 +5.9%)


def combo_marks(stocks: list[dict], signals: dict, data: dict, last_ts) -> None:
    """在每檔加上 td_ago (最近一次台股常見起跌訊號是幾個交易日前，60 天內，否則 None) 與
    combo_tdm (今天是 Minervini 新訊號，且 16～30 個交易日前出現過台股常見起跌)。訊號都是去重後的第一天。"""
    lo, hi = COMBO_TDM
    for m in stocks:
        m["td_ago"], m["combo_tdm"] = None, False
        rows, df = signals.get(m["code"]), data.get(m["code"])
        if not rows or df is None or df.index[-1] != last_ts:
            continue
        idx, last = df.index, len(df.index) - 1
        lags = sorted(last - int(idx.searchsorted(d)) for d, sid, _ in rows if sid == "tw_down" and d <= last_ts)
        if lags and lags[0] <= 60:
            m["td_ago"] = lags[0]
        new_min = any(d == last_ts and sid == "minervini" for d, sid, _ in rows)
        m["combo_tdm"] = bool(new_min and any(lo <= x <= hi for x in lags))


def insti_json(it: dict | None, dates: list) -> dict | None:
    """近 N 日法人買賣超 (張)，給 K 線圖下方的表格用。"""
    if not it:
        return None
    lots = lambda v: [None if x is None else round(x / 1000) for x in v]  # noqa: E731
    return {"dates": [d.isoformat() for d in dates], "foreign": lots(it["foreign"]),
            "trust": lots(it["trust"]), "dealer": lots(it.get("dealer") or [None] * len(dates))}


DAILY_BARS = 250           # 日線約 1 年
WEEKLY_BARS = 156          # 週線約 3 年 (掃描下載的資料就是 3 年)


def _bars_ma(d: pd.DataFrame, mas: tuple, n_bars: int) -> tuple[list, dict, pd.Timestamp]:
    d = d.copy()
    for n in mas:
        d[f"ma{n}"] = d["Close"].rolling(n).mean()
    d = d.iloc[-n_bars:]
    t = [i.strftime("%Y-%m-%d") for i in d.index]
    r2 = lambda x: round(float(x), 2)  # noqa: E731
    bars = [[t[k], r2(r.Open), r2(r.High), r2(r.Low), r2(r.Close), int(r.Volume)] for k, r in enumerate(d.itertuples())]
    ma = {f"ma{n}": [[t[k], r2(x)] for k, x in enumerate(d[f"ma{n}"]) if pd.notna(x)] for n in mas}
    return bars, ma, d.index[0]


def weekly(df: pd.DataFrame) -> pd.DataFrame:
    """日K → 週K；每根週K的日期用「那週最後一個交易日」，網頁上和日線的日期對得起來。"""
    g = df.groupby(df.index.to_period("W-FRI"))
    w = pd.DataFrame({"Open": g["Open"].first(), "High": g["High"].max(), "Low": g["Low"].min(),
                      "Close": g["Close"].last(), "Volume": g["Volume"].sum()})
    w.index = pd.DatetimeIndex(g.apply(lambda x: x.index[-1]))
    return w


def chart_json(df: pd.DataFrame, sig: list | None = None, insti: dict | None = None, fund: dict | None = None) -> dict:
    bars, ma, d0 = _bars_ma(df, (10, 20, 50), DAILY_BARS)
    wbars, wma, w0 = _bars_ma(weekly(df), (10, 30, 40), WEEKLY_BARS)
    return {
        "bars": bars, "ma": ma,                                  # 日線 + MA10/20/50
        "w": {"bars": wbars, "ma": wma},                         # 週線 + 10/30/40 週均線
        # 歷史回放: 週線範圍內 (約 3 年) 出現過的策略訊號 [日期, 策略, 狀態]；日線只畫自己範圍內的
        "sig": [[x[0].strftime("%Y-%m-%d"), x[1], x[2]] for x in (sig or []) if x[0] >= min(d0, w0)],
        "insti": insti,       # 近 10 日法人買賣超 (張)；沒抓到是 null
        "fund": fund,         # 近 6 個月營收、近 4 季 EPS；沒有是 null
    }


INDEX_CLOSE: dict[str, pd.Series] = {}   # market_index() 順便留下指數收盤序列，給訊號成效算每天的大盤多空


def market_index(data: dict | None = None, uni: pd.DataFrame | None = None) -> dict:
    """加權指數 ^TWII、櫃買指數 ^TWOII 的位置 (相對 20/50/200 日線)。失敗回傳 {}，不影響掃描。"""
    out = {}
    INDEX_CLOSE.clear()
    try:
        if os.getenv("SKIP_TW_DATA") == "1":
            raise RuntimeError("測試模式略過下載")
        import yfinance as yf
        raw = yf.download(["^TWII", "^TWOII"], period="5y", group_by="ticker", auto_adjust=True, progress=False)
        for sym, name in (("^TWII", "加權"), ("^TWOII", "櫃買")):
            try:
                c = raw[sym]["Close"].dropna()
                if len(c) < 60:
                    continue
                INDEX_CLOSE[name] = c
                c = c.iloc[-260:]      # 卡片上的數字和以前一樣只看近 1 年
                ma = lambda n, k=0: float(c.iloc[len(c) - n - k:len(c) - k].mean())  # noqa: E731
                last = float(c.iloc[-1])
                out[name] = {
                    "date": str(c.index[-1].date()), "close": round(last, 2),
                    "chg": round(last / float(c.iloc[-2]) - 1, 4),
                    "d_ma20": round(last / ma(20) - 1, 4), "d_ma50": round(last / ma(50) - 1, 4),
                    "d_ma200": round(last / ma(200) - 1, 4) if len(c) >= 200 else None,
                    "ma20_up": bool(ma(20) > ma(20, 5)), "ma50_up": bool(ma(50) > ma(50, 5)),
                }
            except Exception as e:  # noqa: BLE001
                print(f"  [index] {sym} 失敗: {e}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"  [index] 指數下載失敗: {e}", flush=True)
    # 備援: Yahoo 沒有櫃買指數時，用上櫃股票自己算等權指數 (名稱標明「等權」)
    if "櫃買" not in out and data and uni is not None:
        try:
            codes = [c for c in uni.loc[uni["market"] == "TWO", "code"] if c in data]
            full = max(data.values(), key=len).index
            ret = pd.DataFrame({c: data[c]["Close"] for c in codes}).reindex(full).pct_change(fill_method=None).clip(-0.11, 0.11)
            INDEX_CLOSE["櫃買(等權)"] = 100 * (1 + ret.mean(axis=1, skipna=True).fillna(0)).cumprod()
            ret = ret.iloc[-260:]
            c = 100 * (1 + ret.mean(axis=1, skipna=True).fillna(0)).cumprod()
            ma = lambda n, k=0: float(c.iloc[len(c) - n - k:len(c) - k].mean())  # noqa: E731
            last = float(c.iloc[-1])
            out["櫃買(等權)"] = {"date": str(c.index[-1].date()), "close": round(last, 2), "chg": round(last / float(c.iloc[-2]) - 1, 4),
                               "d_ma20": round(last / ma(20) - 1, 4), "d_ma50": round(last / ma(50) - 1, 4), "d_ma200": None,
                               "ma20_up": bool(ma(20) > ma(20, 5)), "ma50_up": bool(ma(50) > ma(50, 5))}
        except Exception as e:  # noqa: BLE001
            print(f"  [index] 櫃買等權備援失敗: {e}", flush=True)
    print(f"  大盤指數: {list(out)}", flush=True)
    return out


EVENT_COLS = ["date", "code", "sid", "st", "up", "grade", "reg", "entry", "stop", "risk", "target", "rr",
              "d_ma20", "d_ma50", "d_ma200", "vol_x50", "d_hi20", "rs", "nf", "r5", "r10", "r20",
              "mfe", "mae", "exit", "sd", "td", "tgt", "rm"]


def write_events(path: str, events: list[dict], last_date: str) -> None:
    """訊號成效逐筆明細 → gzip CSV。檔案約 1～2 MB，為了不讓 repo 每天長大，只在沒有這個檔或星期五才重寫。"""
    try:
        weekday = dt.date.fromisoformat(last_date).weekday()
        if os.path.exists(path) and weekday != 4 and os.getenv("EVENTS_EXPORT") != "1":
            print(f"  訊號逐筆明細：今天不更新 (每週五更新，現有 {os.path.getsize(path) // 1024} KB)", flush=True)
            return
        df = pd.DataFrame([{k: e.get(k) for k in EVENT_COLS} for e in events], columns=EVENT_COLS)
        df["date"] = pd.to_datetime(df["date"]).dt.strftime("%Y-%m-%d")
        df.loc[~df["up"].astype(bool), "grade"] = None
        df["up"] = df["up"].astype(bool).astype(int)
        df.sort_values(["date", "code", "sid"], inplace=True)
        tmp = path + ".tmp"
        # mtime=0 讓內容沒變時檔案也一樣，git 就不會多一個版本
        import gzip
        with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
            gz.write(df.to_csv(index=False, float_format="%.6g").encode("utf-8"))
        os.replace(tmp, path)
        print(f"  訊號逐筆明細 {len(df)} 筆 ({df['date'].min()}～{df['date'].max()})，"
              f"{os.path.getsize(path) // 1024} KB → docs/data/outcome_events.csv.gz", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"::warning::訊號逐筆明細寫入失敗: {e}", flush=True)


def write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def rs_dist(data: dict) -> dict:
    """全市場 1M/3M/6M 漲幅的 0~100% 分位 (每 0.5% 一點)，給網頁「即時查詢」算 RS 百分位用，和 rs_table() 同一群股票。"""
    r = {"ret_1m": [], "ret_3m": [], "ret_6m": []}
    for df in data.values():
        c = df["Close"]
        if len(c) >= 127:
            r["ret_1m"].append(c.iloc[-1] / c.iloc[-22] - 1)
            r["ret_3m"].append(c.iloc[-1] / c.iloc[-64] - 1)
            r["ret_6m"].append(c.iloc[-1] / c.iloc[-127] - 1)
    out = {"n": len(r["ret_6m"])}
    for k, v in r.items():
        out[k] = [round(float(x), 4) for x in pd.Series(v).quantile([i / 200 for i in range(201)])] if v else []
    return out


MODULES = {"build_site": sys.modules[__name__], "breakout_scanner": bs, "tw_data": tw_data, "sectors": sectors,
           "replay": replay, "notify": notify, "picks": picks, "alerts": alerts, "outcomes": outcomes}


def versions() -> dict:
    """各個 .py 的版號；還沒標版號的檔顯示 —。"""
    return {k: getattr(m, "__version__", "—") for k, m in MODULES.items()}


def main() -> int:
    ver = versions()
    print(f"程式版本 {__version__}（" + "、".join(f"{k} {v}" for k, v in ver.items() if k != "build_site") + "）", flush=True)
    p, cfg = load_params()
    now = dt.datetime.now(TZ)

    print("取得股票清單…", flush=True)
    uni = bs.get_universe()
    print(f"  {len(uni)} 檔；下載日K…", flush=True)
    data = bs.download_history(uni)
    print(f"  有效 {len(data)} 檔", flush=True)
    if len(data) < MIN_VALID:
        print(f"::error::有效資料只有 {len(data)} 檔 (< {MIN_VALID})，可能被 Yahoo 限流，保留舊結果", flush=True)
        return 1

    # 資料日 = 「最多股票」的最後一根 K 棒日期 (不能用 max：少數幾檔先有新K棒會讓整份被誤標成新日期)
    from collections import Counter
    ends = Counter(df.index[-1].date() for df in data.values())
    newest = max(ends)
    last_bar, n_last = ends.most_common(1)[0]
    if newest != last_bar:
        print(f"::warning::只有 {ends[newest]} 檔有 {newest} 的K棒，多數 ({n_last} 檔) 停在 {last_bar}，以 {last_bar} 為資料日", flush=True)
    # 只保留最後一根到資料日的股票，避免同一份結果混到不同日期
    data = {c: (df[df.index.date <= last_bar] if df.index[-1].date() > last_bar else df) for c, df in data.items()}
    # 防呆: Yahoo 半夜常常暫時拿掉最新一天的K棒 (12/10、12/12 凌晨手動重掃都發生)，
    # 抓到的資料比網站上已有的還舊時，不覆蓋任何東西 (FORCE 也一樣)
    hdir0 = os.path.join(DATA, "history")
    have = sorted(f[:8] for f in os.listdir(hdir0) if f[:8].isdigit()) if os.path.isdir(hdir0) else []
    if have and last_bar.strftime("%Y%m%d") < have[-1] and os.getenv("ALLOW_OLDER") != "1":
        print(f"::warning::這次抓到的資料只到 {last_bar}，比網站上已有的 {have[-1]} 還舊 (Yahoo 暫時缺資料)，"
              f"不覆蓋，請晚點再重新掃描。", flush=True)
        return 0
    if last_bar != now.date() and os.getenv("FORCE") != "1":
        print(f"最新K棒是 {last_bar}，今天 {now.date()} 非交易日或資料未更新，略過。", flush=True)
        return 0

    diag: dict = {}
    res = bs.scan(uni, data, p, account=1e9, risk=0.01, diag=diag)   # 張數改在網頁端依個人資金計算
    funnel = [{"stage": k, "dropped": diag.get(k, 0)} for k in bs.STAGES]
    print("資料修正:", bs.DATA_QUALITY, flush=True)
    print("篩選漏斗:", ", ".join(f"{f['stage']} -{f['dropped']}" for f in funnel), flush=True)
    res = res.drop(columns=[c for c in ("張", "shares") if c in res.columns], errors="ignore")
    rows = [] if res.empty else res.astype(object).where(res.notna(), None).to_dict("records")

    # --- 給網頁即時篩選用: 所有「基本流動性」股票的指標 (欄位式存放以縮小檔案) ---
    rs = bs.rs_table(data)
    info = uni.set_index("code")
    stocks = []
    for code, df in data.items():
        m = bs.metrics(df, p)
        if m is None or m["close"] < FLOOR_PRICE or m["turnover20"] < FLOOR_TURNOVER:
            continue
        m.update(bs.extra_metrics(df))
        m["rs"] = round(float(rs.loc[code].max()), 4) if code in rs.index else 0.0
        m["code"] = code
        m["name"] = str(info.loc[code, "name"]) if code in info.index else ""
        m["industry"] = str(info.loc[code, "industry"]) if code in info.index else ""
        m["market"] = str(info.loc[code, "market"]) if code in info.index else ""
        stocks.append(m)
    # --- 籌碼與營收 (best-effort) ---
    if os.getenv("SKIP_TW_DATA") != "1":
        ref = max(data.values(), key=len)
        dates = [d.date() for d in ref.index[-INSTI_DAYS:]]
        insti = tw_data.institutional(dates)
        try:
            margin, margin_date = tw_data.margin(dates)
        except Exception as e:  # noqa: BLE001
            margin, margin_date = {}, {}
            tw_data.STATUS["margin"] = f"失敗: {str(e)[:100]}"
            print(f"::warning::融資餘額失敗: {e}", flush=True)
        rev = tw_data.monthly_revenue()
        eps = tw_data.eps_latest()
        try:
            fund = tw_data.update_fundamentals(os.path.join(DATA, "fundamentals.json"), rev, eps,
                                               dict(zip(uni["code"], uni["market"])), now.date())
        except Exception as e:  # noqa: BLE001
            fund = {}
            tw_data.STATUS["fund"] = f"失敗: {str(e)[:100]}"
            print(f"::warning::歷史營收/EPS 失敗: {e}", flush=True)
    else:
        dates, insti, rev, eps, fund = [], {}, {}, {}, {}
        margin, margin_date = {}, {}
        tw_data.STATUS.update(institutional="略過", revenue="略過", eps="略過", fund="略過", margin="略過")
    acfg = alerts.cfg_of(cfg)
    ocfg = outcomes.cfg_of(cfg)
    for m in stocks:
        it = insti.get(m["code"])
        shares20 = m["turnover20"] / m["close"] if m["close"] else 0      # 20 日均量 (股)
        if it:
            t5, f5 = it["trust"][-STRAT_DAYS:], it["foreign"][-STRAT_DAYS:]
            tr = [x for x in t5 if x is not None]
            m["trust_streak"] = tw_data.streak(t5)
            m["trust_lots"] = round((it["trust"][-1] or 0) / 1000)        # 今日投信買賣超 (張)
            m["trust5_pct"] = round(sum(tr) / (shares20 * len(tr)), 4) if tr and shares20 else None
            m["foreign_streak"] = tw_data.streak(f5)
            m["foreign_lots"] = round((it["foreign"][-1] or 0) / 1000)
            m["trust_days"] = tw_data.streak(it["trust"])              # 連買(+)/連賣(-)天數，看近 INSTI_DAYS 天
            m["foreign_days"] = tw_data.streak(it["foreign"])
        else:
            m["trust_streak"] = m["trust_lots"] = m["trust5_pct"] = m["foreign_streak"] = m["foreign_lots"] = None
            m["trust_days"] = m["foreign_days"] = None
        # 融資單日暴增、跳空/漲停追價警示 (scanner/alerts.py)
        m.update(alerts.margin_flags(margin.get(m["code"]), m["close"], m["turnover20"], acfg))
        try:
            m.update(alerts.price_flags(data[m["code"]], acfg["gap_max"]))
        except Exception:  # noqa: BLE001  個股資料異常時不影響整體掃描
            m.update(gap=None, lu=0, lu_prev=False, nochase=None)
        m["lag_of"] = None
        # 第一目標用的前波高低點、放量突破、A/B/C 分級 (scanner/outcomes.py)
        try:
            m.update(outcomes.stock_extra(data[m["code"]], ocfg))
        except Exception:  # noqa: BLE001
            m.update(d_hi20=None, res=[], sup=[])
        m["grade"] = outcomes.grade(m, outcomes.insti_ok(m["trust_days"], m["foreign_days"], ocfg["grade"]["insti_days"]),
                                    ocfg["grade"])
        rv = rev.get(m["code"], {})
        m["rev_yoy"], m["rev_mom"] = rv.get("rev_yoy"), rv.get("rev_mom")
        m["rev_cum_yoy"] = rv.get("rev_cum_yoy")                          # 今年累計營收年增 %
        ep = eps.get(m["code"], {})
        m["eps"], m["eps_q"] = ep.get("eps"), ep.get("eps_q")            # 最新一季財報 EPS (年初累計) 與期別
    rev_month = next((v["rev_month"] for v in rev.values() if v.get("rev_month")), None)

    sector_list = sectors.sector_stats(stocks, data, cfg.get("themes"))
    print(f"  類股/族群 {len(sector_list)} 個", flush=True)
    # 同族群落後股: 族群裡好幾檔大漲、這幾檔還沒跟上 (best-effort)
    try:
        laggards = sectors.laggards(stocks, data, cfg.get("themes"), cfg.get("laggards"))
        print(f"  落後股 {sum(len(g['lag']) for g in laggards['groups'])} 檔，"
              f"熱門族群: {'、'.join(g['name'] for g in laggards['groups']) or '無'}", flush=True)
    except Exception as e:  # noqa: BLE001
        laggards = {}
        print(f"::warning::落後股計算失敗: {e}", flush=True)

    cols = list(stocks[0].keys()) if stocks else []
    print(f"  網頁可篩選股票 {len(stocks)} 檔", flush=True)

    # --- 歷史回放: 用預設參數把每天的策略訊號重算一遍 (best-effort，失敗不影響掃描) ---
    rp = {"signals": {}, "today": {}}
    replay_info = {"ok": False}
    if os.getenv("SKIP_REPLAY") != "1":
        try:
            t0 = dt.datetime.now()
            rp = replay.replay_all(data, asdict(p), events=None if os.getenv("SKIP_OUTCOMES") == "1" else ocfg)
            n = sum(len(v) for v in rp["signals"].values())
            first = min((x[0] for v in rp["signals"].values() for x in v), default=None)
            replay_info = {"ok": True, "signals": n, "stocks": len(rp["signals"]),
                           "from": first.strftime("%Y-%m-%d") if first is not None else None,
                           "dedup_days": replay.DEDUP_DAYS, "seconds": round((dt.datetime.now() - t0).total_seconds())}
            print(f"  歷史回放 {n} 筆訊號 ({replay_info['seconds']} 秒)", flush=True)
        except Exception as e:  # noqa: BLE001
            replay_info = {"ok": False, "error": str(e)[:200]}
            print(f"::warning::歷史回放失敗: {e}", flush=True)

    # --- 跨天組合標記 (起跌 16～30 天後出現 Minervini)；放在 cols 之後補欄位 ---
    try:
        combo_marks(stocks, rp.get("signals", {}), data, pd.Timestamp(last_bar))
        for k in ("td_ago", "combo_tdm"):
            if k not in cols:
                cols.append(k)
        print(f"  組合標記 起跌後Minervini {sum(1 for m in stocks if m['combo_tdm'])} 檔", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"::warning::組合標記計算失敗: {e}", flush=True)

    # --- 訊號成效: 每筆歷史訊號之後 5/10/20 日的表現、2R、大盤、分級 (best-effort，寫到 docs/data/outcomes.json) ---
    market = market_index(data, uni)
    outcome_info = {"ok": False}
    if rp.get("events"):
        try:
            names = {m["code"]: [m["name"], m["industry"]] for m in stocks}
            evs = rp.pop("events")
            oc = outcomes.finalize(evs, data, INDEX_CLOSE, ocfg, names, insti, dates)
            oc["index"] = list(INDEX_CLOSE)
            write_json(os.path.join(DATA, "outcomes.json"), oc)
            write_events(os.path.join(DATA, "outcome_events.csv.gz"), evs, oc["date"])
            s_all = oc["summary"]["periods"]["all"]
            outcome_info = {"ok": True, "n": oc["summary"]["n"], "from": oc["summary"]["from"], "regime": oc["regime_today"]}
            up, dn = s_all.get("_up", {}).get("all") or {}, s_all.get("_down", {}).get("all") or {}
            pct = lambda v: "—" if v is None else f"{v * 100:.0f}%"  # noqa: E731
            print(f"  訊號成效 {outcome_info['n']} 筆 ({outcome_info['from']} 起)：起漲 20 日勝率 {pct(up.get('win20'))}、"
                  f"停損率 {pct(up.get('stop'))}；起跌 20 日勝率 {pct(dn.get('win20'))}；"
                  f"今天大盤 {({'bull': '多頭', 'neutral': '盤整', 'bear': '空頭'}).get(outcome_info['regime'], '—')}；指數 {oc['index']}", flush=True)
        except Exception as e:  # noqa: BLE001
            outcome_info = {"ok": False, "error": str(e)[:200]}
            print(f"::warning::訊號成效計算失敗: {e}", flush=True)
    elif replay_info.get("ok"):
        print("::warning::訊號成效沒有資料 (歷史回放沒有產生事件)", flush=True)

    # --- 類股輪動 (相對強弱輪動圖、廣度、成交值占比、訊號數近 20 日走勢；best-effort) ---
    try:
        rotation = sectors.rotation_stats(stocks, data, cfg.get("themes"), rp.get("signals"), replay.STRATEGY_DIR,
                                          insti, dates)
        print(f"  類股輪動 {len(rotation.get('groups', []))} 個族群", flush=True)
    except Exception as e:  # noqa: BLE001
        rotation = {}
        print(f"::warning::類股輪動計算失敗: {e}", flush=True)

    # --- 漲停打底突破出場提醒: 近期訊號假設收盤買進，照新出場規則算到今天 (best-effort) ---
    lb_holds = []
    if rp.get("signals"):
        try:
            lb_holds = replay.lubase_holds(data, rp["signals"], pd.Timestamp(last_bar),
                                           {m["code"]: [m["name"], m["industry"]] for m in stocks})
            print(f"  漲停打底出場提醒: 持有 {sum(not x['exit'] for x in lb_holds)} 檔、今天出場 "
                  f"{sum(bool(x['exit']) for x in lb_holds)} 檔；蓄勢名單 {len(notify.lb_watch(stocks))} 檔", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"::warning::漲停打底出場提醒計算失敗: {e}", flush=True)

    # --- 今日精選: 策略訊號 + 類股輪動 + RS + 籌碼 + 停損風險的綜合分數 (best-effort) ---
    try:
        top = picks.daily_picks(stocks, rp.get("today", {}), rotation, {**cfg.get("picks", {}), "vol_mult": p.vol_mult})
        print(f"  今日精選 {len(top)} 檔: " + "、".join(f"{x['code']}({x['score']})" for x in top), flush=True)
    except Exception as e:  # noqa: BLE001
        top = []
        print(f"::warning::今日精選計算失敗: {e}", flush=True)

    day = last_bar.strftime("%Y%m%d")
    payload = {
        "date": last_bar.isoformat(),
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "version": __version__, "versions": ver,
        "universe": len(uni), "valid": len(data),
        "params": asdict(p),
        "funnel": funnel,
        "market": market,
        "outcomes": outcome_info,
        "outcome_cfg": {"rr_min": ocfg["rr_min"], "min_gap": ocfg["min_gap"], "grade": ocfg["grade"]},
        "sectors": sector_list,
        "sector_dates": sectors.sector_dates(data),
        "rotation": rotation,
        "picks": top,
        "laggards": laggards,
        "lb_holds": lb_holds,
        "lb_exit": bs.LB_EXIT,
        "alerts": acfg,
        "tw_data": {**tw_data.STATUS, "rev_month": rev_month, "insti_days": STRAT_DAYS, "insti_chart_days": INSTI_DAYS,
                    "margin_date": margin_date},
        "data_quality": dict(bs.DATA_QUALITY),
        "depth_samples": diag.get("_depth_samples", []),
        "rows": rows,
        "replay": replay_info,
        "replay_today": rp.get("today", {}),
        "stock_cols": cols,
        "stocks": [[m[c] for c in cols] for m in stocks],
        "rs_dist": rs_dist(data),
    }
    write_json(os.path.join(DATA, "history", f"{day}.json"), payload)
    write_json(os.path.join(DATA, "latest.json"), payload)

    # 日K圖: 每天覆蓋
    # K 線圖: 網頁上所有可篩選的股票都產生，寫到 CHART_DIR (不進 main 分支)，
    # 由 workflow 推到獨立的 charts 分支 (每天覆蓋、不留歷史)，網頁從 raw.githubusercontent.com 讀取。
    shutil.rmtree(os.path.join(DATA, "charts"), ignore_errors=True)    # 舊版放在 docs 的圖一併清掉
    shutil.rmtree(CHART_DIR, ignore_errors=True)
    os.makedirs(CHART_DIR, exist_ok=True)
    chart_codes = {m["code"] for m in stocks} | {r["code"] for r in rows}
    # 今天成立的訊號一定標在圖上 (去重會把「連續好幾天都成立」的後面幾天拿掉)
    last_ts = pd.Timestamp(last_bar)
    for sid, codes in rp.get("today", {}).items():
        for c in codes:
            lst = rp["signals"].setdefault(c, [])
            if not any(x[0] == last_ts and x[1] == sid for x in lst):
                lst.append((last_ts, sid, "CONT"))      # CONT = 延續中的訊號 (前幾天已出現過)
    for code in chart_codes:
        write_json(os.path.join(CHART_DIR, f"{code}.json"),
                   chart_json(data[code], rp["signals"].get(code), insti_json(insti.get(code), dates), fund.get(code)))
    write_json(os.path.join(CHART_DIR, "_meta.json"), {"date": last_bar.isoformat(), "count": len(chart_codes)})
    print(f"  K線圖 {len(chart_codes)} 檔 → {CHART_DIR}", flush=True)
    if rp["signals"]:   # 完整訊號清單 (3 年) 給之後的成效統計用
        write_json(os.path.join(CHART_DIR, "_signals.json"), {
            "date": last_bar.isoformat(), "dedup_days": replay.DEDUP_DAYS, "defaults": replay.DEFAULTS,
            "signals": {c: [[x[0].strftime("%Y-%m-%d"), x[1], x[2]] for x in v if x[2] != "CONT"] for c, v in rp["signals"].items()}})

    # 歷史清單 + 清除過舊
    hdir = os.path.join(DATA, "history")
    files = sorted(f for f in os.listdir(hdir) if f.endswith(".json"))
    keep = int(cfg.get("keep_history_days", 120))
    for f in files[:-keep]:
        os.remove(os.path.join(hdir, f))
    files = files[-keep:]
    # 超過 FULL_DAYS 天的歷史只留預設結果，拿掉全部股票的指標以控制 repo 大小
    for f in files[:-FULL_DAYS]:
        fp = os.path.join(hdir, f)
        with open(fp, encoding="utf-8") as fh:
            j = json.load(fh)
        if "stocks" in j:
            j.pop("stocks"); j.pop("stock_cols", None); j.pop("rotation", None); j.pop("laggards", None); j.pop("lb_holds", None)
            for g in j.get("sectors", []):
                g.pop("series", None)
            write_json(fp, j)
    idx = []
    for f in reversed(files):
        with open(os.path.join(hdir, f), encoding="utf-8") as fh:
            j = json.load(fh)
        idx.append({"date": j["date"], "file": f,
                    "triggered": sum(r["status"] == "TRIGGERED" for r in j["rows"]),
                    "watch": sum(r["status"] == "WATCH" for r in j["rows"])})
    write_json(os.path.join(DATA, "index.json"), idx)

    t = sum(r["status"] == "TRIGGERED" for r in rows)
    print(f"完成 {last_bar}: 突破 {t} 檔、觀察 {len(rows) - t} 檔", flush=True)
    # 手機推播: 今天各策略訊號 + 進場/停損/張數 (Telegram)
    try:
        ncfg = {**cfg.get("notify", {}), "vol_mult": p.vol_mult, "alerts": acfg, "margin_date": margin_date}
        msg = notify.build_message(last_bar.isoformat(), rp.get("today", {}), stocks, payload["market"], ncfg, top, laggards,
                                   lb_holds)
        if os.getenv("NOTIFY_PREVIEW"):
            print(msg)
        notify.send(msg)
    except Exception as e:  # noqa: BLE001
        print(f"::warning::推播訊息產生失敗: {e}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

