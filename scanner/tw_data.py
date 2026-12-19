"""
台股籌碼與營收資料 (best-effort：任何來源失敗都只記錄，不中斷掃描)

  institutional(dates) → {code: {"trust": [近N日投信買賣超(股)...], "foreign": [...], "dealer": [...]}}
  monthly_revenue()    → {code: {"rev_yoy": %, "rev_mom": %, "rev_cum_yoy": %, "rev_month": "11510"}}
  eps_latest()         → {code: {"eps": 元, "eps_q": "115Q3"}}  最新一季財報的基本每股盈餘 (年初累計)

來源:
  上市 投信/外資  TWSE T86          https://www.twse.com.tw/rwd/zh/fund/T86
  上櫃 投信/外資  TPEx 三大法人日報  https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade
  上市 月營收     TWSE OpenAPI       https://openapi.twse.com.tw/v1/opendata/t187ap05_L
  上櫃 月營收     TPEx OpenAPI       https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O
  上市 EPS        TWSE OpenAPI       https://openapi.twse.com.tw/v1/opendata/t187ap14_L  (各產業EPS統計資訊)
  上櫃 EPS        TPEx OpenAPI       https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap14_O
欄位一律用名稱關鍵字找，避免交易所改欄位順序就壞掉。
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (tw-breakout scanner; +https://github.com)"}
STATUS: dict = {"institutional": "未執行", "revenue": "未執行", "eps": "未執行"}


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
            n = 0
            for r in rows:
                code = str(r[kc]).strip()
                if re.fullmatch(r"[1-9]\d{3}", code):
                    out[code] = {"rev_yoy": _num(r[ky]), "rev_mom": _num(r[km]),
                                 "rev_cum_yoy": _num(r[kcum]) if kcum else None,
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
