// ======================================================================
// 個股即時查詢: 輸入代號 → 當場抓股價、法人、融資、營收、EPS，算出和掃描程式相同的指標，
// 再用網頁原本的策略條件 (STRATS)、提示 (alertList)、K 線圖、營收/EPS/法人表格顯示。
//
// 指標算法照抄 scanner/breakout_scanner.py metrics()、extra_metrics()，
// scanner/alerts.py price_flags()、margin_flags()，scanner/tw_data.py streak()。
// 改 Python 那邊的算法時，這裡要一起改。
//
// 資料來源:
//   沒設代理: 瀏覽器直接連 FinMind (股價用 TaiwanStockPrice，未還原權息)
//   有設代理: 透過自己的 Cloudflare Worker (worker/live-proxy.js)，股價改用 Yahoo (和掃描程式同一個來源、還原權息、盤中有今天的K棒)
//   法人 / 融資 / 月營收 / EPS 一律用 FinMind
// 代理網址、FinMind token 只存在這台裝置的瀏覽器 (localStorage)，不在網頁原始碼裡。
// 這個檔案要在 index.html 主程式之後載入 (會用到 stocks、STRATS、paramsFor、drawCandles、renderFund 等)。
// ======================================================================
const LV = {
  proxy: () => store.get("bo_live_proxy", "").trim().replace(/\/+$/, ""),
  token: () => store.get("bo_live_token", "").trim(),
};
const FM_URL = "https://api.finmindtrade.com/api/v4/data";
const YH_URL = "https://query1.finance.yahoo.com/v8/finance/chart/";

// ---------- 日期 (一律用台北時間) ----------
const tpeDay = (t = Date.now()) => new Date(t + 8 * 3600e3).toISOString().slice(0, 10);
const dayAdd = (d, n) => new Date(Date.parse(d + "T00:00:00Z") + n * 864e5).toISOString().slice(0, 10);

// ---------- 抓資料 ----------
class LiveErr extends Error {}
async function lvFetch(url) {
  const px = LV.proxy();
  const u = px ? `${px}/?url=${encodeURIComponent(url)}` : url;
  let r;
  try { r = await fetch(u, {cache: "no-store"}); }
  catch (e) {
    throw new LiveErr(px ? "連不到你的代理網址（網址打錯或 Worker 沒部署成功）" :
      "瀏覽器不能直接連這個資料來源（被擋或網路問題），請在「設定」填代理網址");
  }
  const txt = await r.text();
  let j = null;
  try { j = JSON.parse(txt); } catch {}
  if (!r.ok) {
    if (r.status === 402) throw new LiveErr("FinMind 這小時的次數用完了（填 token 可提高上限）");
    if (r.status === 403 && /ip banned/i.test(txt)) throw new LiveErr("FinMind 暫時封鎖這個 IP（約 30 分鐘後解除）");
    throw new LiveErr(`HTTP ${r.status}${j?.msg ? "：" + j.msg : j?.error ? "：" + j.error : ""}`);
  }
  if (j == null) throw new LiveErr("回傳的不是 JSON");
  return j;
}
async function finmind(dataset, code, start, end) {
  const q = new URLSearchParams({dataset});
  if (start) q.set("start_date", start);
  if (code) q.set("data_id", code);
  if (end) q.set("end_date", end);
  if (LV.token()) q.set("token", LV.token());          // 放在網址參數，瀏覽器直連時不會多一次 CORS 預檢
  const j = await lvFetch(`${FM_URL}?${q}`);
  if (j.status != null && j.status !== 200) throw new LiveErr(`FinMind ${dataset}：${j.msg || j.status}`);
  return j.data || [];
}

// 日K: [{d,o,h,l,c,v}]，舊到新
async function yahooBars(code, market) {
  const sfx = market === "TWO" ? ["TWO", "TW"] : market === "TW" ? ["TW", "TWO"] : ["TW", "TWO"];
  let last;
  for (const s of sfx) {
    try {
      const j = await lvFetch(`${YH_URL}${code}.${s}?range=5y&interval=1d&includeAdjustedClose=true`);
      const bars = parseYahoo(j);
      if (bars.length) return {bars, market: s, asof: j.chart.result[0].meta?.regularMarketTime, src: "Yahoo（還原權息）"};
      last = new LiveErr(`Yahoo 沒有 ${code}.${s} 的資料`);
    } catch (e) { last = e; }
  }
  throw last;
}
function parseYahoo(j) {
  const res = j?.chart?.result?.[0];
  if (!res || !res.timestamp) return [];
  const q = res.indicators?.quote?.[0] || {}, adj = res.indicators?.adjclose?.[0]?.adjclose;
  const out = new Map();
  res.timestamp.forEach((t, k) => {
    const o = q.open?.[k], h = q.high?.[k], l = q.low?.[k], c = q.close?.[k], v = q.volume?.[k];
    if ([o, h, l, c, v].some(x => x == null || !isFinite(x))) return;
    // 和 yfinance auto_adjust=True 相同: 收盤用還原價，開高低等比例縮放，量不變
    const a = adj?.[k];
    const f = a != null && isFinite(a) && c ? a / c : 1;
    out.set(tpeDay(t * 1000), {o: o * f, h: h * f, l: l * f, c: c * f, v});
  });
  return [...out].map(([d, b]) => ({d, ...b})).sort((a, b) => a.d < b.d ? -1 : 1);
}
async function finmindBars(code) {
  const rows = await finmind("TaiwanStockPrice", code, dayAdd(tpeDay(), -365 * 5));
  const bars = rows.map(r => ({d: r.date, o: +r.open, h: +r.max, l: +r.min, c: +r.close, v: +r.Trading_Volume}))
    .filter(b => [b.o, b.h, b.l, b.c, b.v].every(isFinite));
  return {bars, market: null, asof: null, src: "FinMind（未還原權息）"};
}

