# -*- coding: utf-8 -*-
"""
调优回测 v1.0 —— 双龙寻踪 v4.2 的可调参 / 可复现 / 账实一致回测引擎
================================================================================
相对 backtest_dragon42.py 的改动（只改工程与记账，策略公式一字未动）

  [1] 执行端补 maxHold 与板块上限
      原版只在"排队"时看 len(pos)<4，次日开盘执行时不再校验，
      导致 2024-09-27 一天买 11 只、61.3% 仓位。现在执行端二次校验。

  [2] 分批卖出入账（账实一致）
      原版只在"最后一笔残仓"全平时记一笔 trade，减仓/分批止盈的盈亏不入表，
      出现 PF 0.56 却权益 +0.59% 的自相矛盾。现在每次卖出都记一笔 fill，
      买入费用按份额摊销，回合(round)盈亏 = 该回合所有 fill 盈亏之和，
      并校验 回合盈亏合计 ≈ 权益变动（差值只剩期末未平仓与四舍五入）。

  [3] 账户红线拆分（不再让熔断替代止盈）
      单笔浮亏不再触发"账户红线"清仓（交给 eff stop）；
      组合回撤 ≥ drawdownRed 只"停止开仓 N 日"，不清持仓。
      --dd-mode pause|clear|off 可选，--single-clear 可恢复旧的单票清仓。

  [4] 涨跌停可成交过滤
      买入：开盘 ≥ 前收×1.098（距涨停不足 1 分钱）视为买不进；
      卖出：开盘 ≤ 前收×0.902 视为卖不出，顺延（最多顺延 10 日）。
      --limit-filter off 可关闭。

  [5] 结果可复现
      signals_by_date 按 (score, purple, code) 排序落盘，
      不再依赖线程完成顺序；同参数重复跑结果完全一致。

  [6] 减仓 0 股不再静默跳过
      原版 int(shares*0.3/100)*100 在 100 股时会算成 0 股并静默跳过。
      现在 --trim-floor full（默认）不足 100 股则按全平执行，并单独计数。

  [7] 影子账户（信号层独立评价）
      所有"买点成立"的信号都记 T+1 开盘后的 5/10/20 日收益与 MAE/MFE，
      不论是否真的下单。信号层样本从"成交笔数"扩到"买点成立数"。

  [8] 约束绑定诊断
      每次算仓位都记录 shares=min(试错仓, 风险仓, 上限仓) 里谁在起作用，
      避免扫一个"根本不 binding"的参数还以为是稳健平台区。

  [9] 参数注入 + 网格 + 状态复用
      --set k=0.5,tp1=2   --params my.json   --grid "k=0.3|0.5|0.7"
      --save-state / --load-state 复用已算好的指标，交易层扫描秒级出结果。

  [10] 数据与口径
      默认取到 2020-06-01（预热需 atrPeriod+atrLookback+lookback≈240 根），
      回测起点仍 2022-01-01。--adjust qfq 走腾讯前复权，
      分段固定 850 自然日（腾讯单次最多 640 根，放大分段会被静默截断）。

用法（两种，都不用改代码）
  A. 参数文件：编辑同目录 参数.json（第一次运行会自动生成），然后 python 调优回测.py
  B. 参数台：直接 python 调优回测.py（终端里自动进入），
     输 12=0.006 改第12项 / k=0.4 按名改 / r 运行 / s 存成 参数.json /
     n 名字 存预设 / u 名字 调用预设 / g stopMax=0.06|0.08 网格 / c 会话对照 / q 退出
     （每次运行都追加一行到 调优回测_调参记录.csv，不用自己记）

  # 0) 链路自检（60 只，只验证能跑通）
  python 调优回测.py --limit 60 --offline --no-shadow

  # 1) 基线（首次联网抓数，之后 --offline 秒级复用）
  python 调优回测.py --capital 200000 --adjust qfq
  python 调优回测.py --capital 200000 --adjust qfq --offline

  # 2) 交易参数单变量扫描（复用指标，一次出 3 个点）
  python 调优回测.py --adjust qfq --offline --grid "k=0.3|0.5|0.7"

  # 3) 组合小网格
  python 调优回测.py --adjust qfq --offline --grid "stopMax=0.06|0.08" --grid "tp1=1.5|2"

  # 4) 数据 + 信号落盘，后续进程直接复用
  python 调优回测.py --adjust qfq --save-state state.pkl
  python 调优回测.py --load-state state.pkl --grid "maxHold=2|3|4"

输出（<标签> 默认取 参数.json 里的 tag）
  参数.json            全部可调参数；第一次运行自动生成，以后只改它，不用改脚本
  调优回测_调参记录.csv  每次运行追加一行：改了哪些参数 + 全部指标，替你做调参台账
  调优回测_报告_<标签>.json   指标全量（含影子账户、绑定分布、分年分买点）
  调优回测_成交_<标签>.csv   每一笔买/卖（含分批卖出的原因与摊销后盈亏）
  调优回测_回合_<标签>.csv   完整回合（买入→清空）的汇总
  调优回测_影子_<标签>.csv   每个买点成立信号的 T+1 前瞻收益
  调优回测_网格_<标签>.csv   网格扫描的一行一参数组（--grid 时）

诚实标注（未建模/近似）
  · 交易日历取全股票日期并集；停牌股按上一有效收盘计价
  · 换手率用"今日流通市值/价格"折算历史流通股，定增解禁会有偏差
  · 不复权数据除权日有缺口（--adjust qfq 可消除）
  · 人工项（筹码/板块/突破回踩/高位空字）无法由 K 线推导，取中性默认
  · 成交按 T+1 开盘一次性撮合，无滑点模型（成本×2 压力测试请自行改 commission）
"""
import os
import sys
import json
import time
import gzip
import pickle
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

VERSION = "tune-v1.1"

# ============================================================ 参数（与 scan.py / index.html 同源）
DEF = {
    "atrPeriod": 20, "atrLookback": 100, "tBase": 7, "tK": 4, "nThreshold": 0.5,
    "nHigh": 3, "nLow": 2, "baseA": 1.4, "baseB": 1.1, "bsK": 0.9, "lookback": 120,
    "lowZoneK": 0.2, "highZoneK": 0.2, "cvWeight": 2, "ma20Period": 20,
    "ema13": 13, "ema55": 55, "scoreMin": 6, "scoreHot": 9, "purpleMin": 4.5,
}

TRADE = {
    "commission": 0.000086, "minCommission": 1.0, "stamp": 0.0005, "transfer": 0.00001,
    "maxSingle": 0.20, "maxRisk": 0.02, "drawdownRed": 0.05, "sectorMax": 0.40, "maxHold": 4,
    "firstMin": 0.05, "firstMax": 0.15, "firstRisk": 0.004,
    "k": 0.5, "tp1": 2, "tp2": 3, "tp3": 5, "trail1": 1.5, "trail2": 2, "lockHalf": 0.5,
    "reduce50": 0.5, "reduce20": 0.2, "time1": 10, "time2": 8,
    "stopMin": 0.015, "stopMax": 0.08, "a7Fallback": 0, "jcValidDays": 3,
}

MANUAL = {
    "chipOk": True, "pullbackOk": False, "highKong": False,
    "holdAboveResist2": False, "defenseStage": "未站稳分界线",
    "intraday7": False, "sectorWad": False, "sectorRisk": False,
}

EXEC = {
    "dd_mode": "pause",        # pause（默认，推荐）| clear（原版行为）| off
    "dd_pause": 10,            # 组合熔断后停开仓的交易日数
    "single_clear": 0,         # 1 = 恢复"单票浮亏超账户 maxRisk 就清仓"的旧行为
    "trim_floor": "full",      # full（不足 100 股按全平）| skip（静默跳过，原版行为）
    "limit_filter": 1,         # 1 = 过滤涨跌停不可成交
    "pending_ttl": 10,         # 买/卖单因停牌/跌停顺延的最大交易日数
    "breakeven_in_stop": 1,    # 1 = 止损与保本价取高（原版 eff = max(init, sel, trail)）
}

MIN_BARS = 150
EXPECT_MIN_STOCKS = 2500
MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")

_log_lock = threading.Lock()


def log(msg):
    with _log_lock:
        print(msg, flush=True)


# ============================================================ 指标函数（与 scan.py 同名同义，一字未改）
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
    a, b = pd.Series(a), pd.Series(b)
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


# ============================================================ 指标引擎
def build_arrays(df, cap_hand=0.0, p=None):
    """一次算全历史，输出压缩数组。公式与 scan.py 完全一致，只多导出 ma20/jc_age/high/low。"""
    p = p or DEF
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

    tv1 = (2 * C + H + L) / 4
    tv2 = llv(L, 34)
    tv3 = hhv(H, 34)
    tv4 = ema((tv1 - tv2) / (tv3 - tv2 + 1e-9) * 100, 13)
    tv5 = ema(0.667 * tv4.shift(1).fillna(tv4) + 0.333 * tv4, 2)
    mid = ema(tv5, 8)
    short = tv5
    tbuy = cross(short, mid) & (short < 30)
    jc_today = JC

    r5 = (vma20 / vma20.shift(5)).fillna(1.0)
    vgreen = r5 < 0.96
    vred = r5 > 1.04
    tian = (V > vma20 + 1.8 * sdv) & (V > mv60 * 1.5)
    dil = (V < vma20 * 0.5) & (V < mv60)
    vol_ok = tian | vf
    wadn_down3 = (wadn < wadn.shift(1)) & (wadn.shift(1) < wadn.shift(2)) & (wadn.shift(2) < wadn.shift(3))

    jc_age = barslast(JC).values
    six_ok = (pur >= p["purpleMin"]) & (score >= p["scoreMin"]) & (~top)
    ema13_down3 = (ma13 < ma13.shift(1)) & (ma13.shift(1) < ma13.shift(2)) & (ma13.shift(2) < ma13.shift(3))
    below13_3 = (C < ma13) & (C.shift(1) < ma13.shift(1)) & (C.shift(2) < ma13.shift(2))
    over1 = (score >= p["scoreHot"]) & top
    long_shadow = ((H - C) / (C + 1e-9)) > 0.02
    over3 = (tian & long_shadow) | ((C > prevC) & (V < V.shift(1)))
    trend_code = np.where(short < 30, 0, np.where((short >= 30) & (short <= 60), 1,
                       np.where(short > 70, 2, 3))).astype(np.int8)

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
        "open": f32(O), "close": f32(C), "high": f32(H), "low": f32(L),
        "supp": f32(SUPP), "e13": f32(ma13), "e55": f32(ma55), "ma20": f32(ma20),
        "atr14": f32(atr14), "a1": f32(a1), "a2": f32(a2), "a3": f32(a3),
        "a6": f32(a6), "a7": f32(a7),
        "jc_age": jc_age.astype("int32"),
        "jc": b(jc_today), "six_ok": b(six_ok),
        "base": b(base), "lz": b(LZ), "hz": b(HZ), "maup": b(maUp),
        "short_cross": b(tbuy), "vol_ok": b(vol_ok), "vgreen": b(vgreen), "vred": b(vred),
        "wad3": b(wadn_down3), "ema_d3": b(ema13_down3), "below13_3": b(below13_3),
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
    """宁可报错，也不返回半张表。"""
    out, seen = [], set()
    for node in ("sh_a", "sz_a"):
        got = 0
        for page in range(1, 61):
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}")
            try:
                txt = _get_text(url).strip()
            except Exception as e:
                raise RuntimeError(f"[list] {node} 第{page}页失败：{e}")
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
                    nmc, trade = float(it.get("nmc") or 0), float(it.get("trade") or 0)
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
_rate = {"interval": 0.08, "floor": 0.08, "n": 0}


