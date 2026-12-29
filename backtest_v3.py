# backtest_v3.py — 《大回测寻龙》回测引擎 v3
# 相对 v2 只改了「取数层 + 并发 + 日志」，公式区一字未动。
#
# v2 卡死 23 分钟的真因（已实测复现）：
#   1) 腾讯 ifzq 接口单次最多只返回 640 根K线（任何 count / 日期参数都无效）。
#      v2 拿 640 根后判断"历史不够早"，于是每一只票都再打一次东财。
#   2) 东财接口在境外/CI 环境经常 503，v2 把它当"限流"处理：
#      _th_interval 被抬到 3.0 秒并长期不回落 → 全局被压到 0.33 请求/秒，
#      3000 只票 = 2.5 小时，而且是静默的。
#   3) 所有 print 没 flush，Actions 管道是全缓冲，日志卡在缓冲区里不吐出来，
#      看起来像"卡死"，其实在跑。
#
# v3 的做法：
#   A 首选新浪 K 线接口：一次请求直接返回 3000 根（全历史），0.2~0.3 秒。
#     成交量单位是"股"，已除以 100 统一成"手"，与腾讯口径一致，TUR 不会偏 100 倍。
#   B 新浪失败才回落到腾讯(640根)，再回落东财，请求数从"每票 2~4 次"降到"每票 1 次"。
#   C 全局限速改成"预约时间片"，不再持锁 sleep；被限流升速上限 1.2 秒，成功一次就回落。
#   D 每 25 只打一次进度 + 每 15 秒心跳，带速率与 ETA，永不再"看起来卡死"。
#   E 新增 --budget 时限护栏：到点就停止派发新任务，已拿到的照样出结果。
#   F 线程数默认 12，请求间隔默认 0.08 秒（约 12 请求/秒），全市场约 4~6 分钟。

import json
import os
import sys
import time
import random
import argparse
import threading
import gzip
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import numpy as np
import pandas as pd

# ---------------------------------------------------------------- 参数
MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")
TIMEOUT = (5, 20)             # (连接, 读取)
MAX_WORKERS = 12
MIN_INTERVAL = 0.08           # 全局最小请求间隔（秒）≈ 12 req/s
MAX_INTERVAL = 1.20           # 被拦截时最多退到这么慢，不再无限退
MAX_RETRY = 3
CACHE_DIR = "cache/kline"
DEFAULT_FEE = 0.00025
DEFAULT_STAMP = 0.0005
DEFAULT_SLIP = 0.001
OUT_PATH = "data/backtest_v3.json"
FAIL_PATH = "data/backtest_v3.failed.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36",
           "Referer": "https://finance.sina.com.cn/"}
EXPECT_MIN_STOCKS = 2500
MIN_BARS = 150              # 与 scan.py 一致：K线不足 150 根的票直接丢弃
HOLDS = (3, 5, 10)
FORBIDDEN_OUT = ("candidates.json", "backtest.json", "backtest_v2.json", "scan.py", "scan.yml")


# ---------------------------------------------------------------- 日志（必须 flush）
def log(*a):
    print(*a, flush=True)


try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass


# ---------------------------------------------------------------- 会话与限速
_local = threading.local()
_pace_lock = threading.Lock()
_last_slot = [0.0]
_interval = [MIN_INTERVAL]
_floor = [MIN_INTERVAL]
_nreq = [0]


def _sess():
    """每线程一个 Session，复用 TCP/TLS，实测比 requests.get 快 30% 以上。"""
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        ad = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0)
        s.mount("https://", ad)
        s.mount("http://", ad)
        _local.s = s
    return s


def _pace():
    """预约一个发送时间片：锁只占几微秒，sleep 在锁外，多线程才不会互相排队。"""
    with _pace_lock:
        t = max(_last_slot[0], time.time())
        _last_slot[0] = t + _interval[0]
    wait = t - time.time()
    if wait > 0:
        time.sleep(wait)


def _get(url, tries=MAX_RETRY, base_gap=0.4):
    """限速 + 指数退避；被限流则整体降速（有上限），成功一次就快速恢复。"""
    last = None
    for k in range(tries):
        _pace()
        try:
            with _pace_lock:
                _nreq[0] += 1
            r = _sess().get(url, timeout=TIMEOUT)
            if r.status_code in (403, 429, 501, 502, 503):
                with _pace_lock:
                    _interval[0] = min(max(_interval[0] * 1.5, _interval[0] + 0.03), MAX_INTERVAL)
                raise RuntimeError(f"HTTP {r.status_code}")
            r.raise_for_status()
            if not (r.text or "").strip():
                raise RuntimeError("空响应")
            with _pace_lock:
                _interval[0] = max(_floor[0], _interval[0] * 0.88)
            return r
        except Exception as e:
            last = e
            time.sleep(base_gap * (2 ** k) + random.random() * 0.15)
    raise RuntimeError(str(last)[:120])


