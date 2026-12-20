"""每日掃描完成後，把今天的策略訊號 (含進場/停損/張數) 整理成手機好讀的短訊息，推播到 Telegram。

需要 GitHub Secrets: TG_BOT_TOKEN、TG_CHAT_ID (沒設定就不發)。
今天的訊號來自 replay 的 today (預設參數，和網頁預設參數算的結果一致)；籌碼面策略不在內。
停損規則和網頁完全相同。
"""
from __future__ import annotations

import html
import math
import os

import requests

_own, _, _repo = os.getenv("GITHUB_REPOSITORY", "memorysh/tw-breakout").partition("/")
PAGE_URL = f"https://{_own.lower()}.github.io/{_repo}/"     # repo 改名後網址自動跟著變
SHORT = {"qm": "卡馬吉", "minervini": "Minervini", "wein_up": "W起漲", "pocket": "口袋", "burst": "爆發",
         "squeeze": "擠壓", "maconv": "均線糾結", "wein_down": "W起跌", "min_fail": "破50MA",
         "parabolic": "拋物線轉弱", "tw_down": "台股起跌"}
UP = ["qm", "minervini", "wein_up", "pocket", "maconv", "squeeze", "burst"]       # 多個策略同時成立時，停損照排前面的策略
DOWN = ["wein_down", "min_fail", "parabolic", "tw_down"]
WEEK = "一二三四五六日"


def _f(x) -> float | None:
    try:
        x = float(x)
        return None if math.isnan(x) else x
    except (TypeError, ValueError):
        return None


def plan(sid: str, m: dict, vol_mult: float) -> tuple[float, float, bool]:
    """回傳 (進場, 停損, 是否已觸發)。規則同網頁 planLong / planShort / qmPlan。"""
    c = m["close"]
    lo_t, hi_t = _f(m.get("low_today")) or c, _f(m.get("high_today")) or c
    if sid in ("qm", "minervini"):
        piv = _f(m.get("pivot")) or c
        trig = c > piv and (_f(m.get("vol_x")) or 0) >= vol_mult
        if trig or c > piv:
            return c, lo_t, True
        return piv * 1.001, _f(m.get("low3")) or lo_t, False
    if sid == "wein_up":
        return c, min(lo_t, _f(m.get("rng100_hi")) or lo_t), True
    if sid == "wein_down":
        return c, max(hi_t, _f(m.get("rng100_lo")) or hi_t), True
    if sid in DOWN:
        adr = _f(m.get("adr")) or 3
        return c, max(_f(m.get("high3")) or hi_t, c * (1 + adr / 100)), True
    return c, _f(m.get("low3")) or lo_t, True


def _px(x: float) -> str:
    return f"{x:,.0f}" if x >= 1000 else f"{x:,.1f}" if x >= 100 else f"{x:,.2f}"


def _size(entry: float, stop: float, acct: float, risk: float) -> str:
    per = abs(entry - stop)
    if per <= 0:
        return ""
    sh = min(math.floor(acct * risk / per), math.floor(acct * 0.25 / entry))   # 單檔上限 25% 資金
    if sh <= 0:
        return ""
    return f"{sh / 1000:.1f}張" if sh >= 1000 else f"{sh}股"


def picks_section(top: list[dict], acct: float, risk: float) -> list[str]:
    """今日精選 (scanner/picks.py 的綜合分數前幾名)，放在訊息最前面。"""
    if not top:
        return ["", "⭐ <b>今日精選</b>：今天沒有分數夠高的標的"]
    out = ["", f"⭐ <b>今日精選 {len(top)} 檔</b>"]
    for i, x in enumerate(top, 1):
        pct = x.get("stop_pct")
        size = _size(x["entry"], x["stop"], acct, risk)
        out.append(f"{i}. <b>{x['code']} {html.escape(x['name'])}</b>｜{x['score']:.1f} 分")
        out.append(f"   {'進' if x.get('triggered') else '突破'} {_px(x['entry'])}{'' if x.get('triggered') else ' 才進'} "
                   f"停 {_px(x['stop'])}" + (f"（{pct:+.1f}%）" if pct is not None else "") + (f"・{size}" if size else ""))
        why = [w.replace("Weinstein起漲", "W起漲").replace("Stockbee爆發", "爆發") for w in x.get("why", [])[:4]]
        out.append("   " + html.escape("、".join(why)))
        if x.get("warn"):
            out.append("   ⚠ " + html.escape("、".join(x["warn"])))
    return out