// 和 download_history + clean_ohlc 相同: 去掉量 0 / 價格 ≤ 0、只留 3 年、修正高低點
function prepBars(bars, years = 3) {
  const start = dayAdd(tpeDay(), -(Math.floor(365 * years) + 10));
  const out = [];
  for (const b of bars) {
    if (!(b.v > 0) || b.d < start) continue;
    if (b.o <= 0 || b.h <= 0 || b.l <= 0 || b.c <= 0) continue;
    let h = Math.max(b.h, b.o, b.c), l = Math.min(b.l, b.o, b.c);
    if (h / l > 1.25) { h = Math.max(b.o, b.c); l = Math.min(b.o, b.c); }
    out.push({...b, h, l});
  }
  return out;
}

// ---------- 指標 (照抄 Python) ----------
// 和 Python round() 一樣: 依浮點數的實際值四捨五入 (toFixed)；整數用「四捨六入五成雙」
const rnd = (x, n = 2) => {
  if (x == null || !isFinite(x)) return null;
  const t = x.toFixed(20), i = t.indexOf(".");
  if (i > 0 && /^50*$/.test(t.slice(i + 1 + n))) {          // 剛好在中間 (例 118.125)：取偶數那邊
    const down = Number(t.slice(0, i + 1 + n).replace(/\.$/, ""));
    return Math.round(Math.abs(down) * 10 ** n) % 2 === 0 ? down : Number(x.toFixed(n));
  }
  return Number(x.toFixed(n));
};
const pyRound = x => { const f = Math.floor(x), d = x - f; return d > 0.5 ? f + 1 : d < 0.5 ? f : f % 2 === 0 ? f : f + 1; };
const mean = a => a.length ? a.reduce((s, x) => s + x, 0) / a.length : NaN;
const tail = (a, k, end = a.length) => a.slice(Math.max(0, end - k), end);
const adrPct = bs => (mean(bs.map(b => b.h / b.l)) - 1) * 100;
const argmax = a => a.reduce((bi, x, i) => x > a[bi] ? i : bi, 0);
const argmin = a => a.reduce((bi, x, i) => x < a[bi] ? i : bi, 0);

function lvMetrics(B, p) {                         // = breakout_scanner.metrics
  const n = B.length;
  if (n < 130) return null;
  const C = B.map(b => b.c), V = B.map(b => b.v), L = B.map(b => b.l);
  const close = C[n - 1];
  const maN = k => mean(tail(C, k));
  const ma10 = maN(10), ma20 = maN(20), ma50 = maN(50);
  const vol50 = mean(V.slice(n - 51, n - 1));
  const adr20 = adrPct(tail(B, 20));
  const hist = B.slice(0, n - 1);
  const win = tail(hist, p.base_max);
  const hiPos = argmax(win.map(b => b.h));
  const base = win.slice(hiPos), baseLen = base.length;
  const pivot = Math.max(...base.map(b => b.h)), baseLow = Math.min(...base.map(b => b.l));
  const loI = argmin(base.map(b => b.l));
  const hiIdx = hist.length - win.length + hiPos;
  const pre = hist.slice(Math.max(0, hiIdx - p.prior_lookback), hiIdx + 1);
  const priorGain = pivot / Math.min(...pre.map(b => b.l)) - 1;
  const recentAdr = adrPct(tail(hist, 5));
  const early = base.slice(0, Math.max(3, Math.floor(baseLen / 2)));
  const earlyAdr = early.length >= 3 ? adrPct(early) : adr20;
  const contraction = earlyAdr > 0 ? recentAdr / earlyAdr : 1.0;
  const half = Math.floor(baseLen / 2);
  const higherLows = half >= 2 && Math.min(...base.slice(half).map(b => b.l)) >= Math.min(...base.slice(0, half).map(b => b.l));
  return {
    close: rnd(close), pivot: rnd(pivot), base_low: rnd(baseLow), pivot_date: base[0].d, low_date: base[loI].d,
    dist: rnd(pivot / close - 1, 4), base_days: baseLen, depth: rnd((pivot - baseLow) / pivot, 4),
    prior_gain: rnd(priorGain, 4), adr: rnd(adr20), turnover20: pyRound(mean(tail(B, 20).map(b => b.c * b.v))),
    contraction: rnd(contraction), higher_lows: higherLows,
    ma_ok: close > ma20 && ma10 >= ma20, above_ma50: close > ma50,
    vol_dryup: vol50 ? rnd(mean(V.slice(n - 6, n - 1)) / vol50) : null,
    vol_x: vol50 ? rnd(V[n - 1] / vol50) : null,
    low_today: rnd(L[n - 1]), low3: rnd(Math.min(...tail(L, 3))),
    ret_1m: rnd(C[n - 1] / C[n - 22] - 1, 4), ret_3m: rnd(C[n - 1] / C[n - 64] - 1, 4), ret_6m: rnd(C[n - 1] / C[n - 127] - 1, 4),
  };
}