def _get_json(url, tries=MAX_RETRY):
    """请求 + 解析一起重试：接口偶尔返回 200 空包，不能当成功。"""
    last = None
    for k in range(tries):
        try:
            return _get(url, tries=1).json()
        except Exception as e:
            last = e
            time.sleep(0.3 * (2 ** k) + random.random() * 0.2)
    raise RuntimeError(str(last)[:120])


# ---------------------------------------------------------------- 缓存
def _cache_path(symbol, adjust="qfq"):
    return os.path.join(CACHE_DIR, adjust, f"{symbol}.csv.gz")


def _cache_load(symbol, start, adjust="qfq"):
    p = _cache_path(symbol, adjust)
    if not os.path.exists(p):
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            df = pd.read_csv(f)
    except Exception:
        return None
    if df.empty or "date" not in df.columns or len(df) < MIN_BARS:
        return None
    need = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=15)).strftime("%Y-%m-%d")
    # 历史被截断（根数很足但起点很晚）说明是坏缓存，重抓；新股历史短属正常，直接用
    if df["date"].iat[0] > need and len(df) >= 1200:
        return None
    return df


def _cache_save(symbol, df, adjust="qfq"):
    os.makedirs(os.path.join(CACHE_DIR, adjust), exist_ok=True)
    try:
        with gzip.open(_cache_path(symbol, adjust), "wt", encoding="utf-8") as f:
            df.to_csv(f, index=False)
    except Exception:
        pass


# ---------------------------------------------------------------- 取数
def fetch_stock_list():
    """新浪主板列表。任一分页抓失败 -> 重试 -> 仍失败则抛错，绝不静默返回半张表。"""
    out, seen = [], set()
    for node in ("sh_a", "sz_a"):
        got = 0
        for page in range(1, 61):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}")
            try:
                arr = _get_json(url)
            except Exception as e:
                raise RuntimeError(f"[list] {node} 第{page}页抓取失败：{e}")
            if not arr:
                break
            for it in arr:
                code = str(it.get("code", "")).zfill(6)
                sym = it.get("symbol", "")
                if not (code and sym and code.startswith(MAIN_BOARD_PREFIX)):
                    continue
                if sym in seen:
                    continue
                seen.add(sym)
                try:
                    nmc = float(it.get("nmc") or 0)
                    trade = float(it.get("trade") or 0)
                except Exception:
                    nmc, trade = 0.0, 0.0
                out.append({"symbol": sym, "code": code, "name": it.get("name", "") or "",
                            "nmc": nmc, "trade": trade})
                got += 1
        log(f"[list] {node} 抓到 {got} 只")
        if got < 300:
            raise RuntimeError(f"[list] {node} 只拿到 {got} 只，抓取异常，终止")
    if len(out) < EXPECT_MIN_STOCKS:
        raise RuntimeError(f"[list] 全市场仅 {len(out)} 只 < {EXPECT_MIN_STOCKS}，终止")
    return out


def _norm(rows):
    df = pd.DataFrame(rows)
    df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    return df


def fetch_kline_sina(symbol, start, end):
    """新浪：一次拿 3000 根全历史，0.2~0.3 秒。成交量单位=股 -> 换算成手。"""
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen=3000")
    j = _get_json(url, tries=2)
    if not j:
        return None, 0
    rows = []
    for x in j:
        try:
            rows.append({"date": str(x["day"])[:10], "open": float(x["open"]),
                         "close": float(x["close"]), "high": float(x["high"]),
                         "low": float(x["low"]), "volume": float(x["volume"]) / 100.0})
        except Exception:
            continue
    if not rows:
        return None, 0
    df = _norm(rows)
    return df, len(df)


def fetch_kline_tencent(symbol, start, end):
    """腾讯前复权兜底（单次最多 640 根）。"""
    url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,{start},{end},640,qfq")
    j = _get_json(url, tries=2)
    node = (j.get("data") or {}).get(symbol) or {}
    bars = node.get("qfqday") or node.get("day") or []
    rows = []
    for b in bars:
        try:
            rows.append({"date": str(b[0]), "open": float(b[1]), "close": float(b[2]),
                         "high": float(b[3]), "low": float(b[4]), "volume": float(b[5])})
        except Exception:
            continue
    if not rows:
        return None, 0
    return _norm(rows), len(rows)


def fetch_kline_em(symbol, start, end):
    """东财前复权兜底。"""
    secid = ("1." if symbol.startswith("sh") else "0.") + symbol[2:]
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
           f"?secid={secid}&klt=101&fqt=1&beg={start.replace('-', '')}&end={end.replace('-', '')}"
           "&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56&ut=fa5fd1943c7b386f172d6893dbfba10b")
    try:
        j = _get_json(url, tries=1)
    except Exception:
        return None, 0
    kl = ((j.get("data") or {}).get("klines")) or []
    rows = []
    for line in kl:
        p = str(line).split(",")
        if len(p) < 6:
            continue
        try:
            rows.append({"date": p[0], "open": float(p[1]), "close": float(p[2]),
                         "high": float(p[3]), "low": float(p[4]), "volume": float(p[5])})
        except Exception:
            continue
    if not rows:
        return None, 0
    return _norm(rows), len(rows)


