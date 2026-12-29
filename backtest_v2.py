# backtest_v2.py — 《大回测寻龙》回测引擎 v2
# 原则：公式一行不改，只把"测量"修准。
# 输出 data/backtest_v2.json，绝不触碰 data/candidates.json / data/backtest.json
#
# 相对 v1 修的 8 处：
#  1 股票列表抓取失败不再静默截断，低于 EXPECT_MIN_STOCKS 直接报错退出
#  2 K线请求带起止日期，并记录每只实际根数；覆盖率写进 meta
#  3 加三层基准：全市场同日等权、同股自身平均、超额（区分"择时"和"选股"）
#  4 组合层面模拟（最多 N 只、等权、含现金），回撤按真实时间轴算
#  5 bootstrap 置信区间与 p 值，样本少就直接判"不可下结论"
#  6 分组改成互斥（只大阳/只高换手/两者都有），避免重叠导致对比失真
#  7 交易可行性：开盘涨停买不到、停牌缺口、卖出日跌停顺延、ST 剔除
#  8 按年份分层，避免牛市段掩盖熊市段

import json
import os
import time
import argparse
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import numpy as np
import pandas as pd

MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")
TIMEOUT = 15
MAX_WORKERS = 4               # 对齐 index.html 的“宁慢不乱”：不再 12/16 线程硬冲
MIN_INTERVAL = 0.35           # 全局最小请求间隔（秒），约 3 req/s/源
MAX_RETRY = 4
CACHE_DIR = "cache/kline"
DEFAULT_FEE = 0.00025
DEFAULT_STAMP = 0.0005
DEFAULT_SLIP = 0.001
OUT_PATH = "data/backtest_v2.json"
FAIL_PATH = "data/backtest_v2.failed.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (backtest-v2)"}
EXPECT_MIN_STOCKS = 2500      # 主板应在 3000 只左右；低于此值说明列表没抓全
MIN_BARS = 200                # 低于此根数不做信号（120 日 HH/LL + 55 EMA 预热）
HOLDS = (3, 5, 10)
FORBIDDEN_OUT = ("candidates.json", "backtest.json", "scan.py", "scan.yml")


# ---------------------------------------------------------------- 数据抓取
# 接口层：参照 index.html 的契约与容错方式，只读它、不改它、不引用它
#   - 数据落地固定在 data/ 下，相对路径，UTF-8，结构不改
#   - 失败必须可见（前端 cFetch 是 catch 后 alert + 可手动粘贴），不做静默兜底
#   - 手工兜底优先：网络不通时允许只读本地缓存跑完（--offline）

import threading
import gzip

_th_lock = threading.Lock()
_th_last = [0.0]
_th_interval = [MIN_INTERVAL]     # 自适应：被限流就自动放慢


def _pace():
    """全局限速：所有线程共用一个最小间隔，避免并发把免费接口打挂。"""
    with _th_lock:
        wait = _th_last[0] + _th_interval[0] - time.time()
        if wait > 0:
            time.sleep(wait)
        _th_last[0] = time.time()


def _get(url, tries=MAX_RETRY, base_gap=0.6):
    """限速 + 指数退避 + 遇限流自适应降速。失败直接抛错，不吞。"""
    last = None
    for k in range(tries):
        _pace()
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            if r.status_code in (403, 429, 501, 503):      # 被 WAF / 限流
                with _th_lock:
                    _th_interval[0] = min(_th_interval[0] * 1.8, 3.0)
                raise RuntimeError(f"HTTP {r.status_code} (被拦截/限流)")
            r.raise_for_status()
            with _th_lock:                                  # 成功则缓慢恢复速度
                _th_interval[0] = max(MIN_INTERVAL, _th_interval[0] * 0.92)
            return r
        except Exception as e:
            last = e
            time.sleep(base_gap * (2 ** k))
    raise RuntimeError(f"GET failed {url} :: {last}")


def _cache_path(symbol):
    return os.path.join(CACHE_DIR, f"{symbol}.csv.gz")


def _cache_load(symbol, start):
    """读本地缓存；要求起点足够早，否则当未命中。"""
    p = _cache_path(symbol)
    if not os.path.exists(p):
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            df = pd.read_csv(f)
    except Exception:
        return None
    if df.empty or "date" not in df.columns:
        return None
    need = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=15)).strftime("%Y-%m-%d")
    if df["date"].iat[0] > need:
        return None
    return df