function lvExtra(B) {                              // = breakout_scanner.extra_metrics
  const n = B.length;
  const C = B.map(b => b.c), O = B.map(b => b.o), H = B.map(b => b.h), L = B.map(b => b.l), V = B.map(b => b.v);
  const close = C[n - 1], prev = C[n - 2];
  const ma = (k, s = 0) => n < k + s ? null : mean(C.slice(n - k - s, n - s));
  const r = (x, d = 4) => rnd(x, d);
  const ratio = (a, b) => a == null || b == null || b === 0 ? null : a / b - 1;
  const mas = Object.fromEntries([5, 10, 20, 50, 60, 150, 200].map(k => [k, ma(k)]));
  const vol20 = mean(V.slice(n - 21, n - 1)), vol50 = mean(V.slice(n - 51, n - 1));
  const out = {
    chg: r(close / prev - 1), body: r(close / O[n - 1] - 1),
    vol_x20: vol20 ? r(V[n - 1] / vol20, 2) : null, vol_up: V[n - 1] > V[n - 2],
    high_today: r(H[n - 1], 2), high3: r(Math.max(...tail(H, 3)), 2),
  };
  if (n >= 60) {
    const below = [];
    for (let i = n - 60; i < n; i++) below.push(i >= 49 && C[i] < mean(C.slice(i - 49, i + 1)));
    below.reverse();
    const k = below.findIndex(b => !b);
    out.below50_days = k < 0 ? below.length : k;
  } else out.below50_days = null;
  for (const k of [10, 20, 50, 60, 150, 200]) out[`d_ma${k}`] = r(ratio(close, mas[k]));
  out.ma50_gt_150 = mas[50] == null || mas[150] == null ? null : mas[50] > mas[150];
  out.ma150_gt_200 = mas[150] == null || mas[200] == null ? null : mas[150] > mas[200];
  out.ma200_slope = r(ratio(mas[200], ma(200, 22)));
  out.ma50_slope = r(ratio(mas[50], ma(50, 10)));
  const w = tail(B, 250);
  out.from_52w_low = r(close / Math.min(...w.map(b => b.l)) - 1);
  out.from_52w_high = r(close / Math.max(...w.map(b => b.h)) - 1);
  if (n >= 192) {
    const rng = B.slice(n - 101, n - 1);
    const rh = Math.max(...rng.map(b => b.h)), rl = Math.min(...rng.map(b => b.l));
    Object.assign(out, {rng100_hi: r(rh, 2), rng100_lo: r(rl, 2), rng100_depth: r((rh - rl) / rh),
      d_rng100_hi: r(close / rh - 1), d_rng100_lo: r(close / rl - 1),
      ma150_slope: r(ratio(mas[150], ma(150, 20))), ma150_slope_prev: r(ratio(ma(150, 20), ma(150, 40)))});
  } else for (const k of ["rng100_hi", "rng100_lo", "rng100_depth", "d_rng100_hi", "d_rng100_lo", "ma150_slope", "ma150_slope_prev"]) out[k] = null;
  out.vol_x50 = vol50 ? r(V[n - 1] / vol50, 2) : null;
  // 口袋支點: 前 10 天的下跌日 (第一天和自己的開盤比) 最大量
  const p10 = B.slice(n - 11, n - 1);
  const downV = p10.filter((b, i) => b.c < (i ? p10[i - 1].c : b.o)).map(b => b.v);
  const maxDown = downV.length ? Math.max(...downV) : 0;
  out.pp_vol_ratio = maxDown ? r(V[n - 1] / maxDown, 2) : 99.0;
  const rngs = B.map((b, i) => i ? (b.h - b.l) / C[i - 1] : NaN);
  out.nr7_prev = n > 9 ? rngs[n - 2] <= Math.min(...rngs.slice(n - 8, n - 1)) : null;
  out.range5_prev = r(mean(rngs.slice(n - 6, n - 1)));
  const sqAt = end => {
    const cc = C.slice(end - 20, end), m = mean(cc);
    const sd = Math.sqrt(mean(cc.map(x => (x - m) ** 2)));
    const tr = [];
    for (let i = end - 20; i < end; i++) {
      const pc = i ? C[i - 1] : NaN;
      tr.push(Math.max(...[H[i] - L[i], Math.abs(H[i] - pc), Math.abs(L[i] - pc)].filter(isFinite)));
    }
    const atr = mean(tr);
    return m + 2 * sd < m + 1.5 * atr && m - 2 * sd > m - 1.5 * atr;
  };
  if (n >= 30) {
    out.sq_now = sqAt(n); out.sq_prev = sqAt(n - 1);
    let k = 0; for (let i = 0; i < 10; i++) k += sqAt(n - 1 - i) ? 1 : 0;
    out.sq_days = k;
    const mid = (Math.max(...tail(H, 20)) + Math.min(...tail(L, 20))) / 2;
    out.sq_mom = r(close / ((mid + mas[20]) / 2) - 1);
  } else { out.sq_now = out.sq_prev = out.sq_mom = null; out.sq_days = 0; }
  if (n >= 62) {
    const pm = [5, 10, 20, 60].map(k => ma(k, 1));
    out.ma_spread_prev = r((Math.max(...pm) - Math.min(...pm)) / prev);
    out.above_all_ma = close > Math.max(mas[5], mas[10], mas[20], mas[60]);
  } else { out.ma_spread_prev = null; out.above_all_ma = null; }
  out.runup10 = r(C[n - 2] / Math.min(...L.slice(n - 12, n - 2)) - 1);
  out.break_prev_low = close < L[n - 2];
  out.first_break = close < L[n - 2] && [0, 1, 2, 3, 4].every(i => C[n - 6 + i] >= L[n - 7 + i]);
  if (n >= 64) {
    out.death_cross = mas[5] < mas[20] && ma(5, 3) >= ma(20, 3);
    out.break_low20 = close < Math.min(...L.slice(n - 21, n - 1));
  } else { out.death_cross = null; out.break_low20 = null; }
  Object.assign(out, lvIgnite(H, L, C, V));
  Object.assign(out, lvLubase(H, L, C));
  return out;
}

