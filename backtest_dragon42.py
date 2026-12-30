# -*- coding: utf-8 -*-
"""
双龙寻踪 v4.2 —— 与 scan.py + index.html 完全一致口径的完整回测
================================================================
复刻内容
  1) scan.py 的信号公式（原式一字未改）：PRES/SUPP/T/BS/ms/ljc/紫线/总分/六维/趋势/tv5-mid
  2) index.html 的完整交易系统（不是"固定持有 N 天"）：
     前置 6 项 / 三不碰 5 项 / 买点1(5条) / 买点2(4条) / 突破回踩(3条)
     A1~A7 止损候选池 + 按买点类型优先级选锚 + k*ATR + 幅度闸门(1.5%~8%)
     以损定量（maxRisk 2% / firstMin 5% / firstMax 15% / firstRisk 0.4% / 单票 20% 上限）
     清仓（高位空字/三连绿/跌破防守线/账户红线）、风险减仓(20%/50%)
     档位止盈 tp1/tp2/tp3、移动止盈 trail1/trail2、时间止损 time1/time2
     组合风控：maxHold 4 / 板块 40% / 连亏 3 笔停手
  3) 全套风险指标：夏普、卡尔玛、最大回撤、真实盈亏比（盈利单均值/亏损单均值）、
     最大连续亏损、分年、按买点类型拆分

执行假设（诚实标注）
  - 信号在 T 日收盘判定 → T+1 开盘成交（不使用当日收盘价买卖，无未来函数）
  - 止损/清仓按 T 日收盘价判断，T+1 开盘执行（比盘中触发更保守）
  - 数据默认新浪日线【不复权】：除权日有缺口，收益偏保守；可用 --adjust qfq 换腾讯前复权
  - 人工项无法由 K 线推导，默认按"中性"取值（见 MANUAL_DEFAULTS），会影响成交笔数，不影响公式
  - 板块数据没有，用代码前缀分沪深两组做 40% 集中度代理；板块55EMA用上证指数EMA55代理

用法
  python backtest_dragon42.py                       # 全市场，2022-01-01 起，离线缓存优先
  python backtest_dragon42.py --limit 300           # 试跑 300 只
  python backtest_dragon42.py --capital 20000 --refresh
  python backtest_dragon42.py --adjust qfq          # 前复权口径（慢，3请求/票）
"""
import os
import re
import sys
import json
import time
import gzip
import argparse
import threading
import numpy as np
import pandas as pd
import requests
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
CACHE_DIR = os.path.join(ROOT, "cache", "kline")
os.makedirs(DATA_DIR, exist_ok=True)

# ============================================================ 参数（与 scan.py / index.html 同源）
DEF = {
    "atrPeriod": 20, "atrLookback": 100, "tBase": 7, "tK": 4, "nThreshold": 0.5,
    "nHigh": 3, "nLow": 2, "baseA": 1.4, "baseB": 1.1, "bsK": 0.9, "lookback": 120,
    "lowZoneK": 0.2, "highZoneK": 0.2, "cvWeight": 2, "ma20Period": 20,
    "ema13": 13, "ema55": 55, "scoreMin": 6, "scoreHot": 9, "purpleMin": 4.5,
}

TRADE_DEFAULTS = {
    "commission": 0.000086, "minCommission": 1.0, "stamp": 0.0005, "transfer": 0.00001,
    "maxSingle": 0.20, "maxRisk": 0.02, "drawdownRed": 0.05, "sectorMax": 0.40, "maxHold": 4,
    "firstMin": 0.05, "firstMax": 0.15, "firstRisk": 0.004,
    "k": 0.5, "tp1": 2, "tp2": 3, "tp3": 5, "trail1": 1.5, "trail2": 2, "lockHalf": 0.5,
    "reduce50": 0.5, "reduce20": 0.2, "time1": 10, "time2": 8,
    "stopMin": 0.015, "stopMax": 0.08, "a7Fallback": False,
    "jcValidDays": 3,
}

# 人工项默认值（K线推不出来，取中性）
MANUAL_DEFAULTS = {
    "chipOk": True,          # 筹码结构合格
    "pullbackOk": False,     # 突破回踩已确认（默认不确认 → 突破回踩买点极少触发）
    "highKong": False,       # 高位空字
    "holdAboveResist2": False,  # 站稳压力位2（影响 isMain 主升浪判定）
    "defenseStage": "未站稳分界线",
    "intraday7": False,
    "sectorWad": False,
    "sectorRisk": False,
}

MIN_BARS = 150
EXPECT_MIN_STOCKS = 2500
MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")
OUT_JSON = os.path.join(DATA_DIR, "backtest_dragon42.json")
OUT_TRADES = os.path.join(DATA_DIR, "trades_dragon42.csv")

_log_lock = threading.Lock()
_interval = [0.08]
_floor = [0.08]
_nreq = [0]


def log(msg):
    with _log_lock:
        print(msg, flush=True)


# ============================================================ 指标函数（与 scan.py 同名同义）
def ema(s, n):
    return pd.Series(s).ewm(span=n, adjust=False).mean()


def sma(s, n, m):
    return pd.Series(s).ewm(alpha=float(m) / n, adjust=False).mean()


def ma(s, n):
    return pd.Series(s).rolling(n, min_periods=n).mean()


def hhv(s, n):
    return pd.Series(s).rolling(n, min_periods=n).max()


def llv(s, n):
    return pd.Series(s).rolling(n, min_periods=n).min()


def stds(s, n):
    return pd.Series(s).rolling(n, min_periods=n).std(ddof=1)


def cross(a, b):
    a = pd.Series(a)
    b = pd.Series(b)
    return (a > b) & (a.shift(1) <= b.shift(1))


def every_dyn(cond, n_series):
    c = pd.Series(cond).fillna(False).astype(int).values
    ns = pd.Series(n_series).values
    out = np.zeros(len(c), dtype=bool)
    for i in range(len(c)):
        k = int(ns[i]) if not pd.isna(ns[i]) else 2
        if i + 1 < k:
            continue
        out[i] = c[i - k + 1:i + 1].sum() == k
    return pd.Series(out)