def fetch_kline_tx_qfq(symbol, start, end):
    """腾讯前复权，分段拼接突破单次 640 根上限。实测两段锚点一致，可无缝合并。"""
    s0 = datetime.strptime(start, "%Y-%m-%d")
    cur = s0 - timedelta(days=520)
    today = datetime.now()
    windows = []
    for _ in range(6):                       # 每段 850 自然日 ≈ 585 交易日，稳在 640 根以内
        if cur >= today:
            break
        nxt = min(cur + timedelta(days=850), today)
        windows.append((cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
        cur = nxt
    rows = []
    for a, b in windows:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,{a},{b},640,qfq"
        try:
            j = _get_json(url, tries=2)
        except Exception:
            continue
        node = (j.get("data") or {}).get(symbol) or {}
        bars = node.get("qfqday") or node.get("day") or []
        for x in bars:
            try:
                rows.append({"date": str(x[0]), "open": float(x[1]), "close": float(x[2]),
                             "high": float(x[3]), "low": float(x[4]), "volume": float(x[5])})
            except Exception:
                continue
    if not rows:
        return None, 0
    df = _norm(rows)
    return df, len(df)


def _trim(df, start, warmup_days=520):
    """只留 起点前 520 天 到 今天，保证 ATR100/HHV120 有足够预热，又不浪费算力。"""
    cut = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=warmup_days)).strftime("%Y-%m-%d")
    d = df[df["date"] >= cut].reset_index(drop=True)
    return d if len(d) >= MIN_BARS else df


def fetch_kline_best(symbol, start, end, offline=False, refresh=False, adjust="none"):
    """缓存优先 -> 主源（none=新浪全历史 / qfq=腾讯前复权分段）-> 兜底。返回 (df, 根数, 来源)。"""
    if not refresh:
        df = _cache_load(symbol, start, adjust)
        if df is not None:
            return _trim(df, start), len(df), "cache"
    if offline:
        return None, 0, "offline_miss"

    if adjust == "qfq":
        df, n = fetch_kline_tx_qfq(symbol, start, end)
        src = "tencent_qfq"
        if df is None or n < MIN_BARS:
            df2, n2 = fetch_kline_sina(symbol, start, end)
            if df2 is not None and n2 > (n or 0):
                df, n, src = df2, n2, "sina"
    else:
        df, n = fetch_kline_sina(symbol, start, end)
        src = "sina"
        if df is None or n < MIN_BARS:
            df2, n2 = fetch_kline_tencent(symbol, start, end)
            if df2 is not None and n2 > (n or 0):
                df, n, src = df2, n2, "tencent"

    if df is None or n < MIN_BARS:
        df3, n3 = fetch_kline_em(symbol, start, end)
        if df3 is not None and n3 > (n or 0):
            df, n, src = df3, n3, "eastmoney"
    if df is None:
        return None, 0, "none"
    if n >= MIN_BARS:
        _cache_save(symbol, df, adjust)
    return _trim(df, start), n, src


# ---------------------------------------------------------------- 指标（公式区，一字未改）
def barslast_vec(bool_arr):
    n = len(bool_arr)
    idx = np.where(bool_arr, np.arange(n), -1)
    last = np.maximum.accumulate(idx)
    return np.where(last >= 0, np.arange(n) - last, -1)