// = breakout_scanner.lubase_track (只取最後一天)
function lvLubase(H, L, C) {
  const n = C.length, t = n - 1;
  const lu = i => i >= 1 && lvIsLu(C[i - 1], C[i], H[i]) && C[i] / C[i - 1] - 1 <= 0.105;
  if (t < 70) return {lb_lu: false, lb_rng60: null, lb_spread: null, lb_slope60: null, lb_d_hi60: null, lb_lu60: null,
    lbw_rng60: null, lbw_spread: null, lbw_hi60: null, lbw_gap: null};
  const hi60 = Math.max(...H.slice(t - 60, t)), lo60 = Math.min(...L.slice(t - 60, t));
  const maAt = (k, e) => mean(C.slice(e - k + 1, e + 1));
  const pm = [5, 20, 60].map(k => maAt(k, t - 1));
  let cnt = 0; for (let i = t - 60; i < t; i++) cnt += lu(i) ? 1 : 0;
  const hiw = Math.max(...H.slice(t - 59, t + 1)), low = Math.min(...L.slice(t - 59, t + 1)), tm = [5, 20, 60].map(k => maAt(k, t));
  return {lb_lu: lu(t), lb_rng60: rnd(hi60 / lo60 - 1, 4), lb_spread: rnd(Math.max(...pm) / Math.min(...pm) - 1, 4),
    lb_slope60: rnd(maAt(60, t) / maAt(60, t - 10) - 1, 4), lb_d_hi60: rnd(C[t] / hi60 - 1, 4), lb_lu60: cnt,
    // 蓄勢名單: 含今天的 60 日高低、今天的 5/20/60 日線
    lbw_rng60: rnd(hiw / low - 1, 4), lbw_spread: rnd(Math.max(...tm) / Math.min(...tm) - 1, 4), lbw_hi60: rnd(hiw, 2), lbw_gap: rnd(1 - C[t] / hiw, 4)};
}

// = breakout_scanner.ignite_track (只取最後一天)
const LV_IGN = {vol_mult: 6, min_ret: 0.05, base_rng: 1.5, lookback: 60, max_days: 60, min_days: 5, trig_vm: 2, trig_ret: 0.03, hold_v: 2.5};
function lvIgnite(H, L, C, V, P = LV_IGN) {
  const n = C.length, lb = P.lookback;
  const median = a => { const s = [...a].sort((x, y) => x - y), k = s.length >> 1; return s.length % 2 ? s[k] : (s[k - 1] + s[k]) / 2; };
  let act = [], last = null;
  for (let t = 0; t < n; t++) {
    const ret = t && C[t - 1] > 0 ? C[t] / C[t - 1] - 1 : NaN;
    act = act.filter(a => C[t] >= a.lo);
    let hit = null;
    for (const a of act) {
      const hv = a.k ? a.vs / a.k / a.base : NaN;
      if (t - a.ig >= P.min_days && C[t] > a.hi && V[t] >= P.trig_vm * a.base && ret >= P.trig_ret && hv >= P.hold_v) { hit = a; break; }
    }
    const show = hit || act[0] || null;
    if (t === n - 1) last = show && {ign_days: t - show.ig, ign_low: rnd(show.lo, 4), ign_hi: rnd(show.hi, 4),
      ign_hold_vx: show.k ? rnd(show.vs / show.k / show.base, 4) : null, ign_vx: rnd(V[t] / show.base, 4), ign_trig: !!hit};
    if (hit) act = [];
    else {
      for (const a of act) { a.hi = Math.max(a.hi, H[t]); a.vs += V[t]; a.k++; }
      act = act.filter(a => t + 1 - a.ig <= P.max_days);
    }
    if (t >= lb) {
      const base = median(V.slice(t - lb, t)), lo60 = Math.min(...L.slice(t - lb, t));
      if (base > 0 && lo60 > 0 && V[t] >= P.vol_mult * base && ret >= P.min_ret && Math.max(...H.slice(t - lb, t)) / lo60 <= P.base_rng)
        act.push({ig: t, lo: L[t], base, hi: H[t], vs: 0, k: 0});
    }
  }
  return last || {ign_days: null, ign_low: null, ign_hi: null, ign_hold_vx: null, ign_vx: null, ign_trig: false};
}

// alerts.py
const lvTick = px => px < 10 ? 0.01 : px < 50 ? 0.05 : px < 100 ? 0.1 : px < 500 ? 0.5 : px < 1000 ? 1.0 : 5.0;
const lvLimitUp = prev => { const raw = prev * 1.1, t = lvTick(raw); return Math.floor(raw / t + 1e-6) * t; };
const lvIsLu = (prev, close, high) => {
  if (!(prev > 0 && close > 0)) return false;
  const lim = lvLimitUp(prev);
  return close >= high * 0.999 && (close >= lim - lvTick(lim) / 2 || close / prev - 1 >= 0.095);
};
function lvPriceFlags(B, gapMax) {
  const n = B.length;
  if (n < 3) return {gap: null, lu: 0, lu_prev: false, nochase: null};
  const lu = [];
  for (let i = Math.max(1, n - 10); i < n; i++) lu.push(lvIsLu(B[i - 1].c, B[i].c, B[i].h));
  let s = 0; for (let i = lu.length - 1; i >= 0 && lu[i]; i--) s++;
  return {gap: B[n - 2].c > 0 ? rnd(B[n - 1].o / B[n - 2].c - 1, 4) : null, lu: s,
    lu_prev: lu.length >= 2 ? lu[lu.length - 2] : false, nochase: rnd(B[n - 1].c * (1 + gapMax), 2)};
}
function lvMarginFlags(mg, close, turnover20, a) {
  if (!mg || mg[0] == null || mg[1] == null) return {margin_chg: null, margin_pct: null, margin_x: null, margin_hot: false};
  const [prev, bal] = mg, chg = bal - prev;
  const lots20 = close ? turnover20 / close / 1000 : 0;
  const pct = prev > 0 ? chg / prev : null, x = lots20 ? chg / lots20 : null;
  const hot = chg >= a.margin_min_lots && ((pct != null && pct >= a.margin_pct) || (x != null && x >= a.margin_x));
  return {margin_chg: pyRound(chg), margin_pct: rnd(pct, 4), margin_x: rnd(x, 3), margin_hot: hot};
}
// tw_data.streak: 從最新一天往回數連買(+)/連賣(-)天數，缺資料或 0 就停
function lvStreak(vals) {
  let s = 0;
  for (let i = vals.length - 1; i >= 0; i--) {
    const x = vals[i];
    if (x == null || x === 0) break;
    if (s === 0) s = x > 0 ? 1 : -1;
    else if ((x > 0) === (s > 0)) s += s > 0 ? 1 : -1;
    else break;
  }
  return s;
}