def http_get(url, tries=3):
    s = getattr(_thread_local, "s", None)
    if s is None:
        s = _thread_local.s = _sess()
    last = None
    for k in range(tries):
        t0 = time.time()
        gap = _rate["interval"] - (t0 - getattr(_thread_local, "t_prev", 0.0))
        if gap > 0:
            time.sleep(gap)
        try:
            _thread_local.t_prev = time.time()
            _rate["n"] += 1
            r = s.get(url, timeout=(5, 20))
            if r.status_code == 200 and len(r.content) > 40:
                _rate["interval"] = max(_rate["floor"], _rate["interval"] * 0.85)
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = type(e).__name__
        _rate["interval"] = min(1.2, _rate["interval"] * 1.6)
        time.sleep(0.3 * (k + 1))
    raise RuntimeError(last or "fail")


def fetch_kline(sym, start="2021-06-01", offline=False, refresh=False, adjust="none"):
    """返回 (df, 长度, 来源)。缓存写入时附抓取日期，提示除权后需 --refresh。"""
    cdir = os.path.join(CACHE_DIR, adjust)
    os.makedirs(cdir, exist_ok=True)
    fp = os.path.join(cdir, f"{sym}.csv.gz")
    if os.path.exists(fp) and not refresh:
        try:
            df = pd.read_csv(fp, compression="gzip")
            return df, len(df), "cache"
        except Exception:
            pass
    if offline:
        return None, 0, "miss"
    if adjust == "qfq":
        df = _fetch_tencent_qfq(sym, start)
    else:
        df = _fetch_sina(sym, start)
    if df is None or len(df) < 60:
        return None, 0, "net-fail"
    with gzip.open(fp, "wt", encoding="utf-8") as fh:
        df.to_csv(fh, index=False)
    return df, len(df), "net"


def _fetch_sina(sym, start):
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen=3000")
    txt = http_get(url).text.strip()
    if not txt.startswith("["):
        return None
    arr = json.loads(txt)
    if not arr:
        return None
    df = pd.DataFrame(arr).rename(columns={"day": "date"})
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["close"]).reset_index(drop=True)
    df = df[df["date"] >= start].reset_index(drop=True)
    # 新浪成交量单位=股 → 手（已实测 ratio=100.000）
    df["volume"] = df["volume"] / 100.0
    return df[["date", "open", "high", "low", "close", "volume"]]


def _fetch_tencent_qfq(sym, start):
    """腾讯 qfqday：volume 已是手（实测与新 Sina/100 完全同阶），故不再除 100。
    注意：单次请求最多 640 根，分段必须 ≤850 自然日，放大分段会被静默截断。"""
    out = []
    sdt = datetime.strptime(start, "%Y-%m-%d")
    end = datetime.now()
    cur = sdt
    while cur < end:
        seg_end = min(cur + timedelta(days=850), end)          # 不要改大：640 根上限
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


# ============================================================ 状态存取（指标层复用）
def save_state(path, data, signals, calendar, meta):
    with open(path, "wb") as f:
        pickle.dump({"data": data, "signals": signals, "calendar": calendar,
                     "meta": meta, "def": DEF}, f, protocol=5)


def load_state(path):
    with open(path, "rb") as f:
        return pickle.load(f)


# ============================================================ 止损候选池
PRIO = {
    "买点1·低位埋伏": {"A1": 1, "A2": 2, "A6": 3, "A5": 4, "A4": 5},
    "买点2·金叉确认": {"A3": 1, "A4": 2, "A5": 3, "A6": 4},
    "突破回踩首仓": {"A3": 1, "A4": 2, "A5": 3, "A6": 4},
}


def pick_stop(bt, row, entry, p):
    """A1~A7 候选池 + 买点优先级 + 幅度闸门，与 index.html 一致。"""
    prio = dict(PRIO.get(bt, {}))
    if p["a7Fallback"]:
        prio["A7"] = 9
    cands = [("A1", row["a1"], "struct"), ("A2", row["a2"], "struct"),
             ("A3", row["a3"], "struct"), ("A4", row["e13"], "struct"),
             ("A5", row["e55"], "struct"), ("A6", row["a6"], "direct"), ("A7", row["a7"], "direct")]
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
            best = (pr, float(stop), cid)
    return (best[1], best[2]) if best else (None, None)


def fee_buy(amt, p):
    return max(amt * p["commission"], p["minCommission"]) + amt * p["transfer"]


def fee_sell(amt, p):
    return max(amt * p["commission"], p["minCommission"]) + amt * p["stamp"] + amt * p["transfer"]


def lot(sh):
    return int(sh / 100) * 100


def classify(arr, i, close, pur, manual, p, d):
    """判定当日买点类型（前置6项 / 三不碰 / 买点1 / 买点2 / 突破回踩）。
    返回 (bpt, pre_pass, no_touch)。信号层与组合层共用，保证口径一致。"""
    pre = [
        True,                                                   # scanPass（base 已保证）
        manual["chipOk"],
        bool(arr["maup"][i]),
        (bool(arr["vred"][i]) or not bool(arr["vgreen"][i])),   # 红 / 灰≤3日
        not bool(arr["wad3"][i]),
        sector_ok.get(d, True),                                 # 板块55（上证代理）
    ]
    pre_pass = sum(1 for x in pre if x)
    no_touch = sum([
        bool(arr["hz"][i]), not bool(arr["maup"][i]), bool(arr["vgreen"][i]),
        sector_bad.get(d, False), abs(pur - 1.0) < 1e-6,
    ])
    six = bool(arr["six_ok"][i])
    jc_ok = bool(arr["jc"][i]) and int(arr["jc_age"][i]) <= max(0, int(p["jcValidDays"]) - 1)
    buy1 = [bool(arr["lz"][i]),
            bool(arr["short_cross"][i]) and int(arr["trend"][i]) == 0,
            six, bool(arr["vol_ok"][i]), not bool(arr["wad3"][i])]
    buy2 = [jc_ok and close < float(arr["a3"][i]),
            int(arr["trend"][i]) == 1, six,
            bool(arr["vol_ok"][i]) and bool(arr["vred"][i])]
    breakout = [bool(arr["jc"][i]) and close >= float(arr["a3"][i]),
                manual["pullbackOk"],
                (pre_pass == 6 and no_touch == 0 and six)]
    bpt = None
    if no_touch == 0 and pre_pass == 6:
        if sum(buy2) == 4:
            bpt = "买点2·金叉确认"
        elif sum(buy1) == 5:
            bpt = "买点1·低位埋伏"
        elif all(breakout):
            bpt = "突破回踩首仓"
    return bpt, pre_pass, no_touch


ROWS = ("a1", "a2", "a3", "a6", "a7", "e13", "e55", "supp", "atr14", "score")


def row_of(arr, i):
    return {k: float(arr[k][i]) for k in ROWS}


# ============================================================ 组合引擎 v2
class Pos:
    __slots__ = ("code", "name", "sector", "bt", "entry", "shares", "shares0", "init_stop",
                 "atr", "a1", "a2", "a3", "a6", "a7", "e13", "e55", "supp", "highest",
                 "buy_dint", "hold_days", "trimmed", "reduce_done", "buy_fee", "realized")

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)
        self.highest = kw["entry"]
        self.hold_days = 0
        self.trimmed = 0
        self.reduce_done = 0
        self.realized = 0.0


