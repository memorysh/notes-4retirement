"""每日掃描完成後，把今天的策略訊號 (含進場/停損/張數) 整理成手機好讀的短訊息，推播到 Telegram。

需要 GitHub Secrets: TG_BOT_TOKEN、TG_CHAT_ID (沒設定就不發)。
今天的訊號來自 replay 的 today (預設參數，和網頁預設參數算的結果一致)；籌碼面策略不在內。
停損規則和網頁完全相同。漲停打底突破另外附「出場提醒」(近期訊號還在持有 / 今天要出場) 和「蓄勢名單」(觀察用)。
每檔下面多一行提示 (連漲停/跳空/融資暴增/法人連買/落後股，規則在 alerts.py)，最後附同族群落後股。
"""
from __future__ import annotations

__version__ = "2027.01.02a"

import html
import math
import os

import requests

import alerts

_own, _, _repo = os.getenv("GITHUB_REPOSITORY", "memorysh/tw-breakout").partition("/")
PAGE_URL = f"https://{_own.lower()}.github.io/{_repo}/"     # repo 改名後網址自動跟著變
SHORT = {"qm": "卡馬吉", "minervini": "Minervini", "wein_up": "W起漲", "pocket": "口袋", "burst": "爆發",
         "squeeze": "擠壓", "maconv": "均線糾結", "ignite": "爆量守住", "lubase": "漲停打底", "wein_down": "W起跌", "min_fail": "破50MA",
         "parabolic": "拋物線轉弱", "tw_down": "台股起跌"}
UP = ["qm", "minervini", "ignite", "lubase", "wein_up", "pocket", "maconv", "squeeze", "burst"]       # 多個策略同時成立時，停損照排前面的策略
DOWN = ["wein_down", "min_fail", "parabolic", "tw_down"]
WEEK = "一二三四五六日"
IGN_STOP_MAX = 0.08     # 爆量守住再突破: 停損 = 近 3 日低點，但最多離進場 8% (同網頁 ignitePlan)
LB_STOP = 0.15          # 漲停打底突破: 停損 = 進場 -15% (同 breakout_scanner.LB_EXIT["stop"]、網頁 lubasePlan)
LB_EXIT_TEXT = "停損 -15%；抱 10 天，10 天內漲 30% 以上改抱到收盤跌破 20 日線"
# 蓄勢名單 (觀察用，不是買進訊號): 今天收盤已符合主組合的打底條件、收盤離 60 日高點 5% 以內 (同網頁 lbwatch)
LB_WATCH = dict(rng=0.40, spread=0.10, min_slope=-0.005, gap=0.05, min_price=10.0, min_turnover=5e7)
LB_TIER = {1: "主", 2: "次一", 3: "次二"}


def lb_tier(m: dict) -> int:
    """漲停打底突破分級 (預設門檻，同 replay.lubase_tier / 網頁 lbTier)：1 主、2 次一、3 次二、0 不符合。"""
    import replay
    P = replay.DEFAULTS["lubase"]
    rng, spr, slp, dhi, n60, dma = (_f(m.get(k)) for k in ("lb_rng60", "lb_spread", "lb_slope60", "lb_d_hi60", "lb_lu60", "d_ma60"))
    if not m.get("lb_lu") or None in (slp, dhi, dma) or not (dma > 0 and slp >= P["min_slope"] and dhi > 0):
        return 0
    if rng is not None and spr is not None and rng <= P["rng_a"] and spr <= P["spread_a"]:
        return 1
    if rng is not None and rng <= P["rng_b"]:
        return 2
    return 3 if n60 is not None and n60 <= P["lu_c"] else 0


def lb_watch(stocks: list[dict], P: dict | None = None) -> list[dict]:
    """蓄勢名單: 含今天的前 60 日高低差 ≤ 40%、今天 5/20/60 日線差距 ≤ 10%、收在季線上且季線沒下彎、
    收盤離 60 日高點 ≤ 5%，加上流動性 (股價 ≥ 10、20 日均成交值 ≥ 5,000 萬)。依離高點遠近排序。"""
    P = {**LB_WATCH, **(P or {})}
    out = []
    for m in stocks:
        rng, spr, slp, gap, dma, hi = (_f(m.get(k)) for k in ("lbw_rng60", "lbw_spread", "lb_slope60", "lbw_gap", "d_ma60", "lbw_hi60"))
        if None in (rng, spr, slp, gap, dma, hi):
            continue
        if (rng <= P["rng"] and spr <= P["spread"] and dma > 0 and slp >= P["min_slope"] and gap <= P["gap"]
                and m["close"] >= P["min_price"] and (_f(m.get("turnover20")) or 0) >= P["min_turnover"]):
            out.append(m)
    out.sort(key=lambda m: (m["lbw_gap"], m["code"]))
    return out