def compute_indicators(df, capital_hand):
    """《大回测寻龙》原式实现。capital_hand 单位=手。"""
    d = df.copy()
    c, h, l, o, v = d["close"], d["high"], d["low"], d["open"], d["volume"]

    prev_c = c.shift(1)
    tr = np.maximum.reduce([
        (h - l).values, (h - prev_c).abs().values, (l - prev_c).abs().values,
    ])
    d["ATR20"] = pd.Series(tr, index=d.index).rolling(20).mean()
    d["ATR_MAX"] = d["ATR20"].rolling(100).max().shift(1)
    d["ATR_MIN"] = d["ATR20"].rolling(100).min().shift(1)
    d["ATR_POS"] = (d["ATR20"] - d["ATR_MIN"]) / (d["ATR_MAX"] - d["ATR_MIN"] + 0.001)
    d["T"] = 7 - 4 * d["ATR_POS"]
    d["N_var"] = np.where(d["ATR_POS"] < 0.5, 3, 2).astype(int)
    d["BS"] = (1.4 + 1.1 * d["ATR_POS"]) * 0.9

    d["H1"] = np.maximum(c, o)
    d["L1"] = np.minimum(c, o)

    # HH = REF(HHV(H1,120),1)
    d["HH"] = d["H1"].rolling(120).max().shift(1)
    cond_u = (c < d["HH"] * (1 - d["T"] / 100))
    ev2 = cond_u & cond_u.shift(1, fill_value=False)
    ev3 = ev2 & cond_u.shift(2, fill_value=False)
    every_u = np.where(d["N_var"].values == 2, ev2.values, ev3.values)
    bl_u = barslast_vec(every_u)
    pos = np.arange(len(bl_u))
    src_u = np.clip(pos - np.maximum(bl_u, 0), 0, len(bl_u) - 1)
    hh_arr = d["HH"].values
    ph_arr = hh_arr.copy()
    m_u = bl_u >= 0
    ph_arr[m_u] = hh_arr[src_u[m_u]]
    d["PH"] = ph_arr

    cond_p = (c >= d["PH"] * (1 - d["T"] / 100))
    ep2 = cond_p & cond_p.shift(1, fill_value=False)
    ep3 = ep2 & cond_p.shift(2, fill_value=False)
    every_p = np.where(d["N_var"].values == 2, ep2.values, ep3.values)
    d["PRESSURE"] = np.where(every_p, d["PH"], d["HH"])

    d["LL"] = d["L1"].rolling(120).min().shift(1)
    cond_l = (c > d["LL"] * (1 + d["T"] / 100))
    el2 = cond_l & cond_l.shift(1, fill_value=False)
    el3 = el2 & cond_l.shift(2, fill_value=False)
    every_l = np.where(d["N_var"].values == 2, el2.values, el3.values)
    bl_l = barslast_vec(every_l)
    src_l = np.clip(pos - np.maximum(bl_l, 0), 0, len(bl_l) - 1)
    ll_arr = d["LL"].values
    pl_arr = ll_arr.copy()
    m_l = bl_l >= 0
    pl_arr[m_l] = ll_arr[src_l[m_l]]
    d["PL"] = pl_arr

    cond_s = (c <= d["PL"] * (1 + d["T"] / 100))
    es2 = cond_s & cond_s.shift(1, fill_value=False)
    es3 = es2 & cond_s.shift(2, fill_value=False)
    every_s = np.where(d["N_var"].values == 2, es2.values, es3.values)
    d["SUPPORT"] = np.where(every_s, d["PL"], d["LL"])

    d["MA13"] = c.ewm(span=13, adjust=False).mean()
    d["MA55"] = c.ewm(span=55, adjust=False).mean()
    d["JC"] = (d["MA13"] > d["MA55"]) & (d["MA13"].shift(1) <= d["MA55"].shift(1))

    d["TUR"] = v / capital_hand * 100
    d["AVGTUR"] = d["TUR"].rolling(20).mean()
    d["MARKET_CAP"] = capital_hand * c / 1000000
    d["BASE_MULT"] = np.where(
        d["MARKET_CAP"] <= 50, 2.5,
        np.where(d["MARKET_CAP"] <= 200, 2.0,
                 np.where(d["MARKET_CAP"] <= 800, 1.5, 1.2)))
    d["STDTUR"] = d["TUR"].rolling(20).std()
    d["CV"] = d["STDTUR"] / d["AVGTUR"].replace(0, np.nan)
    d["HIGH_TURN"] = d["TUR"] > d["AVGTUR"] * (d["BASE_MULT"] + 2 * d["CV"])
    d["BIG_YANG"] = (c > o) & ((c - o) > d["BS"] * d["ATR20"])

    d["VOL_MA20"] = v.rolling(20).mean()
    d["VOL_MULT"] = np.where(
        d["MARKET_CAP"] <= 50, 1.5,
        np.where(d["MARKET_CAP"] <= 200, 1.3,
                 np.where(d["MARKET_CAP"] <= 800, 1.2, 1.1)))
    d["VOL_FILTER"] = v > d["VOL_MA20"] * d["VOL_MULT"]

    d["Q"] = d["PRESSURE"] - d["SUPPORT"]
    d["LOW_ZONE"] = c <= d["SUPPORT"] + d["Q"] * 0.2
    d["HIGH_ZONE"] = c >= d["PRESSURE"] - d["Q"] * 0.2

    d["MULTI_SIG"] = d["LOW_ZONE"] & (~d["HIGH_ZONE"]) & (d["BIG_YANG"] | d["HIGH_TURN"]) & d["VOL_FILTER"]
    d["MA20"] = c.rolling(20).mean()
    d["LOW_JC"] = d["JC"] & d["LOW_ZONE"] & d["VOL_FILTER"]
    d["HIT"] = (d["MULTI_SIG"] | d["LOW_JC"]) & (c > d["MA20"]) & (d["MA20"] >= d["MA20"].shift(1))
    return d