def run_backtest(data, signals, calendar, capital, p, manual, ex, shadow=None,
                 breadth_gate=None, cooldown=10, collect_diag=True):
    cash = float(capital)
    pos = {}
    fills = []
    rounds = []
    equity_curve = []
    loss_streak = 0
    block_until = -1
    pause_until = -1
    pending = []
    diag = {"bind_trial": 0, "bind_risk": 0, "bind_cap": 0, "bind_cash": 0,
            "zero_trial": 0, "zero_risk": 0, "zero_cap": 0, "zero_cash": 0,
            "block_maxhold_exec": 0, "block_sector_exec": 0,
            "block_limit_buy": 0, "block_limit_sell": 0, "block_maxhold_signal": 0,
            "trim_floor_full": 0, "trim_skip": 0, "dd_pause_events": 0, "drop_cash_plan": 0,
            "dd_clear_events": 0, "single_clear_events": 0, "pending_ttl_drop": 0,
            "sector_block_signal": 0}
    max_concurrent = 0
    sh_idx = {}
    last_close = {}
    idx_cache = {}

    def sector_of(code):
        return "SH" if code[:3] in ("600", "601", "603", "605") else "SZ"

    def equity_now():
        eq = cash
        for c, ps in pos.items():
            eq += ps.shares * last_close.get(c, ps.entry)
        return eq

    def _idx(code, arr):
        rows = idx_cache.get(code)
        if rows is None:
            rows = {dd: i for i, dd in enumerate(arr["dint"])}
            idx_cache[code] = rows
        return rows

    def _sec_exposure(acc):
        v = {"SH": 0.0, "SZ": 0.0}
        for c, ps in pos.items():
            v[ps.sector] += ps.shares * last_close.get(c, ps.entry)
        return v

    for di, d in enumerate(calendar):
        # ---------- 1) 开盘执行昨日指令 ----------
        if pending:
            todo, pending = pending, []
            acc0 = equity_now()
            for od in todo:
                code = od["code"]
                arr = data.get(code)
                if arr is None:
                    continue
                i = _idx(code, arr).get(d)
                if i is None:                                   # 停牌顺延
                    od["ttl"] = od.get("ttl", 0) + 1
                    if od["ttl"] <= ex["pending_ttl"]:
                        pending.append(od)
                    else:
                        diag["pending_ttl_drop"] += 1
                    continue
                px = float(arr["open"][i])
                pc = float(arr["close"][i - 1]) if i > 0 else 0.0
                if px <= 0:
                    od["ttl"] = od.get("ttl", 0) + 1
                    if od["ttl"] <= ex["pending_ttl"]:
                        pending.append(od)
                    else:
                        diag["pending_ttl_drop"] += 1
                    continue

                if od["act"] == "buy":
                    # [4] 涨跌停可成交
                    if ex["limit_filter"] and pc > 0 and px >= pc * 1.098:
                        diag["block_limit_buy"] += 1
                        od["ttl"] = od.get("ttl", 0) + 1
                        if od["ttl"] <= ex["pending_ttl"]:
                            pending.append(od)
                        else:
                            diag["pending_ttl_drop"] += 1
                        continue
                    # [1] 执行端 maxHold
                    if code in pos or len(pos) >= p["maxHold"]:
                        diag["block_maxhold_exec"] += 1
                        continue
                    # [1] 执行端板块上限
                    sec = sector_of(code)
                    amt_plan = od["shares"] * px
                    if acc0 > 0 and (_sec_exposure(acc0)[sec] + amt_plan) / acc0 > p["sectorMax"]:
                        diag["block_sector_exec"] += 1
                        continue
                    sh = od["shares"]
                    amt = sh * px
                    fee = fee_buy(amt, p)
                    if amt + fee > cash:                        # 现金不足缩量
                        sh = lot((cash - fee) / px)
                        diag["bind_cash"] += 1
                        if sh <= 0:
                            diag["zero_cash"] += 1
                            continue
                        amt = sh * px
                        fee = fee_buy(amt, p)
                    cash -= amt + fee
                    pos[code] = Pos(code=code, name=od["name"], sector=sec, bt=od["bt"],
                                    entry=px, shares=sh, shares0=sh, init_stop=od["stop"],
                                    atr=od["row"]["atr14"], a1=od["row"]["a1"], a2=od["row"]["a2"],
                                    a3=od["row"]["a3"], a6=od["row"]["a6"], a7=od["row"]["a7"],
                                    e13=od["row"]["e13"], e55=od["row"]["e55"],
                                    supp=od["row"]["supp"], buy_dint=d, buy_fee=fee)
                    fills.append({"code": code, "name": od["name"], "bt": od["bt"],
                                  "date": d, "side": "买", "shares": sh, "price": round(px, 3),
                                  "amount": round(amt, 2), "fee": round(fee, 2), "pnl": 0.0,
                                  "pnl_pct": 0.0, "reason": "建仓"})
                    if od["bt"] not in diag:
                        pass
                else:
                    ps = pos.get(code)
                    if ps is None:
                        continue
                    # [4] 跌停卖不出
                    if ex["limit_filter"] and pc > 0 and px <= pc * 0.902:
                        diag["block_limit_sell"] += 1
                        od["ttl"] = od.get("ttl", 0) + 1
                        if od["ttl"] <= ex["pending_ttl"]:
                            pending.append(od)
                        else:
                            diag["pending_ttl_drop"] += 1
                        continue
                    sh = min(od["shares"], ps.shares)
                    amt = sh * px
                    fee = fee_sell(amt, p)
                    cash += amt - fee
                    bfee = ps.buy_fee * sh / ps.shares0
                    pnl = (px - ps.entry) * sh - fee - bfee
                    ps.realized += pnl
                    ps.shares -= sh
                    fills.append({"code": code, "name": ps.name, "bt": ps.bt, "date": d,
                                  "side": "卖", "shares": sh, "price": round(px, 3),
                                  "amount": round(amt, 2), "fee": round(fee + bfee, 2),
                                  "pnl": round(pnl, 2),
                                  "pnl_pct": round(pnl / (ps.entry * sh), 5) if sh > 0 and ps.entry > 0 else 0.0,
                                  "reason": od["reason"]})
                    if ps.shares <= 0:
                        rnd_pct = ps.realized / (ps.entry * ps.shares0) if ps.entry * ps.shares0 > 0 else 0.0
                        rounds.append({"code": code, "name": ps.name, "bt": ps.bt,
                                       "buy_date": ps.buy_dint, "sell_date": d,
                                       "entry": round(ps.entry, 3), "shares0": ps.shares0,
                                       "pnl": round(ps.realized, 2), "pct": round(rnd_pct, 5),
                                       "days": ps.hold_days, "reason": od["reason"],
                                       "chain": od.get("chain", od["reason"])})
                        loss_streak = loss_streak + 1 if ps.realized < 0 else 0
                        last_close.pop(code, None)
                        del pos[code]

        # ---------- 2) 收盘：更新价格与持仓决策 ----------
        for code, ps in list(pos.items()):
            arr = data.get(code)
            if arr is None:
                continue
            i = _idx(code, arr).get(d)
            if i is None:
                continue
            ps.hold_days += 1
            close = float(arr["close"][i])
            last_close[code] = close
            if close > ps.highest:
                ps.highest = close
            row = {k: float(arr[k][i]) for k in ("a1", "a2", "a3", "a6", "a7", "e13", "e55",
                                                 "supp", "atr14", "score")}
            row["over1"] = bool(arr["over1"][i])
            row["over3"] = bool(arr["over3"][i])
            row["trend"] = int(arr["trend"][i])
            acc = equity_now()
            entry = ps.entry
            cost_rate = 2 * p["commission"] + p["stamp"] + 2 * p["transfer"]
            breakeven = entry * (1 + cost_rate)
            sel_stop, _ = pick_stop(ps.bt, row, entry, p)
            R = entry - ps.init_stop if (ps.init_stop and entry > ps.init_stop) else None
            floatR = ((close - breakeven) / R) if (R and R > 1e-6) else None
            trail = 0.0
            if floatR is not None:
                if floatR >= p["trail2"]:
                    trail = breakeven + p["lockHalf"] * R
                elif floatR >= p["trail1"]:
                    trail = breakeven
            vals = [v for v in (ps.init_stop, sel_stop, trail if trail > 0 else None)
                    if v is not None and np.isfinite(v)]
            eff = max(vals) if vals else None

            is_main = (row["e13"] > row["e55"]) and manual["holdAboveResist2"]
            stage = manual["defenseStage"]
            if is_main:
                def_line = row["e13"]
            elif stage == "未站稳分界线":
                def_line = row["supp"]
            elif stage == "站稳分界线两日":
                def_line = float(arr["ma20"][i])          # 原版这里回退到 effStop（缺 ma20）
            elif stage == "突破压力位两日":
                def_line = row["a3"]
            else:
                def_line = eff
            if def_line is None:
                def_line = eff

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
            # [3] 账户红线拆分
            dd_total = 0.0
            if equity_curve:
                peak = max(e[1] for e in equity_curve)
                if peak > 0:
                    dd_total = 1 - acc / peak
            acct_red = False
            if ex["single_clear"] and (close - breakeven) * ps.shares <= -acc * p["maxRisk"]:
                acct_red = True
                diag["single_clear_events"] += 1
            if manual["intraday7"]:
                acct_red = True
            if acct_red:
                clear.append("账户红线")
            if ex["dd_mode"] != "off" and dd_total >= p["drawdownRed"]:
                if ex["dd_mode"] == "clear":
                    if "账户红线" not in clear:
                        clear.append("账户红线")
                        diag["dd_clear_events"] += 1
                else:                                     # pause：只停开仓，不清仓
                    if di > pause_until:
                        pause_until = di + ex["dd_pause"]
                        diag["dd_pause_events"] += 1

            over = int(bool(row["over1"])) + (1 if int(row["trend"]) == 2 else 0) + int(bool(row["over3"]))
            reduce_level = 0 if is_main else (2 if over >= 2 else (1 if over == 1 else 0))
            time_stop = False
            if ps.bt == "买点1·低位埋伏":
                time_stop = ps.hold_days >= p["time1"] and close < breakeven
            else:
                time_stop = ps.hold_days >= p["time2"] and ps.highest <= entry
            tp_level = 0
            if floatR is not None:
                tp_level = 3 if floatR >= p["tp3"] else (2 if floatR >= p["tp2"] else (1 if floatR >= p["tp1"] else 0))

            chain = []
            if clear:
                pending.append({"act": "sell", "code": code, "shares": ps.shares,
                                "reason": clear[0], "chain": "、".join(clear)})
            elif reduce_level > ps.reduce_done:
                frac = p["reduce50"] if reduce_level == 2 else p["reduce20"]
                sh = lot(ps.shares * frac)
                if sh <= 0:
                    if ex["trim_floor"] == "full":
                        sh = ps.shares
                        diag["trim_floor_full"] += 1
                    else:
                        diag["trim_skip"] += 1
                        sh = 0
                if sh > 0:
                    pending.append({"act": "sell", "code": code, "shares": sh,
                                    "reason": f"过热减仓{int(frac*100)}%", "chain": "减仓"})
                    ps.reduce_done = reduce_level
            elif time_stop:
                pending.append({"act": "sell", "code": code, "shares": ps.shares,
                                "reason": "时间止损", "chain": "时间止损"})
            elif tp_level > ps.trimmed:
                frac = {1: 0.30, 2: 0.30, 3: 1.0}[tp_level]
                sh = ps.shares if tp_level == 3 else lot(ps.shares * frac)
                if sh <= 0:
                    if ex["trim_floor"] == "full":
                        sh = ps.shares
                        diag["trim_floor_full"] += 1
                    else:
                        diag["trim_skip"] += 1
                        sh = 0
                if sh > 0:
                    pending.append({"act": "sell", "code": code, "shares": sh,
                                    "reason": f"止盈档{tp_level}", "chain": f"止盈档{tp_level}"})
                    ps.trimmed = tp_level

        # ---------- 3) 收盘：开仓判定 ----------
        if loss_streak >= 3:
            if block_until < 0:
                block_until = di + cooldown
            elif di >= block_until:
                loss_streak, block_until = 0, -1

        cands = signals.get(d, ())            # 已按 (score, purple, code) 排序

        # ---------- 3a) 影子账户：全量评估，与组合状态无关 ----------
        # 只有"买点成立且当时未持仓"的信号才入影子，避免同一轮上涨重复计数
        if shadow is not None and cands:
            for code, i in cands:
                if code in pos:
                    continue
                arr = data[code]
                close = float(arr["close"][i])
                pur = float(arr["purple"][i])
                bpt, _, _ = classify(arr, i, close, pur, manual, p, d)
                if not bpt:
                    continue
                row = row_of(arr, i)
                stop, sid = pick_stop(bpt, row, close, p)
                sh_row = _shadow_row(code, arr.get("name", ""), bpt, d, i, arr, close, stop, row)
                sh_row["taken"] = 0
                sh_idx[(code, i)] = len(shadow)
                shadow.append(sh_row)

        # ---------- 3b) 组合层开仓判定 ----------
        if cands and len(pos) < p["maxHold"] and loss_streak < 3:
            acc = equity_now()
            sec_val = _sec_exposure(acc)
            breadth = len(cands)
            queued = {od["code"] for od in pending if od["act"] == "buy"}
            for code, i in cands:
                if len(pos) + len(queued) >= p["maxHold"]:
                    diag["block_maxhold_signal"] += 1
                    break
                if code in pos or code in queued:
                    continue
                arr = data[code]
                close = float(arr["close"][i])
                pur = float(arr["purple"][i])
                bpt, pre_pass, no_touch = classify(arr, i, close, pur, manual, p, d)
                if bpt is None:
                    continue
                row = row_of(arr, i)
                stop, stop_id = pick_stop(bpt, row, close, p)
                if stop is None:
                    continue

                sec = sector_of(code)
                if sec_val[sec] / max(acc, 1e-9) >= p["sectorMax"]:
                    diag["sector_block_signal"] += 1
                    continue
                if breadth_gate is not None and breadth < breadth_gate:
                    continue

                amp = (close - stop) / close
                max_loss = acc * p["maxRisk"]
                trial_pct = min(p["firstMax"], max(p["firstMin"], p["firstRisk"] / amp))
                trial_sh = lot(acc * trial_pct / close)
                cap_sh = lot(acc * p["maxSingle"] / close)
                per_share = close - stop
                rough = lot(max_loss / per_share)
                buy_amt, sell_amt = rough * close, rough * stop
                fee = (max(buy_amt * p["commission"], p["minCommission"])
                       + max(sell_amt * p["commission"], p["minCommission"])
                       + sell_amt * p["stamp"] + (buy_amt + sell_amt) * p["transfer"])
                total_loss = rough * per_share + fee
                per_total = total_loss / rough if rough > 0 else 0
                risk_sh = lot(max_loss / per_total) if per_total > 0 else 0
                # [8] 谁在约束仓位
                cands_sh = {"trial": trial_sh, "risk": risk_sh, "cap": cap_sh}
                binding = min(cands_sh, key=cands_sh.get)
                diag["bind_" + binding] += 1
                shares = min(trial_sh, risk_sh, cap_sh)
                if shares <= 0:
                    diag["zero_trial"] += 1 if trial_sh <= 0 else 0
                    diag["zero_risk"] += 1 if risk_sh <= 0 else 0
                    diag["zero_cap"] += 1 if cap_sh <= 0 else 0
                    continue
                if cash < shares * close * 1.02:
                    diag["drop_cash_plan"] += 1
                    continue
                pending.append({"act": "buy", "code": code, "name": arr.get("name", code),
                                "shares": shares, "stop": stop, "stop_id": stop_id, "bt": bpt,
                                "row": row, "close": close, "ttl": 0})
                queued.add(code)
                sec_val[sec] += shares * close
                if shadow is not None and (code, i) in sh_idx:
                    shadow[sh_idx[(code, i)]]["taken"] = 1

        # ---------- 4) 记录净值 ----------
        if len(pos) > max_concurrent:
            max_concurrent = len(pos)
        equity_curve.append((d, equity_now()))

    diag["max_concurrent"] = max_concurrent
    diag["open_at_end"] = len(pos)
    diag["cash_at_end"] = round(cash, 2)
    diag["realized_sum"] = round(sum(r["pnl"] for r in rounds), 2)
    return equity_curve, fills, rounds, diag