// ---------- 法人 / 融資 / 營收 / EPS (FinMind) ----------
// 法人: 外資 = Foreign_Investor (不含外資自營商，同證交所「外陸資買賣超」)；自營商 = 自行買賣 + 避險。單位股。
function parseInsti(rows, days = 10) {
  const by = {};
  for (const r of rows) {
    const d = r.date, x = (+r.buy || 0) - (+r.sell || 0);
    const o = by[d] ||= {trust: null, foreign: null, dealer: null};
    if (r.name === "Investment_Trust") o.trust = (o.trust || 0) + x;
    else if (r.name === "Foreign_Investor") o.foreign = (o.foreign || 0) + x;
    else if (r.name === "Dealer_self" || r.name === "Dealer_Hedging") o.dealer = (o.dealer || 0) + x;
  }
  const dates = Object.keys(by).sort().slice(-days);
  if (!dates.length) return null;
  // 掃描程式: 沒有投信資料的那天當 0 (證交所表格裡沒這檔 = 沒買賣)
  return {dates, trust: dates.map(d => by[d].trust ?? 0), foreign: dates.map(d => by[d].foreign), dealer: dates.map(d => by[d].dealer)};
}
function parseMargin(rows) {
  const ok = rows.filter(r => r.MarginPurchaseTodayBalance != null && r.MarginPurchaseYesterdayBalance != null).sort((a, b) => a.date < b.date ? -1 : 1);
  const r = ok.at(-1);
  return r ? {date: r.date, prev: +r.MarginPurchaseYesterdayBalance, bal: +r.MarginPurchaseTodayBalance} : null;
}
const rocYm = (y, m) => `${y - 1911}${String(m).padStart(2, "0")}`;
// 月營收: 年增 / 月增 / 今年累計年增 (%)，加上近 6 個月 [民國年月, 營收(千元), 年增%, 月增%]
function parseRevenue(rows) {
  const by = {};
  for (const r of rows) {
    const y = +r.revenue_year, m = +r.revenue_month, v = +r.revenue;
    if (y && m && isFinite(v)) by[y * 100 + m] = v;
  }
  const keys = Object.keys(by).map(Number).sort((a, b) => a - b);
  if (!keys.length) return null;
  const prevM = k => k % 100 === 1 ? k - 100 + 11 : k - 1;
  const pc = (a, b) => a == null || !b ? null : (a / b - 1) * 100;
  const row = k => [rocYm(Math.floor(k / 100), k % 100), by[k] == null ? null : by[k] / 1000,
    rnd(pc(by[k], by[k - 100]), 2), rnd(pc(by[k], by[prevM(k)]), 2)];
  const L = keys.at(-1), y = Math.floor(L / 100), m = L % 100;
  let cur = 0, last = 0, full = true;
  for (let i = 1; i <= m; i++) {
    if (by[y * 100 + i] == null || by[(y - 1) * 100 + i] == null) { full = false; break; }
    cur += by[y * 100 + i]; last += by[(y - 1) * 100 + i];
  }
  const six = [];
  for (let k = L, i = 0; i < 6; i++, k = prevM(k)) six.unshift(row(k));
  return {rev_yoy: row(L)[2], rev_mom: row(L)[3], rev_cum_yoy: full ? rnd(pc(cur, last), 2) : null, rev_month: rocYm(y, m), six};
}
// EPS: FinMind 是單季 EPS；網頁的 eps 欄是「年初累計」(和財報、掃描程式一樣)
function parseEps(rows) {
  const q = rows.filter(r => r.type === "EPS" && r.value != null && isFinite(+r.value))
    .map(r => { const [y, mo] = r.date.split("-").map(Number); return {y, q: Math.ceil(mo / 3), v: +r.value}; })
    .sort((a, b) => a.y - b.y || a.q - b.q);
  if (!q.length) return null;
  const last = q.at(-1);
  const cum = q.filter(x => x.y === last.y && x.q <= last.q);
  const label = x => `${x.y - 1911}Q${x.q}`;
  return {eps: cum.length === last.q ? rnd(cum.reduce((s, x) => s + x.v, 0), 2) : null, eps_q: label(last),
    four: q.slice(-4).map(x => [label(x), rnd(x.v, 2)])};
}
async function stockInfo(code) {
  const m = stocks.find(x => x.code === code);
  if (m) return {name: m.name, industry: m.industry, market: m.market};
  const key = "bo_live_info_" + code;
  try { const c = JSON.parse(sessionStorage.getItem(key)); if (c) return c; } catch {}
  const rows = (await finmind("TaiwanStockInfo", code)).filter(r => r.stock_id === code);
  if (!rows.length) return null;
  const GEN = ["電子工業", "其他", "化學生技醫療", "創新板股票", "所有證券", "大盤"];
  const r = rows.find(x => !GEN.includes(x.industry_category)) || rows[0];
  const info = {name: r.stock_name, industry: r.industry_category, market: r.type === "tpex" ? "TWO" : r.type === "twse" ? "TW" : null};
  try { sessionStorage.setItem(key, JSON.stringify(info)); } catch {}
  return info;
}