def lb_hold_section(holds: list[dict] | None, limit: int = 12) -> list[str]:
    """漲停打底突破出場提醒: 今天要出場的全列，還在持有的列前幾檔。"""
    if not holds:
        return []
    ex = [x for x in holds if x.get("exit")]
    hd = [x for x in holds if not x.get("exit")]
    out = ["", f"📤 <b>漲停打底出場提醒</b>（訊號日收盤進場）"]
    why = {"停損": "碰到 -15% 停損", "到期": "滿 10 天收盤出場", "破20日線": "收盤跌破 20 日線", "最多天數": "滿 60 天收盤出場"}
    for x in ex:
        out.append(f"• 出場 <b>{x['code']} {html.escape(x['name'])}</b>｜{why.get(x['exit'], x['exit'])}，"
                   f"{x['ret'] * 100:+.1f}%（{x['d'][5:].replace('-', '/')} 訊號）")
    for x in hd[:limit]:
        if x.get("run"):
            nxt = f"已漲過 30%，收盤破 20 日線 {_px(x['ma'])} 才出" if x.get("ma") else "已漲過 30%，抱到收盤破 20 日線"
        else:
            nxt = f"第 {x['days']}/10 天，停損 {_px(x['stop'])}"
        out.append(f"• 持有 {x['code']} {html.escape(x['name'])}（{x['d'][5:].replace('-', '/')} 訊號）{x['ret'] * 100:+.1f}%｜{nxt}")
    if len(hd) > limit:
        out.append(f"   …還有 {len(hd) - limit} 檔持有中")
    return out


def lb_watch_section(watch: list[dict] | None, limit: int = 8) -> list[str]:
    """蓄勢名單 (觀察用)：列離 60 日高點最近的幾檔和高點價位。"""
    if not watch:
        return []
    names = "、".join(f"{m['code']} {html.escape(str(m.get('name', '')))} {_px(m['lbw_hi60'])}" for m in watch[:limit])
    more = f"（列前 {limit}）" if len(watch) > limit else ""
    return ["", f"👀 <b>蓄勢名單 {len(watch)} 檔</b>{more}：只供觀察，突破前高並收漲停才是訊號",
            f"   {names}"]


def sid_label(sid: str, m: dict) -> str:
    """推播用的策略簡稱；漲停打底突破加上分級。"""
    return SHORT[sid] + (LB_TIER.get(lb_tier(m), "") if sid == "lubase" else "")


def ignite_trig(m: dict) -> bool:
    """爆量守住再突破今天是否觸發 (預設門檻，同網頁)。只在觀察名單 (守住中) 的不推播。"""
    import replay
    P = replay.DEFAULTS["ignite"]
    d, hi, vx, chg = (_f(m.get(k)) for k in ("ign_days", "ign_hi", "ign_vx", "chg"))
    return (None not in (d, hi, vx, chg) and d >= P["min_days"] and m["close"] > hi
            and vx >= P["trig_vm"] and chg >= P["trig_ret"])


def active(sid: str, m: dict) -> bool:
    """推播 / 今日精選要不要算這個訊號: 爆量守住再突破只算觸發那天，其他策略都算。"""
    return sid != "ignite" or ignite_trig(m)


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
    if sid == "ignite":
        hi = _f(m.get("ign_hi"))
        trig = hi is None or c > hi
        entry = c if trig else hi * 1.001
        return entry, max(_f(m.get("low3")) or lo_t, entry * (1 - IGN_STOP_MAX)), trig
    if sid == "lubase":
        return c, c * (1 - LB_STOP), True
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


def _hint(m: dict | None, a: dict, mdates: dict, up: bool = True) -> str:
    """個股提示一行；沒有提示回傳空字串。"""
    if not m:
        return ""
    t = alerts.tags(m, a, (mdates or {}).get(m.get("market")))
    if up and t and alerts.nochase_text(m) and (m.get("lu") or (m.get("gap") or 0) >= a["gap_max"]):
        t.append(alerts.nochase_text(m))       # 已經漲停或跳空過大的，提醒明天開太高就不追
    return ("   💡 " + html.escape("・".join(t))) if t else ""