def _shadow_row(code, name, bpt, d, i, arr, close, stop, row=None):
    """T+1 开盘买入的前瞻收益与最大不利/有利偏移，外带"止损会不会被扫"的素材。"""
    n = len(arr["close"])
    e = float(arr["open"][i + 1]) if i + 1 < n and arr["open"][i + 1] > 0 else close
    amp = (e - stop) / e if (stop and e > 0 and stop < e) else np.nan
    atr = float(row["atr14"]) if row else np.nan
    out = {"date": d, "code": code, "name": name, "bt": bpt, "shadow_entry": round(e, 3),
           "stop": round(stop, 3) if stop else None,
           "amp": round(amp, 4) if np.isfinite(amp) else None,
           "atr_pct": round(atr / e, 4) if np.isfinite(atr) and e > 0 else None,
           "ret5": np.nan, "ret10": np.nan, "ret20": np.nan,
           "mae20": np.nan, "mfe20": np.nan, "n_fwd": min(20, n - 1 - i)}
    for h, key in ((5, "ret5"), (10, "ret10"), (20, "ret20")):
        if i + h < n:
            out[key] = round(float(arr["close"][i + h]) / e - 1, 4)
    if i + 1 < n:
        j2 = min(i + 21, n)
        lo = float(np.min(arr["low"][i + 1:j2]))
        hi = float(np.max(arr["high"][i + 1:j2]))
        out["mae20"] = round(lo / e - 1, 4)
        out["mfe20"] = round(hi / e - 1, 4)
        if np.isfinite(amp):
            out["hit_stop"] = int(out["mae20"] <= -amp)
    return out


# ============================================================ 统计
def tstat(x):
    x = np.asarray([v for v in x if np.isfinite(v)], dtype=float)
    if len(x) < 3 or x.std(ddof=1) <= 1e-12:
        return None
    return float(x.mean() / (x.std(ddof=1) / np.sqrt(len(x))))


def metrics(equity_curve, fills, rounds, diag, capital, rf=0.02):
    eq = np.array([e[1] for e in equity_curve], dtype=float)
    dates = [e[0] for e in equity_curve]
    if len(eq) < 2:
        return {}
    ret = np.diff(eq) / np.maximum(eq[:-1], 1e-9)
    years = max((int(dates[-1]) - int(dates[0])) / 10000.0, 0.08)
    total = eq[-1] / capital - 1
    cagr = (1 + total) ** (1 / years) - 1 if total > -1 else -1
    peak = np.maximum.accumulate(eq)
    mdd = float((eq / peak - 1).min())
    sharpe = float((ret.mean() * 252 - rf) / (ret.std() * np.sqrt(252))) if ret.std() > 1e-9 else None
    calmar = float(cagr / abs(mdd)) if mdd < -1e-9 else None

    out = {"capital": capital, "final_equity": round(float(eq[-1]), 2),
           "total_return": round(float(total), 4), "cagr": round(float(cagr), 4),
           "max_drawdown": round(mdd, 4),
           "sharpe": None if sharpe is None else round(sharpe, 3),
           "calmar": None if calmar is None else round(calmar, 3),
           "rounds": len(rounds), "fills": len(fills),
           "days": len(eq), "start": dates[0], "end": dates[-1],
           "equity_check": {"realized_sum": diag.get("realized_sum"),
                            "equity_delta": round(float(eq[-1] - capital), 2),
                            "gap": round(float(eq[-1] - capital) - (diag.get("realized_sum") or 0), 2),
                            "open_at_end": diag.get("open_at_end")}}
    if rounds:
        df = pd.DataFrame(rounds)
        win, lose = df[df["pnl"] > 0], df[df["pnl"] <= 0]
        out.update({
            "win_rate": round(len(win) / len(df), 4),
            "avg_win_pct": round(float(win["pct"].mean()), 4) if len(win) else 0.0,
            "avg_loss_pct": round(float(lose["pct"].mean()), 4) if len(lose) else 0.0,
            "expectancy_pct": round(float(df["pct"].mean()), 5),
            "t_stat": None if tstat(df["pct"]) is None else round(tstat(df["pct"]), 2),
            "payoff": round(float(win["pct"].mean() / abs(lose["pct"].mean())), 3)
            if len(win) and len(lose) and abs(lose["pct"].mean()) > 1e-9 else None,
            "profit_factor": round(float(win["pnl"].sum() / abs(lose["pnl"].sum())), 3)
            if len(lose) and abs(lose["pnl"].sum()) > 1e-9 else None,
            "avg_hold_days": round(float(df["days"].mean()), 1),
            "median_hold_days": float(df["days"].median()),
            "max_consec_loss": int(max([0] + [len(s) for s in _streaks(df["pnl"].values)])),
        })
        srt = df.sort_values("pnl", ascending=False)
        kept = srt.iloc[5:]
        out["after_top5"] = {"pnl": round(float(kept["pnl"].sum()), 2),
                             "total_return": round(float(kept["pnl"].sum()) / capital, 4),
                             "n": int(len(kept))}
        df["y"] = df["sell_date"].astype(str).str[:4]
        out["by_year"] = {y: {"n": int(len(g)), "win": round(float((g["pnl"] > 0).mean()), 3),
                              "avg_pct": round(float(g["pct"].mean()), 4),
                              "pnl": round(float(g["pnl"].sum()), 2)}
                          for y, g in df.groupby("y")}
        out["by_buy_point"] = {b: {"n": int(len(g)), "win": round(float((g["pnl"] > 0).mean()), 3),
                                   "avg_pct": round(float(g["pct"].mean()), 4),
                                   "pnl": round(float(g["pnl"].sum()), 2),
                                   "t": None if tstat(g["pct"]) is None else round(tstat(g["pct"]), 2)}
                               for b, g in df.groupby("bt")}
        out["by_reason"] = {r: {"n": int(len(g)), "pnl": round(float(g["pnl"].sum()), 2),
                                "pct": round(float(g["pct"].mean()), 4)}
                            for r, g in df.groupby("reason")}
    if fills:
        f = pd.DataFrame(fills)
        fs = f[f["side"] == "卖"]
        out["sell_fills"] = {"n": int(len(fs)),
                             "partial": int((fs["shares"] < 1e9).sum()),
                             "by_reason": {r: int(c) for r, c in fs.groupby("reason").size().items()}}
    out["diag"] = {k: v for k, v in diag.items() if k not in ("realized_sum",)}
    return out