def build_message(date: str, today: dict, stocks: list[dict], market: dict, cfg: dict, top: list[dict] | None = None) -> str:
    acct = float(cfg.get("account", 1_000_000))
    risk = float(cfg.get("risk", 0.005))
    max_up, max_down = int(cfg.get("max_up", 10)), int(cfg.get("max_down", 8))
    vol_mult = float(cfg.get("vol_mult", 1.5))
    by = {m["code"]: m for m in stocks}

    hits: dict[str, list[str]] = {}
    for sid, codes in today.items():
        for c in codes:
            if c in by:
                hits.setdefault(c, []).append(sid)

    import datetime as _dt
    d = _dt.date.fromisoformat(date)
    out = [f"📊 <b>台股訊號 {d.month}/{d.day}（{WEEK[d.weekday()]}）</b>"]
    for name, mk in (market or {}).items():
        if not mk or mk.get("close") is None:
            continue
        chg = mk.get("chg") or 0
        pos = "50MA上" if (mk.get("d_ma50") or 0) >= 0 else "50MA下"
        out.append(f"{html.escape(name)} {mk['close']:,.0f} {'+' if chg >= 0 else ''}{chg * 100:.1f}%｜{pos}")

    if top is not None:
        out += picks_section(top, acct, risk)
    n0 = len(out)

    def section(title: str, order: list[str], limit: int, up: bool) -> None:
        lst = [(c, [s for s in order if s in hits[c]]) for c in hits]
        lst = [(c, s) for c, s in lst if s]
        if not lst:
            return
        rs = lambda c: _f(by[c].get("rs")) or 0  # noqa: E731
        lst.sort(key=lambda x: (-len(x[1]), -rs(x[0]) if up else rs(x[0])))
        more = f"（列前 {limit}）" if len(lst) > limit else ""
        out.append("")
        out.append(f"{title} <b>{len(lst)} 檔</b>{more}")
        for i, (c, sids) in enumerate(lst[:limit], 1):
            m = by[c]
            entry, stop, trig = plan(sids[0], m, vol_mult)
            pct = (stop / entry - 1) * 100
            adr = _f(m.get("adr")) or 0
            # 卡馬吉/Minervini: 停損超過 1 個 ADR 就算太寬；其他策略停損本來就比較寬，超過 2 個 ADR 才標
            lim = adr * (1 if sids[0] in ("qm", "minervini") else 2)
            warn = " ⚠寬" if adr and abs(pct) > lim else ""
            tag = "、".join(SHORT[s] for s in sids)
            out.append(f"{i}. <b>{c} {html.escape(str(m.get('name', '')))}</b>｜{tag}")
            verb = ("進" if trig else "突破") if up else "空"
            size = _size(entry, stop, acct, risk)
            out.append(f"   {verb} {_px(entry)}{'' if trig or not up else ' 才進'} 停 {_px(stop)}（{pct:+.1f}%{warn}）"
                       + (f"・{size}" if size else ""))

    section("🔺 起漲", UP, max_up, True)
    section("🔻 起跌", DOWN, max_down, False)
    if len(out) == n0:
        out += ["", "今天沒有符合條件的標的。"]
    out += ["", f"<i>預設參數；⚠寬 = 停損離進場太遠（卡馬吉/Minervini >1 ADR，其他 >2 ADR）；張數以 {acct / 1e4:,.0f} 萬、每筆風險 {risk * 100:g}% 計</i>",
            f'<a href="{PAGE_URL}">完整清單與線圖</a>']
    msg = "\n".join(out)
    return msg if len(msg) < 4000 else msg[:3990] + "\n…"


def send(msg: str) -> bool:
    """TG_CHAT_ID 可放多個，用逗號隔開 (個人 id、群組 id -100…、頻道 @名稱 都可以)"""
    token, chats = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID", "")
    chats = [c.strip() for c in chats.replace("\n", ",").split(",") if c.strip()]
    if not (token and chats):
        print("  未設定 TG_BOT_TOKEN / TG_CHAT_ID，不推播", flush=True)
        return False
    n_ok = 0
    for i, chat in enumerate(chats, 1):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=15,
                              data={"chat_id": chat, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": "true"})
            ok = r.ok and r.json().get("ok")
            n_ok += bool(ok)
            if not ok:   # 不印 chat id，避免出現在公開的執行紀錄
                print(f"  Telegram 第 {i} 個對象推播失敗: {r.text[:200]}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"::warning::Telegram 第 {i} 個對象推播失敗: {str(e).replace(token, '***')}", flush=True)
    print(f"  Telegram 推播 {n_ok}/{len(chats)} 成功", flush=True)
    return n_ok > 0