def barslast(cond):
    c = pd.Series(cond).fillna(False).astype(bool).values
    out = np.empty(len(c), dtype=int)
    last = -1
    for i, v in enumerate(c):
        if v:
            last = i
        out[i] = 99999 if last < 0 else i - last
    return pd.Series(out)


# ============================================================ 指标引擎：一次算全历史，输出压缩数组
def build_arrays(df, cap_hand=0.0, p=DEF):
    """输入 date/open/high/low/close/volume，输出回测需要的全部数组（float32/bool/int8）。"""
    C, O, H, L, V = df["close"], df["open"], df["high"], df["low"], df["volume"]
    prevC = C.shift(1)
    tr = pd.concat([H - L, (H - prevC).abs(), (L - prevC).abs()], axis=1).max(axis=1)
    atr20 = ma(tr, p["atrPeriod"])
    atr14 = ma(tr, 14)
    amx = hhv(atr20, p["atrLookback"]).shift(1)
    amn = llv(atr20, p["atrLookback"]).shift(1)
    ap = (atr20 - amn) / (amx - amn + 0.001)
    T = p["tBase"] - p["tK"] * ap
    N = pd.Series(np.where(ap < p["nThreshold"], p["nHigh"], p["nLow"]), index=C.index)
    BS = (p["baseA"] + p["baseB"] * ap) * p["bsK"]

    H1 = np.maximum(C, O)
    L1 = np.minimum(C, O)
    HH = hhv(H1, p["lookback"]).shift(1)
    LL = llv(L1, p["lookback"]).shift(1)

    ev1 = every_dyn(C < HH * (1 - T / 100), N)
    bl1 = barslast(ev1).values
    idx = np.arange(len(C))
    hh_v = HH.values
    src1 = np.clip(idx - np.where(bl1 > 90000, 0, bl1), 0, len(C) - 1)
    PH = pd.Series(np.where((bl1 < 90000) & (bl1 < idx), hh_v[src1], hh_v), index=C.index)
    PRES = pd.Series(np.where(every_dyn(C >= PH * (1 - T / 100), N), PH, HH), index=C.index)

    ev2 = every_dyn(C > LL * (1 + T / 100), N)
    bl2 = barslast(ev2).values
    ll_v = LL.values
    src2 = np.clip(idx - np.where(bl2 > 90000, 0, bl2), 0, len(C) - 1)
    PL = pd.Series(np.where((bl2 < 90000) & (bl2 < idx), ll_v[src2], ll_v), index=C.index)
    SUPP = pd.Series(np.where(every_dyn(C <= PL * (1 + T / 100), N), PL, LL), index=C.index)

    ma13 = ema(C, p["ema13"])
    ma55 = ema(C, p["ema55"])
    JC = cross(ma13, ma55)
    ma20 = ma(C, p["ma20Period"])
    maUp = ma20 >= ma20.shift(1)

    Q = PRES - SUPP
    LZ = C <= SUPP + Q * p["lowZoneK"]
    HZ = C >= PRES - Q * p["highZoneK"]

    # ---- 量能（换手口径与 scan.py 一致：V 单位手，cap=流通股/100）----
    vma20 = ma(V, 20)
    if cap_hand and cap_hand > 0:
        tur = V / cap_hand * 100.0
        avgtur = ma(tur, 20)
        mkt = cap_hand * C / 1000000.0
        bm = np.where(mkt <= 50, 2.5, np.where(mkt <= 200, 2.0, np.where(mkt <= 800, 1.5, 1.2)))
        cv = stds(tur, 20) / (avgtur + 1e-9)
        dm = bm + p["cvWeight"] * cv
        ht = tur > avgtur * dm
        vm = np.where(mkt <= 50, 1.5, np.where(mkt <= 200, 1.3, np.where(mkt <= 800, 1.2, 1.1)))
        vf = V > vma20 * vm
    else:
        ht = (V > vma20 * 1.5)
        vf = (V > vma20 * 1.25)
    mv60 = ma(V, 60)
    sdv = stds(V, 20)
    by = (C > O) & ((C - O) > BS * atr20)
    mt = by | ht
    ms = LZ & (~HZ) & mt & vf
    ljc = JC & LZ & vf
    base = (ms | ljc) & (C > ma20) & maUp

    # ---- 紫线/总分 ----
    rsi_dn = sma((C - prevC).clip(lower=0), 14, 1)
    rsi_up = sma((C - prevC).abs(), 14, 1)
    rsi14 = rsi_dn / (rsi_up + 1e-9) * 100
    dif = ema(C, 12) - ema(C, 26)
    dea = ema(dif, 9)
    mbar = (dif - dea) * 2
    mnorm = mbar / (atr20 + 1e-9)
    rsv = (C - llv(L, 9)) / (hhv(H, 9) - llv(L, 9) + 1e-9) * 100
    K = sma(rsv, 3, 1)
    D = sma(K, 3, 1)
    bias = (C - ma(C, 12)) / (ma(C, 12) + 1e-9) * 100
    bu = ma20 + 2 * stds(C, 20)
    trl = pd.concat([L, prevC], axis=1).min(axis=1)
    trh = pd.concat([H, prevC], axis=1).max(axis=1)
    ad = pd.Series(np.where(C > prevC, C - trl, np.where(C < prevC, C - trh, 0)), index=C.index)
    wad = ad.cumsum()
    wadn = ((wad - llv(wad, 20)) / (hhv(wad, 20) - llv(wad, 20) + 1e-6)).clip(0, 1)
    wadma = ma(wadn, 10)

    tr1 = pd.concat([H - L, (prevC - H).abs(), (prevC - L).abs()], axis=1).max(axis=1)
    hd = H - H.shift(1)
    ld = L.shift(1) - L
    dmp = pd.Series(np.where((hd > 0) & (hd > ld), hd, 0), index=C.index).rolling(14, min_periods=14).sum()
    dmm = pd.Series(np.where((ld > 0) & (ld > hd), ld, 0), index=C.index).rolling(14, min_periods=14).sum()
    trsum = tr1.rolling(14, min_periods=14).sum()
    pdi = dmp * 100 / (trsum + 1e-9)
    mdi = dmm * 100 / (trsum + 1e-9)
    adx = ma(((pdi - mdi).abs() / (pdi + mdi + 1e-9) * 100), 6)
    adx_add = ((adx > 25) & (pdi > mdi)).astype(int)

    bull = (ma(C, 20) > ma(C, 60)) & (C > ma(C, 20))
    rsim = pd.Series(np.where(bull, (rsi14 > 50) & (rsi14 > rsi14.shift(1)),
                              (rsi14 > 45) & (rsi14 < 80) & (rsi14 > rsi14.shift(1))), index=C.index)
    macdm = pd.Series(np.where(bull, (mbar > mbar.shift(1)) & (dif > dif.shift(1)),
                               (mbar > mbar.shift(1)) & (dif > dif.shift(1)) & (mnorm < 0.3)), index=C.index)
    kdjm = pd.Series(np.where(bull, (K > 50) & (K > K.shift(1)),
                              (K > 40) & (K < 80) & (K > K.shift(1))), index=C.index)
    biasm = (bias > -3) & (bias < 8) & (C > ma(C, 12))
    bollm = pd.Series(np.where(bull, (C > ma20) & ((C < bu) | (bu > bu.shift(1))) & (C > C.shift(1)),
                               (C > ma20) & (C < bu) & (C > C.shift(1))), index=C.index)
    wadm = pd.Series(np.where(bull, (wadn > wadma) & (wadn > wadn.shift(1)) & ((C < bu) | (bu > bu.shift(1))),
                              (wadn > wadma) & (wadn > wadn.shift(1)) & (C < bu)), index=C.index)
    bot = (L <= llv(L, 20)) & (rsi14 > llv(rsi14, 20)) & cross(K, D)
    top = (H >= hhv(H, 20)) & (rsi14 < hhv(rsi14, 20)) & cross(D, K)
    volt = atr14 / (ma(C, 20) + 1e-9) * 100
    vok = volt > 1.2
    score = (rsim.astype(int) + macdm.astype(int) + wadm.astype(int)) * 2 + \
            (kdjm.astype(int) + bollm.astype(int) + biasm.astype(int))
    score = score + bot.astype(int) * 2 - top.astype(int) * 2 + adx_add
    pur = pd.Series(np.where(vok, np.where(score >= 9, 6, np.where(score >= 6, 4.5,
                      np.where(score >= 3, 3, np.where(score >= 1, 1.5, 1)))), 1), index=C.index)

    # ---- 趋势位置 tv5/mid ----
    tv1 = (2 * C + H + L) / 4
    tv2 = llv(L, 34)
    tv3 = hhv(H, 34)
    tv4 = ema((tv1 - tv2) / (tv3 - tv2 + 1e-9) * 100, 13)
    tv5 = ema(0.667 * tv4.shift(1).fillna(tv4) + 0.333 * tv4, 2)
    mid = ema(tv5, 8)
    short = tv5
    tbuy = cross(short, mid) & (short < 30)
    tsync = (short >= 30) & (short <= 60) & (mid >= 30) & (mid <= 60)
    jc_today = JC

    # ---- 量能状态/形态 ----
    r5 = (vma20 / vma20.shift(5)).fillna(1.0)
    vgreen = r5 < 0.96
    vred = r5 > 1.04
    tian = (V > vma20 + 1.8 * sdv) & (V > mv60 * 1.5)
    dil = (V < vma20 * 0.5) & (V < mv60)
    vol_ok = tian | vf
    wadn_down3 = (wadn < wadn.shift(1)) & (wadn.shift(1) < wadn.shift(2)) & (wadn.shift(2) < wadn.shift(3))

    # ---- 前后置衍生 ----
    jc_age = barslast(JC).values
    jc_ok = JC & (jc_age <= max(0, TRADE_DEFAULTS["jcValidDays"] - 1))
    six_ok = (pur >= p["purpleMin"]) & (score >= p["scoreMin"]) & (~top)
    ema13_down3 = (ma13 < ma13.shift(1)) & (ma13.shift(1) < ma13.shift(2)) & (ma13.shift(2) < ma13.shift(3))
    below13_3 = (C < ma13) & (C.shift(1) < ma13.shift(1)) & (C.shift(2) < ma13.shift(2))
    over1 = (score >= p["scoreHot"]) & top
    long_shadow = ((H - C) / (C + 1e-9)) > 0.02
    over3 = (tian & long_shadow) | ((C > prevC) & (V < V.shift(1)))
    trend_code = np.where(short < 30, 0, np.where((short >= 30) & (short <= 60), 1,
                       np.where(short > 70, 2, 3))).astype(np.int8)

    # ---- 触发价锚点 A1~A7 ----
    a1 = llv(C, 20)
    a2 = llv(C, 10)
    a3 = PRES
    a6 = C - 1.6 * atr14
    a7 = C - 2.6 * atr14

    def f32(s):
        return pd.Series(s).astype("float32").values

    def b(s):
        return pd.Series(s).fillna(False).astype(bool).values

    return {
        "date": df["date"].values.astype(str),
        "dint": df["date"].str.replace("-", "", regex=False).astype(int).values,
        "open": f32(O), "close": f32(C),
        "supp": f32(SUPP), "e13": f32(ma13), "e55": f32(ma55),
        "atr14": f32(atr14), "a1": f32(a1), "a2": f32(a2), "a3": f32(a3),
        "a6": f32(a6), "a7": f32(a7),
        "base": b(base), "jc": b(jc_today), "jc_ok": b(jc_ok), "six_ok": b(six_ok),
        "short_cross": b(tbuy), "vol_ok": b(vol_ok), "vgreen": b(vgreen), "vred": b(vred),
        "wad3": b(wadn_down3), "hz": b(HZ), "lz": b(LZ), "maup": b(maUp),
        "ema_d3": b(ema13_down3), "below13_3": b(below13_3),
        "over1": b(over1), "over3": b(over3), "top": b(top),
        "purple": pd.Series(pur).astype("float32").values,
        "score": pd.Series(score).astype("float32").values,
        "trend": trend_code,
    }