def _cache_save(symbol, df):
    os.makedirs(CACHE_DIR, exist_ok=True)
    try:
        with gzip.open(_cache_path(symbol), "wt", encoding="utf-8") as f:
            df.to_csv(f, index=False)
    except Exception:
        pass


def ensure_out_safe(out_path):
    """硬闸门：输出路径一旦指向日常选股体系，立刻退出，绝不污染。"""
    name = os.path.basename(out_path)
    if name in FORBIDDEN_OUT or "candidates" in name:
        raise SystemExit(f"[guard] 输出路径 {out_path} 指向日常选股文件，拒绝写入")
    if not out_path.startswith("data/"):
        raise SystemExit(f"[guard] 输出必须落在 data/ 下（前端契约），当前 {out_path}")


def atomic_write_json(obj, path):
    """原子落盘：先写 .tmp 再替换，半截文件不会污染仓库。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=str)
    os.replace(tmp, path)


def fetch_stock_list():
    """新浪主板列表。任何一页抓失败 -> 重试 -> 仍失败则抛错，绝不静默返回半张表。"""
    out, seen = [], set()
    for node in ("sh_a", "sz_a"):
        got_this_node = 0
        for page in range(1, 61):
            url = (
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}"
            )
            arr = _get(url).json()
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
                out.append({
                    "symbol": sym, "code": code, "name": it.get("name", "") or "",
                    "nmc": nmc, "trade": trade,
                })
                got_this_node += 1
        if got_this_node < 300:
            raise RuntimeError(f"[list] {node} 只拿到 {got_this_node} 只，抓取异常，终止")
    if len(out) < EXPECT_MIN_STOCKS:
        raise RuntimeError(f"[list] 全市场仅 {len(out)} 只 < {EXPECT_MIN_STOCKS}，终止以免又跑出 200 只样本")
    return out


def fetch_kline(symbol, start, end):
    """腾讯前复权日线。先带起止日期请求，失败再退回纯根数。返回 (df, 实际根数)。"""
    urls = [
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,{start},{end},1600,qfq",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,1600,qfq",
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,800,qfq",
    ]
    for url in urls:
        try:
            j = _get(url, tries=2).json()
        except Exception:
            continue
        node = (j.get("data") or {}).get(symbol) or {}
        bars = node.get("qfqday") or node.get("day") or []
        if not bars:
            continue
        rows = []
        for b in bars:
            try:
                rows.append({
                    "date": str(b[0]), "open": float(b[1]), "close": float(b[2]),
                    "high": float(b[3]), "low": float(b[4]), "volume": float(b[5]),
                })
            except Exception:
                continue
        if not rows:
            continue
        df = pd.DataFrame(rows)
        df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
        return df, len(df)
    return None, 0


def fetch_kline_em(symbol, start, end):
    """东方财富前复权日线，专补腾讯历史长度不够的情况。"""
    secid = ("1." if symbol.startswith("sh") else "0.") + symbol[2:]
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid={secid}&klt=101&fqt=1&beg={start.replace('-', '')}&end={end.replace('-', '')}"
        "&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56"
        "&ut=fa5fd1943c7b386f172d6893dbfba10b"
    )
    try:
        j = _get(url, tries=2).json()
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
    df = pd.DataFrame(rows).drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    return df, len(df)


def fetch_kline_best(symbol, start, end, offline=False, refresh=False):
    """缓存优先 -> 腾讯 -> 东财补历史。返回 (df, 根数, 来源)。"""
    need = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=15)).strftime("%Y-%m-%d")

    if not refresh and not offline:
        df = _cache_load(symbol, start)
        if df is not None:
            return df, len(df), "cache"

    if offline:                                   # 断网兜底：只用缓存，抓不到就记失败
        df = _cache_load(symbol, start)
        if df is not None:
            return df, len(df), "cache"
        return None, 0, "offline_miss"

    df, n = fetch_kline(symbol, start, end)
    if df is not None and df["date"].iat[0] > need:
        df2, n2 = fetch_kline_em(symbol, start, end)
        if df2 is not None and df2["date"].iat[0] < df["date"].iat[0]:
            df, n = df2, n2
            src = "eastmoney"
        else:
            src = "tencent"
    elif df is not None:
        src = "tencent"
    else:
        df2, n2 = fetch_kline_em(symbol, start, end)
        if df2 is not None:
            df, n, src = df2, n2, "eastmoney"
        else:
            return None, 0, "none"

    if df is not None and df["date"].iat[0] <= need:
        _cache_save(symbol, df)                   # 只缓存“覆盖够早”的，避免把短历史固化
    return df, n, src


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
    hi = d_ind["high"].values
    lo = d_ind["low"].values

    # 全样本前瞻收益（不扣费，给基准用）：买 T+1 开盘，卖 T+1+hold 收盘
    fwd = np.full(n, np.nan)
    ok = np.arange(n) + 1 + hold < n
    idx = np.where(ok)[0]
    if len(idx):
        fwd[idx] = cl[idx + 1 + hold] / op[idx + 1] - 1.0

    trades = []
    for i in np.where(hit)[0]:
        if i + 1 + hold >= n:
            continue
        if dates[i] < start or dates[i] > end:
            continue
        b, s = i + 1, i + 1 + hold
        if op[b] <= 0 or cl[s] <= 0:
            continue
        # 停牌缺口：信号日到买入日隔太久（bars 跳过停牌日）则不可成交
        if (datetime.strptime(dates[b], "%Y-%m-%d") - datetime.strptime(dates[i], "%Y-%m-%d")).days > 7:
            continue
        # 开盘涨停买不到（主板 10%）
        if op[b] / cl[i] - 1 >= 0.097:
            continue
        # 卖出日跌停卖不出 -> 最多顺延 5 个交易日
        ext = 0
        while ext < 5 and s + 1 < n and cl[s] / cl[s - 1] - 1 <= -0.095 and abs(cl[s] - lo[s]) < 1e-6:
            s += 1
            ext += 1
        if s >= n or dates[s] > end:
            continue
        buy_cost = op[b] * (1 + fee + slip / 2)
        sell_net = cl[s] * (1 - fee - stamp - slip / 2)
        trades.append({
            "code": code, "name": name, "T": dates[i],
            "buy_date": dates[b], "sell_date": dates[s],
            "buy": round(float(op[b]), 3), "sell": round(float(cl[s]), 3),
            "ret": round(float(sell_net / buy_cost - 1), 4),          # 扣费净收益
            "gross": round(float(cl[s] / op[b] - 1), 4),              # 未扣费
            "mkt_gross": round(float(fwd[i]), 4) if not np.isnan(fwd[i]) else None,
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
    # 基准：全市场同日等权（同规则：T+1开盘买、持有 hold 日）
    if len(mk) >= 10:
        out["bench_mkt"] = round(float(mk.mean()), 4)
        out["excess_mkt"] = round(float((g - mk).mean()), 4)
        ex = g - mk
        out["excess_t"] = round(float(ex.mean() / (ex.std(ddof=1) / np.sqrt(len(ex)))), 2) if ex.std(ddof=1) > 0 else None
    out["boot"] = bootstrap_ci(r)
    return out


def group_stats(trades):
    """互斥分组：一笔交易只归一类，才能比较谁真正贡献收益。"""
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
    """真实组合：最多同时持 max_pos 只，等权，空余为现金。回撤按时间轴算。"""
    if len(trades) < 5:
        return {"note": "样本不足"}
    slot = capital / max_pos
    ev_dates = sorted({t["buy_date"] for t in trades} | {t["sell_date"] for t in trades})
    by_buy = {}
    for t in trades:
        by_buy.setdefault(t["buy_date"], []).append(t)
    cash, open_pos, curve = capital, [], []
    for d in ev_dates:
        still = []
        for p in open_pos:                      # 先平仓
            if p[0] <= d:
                cash += p[1] * (1 + p[2])
            else:
                still.append(p)
        open_pos = still
        for t in sorted(by_buy.get(d, []), key=lambda x: -x["ret"]):
            if cash >= slot and len(open_pos) < max_pos:
                cash -= slot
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
        "max_pos": max_pos, "trades_taken": len(trades),
        "total_return": round(total, 4),
        "annual_return": round((1 + total) ** (1 / years) - 1, 4),
        "max_drawdown": round(dd, 4),
        "calmar": round(float(((1 + total) ** (1 / years) - 1) / abs(dd)), 2) if dd < 0 else None,
        "days": (d1 - d0).days,
    }


# ---------------------------------------------------------------- 摘要（给 Actions 日志看）
def summarize(path=OUT_PATH):
    if not os.path.exists(path):
        print("没有结果文件：先看运行日志里的 [WARN] / 失败原因")
        return
    d = json.load(open(path, encoding="utf-8"))
    m = d["meta"]
    print("=" * 62)
    print(f"覆盖 {m['stocks_scanned']}/{m['stocks_listed']}（{m['coverage_ratio']:.1%}）"
          f" K线中位 {m['bars_median']} 根  首笔 {m['first_trade_T']}  末笔 {m['last_trade_T']}")
    print(f"数据源 {m['kline_source']}  跳过 {m['stocks_skipped']}  失败原因 {m['fail_reasons']}")
    print(f"coverage_ok = {m['coverage_ok']}"
          + ("" if m["coverage_ok"] else "   ← 不达标，下面数字不构成结论"))
    print("-" * 62)
    for h in ("3", "5", "10"):
        o = d["by_hold"][h]["overall"]
        if not o.get("n"):
            print(f"{h}日：无交易")
            continue
        b = o.get("boot", {})
        print(f"{h}日 n={o['n']} 胜率={o['win_rate']:.1%} 净均={o['avg_net']:+.2%} "
              f"毛均={o['avg_gross']:+.2%} 超额={o.get('excess_mkt')} "
              f"t={b.get('t_stat')} 显著={b.get('significant')}")
        print(f"      CI95={b.get('ci95')} p(均值<0)={b.get('p_mean_lt_0')} "
              f"盈亏比={o.get('pl_ratio')} 成本拖累={o.get('cost_drag')}")
        pf = d["by_hold"][h]["portfolio"]
        if pf.get("annual_return") is not None:
            print(f"      组合 年化={pf['annual_return']:+.2%} 回撤={pf['max_drawdown']:.2%} "
                  f"Calmar={pf.get('calmar')}")
        yr = d["by_hold"][h].get("by_year", {})
        if yr:
            print("      分年 " + " | ".join(f"{k}:{v['n']}笔/{v['avg_net']:+.2%}" for k, v in yr.items()))
    print("=" * 62)


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--fee", type=float, default=DEFAULT_FEE)
    ap.add_argument("--stamp", type=float, default=DEFAULT_STAMP)
    ap.add_argument("--slip", type=float, default=DEFAULT_SLIP)
    ap.add_argument("--max_pos", type=int, default=5)
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 只，试跑用")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--workers", type=int, default=MAX_WORKERS, help="并发线程数，默认 4")
    ap.add_argument("--min_interval", type=float, default=MIN_INTERVAL, help="全局请求最小间隔秒")
    ap.add_argument("--offline", action="store_true", help="只用本地缓存跑完，完全不联网（对应前端的“手动粘贴”兜底）")
    ap.add_argument("--refresh", action="store_true", help="忽略缓存强制重抓")
    ap.add_argument("--summary", action="store_true", help="只读已有结果打印摘要")
    args = ap.parse_args()
    ensure_out_safe(args.out)
    if args.summary:
        summarize(args.out)
        return
    _th_interval[0] = max(0.0, args.min_interval)
    end = args.end or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    print(f"[cfg] start={args.start} end={end} workers={args.workers} "
          f"interval={_th_interval[0]}s offline={args.offline} refresh={args.refresh}")

    stocks = fetch_stock_list()
    print(f"[list] {len(stocks)} 只主板（校验通过）")
    if args.limit:
        stocks = stocks[:args.limit]
        print(f"[list] 试跑模式，只跑 {len(stocks)} 只")

    kline_len, skipped, src_count = [], 0, {}
    failed = []                        # 失败清单：可见、可复查、可续跑
    mkt = {h: {} for h in HOLDS}        # date -> [sum, cnt]
    results = {h: [] for h in HOLDS}

    def work(st):
        code, sym, name = st["code"], st["symbol"], st["name"]
        if "ST" in name.upper() or "退" in name:      # 剔除 ST / 退市整理
            return {"reason": "ST/退市", "code": code, "name": name}
        if st["nmc"] <= 0 or st["trade"] <= 0:
            return {"reason": "市值/价格缺失", "code": code, "name": name}
        capital_hand = st["nmc"] * 100 / st["trade"]   # 流通市值(万元)->手
        try:
            df, blen, src = fetch_kline_best(sym, args.start, end,
                                             offline=args.offline, refresh=args.refresh)
        except Exception as e:
            return {"reason": f"抓取失败:{type(e).__name__}", "code": code, "name": name}
        if df is None:
            return {"reason": "无数据", "code": code, "name": name, "src": src}
        if blen < MIN_BARS:
            return {"reason": f"K线仅{blen}根", "code": code, "name": name, "bars": blen, "src": src}
        d = compute_indicators(df, capital_hand)
        pack = {"bars": blen, "src": src, "trades": {}}
        for h in HOLDS:
            trades, fwd = build_trades(d, h, code, name, args.start, end,
                                       args.fee, args.stamp, args.slip)
            pack["trades"][h] = trades
            # 全市场同日基准：只用有效前瞻收益
            for i in np.where(~np.isnan(fwd))[0]:
                dt = d["date"].iat[i]
                if dt < args.start or dt > end:
                    continue
                cell = mkt[h].setdefault(dt, [0.0, 0])
                cell[0] += float(fwd[i])
                cell[1] += 1
        return pack

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(work, s): s for s in stocks}
        for fut in as_completed(futs):
            done += 1
            try:
                r = fut.result()
            except Exception as e:
                skipped += 1
                failed.append({"reason": f"线程异常:{type(e).__name__}", "detail": str(e)[:150]})
                continue
            if "trades" not in r:                       # 剔除或失败，全部留痕
                skipped += 1
                failed.append(r)
                if r.get("bars"):
                    kline_len.append(r["bars"])
                    src_count[r.get("src", "none")] = src_count.get(r.get("src", "none"), 0) + 1
            else:
                kline_len.append(r["bars"])
                src_count[r.get("src", "none")] = src_count.get(r.get("src", "none"), 0) + 1
                for h in HOLDS:
                    results[h].extend(r["trades"][h])
            if done % 300 == 0:
                print(f"[progress] {done}/{len(stocks)} ok={len(kline_len)} "
                      f"fail={skipped} trades={sum(len(results[h]) for h in HOLDS)}")

    # 基准回填：按信号日取当日全市场等权的前瞻收益
    bench = {h: {dt: (v[0] / v[1] if v[1] else None) for dt, v in mkt[h].items()} for h in HOLDS}
    for h in HOLDS:
        for t in results[h]:
            t["mkt_gross"] = None if bench[h].get(t["T"], None) is None else round(float(bench[h][t["T"]]), 4)

    first_trade = min((t["T"] for h in HOLDS for t in results[h]), default=None)
    last_trade = max((t["T"] for h in HOLDS for t in results[h]), default=None)

    # 覆盖率三道闸：全市场数、K线中位根数、首笔日期，缺一即判定样本不可用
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

    out = {
        "meta": {
            "version": "v2.1",
            "start": args.start, "end": end,
            "fee": args.fee, "stamp": args.stamp, "slip": args.slip,
            "max_pos": args.max_pos,
            "workers": args.workers, "min_interval": _th_interval[0],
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
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "formula": "《大回测寻龙》原式（与 v1 完全一致，未做任何参数改动）",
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

    atomic_write_json(out, args.out)                       # 原子写，不留半截文件
    atomic_write_json({"generated_at": out["meta"]["generated_at"],
                       "count": len(failed), "reasons": fail_why,
                       "items": failed[:2000]}, FAIL_PATH)   # 失败清单单独落盘

    print(f"[done] -> {args.out}")
    print(f"[coverage] 扫描 {len(kline_len)}/{len(stocks)} 只（{cover_ratio:.1%}）/ 跳过 {skipped} 只 "
          f"/ K线中位 {bars_median} 根 / 来源 {src_count}")
    print(f"[window] 首笔 {first_trade} 末笔 {last_trade}")
    if not coverage_ok:
        print("[WARN] coverage_ok = false —— 股票覆盖或历史长度不达标，本次结果不可用于下结论")
        print(f"[WARN] 失败原因分布：{fail_why}")
        print("[WARN] 建议：先 --limit 200 试跑，确认接口通畅后再全量；网络差可用 --offline 只读缓存续跑")


if __name__ == "__main__":
    main()