// RS: 1M/3M/6M 漲幅在全市場的百分位取最高 (= rs_table，比較對象用最近一次掃描的可篩選股票)
// 掃描檔有全市場分位表 (rs_dist) 時，和掃描程式一樣對全市場排名；舊的掃描檔只能和網頁上的股票比
function qPct(q, x) {
  const n = q.length - 1;
  if (x < q[0]) return 0;
  if (x > q[n]) return 1;
  let i = 0; while (i <= n && q[i] < x) i++;   // 第一個 >= x 的點
  let j = i; while (j <= n && q[j] === x) j++; // q[i..j-1] 都等於 x：取中間
  if (j > i) return ((i + j - 1) / 2) / n;
  return (i - 1 + (x - q[i - 1]) / (q[i] - q[i - 1])) / n;
}
function lvRs(code, m) {
  if (m.ret_6m == null) return 0;
  const D = current?.rs_dist;
  if (D?.ret_6m?.length) {
    let best = 0;
    for (const k of ["ret_1m", "ret_3m", "ret_6m"]) if (m[k] != null && D[k]?.length) best = Math.max(best, qPct(D[k], m[k]));
    LV.rsFull = true;
    return rnd(best, 4);
  }
  LV.rsFull = false;
  let best = 0;
  for (const k of ["ret_1m", "ret_3m", "ret_6m"]) {
    const xs = stocks.filter(s => s.code !== code && s[k] != null).map(s => s[k]);
    if (!xs.length) return null;
    const less = xs.filter(x => x < m[k]).length, eq = xs.filter(x => x === m[k]).length;
    best = Math.max(best, (less + (eq + 1) / 2) / (xs.length + 1));
  }
  return rnd(best, 4);
}

// ---------- 給 K 線圖用的 json (= build_site.chart_json) ----------
function lvChartJson(B, base, insti, fund) {
  const bm = (bars, mas, nBars) => {
    const C = bars.map(b => b.c), r2 = x => rnd(x);
    const s = Math.max(0, bars.length - nBars), t = bars.map(b => b.d);
    const out = bars.slice(s).map(b => [b.d, r2(b.o), r2(b.h), r2(b.l), r2(b.c), Math.round(b.v)]);
    const ma = {};
    for (const k of mas) {
      ma["ma" + k] = [];
      for (let i = s; i < bars.length; i++) if (i >= k - 1) ma["ma" + k].push([t[i], r2(mean(C.slice(i - k + 1, i + 1)))]);
    }
    return {bars: out, ma, d0: t[s]};
  };
  // 週K: 依週五為一週分組，日期用那週最後一個交易日
  const wk = [];
  for (const b of B) {
    const dt = new Date(b.d + "T00:00:00Z"), dow = dt.getUTCDay();
    const fri = dayAdd(b.d, (5 - dow + 7) % 7);
    const g = wk.at(-1);
    if (g && g.k === fri) { g.h = Math.max(g.h, b.h); g.l = Math.min(g.l, b.l); g.c = b.c; g.v += b.v; g.d = b.d; }
    else wk.push({k: fri, d: b.d, o: b.o, h: b.h, l: b.l, c: b.c, v: b.v});
  }
  const D = bm(B, [10, 20, 50], 250), W = bm(wk, [10, 30, 40], 156);
  const from = D.d0 < W.d0 ? D.d0 : W.d0;
  return {bars: D.bars, ma: D.ma, w: {bars: W.bars, ma: W.ma},
    sig: (base?.sig || []).filter(x => x[0] >= from), insti, fund};
}