# ============================================================ 数据层
def _sess():
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
    return s


def _get_text(url, tries=4):
    s = _sess()
    last = None
    for k in range(tries):
        try:
            r = s.get(url, timeout=(5, 20))
            if r.status_code == 200:
                return r.text
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = type(e).__name__
        time.sleep(0.3 * (k + 1))
    raise RuntimeError(last or "fail")


UNIVERSE_CACHE = os.path.join(DATA_DIR, "universe.json")


def fetch_stock_list():
    try:
        lst = _fetch_stock_list_net()
        with open(UNIVERSE_CACHE, "w", encoding="utf-8") as f:
            json.dump(lst, f, ensure_ascii=False)
        return lst
    except Exception as e:
        if os.path.exists(UNIVERSE_CACHE):
            lst = json.load(open(UNIVERSE_CACHE, encoding="utf-8"))
            log(f"[list] 实时列表失败（{e}），改用缓存 {len(lst)} 只")
            return lst
        raise


def _fetch_stock_list_net():
    """新浪主板列表（带重试，宁可报错也不返回半张表）。"""
    out, seen = [], set()
    for node in ("sh_a", "sz_a"):
        got = 0
        for page in range(1, 61):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}")
            try:
                txt = _get_text(url)
            except Exception as e:
                raise RuntimeError(f"[list] {node} 第{page}页失败：{e}")
            txt = txt.strip()
            arr = json.loads(txt) if txt.startswith("[") else []
            time.sleep(0.12)
            if not arr:
                break
            for it in arr:
                code = str(it.get("code", "")).zfill(6)
                sym = it.get("symbol", "")
                if not (code and sym and code[:3] in MAIN_BOARD_PREFIX):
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
            raise RuntimeError(f"[list] {node} 只拿到 {got} 只，抓取异常")
    if len(out) < EXPECT_MIN_STOCKS:
        raise RuntimeError(f"[list] 全市场仅 {len(out)} 只 < {EXPECT_MIN_STOCKS}")
    return out