def _streaks(v):
    out, cur = [], 0
    for x in v:
        if x <= 0:
            cur += 1
        else:
            if cur:
                out.append([0] * cur)
            cur = 0
    if cur:
        out.append([0] * cur)
    return out


def shadow_stats(shadow):
    if not shadow:
        return {}
    df = pd.DataFrame(shadow)
    out = {"n": int(len(df))}
    for k in ("ret5", "ret10", "ret20", "mae20", "mfe20"):
        s = df[k].dropna()
        if len(s) >= 3:
            out[k] = {"mean": round(float(s.mean()), 4), "median": round(float(s.median()), 4),
                      "win": round(float((s > 0).mean()), 3), "t": None if tstat(s) is None else round(tstat(s), 2),
                      "n": int(len(s))}
    if "ret20" in df:
        out["by_bt"] = {}
        for b, g in df.groupby("bt"):
            s = g["ret20"].dropna()
            out["by_bt"][b] = {"n": int(len(g)),
                               "ret20_mean": round(float(s.mean()), 4) if len(s) else None,
                               "win20": round(float((s > 0).mean()), 3) if len(s) else None,
                               "t": None if tstat(s) is None else round(tstat(s), 2)}
    srt = df.dropna(subset=["ret20"]).sort_values("ret20", ascending=False)
    if len(srt) > 5:
        out["after_top5_ret20"] = round(float(srt.iloc[5:]["ret20"].mean()), 4)
    # 止损被扫概率：T+1 开盘买入后 20 日内最低价是否击穿入场时设定的止损价
    if "hit_stop" in df:
        hs = df["hit_stop"].dropna()
        if len(hs):
            out["p_stop_hit"] = round(float(hs.mean()), 3)
            out["p_stop_hit_n"] = int(len(hs))
        if "amp" in df:
            a = df["amp"].dropna()
            if len(a):
                out["amp"] = {"mean": round(float(a.mean()), 4), "median": round(float(a.median()), 4)}
        out["hit_by_bt"] = {b: round(float(g["hit_stop"].dropna().mean()), 3)
                            for b, g in df.groupby("bt") if g["hit_stop"].notna().any()}
    if "taken" in df:
        out["taken_ratio"] = round(float(df["taken"].mean()), 3)
    return out


# ============================================================ 板块代理
sector_ok, sector_bad = {}, {}


def build_sector_proxy(start, offline=False):
    global sector_ok, sector_bad
    try:
        df, _, _ = fetch_kline("sh000001", start, offline=offline)
    except Exception:
        df = None
    if df is None or len(df) < 120:
        log("[sector] 上证代理不可用，板块项视为全部通过")
        return
    e55 = ema(df["close"], 55)
    slope = (e55 - e55.shift(5)) / (e55.shift(5) + 1e-9)
    for i, dt in enumerate(df["date"].astype(str)):
        s = slope.iloc[i]
        if pd.isna(s):
            continue
        dint = int(dt.replace("-", ""))
        sector_ok[dint] = bool(s > 0.002 or (-0.002 <= s <= 0.002))
        sector_bad[dint] = bool(s < -0.002 and df["close"].iloc[i] < e55.iloc[i])
    log(f"[sector] 上证 EMA55 代理覆盖 {len(sector_ok)} 个交易日")


# ============================================================ 参数解析
def apply_kv(p, kvs):
    for kv in kvs:
        for item in kv.split(","):
            item = item.strip()
            if not item:
                continue
            if "=" not in item:
                raise SystemExit(f"[参数] 格式应为 k=v，收到：{item}")
            k, v = item.split("=", 1)
            k, v = k.strip(), v.strip()
            if k not in p:
                raise SystemExit(f"[参数] 未知键 {k}；可用：{sorted(p)}")
            try:
                fv = float(v)
            except ValueError:
                fv = v
            p[k] = fv
    return p


def parse_grid(args):
    axes = []
    for g in args.grid or []:
        k, vals = g.split("=", 1)
        axes.append((k.strip(), [float(x) for x in vals.split("|")]))
    if not axes:
        return []
    combos = [{}]
    for k, vals in axes:
        combos = [{**c, k: v} for c in combos for v in vals]
    if len(combos) > args.grid_max:
        combos = combos[:args.grid_max]
    return combos


# ============================================================ 主流程
# ============================================================ 参数文件 / 参数台
PARAM_FILE = os.path.join(ROOT, "参数.json")
LOG_CSV = os.path.join(ROOT, "调优回测_调参记录.csv")

GROUPS = [
    ("运行", ["capital", "adjust", "start", "end", "offline", "workers", "sector",
              "cooldown", "breadth", "shadow_on"]),
    ("仓位·风控", ["firstRisk", "firstMin", "firstMax", "maxRisk", "maxSingle",
                   "maxHold", "sectorMax"]),
    ("止损", ["stopMin", "stopMax", "k", "a7Fallback"]),
    ("止盈·减仓", ["tp1", "tp2", "tp3", "trail1", "trail2", "lockHalf",
                   "reduce50", "reduce20"]),
    ("时间", ["time1", "time2", "jcValidDays"]),
    ("费用", ["commission", "minCommission", "stamp", "transfer"]),
    ("执行口径", ["dd_mode", "dd_pause", "single_clear", "trim_floor", "limit_filter",
                  "pending_ttl", "breakeven_in_stop"]),
    ("指标（改则重算）", ["atrPeriod", "atrLookback", "tBase", "tK", "nThreshold", "nHigh",
                          "nLow", "baseA", "baseB", "bsK", "lookback", "lowZoneK",
                          "highZoneK", "cvWeight", "ma20Period", "ema13", "ema55",
                          "scoreMin", "scoreHot", "purpleMin"]),
    ("手工闸门", ["chipOk", "pullbackOk", "highKong", "holdAboveResist2"]),
]

DESC = {
    "capital": ("本金 元", "2万与20万是两套策略：2万下试错仓不足100股会被跳过、减仓常被强制全平"),
    "adjust": ("复权 none/qfq", "scan.py 用的是腾讯前复权，要保持一致就选 qfq"),
    "start": ("回测起点", "指标预热另算，从 fetch_start 取数"),
    "end": ("结束日期", "留空=最新"),
    "offline": ("离网 true/false", "true 表示只读本地 cache，秒级；首次需先联网抓一次"),
    "workers": ("线程数", "瓶颈是接口 RTT，12 已饱和，加到 16 不会更快"),
    "sector": ("板块 proxy/none", "proxy=用上证 EMA55 代理板块方向，none=板块项全放行"),
    "cooldown": ("熔断冷却日", "组合回撤触线后停开仓的天数"),
    "breadth": ("广度门槛", "当日候选数少于此值就不开新仓，0=关闭"),
    "shadow_on": ("影子账户 true/false", "每个买点成立信号的 T+1 前瞻收益，与是否下单无关"),

    "firstRisk": ("单笔试错风险", "trial = 该值/振幅，夹在 firstMin~firstMax 之间；实测 96/96 次锁定仓位，最该调"),
    "firstMin": ("首仓下限", "占权益比例，2万本金下 5% 常常买不起 100 股"),
    "firstMax": ("首仓上限", "占权益比例"),
    "maxRisk": ("单笔风险上限", "实测从不 binding（bind_risk=0），扫了空转"),
    "maxSingle": ("单票上限", "实测从不 binding（bind_cap=0），扫了空转"),
    "maxHold": ("最大同时持仓", "执行端已二次校验，2024-09-27 超买 bug 已修"),
    "sectorMax": ("同板块上限", "占权益比例"),

    "stopMin": ("止损最窄", "振幅×k 后不得窄于此；太窄会被日常波动扫掉"),
    "stopMax": ("止损最宽", "振幅×k 后不得宽于此；实测止损被扫率 52.9%，先调这个"),
    "k": ("ATR 止损系数", "止损宽度 = ATR×k，再夹到 stopMin~stopMax"),
    "a7Fallback": ("A7 兜底", "1=A7 缺失时用防守线兜底"),

    "tp1": ("止盈档1 R倍数", "达到 k×该值 时减仓"), "tp2": ("止盈档2 R倍数", ""),
    "tp3": ("止盈档3 R倍数", "最强一档，实测只 3 笔却贡献 +5059"),
    "trail1": ("移动止盈1", "R 倍数"), "trail2": ("移动止盈2", "R 倍数"),
    "lockHalf": ("锁半利阈值", "浮盈达该 R 倍数后止损上移到保本"),
    "reduce50": ("档位减仓比例", "0.5=卖一半"), "reduce20": ("过热减仓比例", "0.2；2万本金下不足100股会被强制全平"),

    "time1": ("时间止损1 日", "持仓超过该天数且未达条件即离场"),
    "time2": ("时间止损2 日", "更宽的兜底天数"),
    "jcValidDays": ("金叉有效日", "买点2 距离金叉的最大天数"),

    "commission": ("佣金率", "0.000086=万0.86，光大金阳光按实际改"),
    "minCommission": ("最低佣金 元", "1.0"), "stamp": ("印花税", "0.0005 卖出单边"),
    "transfer": ("过户费", "0.00001 双边"),

    "dd_mode": ("账户红线 pause/clear/off", "pause=只停开仓（推荐）；clear=清仓；off=关。别把它当扫描维度"),
    "dd_pause": ("停开仓天数", ""), "single_clear": ("单票清仓 0/1", "1=恢复旧版浮亏超限即清仓"),
    "trim_floor": ("减仓取整 full/skip", "full=不足100股按全平（推荐）；skip=静默跳过（原版）"),
    "limit_filter": ("涨跌停过滤 on/off", "on=开盘贴板视为买不进/卖不出"),
    "pending_ttl": ("顺延上限 日", "停牌/跌停卖不出最多顺延几天"),
    "breakeven_in_stop": ("保本入止损 0/1", "1=止损与保本价取高（原版）"),

    "atrPeriod": ("ATR 周期", "scan.py 同源"), "atrLookback": ("ATR 分位回看", ""),
    "tBase": ("温度基准", ""), "tK": ("温度系数", ""),
    "nThreshold": ("N 结构阈值", ""), "nHigh": ("N 高点根数", ""), "nLow": ("N 低点根数", ""),
    "baseA": ("基准线 A", ""), "baseB": ("基准线 B", ""), "bsK": ("买卖线系数", ""),
    "lookback": ("回看窗口", ""), "lowZoneK": ("低位区系数", ""), "highZoneK": ("高位区系数", ""),
    "cvWeight": ("波动权重", ""), "ma20Period": ("MA20 周期", ""),
    "ema13": ("EMA13 周期", ""), "ema55": ("EMA55 周期", ""),
    "scoreMin": ("最低分", "6"), "scoreHot": ("过热分", "9"), "purpleMin": ("紫线最小", "4.5"),

    "chipOk": ("筹码闸门", "K线无法推导，默认 True 中性"),
    "pullbackOk": ("突破回踩", "False 时突破回踩买点永远 0 笔"),
    "highKong": ("高位空字", ""), "holdAboveResist2": ("站稳阻力2", ""),
}