// ---------- 主流程 ----------
let liveCur = null;
async function liveLookup(raw) {
  const code = String(raw || "").trim().toUpperCase().replace(/\.(TWO?|TPEX)$/i, "");
  const msg = $("#lvMsg");
  if (!/^\d{4,6}[A-Z]?$/.test(code)) {
    const hit = stocks.find(s => s.name === String(raw).trim());
    if (hit) return liveLookup(hit.code);
    msg.innerHTML = '<span class="warn">請輸入股票代號（例如 2330）。名稱只認得最近一次掃描裡有的股票。</span>';
    return;
  }
  $("#lvq").value = code;
  msg.textContent = `抓 ${code} 的資料中…`;
  $("#lvGo").disabled = true;
  try {
    const today = tpeDay();
    const info = await stockInfo(code).catch(() => null);
    const viaProxy = !!LV.proxy();
    const [pxR, itR, mgR, rvR, epR, chR] = await Promise.allSettled([
      viaProxy ? yahooBars(code, info?.market) : finmindBars(code),
      finmind("TaiwanStockInstitutionalInvestorsBuySell", code, dayAdd(today, -45)),
      finmind("TaiwanStockMarginPurchaseShortSale", code, dayAdd(today, -30)),
      finmind("TaiwanStockMonthRevenue", code, `${+today.slice(0, 4) - 2}-01-01`),
      finmind("TaiwanStockFinancialStatements", code, dayAdd(today, -365 * 3)),
      fetchChart(code).then(r => r.ok ? r.json() : null).catch(() => null),
    ]);
    if (pxR.status === "rejected") throw pxR.reason;
    const px = pxR.value;
    const B = prepBars(px.bars);
    if (B.length < 130) throw new LiveErr(`${code} 的日K只有 ${B.length} 根（少於 130 根，掃描程式也不會算這檔）。代號打錯、剛上市或已下市？`);
    const market = info?.market || (px.market === "TWO" ? "TWO" : px.market === "TW" ? "TW" : null);
    const p = {base_max: +(CFG.base_max ?? 40), prior_lookback: +(CFG.prior_lookback ?? 63)};   // 盤整區定義 (config.json)
    const m = {...lvMetrics(B, p), ...lvExtra(B), code, name: info?.name || "", industry: info?.industry || "", market};
    m.rs = lvRs(code, m);
    const A = {streak_min: 3, gap_max: 0.05, margin_min_lots: 200, margin_pct: 0.10, margin_x: 0.20, ...(current?.alerts || {})};
    // 法人 (近 10 個有資料的交易日)
    const notes = [];
    let insti = null;
    if (itR.status === "fulfilled") {
      const it = parseInsti(itR.value);
      if (it) {
        const shares20 = m.close ? m.turnover20 / m.close : 0;
        const t5 = it.trust.slice(-5), f5 = it.foreign.slice(-5), tr = t5.filter(x => x != null);
        Object.assign(m, {trust_streak: lvStreak(t5), trust_lots: pyRound((it.trust.at(-1) || 0) / 1000),
          trust5_pct: tr.length && shares20 ? rnd(tr.reduce((s, x) => s + x, 0) / (shares20 * tr.length), 4) : null,
          foreign_streak: lvStreak(f5), foreign_lots: pyRound((it.foreign.at(-1) || 0) / 1000),
          trust_days: lvStreak(it.trust), foreign_days: lvStreak(it.foreign)});
        const lots = a => a.map(x => x == null ? null : pyRound(x / 1000));
        insti = {dates: it.dates, foreign: lots(it.foreign), trust: lots(it.trust), dealer: lots(it.dealer)};
        if (it.dates.at(-1) < B.at(-1).d) notes.push(`法人只到 ${it.dates.at(-1).slice(5)}（當天的通常 15:00 後才公布）`);
      } else notes.push("法人：沒有資料");
    } else notes.push("法人：" + itR.reason.message);
    if (!insti) Object.assign(m, {trust_streak: null, trust_lots: null, trust5_pct: null, foreign_streak: null, foreign_lots: null, trust_days: null, foreign_days: null});
    // 融資
    const mg = mgR.status === "fulfilled" ? parseMargin(mgR.value) : null;
    Object.assign(m, lvMarginFlags(mg && [mg.prev, mg.bal], m.close, m.turnover20, A));
    m._margin_date = mg?.date || null;
    if (mgR.status === "rejected") notes.push("融資：" + mgR.reason.message);
    else if (!mg) notes.push("融資：沒有資料");
    Object.assign(m, lvPriceFlags(B, A.gap_max));
    // 營收 / EPS
    const rv = rvR.status === "fulfilled" ? parseRevenue(rvR.value) : null;
    const ep = epR.status === "fulfilled" ? parseEps(epR.value) : null;
    Object.assign(m, {rev_yoy: rv?.rev_yoy ?? null, rev_mom: rv?.rev_mom ?? null, rev_cum_yoy: rv?.rev_cum_yoy ?? null,
      eps: ep?.eps ?? null, eps_q: ep?.eps_q ?? null});
    if (rvR.status === "rejected") notes.push("營收：" + rvR.reason.message);
    if (epR.status === "rejected") notes.push("EPS：" + epR.reason.message);
    const fund = rv || ep ? {rev: rv?.six || [], eps: ep?.four || []} : null;
    // 落後股: 用最近一次掃描的結果 (要全市場同族群比較，單檔即時算不出來)
    m.lag_of = LAG[code]?.group || null;
    // 策略 (用你在網頁上存的條件，和表格一樣)
    const hasChips = m.trust_streak != null;
    const list = STRATS.filter(s => !s.view && (s.needs !== "chips" || hasChips));
    const res = list.map(s => {
      const ps = paramsFor(s), ch = s.checks(m, ps), fail = ch.filter(c => !c.ok);
      return {s, ps, ok: !fail.length, fail: fail[0], st: fail.length ? null : s.status(m, ps)};
    });
    m._hits = res.filter(x => x.ok).map(x => x.s.id);
    liveCur = {code, m, B, px, res, notes, insti, fund, chart: chR.status === "fulfilled" ? chR.value : null, at: Date.now()};
    msg.textContent = "";
    await liveShow(liveCur);
  } catch (e) {
    console.error(e);
    msg.innerHTML = `<span class="warn">${esc(code)} 查詢失敗：${esc(e instanceof LiveErr ? e.message : e.message || e)}</span>`;
  } finally { $("#lvGo").disabled = false; }
}