_thread_local = threading.local()


def _thread_sleep(sec):
    time.sleep(sec)


def http_get(url, tries=3):
    s = getattr(_thread_local, "s", None)
    if s is None:
        s = _thread_local.s = _sess()
    last = None
    for k in range(tries):
        t0 = time.time()
        gap = _interval[0] - (t0 - getattr(_thread_local, "t_prev", 0.0))
        if gap > 0:
            time.sleep(gap)
        try:
            _thread_local.t_prev = time.time()
            _nreq[0] += 1
            r = s.get(url, timeout=(5, 20))
            if r.status_code == 200 and len(r.content) > 40:
                _interval[0] = max(_floor[0], _interval[0] * 0.85)
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = type(e).__name__
        _interval[0] = min(1.2, _interval[0] * 1.6)
        time.sleep(0.3 * (k + 1))
    raise RuntimeError(last or "fail")


def fetch_kline(sym, start="2021-06-01", offline=False, refresh=False, adjust="none"):
    cdir = os.path.join(CACHE_DIR, adjust)
    os.makedirs(cdir, exist_ok=True)
    fp = os.path.join(cdir, f"{sym}.csv.gz")
    if os.path.exists(fp) and not refresh:
        try:
            df = pd.read_csv(fp, compression="gzip")
            return df, len(df)
        except Exception:
            pass
    if offline:
        return None, 0
    if adjust == "qfq":
        df = _fetch_tencent_qfq(sym, start)
    else:
        df = _fetch_sina(sym, start)
    if df is None or len(df) < 60:
        return None, 0
    with gzip.open(fp, "wt", encoding="utf-8") as fh:
        df.to_csv(fh, index=False)
    return df, len(df)


def _fetch_sina(sym, start):
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen=3000")
    r = http_get(url)
    txt = r.text.strip()
    if not txt.startswith("["):
        return None
    arr = json.loads(txt)
    if not arr:
        return None
    df = pd.DataFrame(arr)
    df = df.rename(columns={"day": "date", "volume": "volume"})
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    df = df[df["date"] >= start].reset_index(drop=True)
    # 新浪成交量单位=股 → 手
    df["volume"] = df["volume"] / 100.0
    return df[["date", "open", "high", "low", "close", "volume"]]