def laggard_section(lag: dict | None, limit_groups: int = 3, limit_names: int = 3) -> list[str]:
    """同族群落後股：族群裡已有好幾檔大漲，挑還沒跟上的。"""
    groups = (lag or {}).get("groups") or []
    if not groups:
        return []
    k = (lag or {}).get("days", 3)
    out = ["", f"🐢 <b>同族群落後股</b>（近 {k} 日）"]
    for g in groups[:limit_groups]:
        names = "、".join(f"{c} {html.escape(n)} {r * 100:+.0f}%" for c, n, r, *_ in g["lag"][:limit_names])
        out.append(f"• <b>{html.escape(g['name'])}</b> {g['lead_n']} 檔領漲（中位 +{g['lead_med'] * 100:.0f}%）")
        out.append(f"   {names}")
    return out


def picks_section(top: list[dict], acct: float, risk: float, by: dict | None = None,
                  a: dict | None = None, mdates: dict | None = None) -> list[str]:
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
        h = _hint((by or {}).get(x["code"]), a, mdates) if a else ""
        if h:
            out.append(h)
    return out


def build_message(date: str, today: dict, stocks: list[dict], market: dict, cfg: dict, top: list[dict] | None = None,
                  laggards: dict | None = None, lb_holds: list[dict] | None = None) -> str:
    acct = float(cfg.get("account", 1_000_000))
    risk = float(cfg.get("risk", 0.005))
    max_up, max_down = int(cfg.get("max_up", 10)), int(cfg.get("max_down", 8))
    vol_mult = float(cfg.get("vol_mult", 1.5))
    by = {m["code"]: m for m in stocks}
    a = alerts.cfg_of({"alerts": cfg.get("alerts") or {}})
    mdates = cfg.get("margin_date") or {}

    hits: dict[str, list[str]] = {}
    for sid, codes in today.items():
        for c in codes:
            if c in by and active(sid, by[c]):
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
        out += picks_section(top, acct, risk, by, a, mdates)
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
            warn = " ⚠寬" if adr and abs(pct) > lim and sids[0] != "lubase" else ""   # 漲停打底是固定 -15% 停損
            tag = "、".join(sid_label(s, m) for s in sids) + (" ★起跌後M" if m.get("combo_tdm") else "")
            out.append(f"{i}. <b>{c} {html.escape(str(m.get('name', '')))}</b>｜{tag}")
            verb = ("進" if trig else "突破") if up else "空"
            size = _size(entry, stop, acct, risk)
            out.append(f"   {verb} {_px(entry)}{'' if trig or not up else ' 才進'} 停 {_px(stop)}（{pct:+.1f}%{warn}）"
                       + (f"・{size}" if size else ""))
            h = _hint(m, a, mdates, up)
            if h:
                out.append(h)

    section("🔺 起漲", UP, max_up, True)
    section("🔻 起跌", DOWN, max_down, False)
    if len(out) == n0:
        out += ["", "今天沒有符合條件的標的。"]
    out += lb_hold_section(lb_holds)
    out += lb_watch_section(lb_watch(stocks))
    lag_lines = laggard_section(laggards)
    n_lag = len(out)
    out += lag_lines
    out += ["", f"<i>💡 提示：連N漲停/跳空 = 追價風險，「開&gt;X不追」= 明天開盤高於 X 就不追；融資暴增括號是融資資料日期</i>",
            f"<i>預設參數；⚠寬 = 停損離進場太遠（卡馬吉/Minervini >1 ADR，其他 >2 ADR）；張數以 {acct / 1e4:,.0f} 萬、每筆風險 {risk * 100:g}% 計</i>",
            *([f"<i>漲停打底：{LB_EXIT_TEXT}</i>"] if lb_holds or any("lubase" in v for v in hits.values()) else []),
            f'<a href="{PAGE_URL}">完整清單與線圖</a>']
    msg = "\n".join(out)
    if len(msg) >= 4000 and lag_lines:          # 太長先縮短落後股，再不夠才截斷
        short = laggard_section(laggards, 2, 2)
        out[n_lag:n_lag + len(lag_lines)] = short
        msg = "\n".join(out)
    if len(msg) >= 4000:                        # 截在中間會弄壞 HTML 標籤，所以從個股清單尾端拿掉整行，保留落後股和結尾
        cut = n_lag if lag_lines else len(out) - 4
        tail = out[cut:]
        body = out[:cut]
        while body and len("\n".join(body + ["…"] + tail)) >= 4000:
            body.pop()
        msg = "\n".join(body + ["…"] + tail)
    return msg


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

