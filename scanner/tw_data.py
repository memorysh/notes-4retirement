"""
台股籌碼與營收資料 (best-effort：任何來源失敗都只記錄，不中斷掃描)

  institutional(dates) → {code: {"trust": [近N日投信買賣超(股)...], "foreign": [...], "dealer": [...]}}
  monthly_revenue()    → {code: {"rev_yoy": %, "rev_mom": %, "rev_cum_yoy": %, "rev_month": "11510"}}
  eps_latest()         → {code: {"eps": 元, "eps_q": "115Q3"}}  最新一季財報的基本每股盈餘 (年初累計)
  margin(dates)        → {code: (融資前日餘額, 融資今日餘額)} 張，和 {"TW": 資料日, "TWO": 資料日}
  update_fundamentals(...) → 近 6 個月營收、近 4 季單季 EPS (存在 docs/data/fundamentals.json 往後累積，
                         缺的月份/季別從公開資訊觀測站補抓)

來源:
  上市 投信/外資  TWSE T86          https://www.twse.com.tw/rwd/zh/fund/T86
  上櫃 投信/外資  TPEx 三大法人日報  https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade
  上市 月營收     TWSE OpenAPI       https://openapi.twse.com.tw/v1/opendata/t187ap05_L
  上櫃 月營收     TPEx OpenAPI       https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O
  上市 EPS        TWSE OpenAPI       https://openapi.twse.com.tw/v1/opendata/t187ap14_L  (各產業EPS統計資訊)
  上櫃 EPS        TPEx OpenAPI       https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap14_O
  上市 融資餘額   TWSE MI_MARGN      https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN  (約 21:30 公布)
  上櫃 融資餘額   TPEx 融資融券餘額  https://www.tpex.org.tw/www/zh-tw/margin/balance
                  備援 TPEx OpenAPI  https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance
  歷史月營收      公開資訊觀測站     /nas/t21/{sii|otc}/t21sc03_{民國年}_{月}_0.html  (全市場彙總表)
  歷史財報 EPS    公開資訊觀測站     /mops/web/ajax_t163sb04  (綜合損益表彙總表，EPS 為年初累計)
欄位一律用名稱關鍵字找，避免交易所改欄位順序就壞掉。
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (tw-breakout scanner; +https://github.com)"}
STATUS: dict = {"institutional": "未執行", "revenue": "未執行", "eps": "未執行", "fund": "未執行", "margin": "未執行"}


def _log(msg: str) -> None:
    print(f"  [tw_data] {msg}", file=sys.stderr, flush=True)


def _num(x) -> float | None:
    if x is None:
        return None
    s = str(x).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _find(fields: list[str], *must: str, avoid: str | None = None) -> int | None:
    for i, f in enumerate(fields):
        if all(m in f for m in must) and (avoid is None or avoid not in f):
            return i
    return None


def _table(j: dict) -> tuple[list[str], list[list]]:
    """從交易所 JSON 找出 (欄位, 資料列)。TWSE: fields/data；TPEx 新版: tables[0]."""
    if isinstance(j, dict):
        if "fields" in j and "data" in j:
            return j["fields"], j["data"]
        for t in j.get("tables", []) or []:
            if t.get("fields") and t.get("data"):
                return t["fields"], t["data"]
    return [], []


def _parse_insti(fields, rows) -> dict:
    """回傳 {代號: (投信, 外資, 自營商)} 買賣超股數；自營商找不到就是 None。"""
    ic = _find(fields, "代號")
    it = _find(fields, "投信", "買賣超")
    ifo = _find(fields, "外陸資", "買賣超") or _find(fields, "外資", "買賣超", avoid="自營商買")
    # 自營商合計: 欄名剛好是「自營商買賣超股數」；沒有合計欄就用 自行買賣 + 避險 相加
    idl = next((k for k, f in enumerate(fields) if re.sub(r"\s", "", f) == "自營商買賣超股數"), None)
    ids = [k for k, f in enumerate(fields) if "自營商" in f and "買賣超" in f and ("自行" in f or "避險" in f)]
    out = {}
    if ic is None or it is None:
        return out
    for r in rows:
        code = str(r[ic]).strip()
        if re.fullmatch(r"[1-9]\d{3}", code):
            if idl is not None:
                dl = _num(r[idl])
            elif len(ids) == 2:
                a, b = _num(r[ids[0]]), _num(r[ids[1]])
                dl = None if a is None and b is None else (a or 0) + (b or 0)
            else:
                dl = None
            out[code] = (_num(r[it]) or 0.0, _num(r[ifo]) if ifo is not None else None, dl)
    return out


def _twse_day(d: dt.date) -> dict:
    r = requests.get("https://www.twse.com.tw/rwd/zh/fund/T86",
                     params={"date": d.strftime("%Y%m%d"), "selectType": "ALLBUT0999", "response": "json"},
                     headers=UA, timeout=30)
    return _parse_insti(*_table(r.json()))


TPEX_URL = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
TPEX_OPENAPI = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"


def _roc(d: dt.date, sep: str = "/") -> str:
    return f"{d.year - 1911}{sep}{d.month:02d}{sep}{d.day:02d}"


def _date_ok(s, d: dt.date) -> bool:
    """回應裡的日期 (西元或民國、任何分隔符) 是否就是要的那天；沒有日期欄位就當作是。"""
    digits = re.sub(r"\D", "", str(s or ""))
    return not digits or digits in (d.strftime("%Y%m%d"), _roc(d, ""))


def _parse_tpex_positional(rows) -> dict:
    """櫃買 insti/dailyTrade 的欄名每組都叫「買進股數/賣出股數/買賣超股數」，只能依位置讀。
    官方順序 (data.gov.tw 資料集 11856):
      0 代號, 1 名稱, 2-4 外資及陸資(不含外資自營商), 5-7 外資自營商, 8-10 外資及陸資合計,
      11-13 投信, 14-16 自營商(自行買賣), 17-19 自營商(避險), 20-22 自營商合計, 23 三大法人合計
    用「外資(不含自營商) + 投信 + 自營商 = 三大法人合計」逐列檢查，順序一變就報錯。"""
    out, ok, bad = {}, 0, 0
    for r in rows:
        if len(r) < 24:
            continue
        code = str(r[0]).strip()
        if not re.fullmatch(r"[1-9]\d{3}", code):
            continue
        f, t, dl, tot = _num(r[4]), _num(r[13]), _num(r[22]), _num(r[23])
        if None not in (f, t, dl, tot):
            if abs(f + t + dl - tot) <= 1:
                ok += 1
            else:
                bad += 1
        out[code] = (t or 0.0, f, dl)
    if ok + bad and bad > 0.1 * (ok + bad):
        raise ValueError(f"櫃買法人欄位順序可能改了 (加總不符 {bad}/{ok + bad} 列)")
    return out


def _tpex_day(d: dt.date) -> dict:
    """依序試 POST/GET、西元/民國日期，拿到「那一天」且有資料就停。"""
    tries = [("post", d.strftime("%Y/%m/%d")), ("post", _roc(d)), ("get", d.strftime("%Y/%m/%d")), ("get", _roc(d))]
    errs = []
    for method, ds in tries:
        try:
            q = {"type": "Daily", "sect": "EW", "date": ds, "response": "json"}
            r = (requests.post(TPEX_URL, data=q, headers=UA, timeout=30) if method == "post"
                 else requests.get(TPEX_URL, params=q, headers=UA, timeout=30))
            j = r.json()
            tbl = next((t for t in (j.get("tables") or []) if t.get("data")), None) if isinstance(j, dict) else None
            if not tbl:
                errs.append(f"{method} {ds}: 空表")
                continue
            if not _date_ok(tbl.get("date") or j.get("date"), d):
                errs.append(f"{method} {ds}: 回傳日期 {tbl.get('date') or j.get('date')} 不符")
                continue
            out = _parse_insti(tbl.get("fields") or [], tbl["data"]) or _parse_tpex_positional(tbl["data"])
            if out:
                return out
            errs.append(f"{method} {ds}: 解析不到 (欄位 {(tbl.get('fields') or [])[:5]}…，每列 {len(tbl['data'][0])} 欄)")
        except Exception as e:  # noqa: BLE001
            errs.append(f"{method} {ds}: {e}")
        time.sleep(1)
    raise RuntimeError("；".join(errs) or "沒有資料")


def _tpex_latest() -> tuple[str, dict]:
    """備援: 櫃買 OpenAPI，只有最新一個交易日，欄位名稱用關鍵字找 (中英文都試)。"""
    rows = requests.get(TPEX_OPENAPI, headers=UA, timeout=60).json()
    keys = list(rows[0].keys())
    has = lambda k, words: any(w.lower() in k.lower() for w in words)  # noqa: E731
    net = ["買賣超", "Difference", "NetBuy", "Net"]
    kc = next(k for k in keys if has(k, ["代號", "Code"]))
    kd = next((k for k in keys if has(k, ["日期", "Date"])), None)
    kt = next(k for k in keys if has(k, ["投信", "InvestmentTrust", "Investment Trust"]) and has(k, net))
    fk = [k for k in keys if has(k, ["外資", "Foreign"]) and has(k, net)]
    kf = next((k for k in fk if has(k, ["不含", "excluded", "Excluding"])), None) or \
        next((k for k in fk if not has(k, ["自營", "Dealer"])), None)
    dk = [k for k in keys if has(k, ["自營", "Dealer"]) and has(k, net) and not has(k, ["外資", "Foreign"])]
    kd2 = next((k for k in dk if has(k, ["合計", "Total"])), None) or (dk[0] if len(dk) == 1 else None)
    out = {}
    for r in rows:
        code = str(r.get(kc, "")).strip()
        if re.fullmatch(r"[1-9]\d{3}", code):
            out[code] = (_num(r.get(kt)) or 0.0, _num(r.get(kf)) if kf else None, _num(r.get(kd2)) if kd2 else None)
    return (str(rows[0].get(kd, "")) if kd else ""), out


def institutional(dates: list[dt.date]) -> dict:
    """dates: 由舊到新的交易日。回傳每檔股票在這些日子的投信/外資買賣超(股)。"""
    days: list[dict] = []
    ok_twse = ok_tpex = 0
    tpex_missing_last = False
    for i, d in enumerate(dates):
        merged: dict = {}
        for name, fn in (("TWSE", _twse_day), ("TPEx", _tpex_day)):
            try:
                part = fn(d)
                merged.update(part)
                if part:
                    ok_twse += name == "TWSE"
                    ok_tpex += name == "TPEx"
                else:
                    _log(f"{name} {d} 沒有資料")
                    tpex_missing_last |= name == "TPEx" and i == len(dates) - 1
            except Exception as e:  # noqa: BLE001
                _log(f"{name} {d} 失敗: {e}")
                tpex_missing_last |= name == "TPEx" and i == len(dates) - 1
            time.sleep(2.5)                                  # TWSE 有頻率限制
        days.append(merged)
    note = ""
    if tpex_missing_last and dates:                          # 最新一天上櫃沒抓到 → 用 OpenAPI 補
        try:
            ddate, part = _tpex_latest()
            if part and _date_ok(ddate, dates[-1]):
                days[-1].update(part)
                ok_tpex += 1
                note = "（最新一天由 OpenAPI 補）"
                _log(f"TPEx OpenAPI 補上 {dates[-1]}：{len(part)} 檔")
            else:
                _log(f"TPEx OpenAPI 日期 {ddate} 不是 {dates[-1]}，不採用")
        except Exception as e:  # noqa: BLE001
            _log(f"TPEx OpenAPI 失敗: {e}")
    STATUS["institutional"] = f"上市 {ok_twse}/{len(dates)} 天、上櫃 {ok_tpex}/{len(dates)} 天{note}"
    _log("法人資料 " + STATUS["institutional"])
    codes = set().union(*days) if days else set()
    out = {}
    for code in codes:
        v = [day.get(code, (None, None, None)) for day in days]
        out[code] = {"trust": [x[0] for x in v], "foreign": [x[1] for x in v], "dealer": [x[2] for x in v]}
    return out


def streak(vals: list) -> int:
    """從最新一天往回數連續買超(正)或賣超(負)的天數；缺資料就停。"""
    n = 0
    for x in reversed(vals):
        if x is None or x == 0:
            break
        if n == 0:
            n = 1 if x > 0 else -1
        elif (x > 0) == (n > 0):
            n += 1 if n > 0 else -1
        else:
            break
    return n


# ======================================================================
# 融資餘額 (融資單日暴增警示用)
# 證交所約 21:30 才公布當天的融資融券，18:30 掃描時通常只拿得到前一個交易日，
# 所以從最新一天往回試 3 天，用拿得到的最新一天，資料日另外記下來 (網頁和推播會標出日期)。
# 欄名兩家交易所都有重複 (融資、融券都叫「買進/賣出/前日餘額…」)，所以不靠欄名，
# 用恆等式「今日餘額 = 前日餘額 + 買進 − 賣出 − 現金償還」找出融資那 5 欄:
#   證交所 MI_MARGN: 代號, 名稱, 買進, 賣出, 現金償還, 前日餘額, 今日餘額, 限額, (融券…)
#   櫃買中心:        代號, 名稱, 前資餘額, 資買, 資賣, 現償, 資餘額, …
# 兩種排列都試，逐列驗算，九成五以上的列對得起來才採用；單位兩家都是「張」。
# ======================================================================
TWSE_MARGIN = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
TPEX_MARGIN = "https://www.tpex.org.tw/www/zh-tw/margin/balance"
TPEX_MARGIN_OPENAPI = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance"
_MARGIN_LAYOUTS = {"買賣償前今": (3, 4, 0, 1, 2), "前買賣償今": (0, 4, 1, 2, 3)}   # (前日, 今日, 買進, 賣出, 償還) 的相對位置


def _code_first(r: dict) -> list:
    """OpenAPI 物件列: 把「代號」欄移到第一欄 (有些欄位順序是日期在前)。"""
    vals = list(r.values())
    k = next((i for i, (key, v) in enumerate(r.items())
              if ("code" in key.lower() or "代號" in key) and re.fullmatch(r"[1-9]\d{3}", str(v).strip())), None)
    return vals if k is None else [vals[k]] + vals[:k] + vals[k + 1:]


def _code_rows(j) -> list[list]:
    """在交易所回應裡找「代號在第一欄」最多列的那張表 (TWSE tables[*].data、TPEx tables、OpenAPI 物件陣列都可)。"""
    cands = []

    def walk(x):
        if isinstance(x, list) and x:
            if all(isinstance(r, list) for r in x[:5]):
                cands.append(x)
            elif all(isinstance(r, dict) for r in x[:5]):
                cands.append([_code_first(r) for r in x])
                for y in x:          # TWSE/TPEx 的 tables 也是物件陣列，表格在 data 裡面
                    walk(y)
            else:
                for y in x:
                    walk(y)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
    walk(j)
    best = []
    for t in cands:
        rows = [r for r in t if r and re.fullmatch(r"[1-9]\d{3}", str(r[0]).strip())]
        if len(rows) > len(best):
            best = rows
    return best


def _parse_margin(rows: list[list]) -> dict:
    """回傳 {代號: (前日餘額, 今日餘額)}；找不到能驗算的欄位就丟 ValueError。"""
    if not rows:
        return {}
    width = min(len(r) for r in rows[:50])
    nums = [[_num(x) for x in r] for r in rows]
    for k in range(1, width - 4):
        for name, (ip, it, ib, isl, ic) in _MARGIN_LAYOUTS.items():
            ok = bad = active = 0
            for v in nums:
                xs = [v[k + ip], v[k + it], v[k + ib], v[k + isl], v[k + ic]]
                if None in xs:
                    continue
                prev, bal, buy, sell, cash = xs
                if abs(prev + buy - sell - cash - bal) <= 1:
                    ok += 1
                    active += (buy + sell + cash) > 0
                else:
                    bad += 1
            if ok >= 20 and active >= 0.1 * ok and bad <= 0.05 * (ok + bad):
                out = {}
                for r, v in zip(rows, nums):
                    if v[k + ip] is not None and v[k + it] is not None:
                        out[str(r[0]).strip()] = (v[k + ip], v[k + it])
                return out
    raise ValueError(f"找不到融資欄位 (每列 {width} 欄，第一列 {rows[0][:8]})")


def _resp_date(j) -> str:
    if isinstance(j, dict):
        for t in j.get("tables") or []:
            if isinstance(t, dict) and t.get("date"):
                return str(t["date"])
        return str(j.get("date") or "")
    if isinstance(j, list) and j and isinstance(j[0], dict):
        k = next((k for k in j[0] if "date" in k.lower() or "日期" in k), None)
        return str(j[0].get(k, "")) if k else ""
    return ""


def _twse_margin_day(d: dt.date) -> dict:
    r = requests.get(TWSE_MARGIN, params={"date": d.strftime("%Y%m%d"), "selectType": "STOCK", "response": "json"},
                     headers=UA, timeout=30)
    j = r.json()
    rows = _code_rows(j)
    if not rows:
        raise RuntimeError(f"沒有資料 ({str(j.get('stat', ''))[:30] if isinstance(j, dict) else '?'})")
    if not _date_ok(_resp_date(j), d):
        raise RuntimeError(f"回傳日期 {_resp_date(j)} 不符")
    return _parse_margin(rows)


def _tpex_margin_day(d: dt.date) -> dict:
    errs = []
    for method, ds in (("post", d.strftime("%Y/%m/%d")), ("post", _roc(d)), ("get", d.strftime("%Y/%m/%d")), ("get", _roc(d))):
        try:
            q = {"date": ds, "response": "json"}
            r = (requests.post(TPEX_MARGIN, data=q, headers=UA, timeout=30) if method == "post"
                 else requests.get(TPEX_MARGIN, params=q, headers=UA, timeout=30))
            j = r.json()
            rows = _code_rows(j)
            if not rows:
                errs.append(f"{method} {ds}: 空表")
            elif not _date_ok(_resp_date(j), d):
                errs.append(f"{method} {ds}: 回傳日期 {_resp_date(j)} 不符")
            else:
                return _parse_margin(rows)
        except requests.RequestException:
            raise                    # 連不上就不用再換參數試
        except Exception as e:  # noqa: BLE001
            errs.append(f"{method} {ds}: {str(e)[:120]}")
        time.sleep(1)
    raise RuntimeError("；".join(errs))


def _tpex_margin_openapi(d: dt.date) -> dict:
    """備援: 櫃買 OpenAPI 只有最新一天，日期一定要對得上才用。"""
    j = requests.get(TPEX_MARGIN_OPENAPI, headers=UA, timeout=60).json()
    ds = _resp_date(j)
    if not ds or not _date_ok(ds, d):
        raise RuntimeError(f"OpenAPI 日期 {ds or '?'} 不是 {d}")
    return _parse_margin(_code_rows(j))


def margin(dates: list[dt.date]) -> tuple[dict, dict]:
    """dates: 由舊到新的交易日。回傳 ({代號: (前日餘額, 今日餘額)}, {"TW": "YYYY-MM-DD", "TWO": ...})。"""
    out: dict = {}
    used: dict = {}
    notes = []
    for mkt, label, fns in (("TW", "上市", (_twse_margin_day,)), ("TWO", "上櫃", (_tpex_margin_day, _tpex_margin_openapi))):
        errs, down = [], set()
        for d in list(reversed(dates))[:3]:
            for fn in fns:
                if fn in down:
                    continue
                try:
                    part = fn(d)
                    if part:
                        out.update(part)
                        used[mkt] = d.isoformat()
                        break
                except requests.RequestException as e:    # 網站連不上: 這個來源今天不再試，避免拖慢掃描
                    down.add(fn)
                    errs.append(f"{d:%m/%d} 連線失敗 {type(e).__name__}")
                except Exception as e:  # noqa: BLE001
                    errs.append(f"{d:%m/%d} {str(e)[:160]}")
                time.sleep(2.5)
            if mkt in used or len(down) == len(fns):
                break
        if mkt in used:
            notes.append(f"{label} {used[mkt][5:].replace('-', '/')}")
        else:
            notes.append(f"{label}失敗")
            _log(f"{label}融資失敗: " + "；".join(errs[-3:]))
    STATUS["margin"] = "、".join(notes)
    _log("融資餘額 " + STATUS["margin"] + f"（{len(out)} 檔）")
    return out, used


def _get_rows(url: str, tries: int = 3, wait: int = 10) -> list:
    """抓一份 JSON 陣列；回應不是 JSON 或是空的就隔幾秒重試，失敗時把回應開頭記進 log。"""
    last = "?"
    for i in range(1, tries + 1):
        try:
            r = requests.get(url, headers=UA, timeout=60)
            body = r.text
            try:
                rows = r.json()
            except ValueError:
                rows = None
            if r.ok and isinstance(rows, list) and rows:
                if i > 1:
                    _log(f"第 {i} 次重試成功: {url}")
                return rows
            snippet = re.sub(r"\s+", " ", body[:120])
            last = (f"HTTP {r.status_code}, {r.headers.get('content-type', '?')}, "
                    f"{len(body)} 字, 開頭: {snippet!r}")
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {e}"
        _log(f"第 {i}/{tries} 次失敗 ({last})")
        if i < tries:
            time.sleep(wait * i)
    raise RuntimeError(last)


def monthly_revenue() -> dict:
    out = {}
    ok = []
    for name, url in (("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"),
                      ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O")):
        try:
            rows = _get_rows(url)
            keys = list(rows[0].keys())
            kc = next(k for k in keys if "公司代號" in k)
            ky = next(k for k in keys if "去年同月增減" in k)
            km = next(k for k in keys if "上月比較增減" in k)
            kmon = next((k for k in keys if "資料年月" in k), None)
            kcum = next((k for k in keys if "累計" in k and "前期比較增減" in k), None)
            kamt = next((k for k in keys if "當月營收" in k and not any(w in k for w in ("累計", "去年", "上月"))), None)
            n = 0
            for r in rows:
                code = str(r[kc]).strip()
                if re.fullmatch(r"[1-9]\d{3}", code):
                    out[code] = {"rev_yoy": _num(r[ky]), "rev_mom": _num(r[km]),
                                 "rev_cum_yoy": _num(r[kcum]) if kcum else None,
                                 "rev_amt": _num(r[kamt]) if kamt else None,       # 當月營收 (千元)
                                 "rev_month": str(r[kmon]) if kmon else None}
                    n += 1
            ok.append(f"{name} {n} 檔")
        except Exception as e:  # noqa: BLE001
            _log(f"{name}月營收失敗: {e}")
            ok.append(f"{name} 失敗")
    STATUS["revenue"] = "、".join(ok)
    _log("月營收 " + STATUS["revenue"])
    return out


def _key(keys: list[str], words: list[str], avoid: list[str] = ()) -> str | None:
    """依關鍵字找欄名 (中英文都試、不分大小寫)。"""
    for k in keys:
        kl = k.lower()
        if any(w.lower() in kl for w in words) and not any(a.lower() in kl for a in avoid):
            return k
    return None


def eps_latest() -> dict:
    """最新一季財報 EPS (各產業EPS統計資訊)。財報的 EPS 是年初累計: Q3 = 前三季合計、Q4 = 全年。
    兩個交易所的欄名不一定一樣 (上櫃有些資料集用英文欄名)，用關鍵字找；找不到就把欄名記進 log。"""
    out = {}
    ok = []
    for name, url in (("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap14_L"),
                      ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap14_O")):
        try:
            rows = _get_rows(url)
            keys = list(rows[0].keys())
            kc = _key(keys, ["公司代號", "SecuritiesCompanyCode", "CompanyCode"]) or _key(keys, ["代號", "Code"], ["Industry", "產業"])
            ke = _key(keys, ["每股盈餘", "EarningsPerShare", "EPS"], ["稀釋", "Diluted"])
            ky = _key(keys, ["年度", "Year"])
            kq = _key(keys, ["季別", "Season", "Quarter"])
            if not (kc and ke):
                raise RuntimeError(f"找不到代號/EPS 欄位，欄名: {keys}")
            n = 0
            for r in rows:
                code = str(r.get(kc, "")).strip()
                eps = _num(r.get(ke))
                if re.fullmatch(r"[1-9]\d{3}", code) and eps is not None:
                    y = re.sub(r"\D", "", str(r.get(ky, ""))) if ky else ""
                    q = re.sub(r"\D", "", str(r.get(kq, ""))) if kq else ""
                    if y and int(y) > 1911:                 # 西元年 → 民國年，和月營收的年月一致
                        y = str(int(y) - 1911)
                    out[code] = {"eps": round(eps, 2), "eps_q": f"{y}Q{q}" if y and q else None}
                    n += 1
            ok.append(f"{name} {n} 檔")
        except Exception as e:  # noqa: BLE001
            _log(f"{name} EPS 失敗: {e}")
            ok.append(f"{name} 失敗")
    STATUS["eps"] = "、".join(ok)
    _log("EPS " + STATUS["eps"])
    return out


# ======================================================================
# 近 6 個月營收、近 4 季 EPS: 交易所 OpenAPI 只有最新一期，所以每天把最新一期存進
# docs/data/fundamentals.json 往後累積；缺的月份/季別 (第一次執行、或 OpenAPI 那天失敗) 從公開資訊觀測站補。
# ======================================================================
from html.parser import HTMLParser  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402

MOPS_HOSTS = ["https://mopsov.twse.com.tw", "https://mops.twse.com.tw"]   # 觀測站改版後舊版移到 mopsov
MOPS_MAX_FETCH = int(os.getenv("MOPS_MAX_FETCH", 24))   # 每次掃描最多補抓幾份 (避免被觀測站擋)
REV_KEEP, EPS_KEEP = 7, 6                                # 檔案裡保留幾個月 / 幾季
_mops_count = 0
_mops_fail = 0                                           # 連續失敗次數: 觀測站整個連不上時不要每份都白等


class _Tables(HTMLParser):
    """極簡表格解析 (不需要 lxml): tables = [[[儲存格文字...], ...], ...]"""
    def __init__(self):
        super().__init__()
        self.tables, self._row, self._cell, self._stack = [], None, None, []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(re.sub(r"\s+", "", "".join(self._cell)))
            self._cell = None
        elif tag == "tr" and self._row is not None and self._stack:
            if self._row:
                self._stack[-1].append(self._row)
            self._row = None
        elif tag == "table" and self._stack:
            t = self._stack.pop()
            if t:
                self.tables.append(t)

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _html_tables(html: str) -> list:
    p = _Tables()
    p.feed(html)
    return p.tables


def _decode(b: bytes) -> str:
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("cp950", errors="replace")      # 觀測站 nas 靜態頁是 Big5


def _mops(path: str, data: dict | None = None) -> str:
    """依序試觀測站新舊網址；遇到「查詢過於頻繁」或安全性阻擋就換下一個/放棄。"""
    global _mops_count, _mops_fail
    if _mops_fail >= 3:
        raise RuntimeError("觀測站連續失敗，本次掃描略過其餘補抓")
    if _mops_count >= MOPS_MAX_FETCH:
        raise RuntimeError(f"本次已補抓 {MOPS_MAX_FETCH} 份，其餘下次掃描再補")
    _mops_count += 1
    errs = []
    for host in MOPS_HOSTS:
        try:
            r = (requests.post(host + path, data=data, headers=UA, timeout=40) if data
                 else requests.get(host + path, headers=UA, timeout=40))
            txt = _decode(r.content)
            if not r.ok:
                errs.append(f"{host} HTTP {r.status_code}")
            elif re.search(r"查詢過於頻繁|FOR SECURITY REASONS|CAN NOT BE ACCESSED|資料庫中查無需求資料", txt):
                plain = re.sub(r"<[^>]+>|\s+", " ", txt)[:80].strip()
                errs.append(f"{host}: {plain}")
            elif "<table" not in txt.lower():
                errs.append(f"{host}: 沒有表格 ({len(txt)} 字)")
            else:
                time.sleep(4)                                 # 觀測站對連續查詢很敏感
                _mops_fail = 0
                return txt
        except requests.RequestException as e:
            errs.append(f"{host}: {type(e).__name__}")
        time.sleep(4)
    _mops_fail += 1
    raise RuntimeError("；".join(errs))


def mops_revenue(ym: str, typek: str) -> dict:
    """觀測站月營收彙總表。ym='11510'，typek='sii' (上市) / 'otc' (上櫃)。
    回傳 {code: [當月營收(千元), 年增%, 月增%]}。用金額自己驗算年增率，欄位位置不對就整份不用。"""
    y, m = int(ym[:3]), int(ym[3:])
    html = _mops(f"/nas/t21/{typek}/t21sc03_{y}_{m}_0.html")
    out, good, bad = {}, 0, 0
    for t in _html_tables(html):
        for r in t:
            # 資料列: 代號, 名稱, 當月營收, 上月營收, 去年當月營收, 上月比較增減%, 去年同月增減%, 當月累計, 去年累計, 前期比較%, 備註
            if len(r) < 10 or not re.fullmatch(r"[1-9]\d{3}", r[0]):
                continue
            cur, prev, ly, mom, yoy = _num(r[2]), _num(r[3]), _num(r[4]), _num(r[5]), _num(r[6])
            if cur is None:
                continue
            if ly and yoy is not None:
                if abs((cur / ly - 1) * 100 - yoy) < 0.2:
                    good += 1
                else:
                    bad += 1
            out[r[0]] = [cur, yoy, mom]
    if not out or bad > max(5, 0.1 * (good + bad)):
        raise RuntimeError(f"月營收表欄位對不上 ({len(out)} 列，驗算不符 {bad}/{good + bad})")
    return out


def mops_eps(q: str, typek: str) -> dict:
    """觀測站綜合損益表彙總表 (各業別一個表)。q='115Q3'。回傳 {code: 年初累計基本 EPS}。"""
    y, s = q.split("Q")
    html = _mops("/mops/web/ajax_t163sb04", {"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1,
                                              "isQuery": "Y", "TYPEK": typek, "year": y, "season": f"{int(s):02d}"})
    out = {}
    for t in _html_tables(html):
        hdr = next((r for r in t if "公司代號" in r), None)
        if not hdr:
            continue
        ic = hdr.index("公司代號")
        ie = next((k for k, h in enumerate(hdr) if "每股盈餘" in h and "稀釋" not in h), None)
        if ie is None:
            continue
        for r in t:
            if len(r) == len(hdr) and re.fullmatch(r"[1-9]\d{3}", r[ic]):
                v = _num(r[ie])
                if v is not None:
                    out[r[ic]] = v
    if not out:
        raise RuntimeError("財報彙總表找不到 EPS 欄")
    return out


def _ym_add(ym: str, k: int) -> str:
    y, m = int(ym[:3]), int(ym[3:]) - 1 + k
    return f"{y + m // 12}{m % 12 + 1:02d}"


def _q_add(q: str, k: int) -> str:
    y, s = map(int, q.split("Q"))
    n = y * 4 + s - 1 + k
    return f"{n // 4}Q{n % 4 + 1}"


def _q_key(q: str) -> int:
    y, s = map(int, q.split("Q"))
    return y * 4 + s


def _latest_season(today: dt.date) -> str:
    """依法定公告期限推最新已公告的季: Q1 5/15、Q2 8/14、Q3 11/14、年報 3/31。"""
    y = today.year - 1911
    md = (today.month, today.day)
    if md > (11, 14):
        return f"{y}Q3"
    if md > (8, 14):
        return f"{y}Q2"
    if md > (5, 15):
        return f"{y}Q1"
    if md > (3, 31):
        return f"{y - 1}Q4"
    return f"{y - 1}Q3"


def update_fundamentals(path: str, rev: dict, eps: dict, markets: dict, today: dt.date) -> dict:
    """rev/eps: 今天 OpenAPI 抓到的最新一期 (monthly_revenue()/eps_latest() 的結果)；
    markets: {code: 'TW'/'TWO'}。回傳 {code: {"rev": [[年月, 營收千元, 年增%, 月增%] ×6], "eps": [[季, 單季EPS] ×4]}}。"""
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:  # noqa: BLE001
        st = {}
    st.setdefault("rev", {})
    st.setdefault("eps", {})
    notes = []
    # 1) 今天 OpenAPI 的最新一期併進去
    for code, v in rev.items():
        if v.get("rev_month") and v.get("rev_amt") is not None:
            st["rev"].setdefault(v["rev_month"], {})[code] = [v["rev_amt"], v.get("rev_yoy"), v.get("rev_mom")]
    for code, v in eps.items():
        if v.get("eps_q") and v.get("eps") is not None and re.fullmatch(r"\d{3}Q[1-4]", v["eps_q"]):
            st["eps"].setdefault(v["eps_q"], {}).setdefault(code, v["eps"])   # 觀測站抓到的優先，不覆蓋
    by_mkt = {"sii": {c for c, m in markets.items() if m != "TWO"}, "otc": {c for c, m in markets.items() if m == "TWO"}}

    def missing(bucket: dict, typek: str, ratio: float) -> bool:
        u = by_mkt[typek]
        return bool(u) and len(u & set(bucket)) < ratio * len(u)

    # 2) 補月營收: 最近 6 個月，哪個市場缺太多就從觀測站抓那個月
    last_m = max([k for k in st["rev"] if st["rev"][k]] + [v["rev_month"] for v in rev.values() if v.get("rev_month")],
                 default=_ym_add(f"{today.year - 1911}{today.month:02d}", -1))
    months = [_ym_add(last_m, -k) for k in range(5, -1, -1)]
    nrev = 0
    for ym in reversed(months):
        for typek in ("sii", "otc"):
            b = st["rev"].setdefault(ym, {})
            if missing(b, typek, 0.8):
                try:
                    part = mops_revenue(ym, typek)
                    b.update(part)
                    nrev += 1
                    _log(f"觀測站月營收 {ym} {typek}: {len(part)} 檔")
                except Exception as e:  # noqa: BLE001
                    _log(f"觀測站月營收 {ym} {typek} 失敗: {e}")
                    notes.append(f"營收{ym}{'上市' if typek == 'sii' else '上櫃'}缺")
    # 3) 補財報 EPS: 近 4 季單季 = 累計相減，需要 5 個累計季 (例: 115Q3,Q2,Q1 + 114Q4,Q3)
    last_q = max([k for k in st["eps"] if st["eps"][k]] + [_latest_season(today)], key=_q_key)
    singles = [_q_add(last_q, -k) for k in range(3, -1, -1)]
    need = set()
    for q in singles:
        need.add(q)
        if not q.endswith("Q1"):
            need.add(_q_add(q, -1))
    done = st.setdefault("mops_eps_done", {})          # 哪些季別/市場已經用觀測站的數字 (確定是年初累計)
    neps = 0
    for q in sorted(need, key=_q_key, reverse=True):
        for typek in ("sii", "otc"):
            b = st["eps"].setdefault(q, {})
            if typek not in done.get(q, []):
                try:
                    part = mops_eps(q, typek)
                    b.update(part)                               # 觀測站覆蓋 OpenAPI
                    neps += 1
                    if len(by_mkt[typek] & set(part)) >= 0.7 * len(by_mkt[typek]):   # 財報季還沒公告完就明天再抓
                        done.setdefault(q, []).append(typek)
                    _log(f"觀測站財報 {q} {typek}: {len(part)} 檔")
                except Exception as e:  # noqa: BLE001
                    _log(f"觀測站財報 {q} {typek} 失敗: {e}")
                    notes.append(f"EPS{q}{'上市' if typek == 'sii' else '上櫃'}缺")
    # 4) 只留最近幾期，存檔 (排序固定，資料沒變就不會產生新的 commit)
    st["rev"] = {k: st["rev"][k] for k in sorted(st["rev"])[-REV_KEEP:] if st["rev"][k]}
    st["eps"] = {k: st["eps"][k] for k in sorted(st["eps"], key=_q_key)[-EPS_KEEP:] if st["eps"][k]}
    st["mops_eps_done"] = {k: sorted(v) for k, v in done.items() if k in st["eps"]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    # 5) 每檔整理
    out = {}
    codes = set(markets)
    for code in codes:
        rv = []
        for ym in months:
            x = st["rev"].get(ym, {}).get(code)
            rv.append([ym] + (x if x else [None, None, None]))
        ep = []
        for s in singles:
            cum = st["eps"].get(s, {}).get(code)
            if s.endswith("Q1"):
                v = cum
            else:
                prev = st["eps"].get(_q_add(s, -1), {}).get(code)
                v = None if cum is None or prev is None else round(cum - prev, 2)
            ep.append([s, v])
        if any(x[1] is not None for x in rv) or any(x[1] is not None for x in ep):
            out[code] = {"rev": rv, "eps": ep}
    STATUS["fund"] = (f"營收 {months[0]}~{months[-1]}、EPS {singles[0]}~{singles[-1]}"
                      f"（觀測站補抓 營收{nrev}份/財報{neps}份{'；' + '、'.join(notes[:6]) if notes else ''}）")
    _log("歷史營收/EPS " + STATUS["fund"])
    return out