# ---------------------------------------------------------------- 逐笔撮合
def build_trades(d_ind, hold, code, name, start, end, fee, stamp, slip):
    """T日收盘出信号 -> T+1开盘买 -> 持有 hold 日后收盘卖。返回 (trades, fwd_rets)。"""
    dates = d_ind["date"].tolist()
    n = len(dates)
    hit = d_ind["HIT"].values
    op = d_ind["open"].values
    cl = d_ind["close"].values
    lo = d_ind["low"].values

    fwd = np.full(n, np.nan)
    ok = np.arange(n) + 1 + hold < n
    idx = np.where(ok)[0]
    if len(idx):
        fwd[idx] = cl[idx + 1 + hold] / op[idx + 1] - 1.0
    # 只在回测窗口内计基准，减少无谓计算
    in_win = np.array([(dt >= start and dt <= end) for dt in dates])
    fwd = np.where(in_win, fwd, np.nan)

    trades = []
    for i in np.where(hit)[0]:
        if i + 1 + hold >= n:
            continue
        dt_i = dates[i]
        if dt_i < start or dt_i > end:
            continue
        b, s = i + 1, i + 1 + hold
        if op[b] <= 0 or cl[s] <= 0:
            continue
        if (datetime.strptime(dates[b], "%Y-%m-%d") - datetime.strptime(dt_i, "%Y-%m-%d")).days > 7:
            continue
        if op[b] / cl[i] - 1 >= 0.097:          # 开盘涨停买不到
            continue
        ext = 0
        while ext < 5 and s + 1 < n and cl[s] / cl[s - 1] - 1 <= -0.095 and abs(cl[s] - lo[s]) < 1e-6:
            s += 1
            ext += 1
        if s >= n or dates[s] > end:
            continue
        buy_cost = op[b] * (1 + fee + slip / 2)
        sell_net = cl[s] * (1 - fee - stamp - slip / 2)
        trades.append({
            "code": code, "name": name, "T": dt_i,
            "buy_date": dates[b], "sell_date": dates[s],
            "buy": round(float(op[b]), 3), "sell": round(float(cl[s]), 3),
            "ret": round(float(sell_net / buy_cost - 1), 4),
            "gross": round(float(cl[s] / op[b] - 1), 4),
            "mkt_gross": None,
            "ext_days": ext,
            "multi_sig": bool(d_ind["MULTI_SIG"].iat[i]),
            "low_jc": bool(d_ind["LOW_JC"].iat[i]),
            "big_yang": bool(d_ind["BIG_YANG"].iat[i]),
            "high_turn": bool(d_ind["HIGH_TURN"].iat[i]),
            "low_zone": bool(d_ind["LOW_ZONE"].iat[i]),
            "atr_pos": round(float(d_ind["ATR_POS"].iat[i]), 3),
            "mcap": round(float(d_ind["MARKET_CAP"].iat[i]), 1),
        })
    return trades, fwd


# ---------------------------------------------------------------- 统计
def bootstrap_ci(rets, iters=5000, seed=42):
    n = len(rets)
    if n < 10:
        return {"note": "样本<10，不做区间"}
    rng = np.random.default_rng(seed)
    means = rng.choice(rets, size=(iters, n), replace=True).mean(axis=1)
    return {
        "ci95": [round(float(np.percentile(means, 2.5)), 4), round(float(np.percentile(means, 97.5)), 4)],
        "p_mean_lt_0": round(float((means < 0).mean()), 4),
        "t_stat": round(float(rets.mean() / (rets.std(ddof=1) / np.sqrt(n))), 2) if n > 1 else None,
        "significant": bool(abs(rets.mean() / (rets.std(ddof=1) / np.sqrt(n))) >= 1.96) if n > 1 and rets.std(ddof=1) > 0 else False,
    }


def stats(trades):
    if not trades:
        return {"n": 0}
    r = np.array([t["ret"] for t in trades], dtype=float)
    g = np.array([t["gross"] for t in trades], dtype=float)
    mk = np.array([t["mkt_gross"] for t in trades if t["mkt_gross"] is not None], dtype=float)
    wins, losses = r[r > 0], r[r < 0]
    pl = float(wins.mean() / abs(losses.mean())) if len(wins) and len(losses) else None
    out = {
        "n": len(trades),
        "win_rate": round(float((r > 0).mean()), 4),
        "avg_net": round(float(r.mean()), 4),
        "avg_gross": round(float(g.mean()), 4),
        "median_net": round(float(np.median(r)), 4),
        "pl_ratio": round(pl, 3) if pl else None,
        "cost_drag": round(float(g.mean() - r.mean()), 4),
    }
    if len(mk) >= 10:
        out["bench_mkt"] = round(float(mk.mean()), 4)
        out["excess_mkt"] = round(float((g - mk).mean()), 4)
        ex = g - mk
        out["excess_t"] = round(float(ex.mean() / (ex.std(ddof=1) / np.sqrt(len(ex)))), 2) if ex.std(ddof=1) > 0 else None
    out["boot"] = bootstrap_ci(r)
    return out