def _fetch_tencent_qfq(sym, start):
    out = []
    sdt = datetime.strptime(start, "%Y-%m-%d")
    end = datetime.now()
    cur = sdt
    while cur < end:
        seg_end = min(cur + timedelta(days=850), end)
        url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?"
               f"param={sym},day,{cur:%Y-%m-%d},{seg_end:%Y-%m-%d},640,qfq")
        try:
            j = http_get(url).json()
        except Exception:
            cur = seg_end
            continue
        node = (j.get("data") or {}).get(sym) or {}
        rows = node.get("qfqday") or node.get("day") or []
        for row in rows:
            out.append(row[:6])
        cur = seg_end
    if not out:
        return None
    df = pd.DataFrame(out, columns=["date", "open", "close", "high", "low", "volume"])
    for c in ("open", "close", "high", "low", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["close"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    return df[["date", "open", "high", "low", "close", "volume"]]


# ============================================================ 组合引擎
class Position:
    __slots__ = ("code", "name", "sector", "bt", "entry", "shares", "init_stop", "selected_stop",
                 "atr", "a1", "a2", "a3", "a6", "a7", "e13", "e55", "supp", "highest",
                 "buy_dint", "hold_days", "trimmed", "reduce_done", "trail_layer")

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.highest = kw["entry"]
        self.hold_days = 0
        self.trimmed = 0
        self.reduce_done = 0
        self.trail_layer = 0


def fee_buy(amt, p):
    return max(amt * p["commission"], p["minCommission"]) + amt * p["transfer"]


def fee_sell(amt, p):
    return max(amt * p["commission"], p["minCommission"]) + amt * p["stamp"] + amt * p["transfer"]


def pick_stop(bt, row, entry, p):
    """A1~A7 候选池 + 买点优先级 + 幅度闸门，完全按 index.html。"""
    prio = {
        "买点1·低位埋伏": {"A1": 1, "A2": 2, "A6": 3, "A5": 4, "A4": 5},
        "买点2·金叉确认": {"A3": 1, "A4": 2, "A5": 3, "A6": 4},
        "突破回踩首仓": {"A3": 1, "A4": 2, "A5": 3, "A6": 4},
    }.get(bt, {})
    cands = [("A1", row["a1"], "struct"), ("A2", row["a2"], "struct"), ("A3", row["a3"], "struct"),
             ("A4", row["e13"], "struct"), ("A5", row["e55"], "struct"),
             ("A6", row["a6"], "direct"), ("A7", row["a7"], "direct")]
    best = None
    for cid, anchor, kind in cands:
        if anchor is None or not np.isfinite(anchor) or anchor <= 0:
            continue
        stop = anchor if kind == "direct" else anchor - p["k"] * row["atr14"]
        if not np.isfinite(stop) or stop >= entry:
            continue
        amp = (entry - stop) / entry
        if amp < p["stopMin"] or amp > p["stopMax"]:
            continue
        pr = prio.get(cid, 999)
        if best is None or pr < best[0]:
            best = (pr, stop, cid)
    return (best[1], best[2]) if best else (None, None)


FUNNEL = {}


def _tick(k):
    FUNNEL[k] = FUNNEL.get(k, 0) + 1


def run_backtest(data, signals_by_date, calendar, capital, p, manual, breadth_gate=None, cooldown=10):
    cash = float(capital)
    pos = {}
    trades = []
    equity_curve = []
    loss_streak = 0
    block_until = -1          # 连亏3笔 → 停手 cooldown 个交易日（原文是人工解锁，回测按冷却期模拟）
    pending = []          # [(kind, ...)]  T+1 开盘执行
    stats_buy = {}

    def sector_of(code):
        return "SH" if code[:3] in ("600", "601", "603", "605") else "SZ"

    def equity_now(px_override=None):
        eq = cash
        for c, ps in pos.items():
            px = px_override.get(c) if px_override else None
            if px is None:
                px = last_close.get(c, ps.entry)
            eq += ps.shares * px
        return eq

    last_close = {}
    idx_cache = {}
    reserved = set()

    for di, d in enumerate(calendar):
        # ---------- 1) 开盘执行昨日指令 ----------
        if pending:
            todo, pending = pending, []
            for od in todo:
                code = od["code"]
                arr = data.get(code)
                if arr is None:
                    continue
                rows = idx_cache.get(code)
                if rows is None:
                    rows = {dd: i for i, dd in enumerate(arr["dint"])}
                    idx_cache[code] = rows
                i = rows.get(d)
                if i is None:
                    pending.append(od)          # 停牌顺延
                    continue
                px = float(arr["open"][i])
                if px <= 0:
                    pending.append(od)
                    continue
                if od["act"] == "buy":
                    shares = od["shares"]
                    amt = shares * px
                    fee = fee_buy(amt, p)
                    if amt + fee > cash:                     # 现金不足则缩量
                        shares = int((cash - fee) / px / 100) * 100
                        if shares <= 0:
                            continue
                        amt = shares * px
                        fee = fee_buy(amt, p)
                    cash -= amt + fee
                    pos[code] = Position(
                        code=code, name=od["name"], sector=sector_of(code), bt=od["bt"],
                        entry=px, shares=shares, init_stop=od["stop"], selected_stop=od["stop"],
                        atr=od["row"]["atr14"], a1=od["row"]["a1"], a2=od["row"]["a2"],
                        a3=od["row"]["a3"], a6=od["row"]["a6"], a7=od["row"]["a7"],
                        e13=od["row"]["e13"], e55=od["row"]["e55"], supp=od["row"]["supp"],
                        buy_dint=d,
                    )
                    od["entry"] = px
                    od["shares"] = shares
                    od["buy_fee"] = fee
                    stats_buy[od["bt"]] = stats_buy.get(od["bt"], 0) + 1
                else:  # sell
                    ps = pos.get(code)
                    if ps is None:
                        continue
                    shares = min(od["shares"], ps.shares)
                    amt = shares * px
                    fee = fee_sell(amt, p)
                    cash += amt - fee
                    ps.shares -= shares
                    if ps.shares <= 0:
                        gross = (px - ps.entry) * shares
                        pnl = gross - fee - od.get("buy_fee", 0) * (shares / max(od.get("shares0", shares), 1))
                        trades.append({
                            "code": code, "name": ps.name, "bt": ps.bt, "buy_date": ps.buy_dint,
                            "sell_date": d, "entry": round(ps.entry, 3), "exit": round(px, 3),
                            "shares": shares, "pnl": round(pnl, 2),
                            "pct": round((px * (1 - p["commission"] - p["stamp"] - p["transfer"])
                                          / (ps.entry * (1 + p["commission"] + p["transfer"])) - 1), 5),
                            "days": ps.hold_days, "reason": od["reason"],
                        })
                        loss_streak = loss_streak + 1 if pnl < 0 else 0
                        del pos[code]

        # ---------- 2) 收盘：更新价格与持仓判定 ----------
        for code, ps in list(pos.items()):
            arr = data.get(code)
            if arr is None:
                continue
            rows = idx_cache.get(code)
            if rows is None:
                rows = {dd: i for i, dd in enumerate(arr["dint"])}
                idx_cache[code] = rows
            i = rows.get(d)
            if i is None:
                continue
            ps.hold_days += 1
            close = float(arr["close"][i])
            last_close[code] = close
            if close > ps.highest:
                ps.highest = close
            row = {k: arr[k][i] for k in ("a1", "a2", "a3", "a6", "a7", "e13", "e55", "supp",
                                          "atr14", "over1", "over3", "trend", "top", "score")}
            acc = equity_now()
            entry = ps.entry
            # 成本 / R / 浮盈R
            cost_rate = 2 * p["commission"] + p["stamp"] + 2 * p["transfer"]
            breakeven = entry * (1 + cost_rate)
            sel_stop, _ = pick_stop(ps.bt, row, entry, p)
            R = entry - ps.init_stop if (ps.init_stop and entry > ps.init_stop) else None
            floatR = ((close - breakeven) / R) if (R and R > 1e-6) else None
            # 移动止盈 → 抬止损
            trail = 0.0
            if floatR is not None:
                if floatR >= p["trail2"]:
                    trail = breakeven + p["lockHalf"] * R
                    ps.trail_layer = 2
                elif floatR >= p["trail1"]:
                    trail = breakeven
                    ps.trail_layer = 1
            eff = max([v for v in (ps.init_stop, sel_stop, trail) if v is not None], default=None)
            # 防守线
            is_main = (row["e13"] > row["e55"]) and (arr["e55"][i] >= arr["e55"][max(i - 1, 0)]) \
                and manual["holdAboveResist2"]
            stage = manual["defenseStage"]
            if is_main:
                def_line = row["e13"]
            elif stage == "未站稳分界线":
                def_line = row["supp"]
            elif stage == "站稳分界线两日":
                pass
            elif stage == "突破压力位两日":
                def_line = row["a3"]
            else:
                def_line = eff
            if def_line is None:
                def_line = eff
            # 清仓判定
            clear = []
            if manual["highKong"]:
                clear.append("高位空字")
            three_green = bool(arr["ema_d3"][i]) or bool(arr["below13_3"][i])
            if three_green:
                clear.append("三连绿")
            if def_line is not None and close < def_line and not (is_main and not three_green):
                clear.append("跌破防守线")
            if eff is not None and close < eff:
                clear.append("跌破止损")
            acct_red = False
            if (close - breakeven) * ps.shares <= -acc * p["maxRisk"]:
                acct_red = True
            dd_total = 0.0
            if equity_curve:
                peak = max(e[1] for e in equity_curve)
                if peak > 0:
                    dd_total = 1 - acc / peak
            if dd_total >= p["drawdownRed"] or manual["intraday7"]:
                acct_red = True
            if acct_red:
                clear.append("账户红线")
            # 过热减仓
            over = int(bool(row["over1"])) + (1 if int(row["trend"]) == 2 else 0) + int(bool(row["over3"]))
            reduce_level = 0 if is_main else (2 if over >= 2 else (1 if over == 1 else 0))
            # 时间止损
            time_stop = False
            if ps.bt == "买点1·低位埋伏":
                time_stop = ps.hold_days >= p["time1"] and close < breakeven
            else:
                time_stop = ps.hold_days >= p["time2"] and ps.highest <= entry
            # 档位止盈
            tp_level = 0
            if floatR is not None:
                tp_level = 3 if floatR >= p["tp3"] else (2 if floatR >= p["tp2"] else (1 if floatR >= p["tp1"] else 0))
            # 决策（清仓 > 减仓 > 时间止损 > 止盈档）
            if clear:
                pending.append({"act": "sell", "code": code, "shares": ps.shares,
                                "reason": clear[0], "shares0": ps.shares,
                                "buy_fee": 0})
            elif reduce_level > ps.reduce_done:
                frac = p["reduce50"] if reduce_level == 2 else p["reduce20"]
                sh = int(ps.shares * frac / 100) * 100
                if sh > 0:
                    pending.append({"act": "sell", "code": code, "shares": sh,
                                    "reason": f"过热减仓{int(frac*100)}%", "shares0": ps.shares,
                                    "buy_fee": 0})
                    ps.reduce_done = reduce_level
            elif time_stop:
                pending.append({"act": "sell", "code": code, "shares": ps.shares,
                                "reason": "时间止损", "shares0": ps.shares, "buy_fee": 0})
            elif tp_level > ps.trimmed:
                frac = {1: 0.30, 2: 0.30, 3: 1.0}[tp_level]
                sh = ps.shares if tp_level == 3 else int(ps.shares * frac / 100) * 100
                if sh > 0:
                    pending.append({"act": "sell", "code": code, "shares": sh,
                                    "reason": f"止盈档{tp_level}", "shares0": ps.shares,
                                    "buy_fee": 0})
                    ps.trimmed = tp_level

        # ---------- 3) 收盘：开仓判定 ----------
        if loss_streak >= 3:
            if block_until < 0:
                block_until = di + cooldown
            elif di >= block_until:
                loss_streak, block_until = 0, -1
        cands = signals_by_date.get(d, ())
        if cands and len(pos) < p["maxHold"] and loss_streak < 3:
            acc = equity_now()
            # 板块集中度（沪深代理）
            sec_val = {"SH": 0.0, "SZ": 0.0}
            for c, ps in pos.items():
                sec_val[ps.sector] += ps.shares * last_close.get(c, ps.entry)
            breadth = len(cands)
            for code, i in cands:
                if len(pos) >= p["maxHold"]:
                    break
                if code in pos:
                    continue
                arr = data[code]
                row = {k: arr[k][i] for k in ("a1", "a2", "a3", "a6", "a7", "e13", "e55",
                                              "supp", "atr14", "over1", "over3", "trend", "top", "score")}
                close = float(arr["close"][i])
                pur = float(arr["purple"][i])
                # 前置 6 项
                pre = [
                    True,                                          # scanPass（由 base 保证）
                    manual["chipOk"],                              # 筹码结构
                    bool(arr["maup"][i]),                          # MA20 向上
                    (bool(arr["vred"][i]) or not bool(arr["vgreen"][i])),  # 红 / 灰≤3日
                    not bool(arr["wad3"][i]),                      # WAD 未连跌3日
                    sector_ok_row.get(d, True),                    # 板块55（上证代理）
                ]
                pre_pass = sum(1 for x in pre if x)
                # 三不碰
                no_touch = sum([
                    bool(arr["hz"][i]),
                    not bool(arr["maup"][i]),
                    bool(arr["vgreen"][i]),
                    sector_bad.get(d, False),
                    abs(pur - 1.0) < 1e-6,
                ])
                six_ok = bool(arr["six_ok"][i])
                # 买点1
                buy1 = [bool(arr["lz"][i]),
                        bool(arr["short_cross"][i]) and int(arr["trend"][i]) == 0,
                        six_ok, bool(arr["vol_ok"][i]), not bool(arr["wad3"][i])]
                # 买点2
                buy2 = [bool(arr["jc_ok"][i]) and close < float(arr["a3"][i]),
                        int(arr["trend"][i]) == 1, six_ok,
                        bool(arr["vol_ok"][i]) and bool(arr["vred"][i])]
                # 突破回踩
                breakout = [bool(arr["jc"][i]) and close >= float(arr["a3"][i]),
                            manual["pullbackOk"],
                            (pre_pass == 6 and no_touch == 0 and six_ok)]
                _tick("信号")
                if no_touch > 0:
                    _tick("三不碰拦截")
                if pre_pass < 6:
                    _tick(f"前置不足{pre_pass}")
                bpt = None
                if no_touch > 0 or pre_pass < 6:
                    bpt = None
                elif sum(buy2) == 4:
                    bpt = "买点2·金叉确认"
                elif sum(buy1) == 5:
                    bpt = "买点1·低位埋伏"
                elif breakout and all(breakout):
                    bpt = "突破回踩首仓"
                if bpt is None:
                    _tick("无买点")
                    continue
                _tick("买点成立")
                sec = sector_of(code)
                if (sec_val[sec] / max(acc, 1e-9)) >= p["sectorMax"]:
                    continue
                if breadth_gate is not None and breadth < breadth_gate:
                    continue
                stop, stop_id = pick_stop(bpt, row, close, p)
                if stop is None:
                    continue
                amp = (close - stop) / close
                max_loss = acc * p["maxRisk"]
                trial_pct = min(p["firstMax"], max(p["firstMin"], p["firstRisk"] / amp))
                trial_sh = int(acc * trial_pct / close / 100) * 100
                cap_sh = int(acc * p["maxSingle"] / close / 100) * 100
                per_share = close - stop
                rough = int(max_loss / per_share / 100) * 100
                buy_amt, sell_amt = rough * close, rough * stop
                fee = (max(buy_amt * p["commission"], p["minCommission"])
                       + max(sell_amt * p["commission"], p["minCommission"])
                       + sell_amt * p["stamp"] + (buy_amt + sell_amt) * p["transfer"])
                total_loss = rough * per_share + fee
                per_total = total_loss / rough if rough > 0 else 0
                risk_sh = int(max_loss / per_total / 100) * 100 if per_total > 0 else 0
                shares = min(trial_sh, risk_sh, cap_sh)
                if shares <= 0:
                    _tick("仓位算出0股")
                    continue
                _tick("下单")
                pending.append({"act": "buy", "code": code, "name": arr.get("name", code),
                                "shares": shares, "stop": stop, "bt": bpt, "row": row,
                                "close": close})
                sec_val[sec] += shares * close
                reserved.add(code)

        reserved.clear()

        # ---------- 4) 记录净值 ----------
        eq = equity_now()
        equity_curve.append((d, eq))

    return equity_curve, trades, stats_buy


# ============================================================ 指标统计
def metrics(equity_curve, trades, capital, rf=0.02):
    eq = np.array([e[1] for e in equity_curve], dtype=float)
    if len(eq) < 2:
        return {}
    dates = [e[0] for e in equity_curve]
    ret = np.diff(eq) / np.maximum(eq[:-1], 1e-9)
    years = (int(dates[-1]) - int(dates[0])) / 10000.0
    years = max(years, 0.08)
    total = eq[-1] / capital - 1
    cagr = (1 + total) ** (1 / years) - 1 if total > -1 else -1
    peak = np.maximum.accumulate(eq)
    dd = eq / peak - 1
    mdd = float(dd.min())
    sharpe = float((ret.mean() * 252 - rf) / (ret.std() * np.sqrt(252))) if ret.std() > 1e-9 else None
    calmar = float(cagr / abs(mdd)) if mdd < -1e-9 else None
    n = len(trades)
    out = {
        "capital": capital, "final_equity": round(float(eq[-1]), 2),
        "total_return": round(float(total), 4), "cagr": round(float(cagr), 4),
        "max_drawdown": round(mdd, 4),
        "sharpe": None if sharpe is None else round(sharpe, 3),
        "calmar": None if calmar is None else round(calmar, 3),
        "trades": n, "days": len(eq),
        "start": dates[0], "end": dates[-1],
    }
    if n:
        df = pd.DataFrame(trades)
        win = df[df["pnl"] > 0]
        lose = df[df["pnl"] <= 0]
        out.update({
            "win_rate": round(len(win) / n, 4),
            "avg_win_pct": round(float(win["pct"].mean()), 4) if len(win) else 0.0,
            "avg_loss_pct": round(float(lose["pct"].mean()), 4) if len(lose) else 0.0,
            "payoff": round(float(abs(win["pct"].mean() / lose["pct"].mean())), 3) if len(win) and len(lose) and abs(lose["pct"].mean()) > 1e-9 else None,
            "avg_hold_days": round(float(df["days"].mean()), 1),
            "profit_factor": round(float(win["pnl"].sum() / abs(lose["pnl"].sum())), 3) if len(lose) and abs(lose["pnl"].sum()) > 1e-9 else None,
        })
        # 最大连续亏损
        cur = mx = 0
        for v in df["pnl"].values:
            if v <= 0:
                cur += 1
                mx = max(mx, cur)
            else:
                cur = 0
        out["max_consec_loss"] = mx
        # 分年
        df["y"] = df["sell_date"].astype(str).str[:4]
        out["by_year"] = {y: {"n": int(g["pnl"].count()), "win": round(float((g["pnl"] > 0).mean()), 3),
                              "avg_pct": round(float(g["pct"].mean()), 4), "pnl": round(float(g["pnl"].sum()), 2)}
                          for y, g in df.groupby("y")}
        out["by_buy_point"] = {b: {"n": int(g["pnl"].count()), "win": round(float((g["pnl"] > 0).mean()), 3),
                                   "avg_pct": round(float(g["pct"].mean()), 4),
                                   "pnl": round(float(g["pnl"].sum()), 2)}
                               for b, g in df.groupby("bt")}
        out["by_reason"] = {r: int(c) for r, c in df.groupby("reason").size().items()}
    return out


# ============================================================ 主流程
sector_ok_row = {}
sector_bad = {}


def build_sector_proxy(start):
    """上证指数 EMA55 方向代理板块方向。"""
    global sector_ok_row, sector_bad
    try:
        df, _ = fetch_kline("sh000001", start, offline=os.environ.get("OFFLINE") == "1")
    except Exception:
        df = None
    if df is None or len(df) < 120:
        return
    e55 = ema(df["close"], 55)
    slope = (e55 - e55.shift(5)) / (e55.shift(5) + 1e-9)
    for i, dt in enumerate(df["date"].astype(str)):
        s = slope.iloc[i]
        if pd.isna(s):
            continue
        dint = int(dt.replace("-", ""))
        up = s > 0.002
        flat = -0.002 <= s <= 0.002
        downhard = (s < -0.002) and (df["close"].iloc[i] < e55.iloc[i])
        sector_ok_row[dint] = bool(up or flat)
        sector_bad[dint] = bool(downhard)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--capital", type=float, default=20000.0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--min_interval", type=float, default=0.08)
    ap.add_argument("--adjust", choices=("none", "qfq"), default="none")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--sector", choices=("proxy", "none"), default="proxy",
                    help="proxy=用上证EMA55代理板块55方向（默认）；none=视为板块全部通过")
    ap.add_argument("--cooldown", type=int, default=10,
                    help="连亏3笔后的停手冷却交易日数（原文由人工解锁，回测用冷却期近似）")
    ap.add_argument("--breadth", type=int, default=0, help="当日信号数少于该值则不开仓（0=不启用）")
    ap.add_argument("--out", default=OUT_JSON)
    args = ap.parse_args()

    _floor[0] = max(0.01, args.min_interval)
    _interval[0] = _floor[0]
    end = args.end or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    log(f"[boot] start={args.start} end={end} adjust={args.adjust} capital={args.capital} "
        f"workers={args.workers} offline={args.offline} breadth={args.breadth}")

    t0 = time.time()
    stocks = fetch_stock_list()
    log(f"[list] 主板 {len(stocks)} 只，用时 {time.time() - t0:.0f}s")
    if args.limit:
        stocks = stocks[:args.limit]
        log(f"[list] 试跑 {len(stocks)} 只")

    if args.sector == "proxy":
        build_sector_proxy(args.start)
        log(f"[sector] 上证EMA55代理覆盖 {len(sector_ok_row)} 个交易日")
    else:
        log("[sector] 板块项全部视为通过（--sector none）")

    data, signals_by_date, failed = {}, {}, []
    klen, done, n_ok = [], 0, 0

    def work(st):
        code, sym = st["code"], st["symbol"]
        if "ST" in st["name"].upper() or "退" in st["name"]:
            return None, "ST/退市"
        df, blen = fetch_kline(sym, "2021-06-01", offline=args.offline,
                               refresh=args.refresh, adjust=args.adjust)
        if df is None or blen < MIN_BARS:
            return None, f"K线不足({blen})"
        cap_hand = (st["nmc"] * 100.0 / st["trade"]) if (st["trade"] > 0 and st["nmc"] > 0) else 0.0
        try:
            arr = build_arrays(df, cap_hand)
        except Exception as e:
            return None, f"指标异常:{type(e).__name__}"
        arr["name"] = st["name"]
        dint = arr["dint"]
        lo = int(args.start.replace("-", ""))
        sel = np.where((dint >= lo) & arr["base"])[0]
        return (code, arr, sel), None

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(work, s): s for s in stocks}
        for fut in as_completed(futs):
            done += 1
            try:
                res, why = fut.result()
            except Exception as e:
                res, why = None, f"线程异常:{type(e).__name__}"
            if res is None:
                failed.append(why)
            else:
                code, arr, sel = res
                data[code] = arr
                klen.append(len(arr["date"]))
                n_ok += 1
                for i in sel:
                    signals_by_date.setdefault(int(arr["dint"][i]), []).append((code, i))
            if done % 200 == 0:
                log(f"[fetch] {done}/{len(stocks)} ok={n_ok} 用时{time.time()-t0:.0f}s 信号日{len(signals_by_date)}")

    if not data:
        log("[fatal] 无可用数据（离线模式需先有 cache）")
        return

    calendar = sorted({int(x) for x in signals_by_date.keys()})
    # 日历需要连续交易日：用全体股票日期并集
    all_dates = set(calendar)
    for arr in data.values():
        all_dates.update(int(x) for x in arr["dint"])
    calendar = sorted(d for d in all_dates if d >= int(args.start.replace("-", "")))
    log(f"[run] {n_ok} 只 / 信号日 {len(signals_by_date)} / 交易日 {len(calendar)}")

    eq, trades, buy_stat = run_backtest(data, signals_by_date, calendar, args.capital,
                                        TRADE_DEFAULTS, MANUAL_DEFAULTS,
                                        breadth_gate=(args.breadth or None),
                                        cooldown=args.cooldown)
    m = metrics(eq, trades, args.capital)

    out = {
        "meta": {
            "version": "dragon42-v1",
            "source": "scan.py + index.html 完全复刻",
            "start": args.start, "end": end, "capital": args.capital,
            "adjust": args.adjust, "stocks_listed": len(stocks), "stocks_ok": n_ok,
            "kline_median": int(np.median(klen)) if klen else 0,
            "failed": dict(pd.Series(failed).value_counts()) if failed else {},
            "trade_params": TRADE_DEFAULTS, "scan_params": DEF,
            "manual_defaults": MANUAL_DEFAULTS,
            "note": ("T日收盘出信号，T+1开盘成交；止损/清仓按收盘判定次日开盘执行；"
                     "不复权数据除权日有缺口；人工项按中性默认，与手工录入会有差异"),
            "elapsed_sec": round(time.time() - t0, 1),
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        },
        "metrics": m,
        "buy_point_stat": buy_stat,
        "equity_curve": [[str(a), round(float(b), 2)] for a, b in eq[::5]],
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1,
                  default=lambda o: int(o) if isinstance(o, np.integer)
                  else (float(o) if isinstance(o, np.floating) else str(o)))
    if trades:
        pd.DataFrame(trades).to_csv(OUT_TRADES, index=False, encoding="utf-8-sig")
    log("=" * 64)
    log(f"资金 {args.capital:,.0f} → {m.get('final_equity', 0):,.0f}  总收益 {m.get('total_return', 0):+.2%}  "
        f"年化 {m.get('cagr', 0):+.2%}  最大回撤 {m.get('max_drawdown', 0):+.2%}")
    log(f"夏普 {m.get('sharpe')}  卡尔玛 {m.get('calmar')}  成交 {m.get('trades')} 笔")
    log(f"胜率 {m.get('win_rate')}  均盈 {m.get('avg_win_pct')}  均亏 {m.get('avg_loss_pct')}  "
        f"真实盈亏比 {m.get('payoff')}  最大连亏 {m.get('max_consec_loss')}")
    log(f"买点数 {buy_stat}")
    log(f"漏斗 {FUNNEL}")
    log(f"输出 {args.out}")


if __name__ == "__main__":
    main()