async function liveShow(L) {
  const {code, m, B, px, res} = L;
  const hit = res.find(x => x.ok && x.s.dir === "up") || res.find(x => x.ok);
  const s0 = hit?.s || SBYID.qm;
  const [entry, stop] = hit ? s0.plan(m, hit.st) : planLong(m);
  const risk = Math.abs(entry - stop) / entry * 100;
  const i = {status: "LIVE", code, name: m.name, industry: m.industry, close: m.close, chg: m.chg,
    entry: rnd(entry), stop: rnd(stop), risk: rnd(risk), lots: "—", rs: m.rs, m};
  selected = code;
  $("#chartCard").style.display = "block";
  $("#cTitle").textContent = `${code} ${m.name}　${m.industry || ""}　即時查詢`;
  const last = B.at(-1), hm = new Date(Date.now() + 8 * 3600e3).toISOString().slice(11, 16);
  const intraday = last.d === tpeDay() && hm < "13:31";
  const when = px.asof ? new Date(px.asof * 1000 + 8 * 3600e3).toISOString().slice(5, 16).replace("T", " ") : last.d.slice(5);
  const scan = stocks.find(x => x.code === code);
  const pc = v => v == null ? "—" : `<b class="${v > 0 ? "pos" : v < 0 ? "neg" : ""}">${v > 0 ? "+" : ""}${(v * 100).toFixed(2)}%</b>`;
  const kv = [
    ["價格", `<b>${cell(m.close)}</b> ${pc(m.chg)}`],
    ["資料", `${esc(when)}${intraday ? '<span class="tag warn">盤中，量還沒走完</span>' : ""}<span class="sub"> ${esc(px.src)}</span>`],
    ["即時符合", m._hits.length ? `<b>${esc(m._hits.map(NAME).join("、"))}</b>` : "沒有符合任何策略"],
    ...(scan ? [[`掃描 ${esc(current?.date?.slice(5) || "")} 符合`, (scan._hits || []).length ? esc(scan._hits.map(NAME).join("、")) : "沒有"]] : [["掃描", '<span class="sub">不在最近一次掃描的可篩選範圍</span>']]),
    [hit ? (s0.dir === "down" ? "參考價" : "進場") : "參考價", `${i.entry}`],
    [s0.dir === "down" ? "停損(空)" : "停損", `${i.stop}（${cell(i.risk)}%）`],
    ["RS", m.rs == null ? "—" : fv(m.rs, "rs")], ["ADR", fv(m.adr, "%r")], ["20日均成交值", fv(m.turnover20 / 1e8) + " 億"],
  ];
  $("#cKv").innerHTML = kv.map(([k, v]) => `<span>${esc(k)} ${v}</span>`).join("") +
    ` <a href="https://tw.tradingview.com/chart/?symbol=${m.market === "TWO" ? "TPEX" : "TWSE"}%3A${encodeURIComponent(code)}" target="_blank" rel="noopener">TradingView ↗</a>`;
  const lines = [...(hit ? s0.lines(m) : [["盤整高點", m.pivot, "#2563d9"]]), ["停損", i.stop, s0.dir === "down" ? "#22915a" : "#d93838"]].filter(l => l[1] != null);
  const j = lvChartJson(B, L.chart, L.insti, L.fund);
  $("#members").innerHTML = liveTable(L);
  await drawCandles(i, lines, {ok: true, _json: j});
}

// 每個策略: 成立 / 卡在哪一關 (實際值 vs 門檻)
function liveTable(L) {
  const {res, notes} = L;
  const row = x => {
    const f = x.fail;
    const out = x.ok ? `<span class="badge ${x.s.dir === "down" ? "DOWN" : "TRIGGERED"}">${esc(x.s.statuses?.[x.st] || "符合")}</span>` :
      `<span class="sub">✗ ${esc(f.label || f.stage)}</span>`;
    const det = x.ok ? "" : [f.actual, f.need].every(v => v != null) ? `${esc(f.actual)} <span class="sub">需 ${esc(f.need)}</span>` : "";
    return `<tr><td class="l">${esc(x.s.name)}</td><td class="l">${out}</td><td class="l">${det}</td></tr>`;
  };
  const up = res.filter(x => x.s.dir === "up"), down = res.filter(x => x.s.dir === "down");
  return `<h3>各策略即時結果 <span class="sub">（用你在網頁上存的條件）</span></h3>
    <div class="tablewrap" style="max-height:none"><table><thead><tr><th class="l">策略</th><th class="l">結果</th><th class="l">沒過的那一關</th></tr></thead><tbody>
    <tr><td class="l" colspan="3"><b>起漲</b></td></tr>${up.map(row).join("")}
    <tr><td class="l" colspan="3"><b>起跌</b></td></tr>${down.map(row).join("")}</tbody></table></div>` +
    (notes.length ? `<div class="sub" style="margin-top:6px">${notes.map(esc).join("；")}</div>` : "") +
    `<div class="sub" style="margin-top:4px">${LV.rsFull ? "RS 用最近一次掃描的全市場漲幅分位來比" : "RS 和最近一次掃描的網頁股票比（掃描程式更新後會改成和全市場比）"}；落後股沿用最近一次掃描的結果。圖上的歷史訊號標記來自每天的掃描${L.chart ? "" : "（這檔沒有，所以不標）"}。</div>`;
}

// ---------- 畫面 ----------
function liveInit() {
  const box = $("#liveCard");
  if (!box) return;
  $("#lvProxy").value = store.get("bo_live_proxy", "");
  $("#lvToken").value = store.get("bo_live_token", "");
  const saveCfg = () => { store.set("bo_live_proxy", $("#lvProxy").value.trim()); store.set("bo_live_token", $("#lvToken").value.trim()); liveSrcHint(); };
  $("#lvProxy").onchange = saveCfg; $("#lvToken").onchange = saveCfg;
  $("#lvGo").onclick = () => liveLookup($("#lvq").value);
  $("#lvq").onkeydown = e => { if (e.key === "Enter") liveLookup($("#lvq").value); };
  liveSrcHint();
}
function liveSrcHint() {
  $("#lvSrc").textContent = LV.proxy() ? "股價：Yahoo（經你的代理，盤中有今天的K棒）" : "股價：FinMind（收盤後更新）";
}
liveInit();