def group_stats(trades):
    def cls(t):
        if t["low_jc"] and not t["multi_sig"]:
            return "jc_only"
        if t["multi_sig"] and t["big_yang"] and t["high_turn"]:
            return "multi_both"
        if t["multi_sig"] and t["big_yang"]:
            return "multi_big_yang"
        if t["multi_sig"] and t["high_turn"]:
            return "multi_high_turn"
        return "multi_other"

    buckets = {}
    for t in trades:
        buckets.setdefault(cls(t), []).append(t)
    return {k: stats(v) for k, v in buckets.items()}


def by_year(trades):
    buckets = {}
    for t in trades:
        buckets.setdefault(t["T"][:4], []).append(t)
    return {k: {"n": len(v), "win_rate": round(float(np.mean([x["ret"] > 0 for x in v])), 3),
                "avg_net": round(float(np.mean([x["ret"] for x in v])), 4),
                "excess_mkt": round(float(np.mean([x["gross"] - x["mkt_gross"] for x in v
                                                   if x["mkt_gross"] is not None])), 4)
                if any(x["mkt_gross"] is not None for x in v) else None}
            for k, v in sorted(buckets.items())}


def portfolio(trades, max_pos=5, capital=1.0):
    if len(trades) < 5:
        return {"note": "样本不足"}
    slot = capital / max_pos
    ev_dates = sorted({t["buy_date"] for t in trades} | {t["sell_date"] for t in trades})
    by_buy = {}
    for t in trades:
        by_buy.setdefault(t["buy_date"], []).append(t)
    cash, open_pos, curve, taken = capital, [], [], 0
    for d in ev_dates:
        still = []
        for p in open_pos:
            if p[0] <= d:
                cash += p[1] * (1 + p[2])
            else:
                still.append(p)
        open_pos = still
        # 选单必须只用“信号日可知”的信息：atr_pos(低位优先) + 代码，避免用未来收益挑单
        for t in sorted(by_buy.get(d, []), key=lambda x: (x["atr_pos"], x["code"])):
            if cash >= slot and len(open_pos) < max_pos:
                cash -= slot
                taken += 1
                open_pos.append((t["sell_date"], slot, t["ret"]))
        curve.append((d, cash + sum(p[1] for p in open_pos)))
    eq = np.array([c[1] for c in curve], dtype=float)
    peak = np.maximum.accumulate(eq)
    dd = float((eq / peak - 1).min())
    d0 = datetime.strptime(curve[0][0], "%Y-%m-%d")
    d1 = datetime.strptime(curve[-1][0], "%Y-%m-%d")
    years = max((d1 - d0).days / 365.25, 0.08)
    total = float(eq[-1] / capital - 1)
    return {
        "max_pos": max_pos, "trades_taken": taken, "trades_available": len(trades),
        "total_return": round(total, 4),
        "annual_return": round((1 + total) ** (1 / years) - 1, 4),
        "max_drawdown": round(dd, 4),
        "calmar": round(float(((1 + total) ** (1 / years) - 1) / abs(dd)), 2) if dd < 0 else None,
        "days": (d1 - d0).days,
    }


# ---------------------------------------------------------------- 摘要
def summarize(path=OUT_PATH):
    if not os.path.exists(path):
        log("没有结果文件：先看运行日志里的 [WARN] / 失败原因")
        return
    d = json.load(open(path, encoding="utf-8"))
    m = d["meta"]
    log("=" * 62)
    log(f"覆盖 {m['stocks_scanned']}/{m['stocks_listed']}（{m['coverage_ratio']:.1%}）"
        f" K线中位 {m['bars_median']} 根  首笔 {m['first_trade_T']}  末笔 {m['last_trade_T']}")
    log(f"数据源 {m['kline_source']}  跳过 {m['stocks_skipped']}  失败原因 {m['fail_reasons']}")
    log(f"coverage_ok = {m['coverage_ok']}" + ("" if m["coverage_ok"] else "   ← 不达标，下面数字不构成结论"))
    log("-" * 62)
    for h in ("3", "5", "10"):
        o = d["by_hold"][h]["overall"]
        if not o.get("n"):
            log(f"{h}日：无交易")
            continue
        b = o.get("boot", {})
        log(f"{h}日 n={o['n']} 胜率={o['win_rate']:.1%} 净均={o['avg_net']:+.2%} "
            f"毛均={o['avg_gross']:+.2%} 超额={o.get('excess_mkt')} "
            f"t={b.get('t_stat')} 显著={b.get('significant')}")
        log(f"      CI95={b.get('ci95')} p(均值<0)={b.get('p_mean_lt_0')} "
            f"盈亏比={o.get('pl_ratio')} 成本拖累={o.get('cost_drag')}")
        pf = d["by_hold"][h]["portfolio"]
        if pf.get("annual_return") is not None:
            log(f"      组合 年化={pf['annual_return']:+.2%} 回撤={pf['max_drawdown']:.2%} Calmar={pf.get('calmar')}")
        yr = d["by_hold"][h].get("by_year", {})
        if yr:
            log("      分年 " + " | ".join(f"{k}:{v['n']}笔/{v['avg_net']:+.2%}" for k, v in yr.items()))
    log("=" * 62)