def _find(key, run, p, tp, manual, ex):
    for d in (run, p, tp, manual, ex):
        if key in d:
            return d
    return None


def _cast(v, cur):
    s = str(v).strip()
    low = s.lower()
    if isinstance(cur, bool):
        if low in ("1", "true", "on", "开", "是", "y", "yes"):
            return True
        if low in ("0", "false", "off", "关", "否", "n", "no"):
            return False
        raise ValueError(f"布尔值只认 1/0/开/关，收到 {s}")
    if isinstance(cur, float):
        if low.endswith("%"):
            return round(float(low[:-1]) / 100.0, 8)
        return float(s)
    if isinstance(cur, int):
        return int(float(s))
    return s


def load_param_file(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            j = json.load(f)
    except Exception as e:
        log(f"[参数文件] {path} 读取失败：{e}（改用内置默认）")
        return {}
    return {k: v for k, v in j.items() if not k.startswith("_")}


def dump_params(path, run, p, tp, manual, ex, presets=None):
    old = load_param_file(path)
    presets = presets if presets is not None else (old.get("presets") or {})
    j = {
        "_说明": "改这个文件就行，不用改 .py；比例为小数（0.05 表示 5%）。"
                 "presets 里可以存多套方案，运行时用 --preset 名字 调用。",
        "run": {k: run[k] for k in ("capital", "adjust", "start", "end", "offline",
                                    "workers", "sector", "cooldown", "breadth",
                                    "shadow_on", "tag")},
        "scanParams": dict(p),
        "tradeParams": dict(tp),
        "exec": dict(ex),
        "manual": dict(manual),
        "presets": presets,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(j, f, ensure_ascii=False, indent=1)
    return path


def _apply_run(args, run):
    args.capital = float(run["capital"])
    args.adjust = str(run["adjust"])
    args.start = str(run["start"])
    args.end = "" if run["end"] in ("", None) else str(run["end"])
    args.offline = bool(run["offline"])
    args.workers = int(run["workers"])
    args.sector = str(run["sector"])
    args.cooldown = int(run["cooldown"])
    args.breadth = int(run["breadth"])
    args.no_shadow = not bool(run["shadow_on"])
    return args


# ============================================================ 数据装载（可复用）
_CACHE = {"key": None, "data": None, "signals": None, "calendar": None}


def load_dataset(args, p, force=False):
    """返回 (data, signals, calendar)。同参数下第二次调用直接复用内存结果。"""
    key = "|".join(str(x) for x in (args.start, args.end, args.limit, args.adjust,
                                    args.offline, args.refresh, args.sector,
                                    args.load_state, json.dumps(p, sort_keys=True)))
    if not force and _CACHE["key"] == key and _CACHE["data"] is not None:
        log(f"[cache] 复用内存数据：{len(_CACHE['data'])} 只")
        return _CACHE["data"], _CACHE["signals"], _CACHE["calendar"]

    t0 = time.time()
    end_dint = int(args.end.replace("-", "")) if args.end else 99999999
    if args.load_state:
        st = load_state(args.load_state)
        data, signals, calendar = st["data"], st["signals"], st["calendar"]
        p.update(st.get("def") or {})
        log(f"[state] 载入 {args.load_state}：{len(data)} 只 / 信号日 {len(signals)} / "
            f"交易日 {len(calendar)}")
        if args.sector == "proxy":
            build_sector_proxy(args.fetch_start, offline=args.offline)
    else:
        stocks = fetch_stock_list()
        log(f"[list] 主板 {len(stocks)} 只，用时 {time.time() - t0:.0f}s")
        if args.limit:
            stocks = stocks[:args.limit]
            log(f"[list] 试跑 {len(stocks)} 只")
        if args.sector == "proxy":
            build_sector_proxy(args.fetch_start, offline=args.offline)

        data, sig_tmp, failed = {}, {}, []
        n_ok, done, klen, src_stat = 0, 0, [], {}

        def work(st):
            code, sym = st["code"], st["symbol"]
            if "ST" in st["name"].upper() or "退" in st["name"]:
                return None, "ST/退市"
            df, blen, src = fetch_kline(sym, args.fetch_start, offline=args.offline,
                                        refresh=args.refresh, adjust=args.adjust)
            src_stat[src] = src_stat.get(src, 0) + 1
            if df is None or blen < MIN_BARS:
                return None, f"K线不足({blen})"
            cap_hand = (st["nmc"] * 100.0 / st["trade"]) if (st["trade"] > 0 and st["nmc"] > 0) else 0.0
            try:
                arr = build_arrays(df, cap_hand, p)
            except Exception as e:
                return None, f"指标异常:{type(e).__name__}"
            arr["name"] = st["name"]
            sel = np.where((arr["dint"] >= int(args.start.replace("-", ""))) & arr["base"])[0]
            return (code, arr, sel), None

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex_:
            futs = {ex_.submit(work, s): s for s in stocks}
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
                        sig_tmp.setdefault(int(arr["dint"][i]), []).append(
                            (code, int(i), float(arr["score"][i]), float(arr["purple"][i])))
                if done % 400 == 0:
                    log(f"[fetch] {done}/{len(stocks)} ok={n_ok} 用时{time.time() - t0:.0f}s")
        if not data:
            log("[fatal] 无可用数据")
            log(f"[提示] 缓存按复权口径分目录：cache/kline/{args.adjust}。"
                f"离线跑前先联网跑一次同口径（--adjust {args.adjust}）生成缓存，"
                f"或换成本机已有缓存的口径（--adjust none 或 qfq）。")
            return None, None, None
        signals = {d: [(c, i) for c, i, _, _ in sorted(v, key=lambda x: (-x[2], -x[3], x[0]))]
                   for d, v in sig_tmp.items()}
        all_dates = set(signals.keys())
        for arr in data.values():
            all_dates.update(int(x) for x in arr["dint"])
        lo = int(args.start.replace("-", ""))
        calendar = sorted(d for d in all_dates if lo <= d <= end_dint)
        log(f"[run] {n_ok} 只 / 信号日 {len(signals)} / 交易日 {len(calendar)} / "
            f"K线中位 {int(np.median(klen)) if klen else 0} / 来源 {src_stat}")
        log(f"[data] 失败分布：{dict(pd.Series(failed).value_counts()) if failed else '无'}")
        if args.save_state:
            save_state(args.save_state, data, signals, calendar,
                       {"start": args.start, "fetch_start": args.fetch_start,
                        "adjust": args.adjust, "n_ok": n_ok,
                        "kmedian": int(np.median(klen)) if klen else 0})
            log(f"[state] 已写 {args.save_state}")

    if args.sector == "none":
        sector_ok.clear()
        sector_bad.clear()
        log("[sector] 板块项全部视为通过（--sector none）")

    _CACHE.update({"key": key, "data": data, "signals": signals, "calendar": calendar})
    return data, signals, calendar


# ============================================================ 单次执行 + 落盘
def execute(args, run, p, tp, manual, ex, data, signals, calendar, tag=None, write=True,
            label=""):
    sh = None if args.no_shadow else []
    eq, fills, rounds, dg = run_backtest(data, signals, calendar, args.capital, tp, manual, ex,
                                         shadow=sh, breadth_gate=(args.breadth or None),
                                         cooldown=args.cooldown)
    m = metrics(eq, fills, rounds, dg, args.capital)
    ss = shadow_stats(sh) if sh is not None else {}
    tag = run.get("tag") or tag or "调参"
    paths = {}
    if write:
        paths = {
            "report": os.path.join(ROOT, f"调优回测_报告_{tag}.json"),
            "trades": os.path.join(ROOT, f"调优回测_成交_{tag}.csv"),
            "rounds": os.path.join(ROOT, f"调优回测_回合_{tag}.csv"),
            "shadow": os.path.join(ROOT, f"调优回测_影子_{tag}.csv"),
        }
        report = {
            "meta": {"version": VERSION, "start": args.start, "end": args.end or "最新",
                     "fetch_start": args.fetch_start, "capital": args.capital,
                     "adjust": args.adjust, "stocks": len(data),
                     "kline_median": int(np.median([len(v["date"]) for v in data.values()])),
                     "scan_params": p, "trade_params": tp, "exec": ex, "manual": manual,
                     "label": label,
                     "generated_at": datetime.now().isoformat(timespec="seconds"),
                     "note": ("T日收盘出信号，T+1开盘成交；执行端校验 maxHold/板块；"
                              "分批卖出入账；账户红线=组合回撤停开仓；涨跌停过滤；"
                              "影子账户为每个买点成立信号的T+1前瞻收益")},
            "metrics": m,
            "shadow": ss,
            "equity_curve": [[str(a), round(float(b), 2)] for a, b in eq[::5]],
        }
        with open(paths["report"], "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1,
                      default=lambda o: int(o) if isinstance(o, np.integer)
                      else (float(o) if isinstance(o, np.floating) else str(o)))
        if fills:
            pd.DataFrame(fills).to_csv(paths["trades"], index=False, encoding="utf-8-sig")
        if rounds:
            pd.DataFrame(rounds).to_csv(paths["rounds"], index=False, encoding="utf-8-sig")
        if sh:
            pd.DataFrame(sh).to_csv(paths["shadow"], index=False, encoding="utf-8-sig")
    return m, ss, eq, fills, rounds, dg, paths


def print_summary(m, tp, ss, paths=None):
    ec = (m.get("equity_check") or {})
    log("=" * 68)
    log(f"资金 {m.get('capital', 0):,.0f} → {m.get('final_equity', 0):,.0f}  "
        f"总收益 {m.get('total_return', 0):+.2%}  年化 {m.get('cagr', 0):+.2%}  "
        f"MDD {m.get('max_drawdown', 0):+.2%}")
    log(f"回合 {m.get('rounds')}  卖出笔 {(m.get('sell_fills') or {}).get('n')}  "
        f"胜率 {m.get('win_rate')}  盈亏比 {m.get('payoff')}  PF {m.get('profit_factor')}  "
        f"单笔期望 {m.get('expectancy_pct')}  t值 {m.get('t_stat')}")
    log(f"中位持仓 {m.get('median_hold_days')} 天  最大连亏 {m.get('max_consec_loss')}  "
        f"最大同时持仓 {(m.get('diag') or {}).get('max_concurrent')}（上限 {tp['maxHold']}）")
    log(f"账实校验：回合盈亏合计 {ec.get('realized_sum')}  权益变动 {ec.get('equity_delta')}  "
        f"差额 {ec.get('gap')}")
    log(f"出场：{ {k: v['n'] for k, v in (m.get('by_reason') or {}).items()} }")
    yrs = (m.get("by_year") or {})
    log("分年：" + "  ".join(f"{k}:{v['pnl']:+.0f}({v['n']}笔)" for k, v in yrs.items()))
    log(f"剔除Top5后 {((m.get('after_top5') or {}).get('total_return'))}   "
        f"绑定 { {k: (m.get('diag') or {}).get(k) for k in ('bind_trial', 'bind_risk', 'bind_cap', 'bind_cash')} }")
    if ss:
        r20 = ss.get("ret20") or {}
        log(f"影子 {ss.get('n')} 个买点：20日 {r20.get('mean')} t {r20.get('t')}  "
            f"止损被扫率 {ss.get('p_stop_hit')}  入场-止损宽度中位 {(ss.get('amp') or {}).get('median')}")
    if paths:
        log(f"输出：{paths.get('report')}")


def _log_run(changed, m, ss, tag):
    row = {
        "时间": datetime.now().isoformat(timespec="seconds"), "标签": tag,
        "改动": " ".join(changed) if changed else "(基线)",
        "回合": m.get("rounds"), "卖出笔": (m.get("sell_fills") or {}).get("n"),
        "总收益": m.get("total_return"), "年化": m.get("cagr"), "MDD": m.get("max_drawdown"),
        "PF": m.get("profit_factor"), "胜率": m.get("win_rate"), "盈亏比": m.get("payoff"),
        "单笔期望": m.get("expectancy_pct"), "t值": m.get("t_stat"),
        "最大连亏": m.get("max_consec_loss"),
        "最大同持": (m.get("diag") or {}).get("max_concurrent"),
        "剔除Top5": (m.get("after_top5") or {}).get("total_return"),
        "止损被扫率": ss.get("p_stop_hit"),
    }
    df = pd.DataFrame([row])
    if os.path.exists(LOG_CSV):
        df.to_csv(LOG_CSV, mode="a", header=False, index=False, encoding="utf-8-sig")
    else:
        df.to_csv(LOG_CSV, index=False, encoding="utf-8-sig")
    return row


# ============================================================ 参数台
SESSION = []
PENDING = []


def _keymap(run, p, tp, manual, ex):
    m, n = {}, 0
    for _, keys in GROUPS:
        for k in keys:
            if _find(k, run, p, tp, manual, ex) is None:
                continue
            n += 1
            m[n] = k
    return m


def _print_menu(run, p, tp, manual, ex):
    km = _keymap(run, p, tp, manual, ex)
    print("\n" + "─" * 74)
    print(f" 参数台 {VERSION}   本会话已跑 {len(SESSION)} 次   改完输 r 运行，q 退出")
    print(f" 资金 {run['capital']:,.0f} | 复权 {run['adjust']} | {run['start']}~{run['end'] or '最新'} "
          f"| 离网 {run['offline']} | 影子 {run['shadow_on']}")
    print("─" * 74)
    i = 0
    for gname, keys in GROUPS:
        rows = []
        for k in keys:
            d = _find(k, run, p, tp, manual, ex)
            if d is None:
                continue
            i += 1
            rows.append(f" {i:>2}. {k:<17}{str(d[k]):>9}  {DESC.get(k, ('', ''))[0]}")
        if rows:
            print(f"\n[{gname}]")
            print("\n".join(rows))
    print("\n 命令：12=0.006 改一项 / k=0.4 直接按名改 / r 运行 / p 打印JSON / s 存参数.json")
    print("       n 名字 存为预设 / u 名字 调用预设 / g stopMax=0.06|0.08 网格 / c 会话对照 / q 退出")
    return km


def _assign(tokens, km, run, p, tp, manual, ex):
    changed = []
    for tk in str(tokens).replace("，", ",").replace("；", ";").replace(",", " ").replace(";", " ").split():
        if not tk:
            continue
        a, b = (tk.split("=", 1) + [None])[:2] if "=" in tk else (tk.split(":", 1) + [None])[:2]
        if b is None:
            raise ValueError(f"看不懂：{tk}（应为 12=0.006 或 k=0.4）")
        a = a.strip()
        if a.isdigit():
            k = km.get(int(a))
            if not k:
                raise ValueError(f"没有编号 {a}")
        else:
            k = a
        d = _find(k, run, p, tp, manual, ex)
        if d is None:
            raise ValueError(f"未知参数 {k}")
        old = d[k]
        new = _cast(b, old)
        d[k] = new
        changed.append(f"{k}:{old}→{new}")
    return changed


def _run_grid(spec, run, p, tp, manual, ex, args):
    axes, combos = [], [{}]
    for g in spec:
        if "=" not in g:
            raise ValueError(f"网格格式应为 键=v1|v2，收到 {g}")
        k, vals = g.split("=", 1)
        axes.append((k.strip(), [x.strip() for x in vals.split("|")]))
    for k, vals in axes:
        combos = [{**c, k: _cast(v, _find(k, run, p, tp, manual, ex)[k])}
                  for c in combos for v in vals]
    data, signals, calendar = load_dataset(args, p)
    if data is None:
        return
    rows = []
    for c in combos:
        tpx = {**tp, **c}
        m, ss, _, _, _, _, _ = execute(args, run, p, tpx, manual, ex, data, signals,
                                      calendar, write=False)
        rows.append({**{k: c[k] for k in c}, "回合": m.get("rounds"),
                     "总收益": m.get("total_return"), "MDD": m.get("max_drawdown"),
                     "PF": m.get("profit_factor"), "胜率": m.get("win_rate"),
                     "单笔期望": m.get("expectancy_pct"), "t值": m.get("t_stat"),
                     "剔除Top5": (m.get("after_top5") or {}).get("total_return"),
                     "止损被扫率": ss.get("p_stop_hit")})
        _log_run([f"{k}={c[k]}" for k in c], m, ss, run.get("tag") or "网格")
    df = pd.DataFrame(rows).sort_values("单笔期望", ascending=False)
    print("\n" + df.to_string(index=False))
    out = os.path.join(ROOT, f"调优回测_网格_{run.get('tag') or '调参'}.csv")
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print(f"\n已写 {out}")


def console(run, p, tp, manual, ex, args, presets):
    while True:
        km = _print_menu(run, p, tp, manual, ex)
        try:
            cmd = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if cmd in ("q", "quit", "exit"):
            return
        if cmd in ("", "r", "run"):
            data, signals, calendar = load_dataset(args, p)
            if data is None:
                continue
            m, ss, _, _, _, _, paths = execute(args, run, p, tp, manual, ex, data, signals,
                                               calendar)
            print_summary(m, tp, ss, paths)
            row = _log_run(list(PENDING), m, ss, run.get("tag") or "调参")
            PENDING.clear()
            SESSION.append(row)
            print(f"\n已写入 {LOG_CSV}（第 {len(SESSION)} 条）")
            continue
        if cmd in ("c", "cmp"):
            if not SESSION:
                print("本会话还没跑过")
                continue
            df = pd.DataFrame(SESSION)[["标签", "改动", "回合", "总收益", "MDD", "PF",
                                        "单笔期望", "t值", "止损被扫率"]]
            print("\n" + df.to_string(index=False))
            continue
        if cmd in ("p", "print"):
            print(json.dumps({"run": run, "scanParams": p, "tradeParams": tp,
                              "exec": ex, "manual": manual},
                             ensure_ascii=False, indent=1, default=str))
            continue
        if cmd == "s" or cmd.startswith("s "):
            name = cmd[2:].strip()
            if name:
                presets[name] = {"run": dict(run), "scanParams": dict(p),
                                 "tradeParams": dict(tp), "exec": dict(ex),
                                 "manual": dict(manual)}
            path = dump_params(PARAM_FILE, run, p, tp, manual, ex, presets)
            print(f"已存 {path}" + (f"（预设 {name}）" if name else ""))
            continue
        if cmd.startswith("n "):
            name = cmd[2:].strip()
            presets[name] = {"run": dict(run), "scanParams": dict(p), "tradeParams": dict(tp),
                             "exec": dict(ex), "manual": dict(manual)}
            print(f"预设 {name} 已记（输 s 才会写进 参数.json）")
            continue
        if cmd.startswith("u "):
            name = cmd[2:].strip()
            jj = presets.get(name)
            if not jj:
                print(f"没有预设 {name}；现有 {list(presets)}")
                continue
            run.update(jj.get("run") or {})
            p.update(jj.get("scanParams") or {})
            tp.update(jj.get("tradeParams") or {})
            ex.update(jj.get("exec") or {})
            manual.update(jj.get("manual") or {})
            _apply_run(args, run)
            print(f"已切换到预设 {name}")
            continue
        if cmd.startswith("g "):
            try:
                _run_grid(cmd[2:].split(), run, p, tp, manual, ex, args)
            except Exception as e:
                print(f"网格失败：{e}")
            continue
        try:
            changed = _assign(cmd, km, run, p, tp, manual, ex)
            PENDING.extend(changed)
            _apply_run(args, run)
            print("✓ " + "  ".join(changed))
            if any(c.split(":")[0] in p for c in changed):
                print("（改到指标参数，下次运行会自动重算指标，约 40 秒）")
        except Exception as e:
            print(f"× {e}")


# ============================================================ 主流程
def main():
    argv = sys.argv[1:]
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--params", default="")
    pre.add_argument("--no-config", action="store_true")
    pre.add_argument("--init-params", default="")
    pre.add_argument("--preset", default="")
    pre.add_argument("--wizard", action="store_true")
    pre.add_argument("--no-wizard", action="store_true")
    pre.add_argument("--list-params", action="store_true")
    kn, _ = pre.parse_known_args(argv)

    path = kn.params or PARAM_FILE
    if kn.no_config:
        cfg = {}
    else:
        cfg = load_param_file(path)
        if not cfg and path == PARAM_FILE and os.path.exists(PARAM_FILE):
            cfg = load_param_file(PARAM_FILE)

    run = {"capital": 200000.0, "adjust": "qfq", "start": "2022-01-01", "end": "",
           "offline": False, "workers": 12, "sector": "proxy", "cooldown": 10,
           "breadth": 0, "shadow_on": True, "tag": "调参"}
    p, tp, manual, ex = dict(DEF), dict(TRADE), dict(MANUAL), dict(EXEC)
    presets = {}
    if cfg:
        run.update({k: v for k, v in (cfg.get("run") or {}).items() if k in run})
        p.update(cfg.get("scanParams") or {})
        tp.update(cfg.get("tradeParams") or {})
        ex.update(cfg.get("exec") or {})
        manual.update(cfg.get("manual") or {})
        presets = cfg.get("presets") or {}
        log(f"[参数] 已读 {path}")
    if kn.preset:
        jj = presets.get(kn.preset)
        if not jj:
            raise SystemExit(f"[参数] 没有预设 {kn.preset}；现有 {list(presets)}")
        run.update(jj.get("run") or {})
        p.update(jj.get("scanParams") or {})
        tp.update(jj.get("tradeParams") or {})
        ex.update(jj.get("exec") or {})
        manual.update(jj.get("manual") or {})
        log(f"[参数] 使用预设 {kn.preset}")

    ap = argparse.ArgumentParser(description=f"调优回测 {VERSION}")
    ap.add_argument("--start", default=run["start"])
    ap.add_argument("--end", default=run["end"])
    ap.add_argument("--fetch-start", default="2020-06-01")
    ap.add_argument("--capital", type=float, default=run["capital"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=run["workers"])
    ap.add_argument("--min-interval", type=float, default=0.08)
    ap.add_argument("--adjust", choices=("none", "qfq"), default=run["adjust"])
    ap.add_argument("--offline", action="store_true", default=bool(run["offline"]))
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--sector", choices=("proxy", "none"), default=run["sector"])
    ap.add_argument("--cooldown", type=int, default=run["cooldown"])
    ap.add_argument("--breadth", type=int, default=run["breadth"])
    ap.add_argument("--params", default="")
    ap.add_argument("--preset", default="")
    ap.add_argument("--set", action="append", default=[])
    ap.add_argument("--grid", action="append", default=[])
    ap.add_argument("--grid-max", type=int, default=24)
    ap.add_argument("--dd-mode", choices=("pause", "clear", "off"), default=ex["dd_mode"])
    ap.add_argument("--dd-pause", type=int, default=ex["dd_pause"])
    ap.add_argument("--single-clear", action="store_true")
    ap.add_argument("--trim-floor", choices=("full", "skip"), default=ex["trim_floor"])
    ap.add_argument("--limit-filter", choices=("on", "off"),
                    default="on" if ex["limit_filter"] else "off")
    ap.add_argument("--no-shadow", action="store_true", default=not run["shadow_on"])
    ap.add_argument("--save-state", default="")
    ap.add_argument("--load-state", default="")
    ap.add_argument("--tag", default=run["tag"])
    ap.add_argument("--out-report", default="")
    ap.add_argument("--out-trades", default="")
    ap.add_argument("--out-rounds", default="")
    ap.add_argument("--out-shadow", default="")
    ap.add_argument("--out-grid", default="")
    ap.add_argument("--no-config", action="store_true")
    ap.add_argument("--init-params", default="")
    ap.add_argument("--list-params", action="store_true")
    ap.add_argument("--wizard", action="store_true")
    ap.add_argument("--no-wizard", action="store_true")
    args = ap.parse_args(argv)

    run["capital"] = float(args.capital)
    run["adjust"] = args.adjust
    run["start"] = args.start
    run["end"] = args.end
    run["offline"] = bool(args.offline)
    run["workers"] = int(args.workers)
    run["sector"] = args.sector
    run["cooldown"] = int(args.cooldown)
    run["breadth"] = int(args.breadth)
    run["shadow_on"] = not args.no_shadow
    run["tag"] = args.tag

    def given(flag):
        return any(a == flag or a.startswith(flag + "=") for a in argv)

    if given("--dd-mode"):
        ex["dd_mode"] = args.dd_mode
    if given("--dd-pause"):
        ex["dd_pause"] = args.dd_pause
    if given("--single-clear"):
        ex["single_clear"] = 1
    if given("--trim-floor"):
        ex["trim_floor"] = args.trim_floor
    if given("--limit-filter"):
        ex["limit_filter"] = 1 if args.limit_filter == "on" else 0
    apply_kv(p, args.set)
    apply_kv(tp, args.set)
    apply_kv(manual, args.set)
    apply_kv(ex, args.set)

    if kn.list_params or args.list_params:
        km = _keymap(run, p, tp, manual, ex)
        for n, k in km.items():
            d = _find(k, run, p, tp, manual, ex)
            lab, hint = DESC.get(k, (k, ""))
            print(f"{n:>3}. {k:<17}{str(d[k]):>10}  {lab}  {hint}")
        return
    if kn.init_params or args.init_params:
        outp = kn.init_params or args.init_params
        dump_params(outp, run, p, tp, manual, ex, presets)
        print(f"已写参数模板 {outp}")
        return

    _rate["floor"] = max(0.01, args.min_interval)
    _rate["interval"] = _rate["floor"]

    # 首次运行自动生成参数文件，之后改它就行
    if not kn.no_config and not cfg and not os.path.exists(PARAM_FILE):
        dump_params(PARAM_FILE, run, p, tp, manual, ex, presets)
        log(f"[参数] 已生成 {PARAM_FILE}（以后改这个文件，不用改脚本）")

    log(f"[boot] {VERSION} start={args.start} end={args.end or '最新'} adjust={args.adjust} "
        f"capital={args.capital:,.0f} workers={args.workers} offline={args.offline} "
        f"dd={ex['dd_mode']} trim={ex['trim_floor']}")

    tty = sys.stdin.isatty()
    if (args.wizard or tty) and not args.no_wizard:
        run["tag"] = args.tag or run["tag"]
        _apply_run(args, run)
        console(run, p, tp, manual, ex, args, presets)
        return

    data, signals, calendar = load_dataset(args, p)
    if data is None:
        return
    _apply_run(args, run)

    combos = parse_grid(args)
    if combos:
        rows = []
        for c in combos:
            tpx = {**tp, **c}
            m, ss, _, _, _, _, _ = execute(args, run, p, tpx, manual, ex, data, signals,
                                          calendar, write=False)
            rows.append({**c, "回合": m.get("rounds"), "总收益": m.get("total_return"),
                         "MDD": m.get("max_drawdown"), "PF": m.get("profit_factor"),
                         "单笔期望": m.get("expectancy_pct"), "t值": m.get("t_stat"),
                         "止损被扫率": ss.get("p_stop_hit")})
            log(f"[grid] {json.dumps(c, ensure_ascii=False)} → 回合{m.get('rounds')} "
                f"收益{m.get('total_return')} 期望{m.get('expectancy_pct')}")
        out_grid = args.out_grid or os.path.join(ROOT, f"调优回测_网格_{args.tag or '调参'}.csv")
        pd.DataFrame(rows).to_csv(out_grid, index=False, encoding="utf-8-sig")
        log(f"输出：{out_grid}")

    m, ss, eq, fills, rounds, dg, paths = execute(args, run, p, tp, manual, ex, data, signals,
                                                  calendar, write=True, label=args.tag)
    if args.out_report:
        os.replace(paths["report"], args.out_report)
        paths["report"] = args.out_report
    print_summary(m, tp, ss, paths)
    _log_run([], m, ss, args.tag or "调参")
    log(f"参数文件：{PARAM_FILE if os.path.exists(PARAM_FILE) else '（未生成，运行一次即生成）'}")


if __name__ == "__main__":
    main()