# ---------------------------------------------------------------- 落盘
def ensure_out_safe(out_path):
    name = os.path.basename(out_path)
    if name in FORBIDDEN_OUT or "candidates" in name:
        raise SystemExit(f"[guard] 输出路径 {out_path} 指向日常选股文件，拒绝写入")
    if not out_path.startswith("data/"):
        raise SystemExit(f"[guard] 输出必须落在 data/ 下（前端契约），当前 {out_path}")


def atomic_write_json(obj, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--fee", type=float, default=DEFAULT_FEE)
    ap.add_argument("--stamp", type=float, default=DEFAULT_STAMP)
    ap.add_argument("--slip", type=float, default=DEFAULT_SLIP)
    ap.add_argument("--max_pos", type=int, default=5)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--workers", type=int, default=MAX_WORKERS)
    ap.add_argument("--min_interval", type=float, default=MIN_INTERVAL)
    ap.add_argument("--budget", type=float, default=45, help="最长运行分钟数，到点停止派发新任务")
    ap.add_argument("--adjust", choices=("none", "qfq"), default="none",
                    help="none=新浪不复权(默认,1请求/票,全市场约4分半,稳定) "
                         "qfq=腾讯前复权分段(与scan.py同口径,3请求/票,易被限流,20分钟起)")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()

    ensure_out_safe(args.out)
    if args.summary:
        summarize(args.out)
        return

    _floor[0] = max(0.01, args.min_interval)
    _interval[0] = _floor[0]
    end = args.end or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    log(f"[boot] start={args.start} end={end} adjust={args.adjust} workers={args.workers} "
        f"interval={_interval[0]:.2f}s budget={args.budget}min offline={args.offline} refresh={args.refresh}")

    t0 = time.time()
    stocks = fetch_stock_list()
    log(f"[list] {len(stocks)} 只主板（校验通过）用时 {time.time() - t0:.0f}s")
    if args.limit:
        stocks = stocks[:args.limit]
        log(f"[list] 试跑模式，只跑 {len(stocks)} 只")

    deadline = t0 + args.budget * 60
    kline_len, skipped, src_count = [], 0, {}
    failed = []
    mkt = {h: {} for h in HOLDS}
    results = {h: [] for h in HOLDS}
    mkt_lock = threading.Lock()

    def work(st):
        code, sym, name = st["code"], st["symbol"], st["name"]
        if "ST" in name.upper() or "退" in name:
            return {"reason": "ST/退市", "code": code, "name": name}
        if st["nmc"] <= 0 or st["trade"] <= 0:
            return {"reason": "市值/价格缺失", "code": code, "name": name}
        if time.time() > deadline:
            return {"reason": "超时限跳过", "code": code, "name": name}
        capital_hand = st["nmc"] * 100 / st["trade"]
        try:
            df, blen, src = fetch_kline_best(sym, args.start, end, offline=args.offline,
                                             refresh=args.refresh, adjust=args.adjust)
        except Exception as e:
            return {"reason": f"抓取失败:{type(e).__name__}", "code": code, "name": name}
        if df is None:
            return {"reason": "无数据", "code": code, "name": name, "src": src}
        if blen < MIN_BARS:
            return {"reason": f"K线仅{blen}根", "code": code, "name": name, "bars": blen, "src": src}
        d = compute_indicators(df, capital_hand)
        pack = {"bars": blen, "src": src, "trades": {}, "mkt": {}}
        for h in HOLDS:
            trades, fwd = build_trades(d, h, code, name, args.start, end,
                                       args.fee, args.stamp, args.slip)
            pack["trades"][h] = trades
            acc = {}
            dates = d["date"].values
            for i in np.where(~np.isnan(fwd))[0]:
                dt = dates[i]
                cell = acc.setdefault(dt, [0.0, 0])
                cell[0] += float(fwd[i])
                cell[1] += 1
            pack["mkt"][h] = acc
        return pack

    done, last_log = 0, time.time()
    total = len(stocks)
    n_ok = n_fail = 0
    log(f"[run] 开始扫描 {total} 只，输出 {args.out}")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(work, s): s for s in stocks}
        for fut in as_completed(futs):
            done += 1
            try:
                r = fut.result()
            except Exception as e:
                skipped += 1
                n_fail += 1
                failed.append({"reason": f"线程异常:{type(e).__name__}", "detail": str(e)[:150]})
                continue
            if "trades" not in r:
                skipped += 1
                n_fail += 1
                failed.append(r)
                if r.get("bars"):
                    kline_len.append(r["bars"])
                    src_count[r.get("src", "none")] = src_count.get(r.get("src", "none"), 0) + 1
            else:
                n_ok += 1
                kline_len.append(r["bars"])
                src_count[r.get("src", "none")] = src_count.get(r.get("src", "none"), 0) + 1
                for h in HOLDS:
                    results[h].extend(r["trades"][h])
                    with mkt_lock:
                        for dt, cell in r["mkt"][h].items():
                            tgt = mkt[h].setdefault(dt, [0.0, 0])
                            tgt[0] += cell[0]
                            tgt[1] += cell[1]
            now = time.time()
            if done % 25 == 0 or now - last_log >= 15 or done == total:
                last_log = now
                el = now - t0
                rate = done / el if el > 0 else 0
                eta = (total - done) / rate if rate > 0 else 0
                log(f"[progress] {done}/{total} ({done / total:.0%}) ok={n_ok} fail={n_fail} "
                    f"{rate:.1f}只/s req={_nreq[0]} interval={_interval[0]:.2f}s "
                    f"用时{el:.0f}s 剩余约{eta:.0f}s 笔数={sum(len(results[h]) for h in HOLDS)}")

    # 基准回填
    bench = {h: {dt: (v[0] / v[1] if v[1] else None) for dt, v in mkt[h].items()} for h in HOLDS}
    for h in HOLDS:
        for t in results[h]:
            b = bench[h].get(t["T"])
            t["mkt_gross"] = None if b is None else round(float(b), 4)

    first_trade = min((t["T"] for h in HOLDS for t in results[h]), default=None)
    last_trade = max((t["T"] for h in HOLDS for t in results[h]), default=None)

    cover_ratio = round(len(kline_len) / max(len(stocks), 1), 3)
    bars_median = int(np.median(kline_len)) if kline_len else 0
    coverage_ok = bool(
        len(stocks) >= EXPECT_MIN_STOCKS
        and cover_ratio >= 0.85
        and bars_median >= 1000
        and (first_trade or "9999") < (args.start[:4] + "-12-31")
    )
    fail_why = {}
    for f in failed:
        fail_why[f.get("reason", "?")] = fail_why.get(f.get("reason", "?"), 0) + 1

    elapsed = time.time() - t0
    out = {
        "meta": {
            "version": "v3.0",
            "start": args.start, "end": end,
            "fee": args.fee, "stamp": args.stamp, "slip": args.slip,
            "max_pos": args.max_pos,
            "workers": args.workers, "min_interval": _floor[0], "adjust": args.adjust,
            "offline": bool(args.offline), "refresh": bool(args.refresh),
            "stocks_listed": len(stocks), "stocks_scanned": len(kline_len),
            "stocks_skipped": skipped, "coverage_ratio": cover_ratio,
            "kline_source": src_count,
            "bars_min": int(min(kline_len)) if kline_len else 0,
            "bars_median": bars_median,
            "bars_max": int(max(kline_len)) if kline_len else 0,
            "first_trade_T": first_trade, "last_trade_T": last_trade,
            "coverage_ok": coverage_ok,
            "fail_reasons": fail_why,
            "elapsed_sec": round(elapsed, 1),
            "requests": _nreq[0],
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "formula": "《大回测寻龙》原式（公式区与 v2 完全一致，未做任何参数改动）",
            "data_note": ("新浪日线=不复权（除权日有缺口、不含分红，收益偏保守），一次请求拿全历史；"
                          "腾讯=前复权分段拼接（含分红调整，需两次请求）。adjust=" + args.adjust),
            "note": "avg_net=扣费后；avg_gross=未扣费；excess_mkt=毛收益-全市场同日等权毛收益；"
                    "bench 为同日等权、同规则(T+1开盘买/收盘卖)。coverage_ok=false 时结论无效",
        },
        "by_hold": {},
        "trades_sample": [],
    }
    for h in HOLDS:
        ts = results[h]
        out["by_hold"][str(h)] = {
            "overall": stats(ts),
            "groups": group_stats(ts),
            "portfolio": portfolio(ts, max_pos=args.max_pos),
            "by_year": by_year(ts),
        }
    out["trades_sample"] = results[5][:300]

    atomic_write_json(out, args.out)
    atomic_write_json({"generated_at": out["meta"]["generated_at"],
                       "count": len(failed), "reasons": fail_why,
                       "items": failed[:2000]}, FAIL_PATH)

    log(f"[done] -> {args.out}  总用时 {elapsed:.0f}s  请求 {_nreq[0]} 次")
    log(f"[coverage] 扫描 {len(kline_len)}/{len(stocks)} 只（{cover_ratio:.1%}）/ 跳过 {skipped} 只 "
        f"/ K线中位 {bars_median} 根 / 来源 {src_count}")
    log(f"[window] 首笔 {first_trade} 末笔 {last_trade}")
    if not coverage_ok:
        log("[WARN] coverage_ok = false —— 股票覆盖或历史长度不达标，本次结果不可用于下结论")
        log(f"[WARN] 失败原因分布：{fail_why}")


if __name__ == "__main__":
    main()
