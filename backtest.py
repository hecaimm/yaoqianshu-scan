# backtest.py — 《大回测寻龙》精确回测（B方案：公式副本，不 import scan.py）
# 只写 data/backtest.json，绝不触碰 data/candidates.json
# 所有指标只使用 <= T 的数据，逐日回放防未来函数

import json
import os
import argparse
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import numpy as np
import pandas as pd

MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")
KLINE_DAYS = 1200
TIMEOUT = 10
MAX_WORKERS = 16
DEFAULT_FEE = 0.00025
DEFAULT_STAMP = 0.0005
DEFAULT_SLIP = 0.001
OUT_PATH = "data/backtest.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (backtest)"}


def fetch_stock_list():
    """新浪主板列表，带 nmc(流通市值万元) 和 trade(最新价) 用于反算 CAPITAL 手数。"""
    stocks = []
    for node in ("sh_a", "sz_a"):
        page = 1
        while True:
            url = (
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}"
            )
            try:
                r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
                r.raise_for_status()
                arr = r.json()
            except Exception as e:
                print(f"[list] {node} p{page} err: {e}")
                break
            if not arr:
                break
            for it in arr:
                code = str(it.get("code", "")).zfill(6)
                sym = it.get("symbol", "")
                if code and sym and code.startswith(MAIN_BOARD_PREFIX):
                    try:
                        nmc = float(it.get("nmc") or 0)
                        trade = float(it.get("trade") or 0)
                    except Exception:
                        nmc, trade = 0.0, 0.0
                    stocks.append((sym, code, it.get("name", ""), nmc, trade))
            page += 1
            if page > 80:
                break
    seen, out = set(), []
    for s in stocks:
        if s[0] not in seen:
            seen.add(s[0])
            out.append(s)
    return out
  
def fetch_kline(symbol, days=KLINE_DAYS):
    for d in (days, 800, 640):
        url = (
            "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
            f"?param={symbol},day,,,{d},qfq"
        )
        try:
            r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            j = r.json()
        except Exception:
            continue
        data = j.get("data", {}).get(symbol, {})
        bars = data.get("qfqday") or data.get("day") or []
        if not bars:
            continue
        rows = []
        for b in bars:
            try:
                rows.append({
                    "date": b[0], "open": float(b[1]), "close": float(b[2]),
                    "high": float(b[3]), "low": float(b[4]), "volume": float(b[5]),
                })
            except Exception:
                continue
        if rows:
            df = pd.DataFrame(rows)
            df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
            return df
    return None


def barslast_vec(bool_arr):
    """向量化 BARSLAST：返回上次 True 到当前的周期数（0=当天），从未成立=-1。"""
    n = len(bool_arr)
    idx = np.where(bool_arr, np.arange(n), -1)
    last = np.maximum.accumulate(idx)
    return np.where(last >= 0, np.arange(n) - last, -1)


def compute_indicators(df, capital_hand):
    """《大回测寻龙》精确公式实现。capital_hand 单位=手。"""
    d = df.copy()
    c, h, l, o, v = d["close"], d["high"], d["low"], d["open"], d["volume"]

    # ---- ATR20 = MA(TR, 20)，通达信 ATR 用简单均线 ----
    prev_c = c.shift(1)
    tr = np.maximum.reduce([
        (h - l).values,
        (h - prev_c).abs().values,
        (l - prev_c).abs().values,
    ])
    d["ATR20"] = pd.Series(tr, index=d.index).rolling(20).mean()

    # ---- ATR_MAX / ATR_MIN（前一日为止的100日高低） ----
    d["ATR_MAX"] = d["ATR20"].rolling(100).max().shift(1)
    d["ATR_MIN"] = d["ATR20"].rolling(100).min().shift(1)

    d["ATR_POS"] = (d["ATR20"] - d["ATR_MIN"]) / (d["ATR_MAX"] - d["ATR_MIN"] + 0.001)
    d["T"] = 7 - 4 * d["ATR_POS"]
    d["N_var"] = np.where(d["ATR_POS"] < 0.5, 3, 2).astype(int)
    d["BASE"] = 1.4 + 1.1 * d["ATR_POS"]
    d["BS"] = d["BASE"] * 0.9

    # ---- H1 / L1 ----
    d["H1"] = np.maximum(c, o)
    d["L1"] = np.minimum(c, o)

    # ---- HH = REF(HHV(H1, 120), 1) ----
    d["HH"] = d["H1"].rolling(120).max().shift(1)# ---- PH = REF(HH, BARSLAST(EVERY(C < HH*(1-T/100), N))) ----
cond_u = (c < d["HH"] * (1 - d["T"] / 100))
ev2_u = cond_u & cond_u.shift(1).fillna(False)
ev3_u = ev2_u & cond_u.shift(2).fillna(False)
every_u = np.where(d["N_var"].values == 2, ev2_u.values, ev3_u.values)
bl_u = barslast_vec(every_u)
pos = np.arange(len(bl_u))
src_u = np.clip(pos - np.maximum(bl_u, 0), 0, len(bl_u) - 1)
hh_arr = d["HH"].values
ph_arr = hh_arr.copy()
mask_u = bl_u >= 0
ph_arr[mask_u] = hh_arr[src_u[mask_u]]
d["PH"] = ph_arr

# ---- 压力位 = IF(EVERY(C >= PH*(1-T/100), N), PH, HH) ----
cond_p = (c >= d["PH"] * (1 - d["T"] / 100))
ev2_p = cond_p & cond_p.shift(1).fillna(False)
ev3_p = ev2_p & cond_p.shift(2).fillna(False)
every_p = np.where(d["N_var"].values == 2, ev2_p.values, ev3_p.values)
d["PRESSURE"] = np.where(every_p, d["PH"], d["HH"])

# ---- LL = REF(LLV(L1, 120), 1) ----
d["LL"] = d["L1"].rolling(120).min().shift(1)

# ---- PL = REF(LL, BARSLAST(EVERY(C > LL*(1+T/100), N))) ----
cond_l = (c > d["LL"] * (1 + d["T"] / 100))
ev2_l = cond_l & cond_l.shift(1).fillna(False)
ev3_l = ev2_l & cond_l.shift(2).fillna(False)
every_l = np.where(d["N_var"].values == 2, ev2_l.values, ev3_l.values)
bl_l = barslast_vec(every_l)
src_l = np.clip(pos - np.maximum(bl_l, 0), 0, len(bl_l) - 1)
ll_arr = d["LL"].values
pl_arr = ll_arr.copy()
mask_l = bl_l >= 0
pl_arr[mask_l] = ll_arr[src_l[mask_l]]
d["PL"] = pl_arr

# ---- 支撑位 = IF(EVERY(C <= PL*(1+T/100), N), PL, LL) ----
cond_s = (c <= d["PL"] * (1 + d["T"] / 100))
ev2_s = cond_s & cond_s.shift(1).fillna(False)
ev3_s = ev2_s & cond_s.shift(2).fillna(False)
every_s = np.where(d["N_var"].values == 2, ev2_s.values, ev3_s.values)
d["SUPPORT"] = np.where(every_s, d["PL"], d["LL"])

# ---- MA13 / MA55 是 EMA！----
d["MA13"] = c.ewm(span=13, adjust=False).mean()
d["MA55"] = c.ewm(span=55, adjust=False).mean()
d["JC"] = (d["MA13"] > d["MA55"]) & (d["MA13"].shift(1) <= d["MA55"].shift(1))# ---- TUR / 市值 / 动态倍数 / 高换手率 ----
d["TUR"] = v / capital_hand * 100
d["AVGTUR"] = d["TUR"].rolling(20).mean()
d["MARKET_CAP"] = capital_hand * c / 1000000  # 亿
d["BASE_MULT"] = np.where(
    d["MARKET_CAP"] <= 50, 2.5,
    np.where(d["MARKET_CAP"] <= 200, 2.0,
             np.where(d["MARKET_CAP"] <= 800, 1.5, 1.2)))
d["STDTUR"] = d["TUR"].rolling(20).std()
d["CV"] = d["STDTUR"] / d["AVGTUR"].replace(0, np.nan)
d["DYN_MULT"] = d["BASE_MULT"] + 2 * d["CV"]
d["HIGH_TURN"] = d["TUR"] > d["AVGTUR"] * d["DYN_MULT"]

# ---- 大阳：C>O 且 (C-O) > BS*ATR20 ----
d["BIG_YANG"] = (c > o) & ((c - o) > d["BS"] * d["ATR20"])
d["MULTI_TRIG"] = d["BIG_YANG"] | d["HIGH_TURN"]

# ---- 成交量过滤 ----
d["VOL_MA20"] = v.rolling(20).mean()
d["VOL_MULT"] = np.where(
    d["MARKET_CAP"] <= 50, 1.5,
    np.where(d["MARKET_CAP"] <= 200, 1.3,
             np.where(d["MARKET_CAP"] <= 800, 1.2, 1.1)))
d["VOL_FILTER"] = v > d["VOL_MA20"] * d["VOL_MULT"]

# ---- Q / 低位区 / 高位区 ----
    d["Q"] = d["PRESSURE"] - d["SUPPORT"]
    d["LOW_ZONE"] = c <= d["SUPPORT"] + d["Q"] * 0.2
    d["HIGH_ZONE"] = c >= d["PRESSURE"] - d["Q"] * 0.2

# ---- 多信号 ----
    d["MULTI_SIG"] = d["LOW_ZONE"] & (~d["HIGH_ZONE"]) & d["MULTI_TRIG"] & d["VOL_FILTER"]

# ---- MA20 / 价格条件 / 均线向上 ----
    d["MA20"] = c.rolling(20).mean()
    d["MA20_UP"] = d["MA20"] >= d["MA20"].shift(1)
    d["PRICE_COND"] = c > d["MA20"]

# ---- 低位金叉选股 ----
    d["LOW_JC"] = d["JC"] & d["LOW_ZONE"] & d["VOL_FILTER"]

# ---- 最终选股 ----
    d["HIT"] = (d["MULTI_SIG"] | d["LOW_JC"]) & d["PRICE_COND"] & d["MA20_UP"]
    return d
def evaluate(df_ind, hold, fee, stamp, slip, start, end, code, name):
    trades = []
    dates = df_ind["date"].tolist()
    n = len(dates)
    hit = df_ind["HIT"].values
    for i in range(n - 1 - hold):
        if not hit[i]:
            continue
        if dates[i] < start or dates[i] > end:
            continue
        buy_idx, sell_idx = i + 1, i + 1 + hold
        if sell_idx >= n or dates[sell_idx] > end:
            continue
        buy_price = df_ind["open"].iloc[buy_idx]
        sell_price = df_ind["close"].iloc[sell_idx]
        if buy_price <= 0 or sell_price <= 0:
            continue
        # 剔除 T+1 一字涨停（开盘=最高=最低 且 相对昨收 > 9%）
        t1 = df_ind.iloc[buy_idx]
        prev_c = df_ind["close"].iloc[i]
        if abs(t1["high"] - t1["low"]) < 1e-6 and t1["open"] > prev_c * 1.09:
            continue
        cost_buy = buy_price * (1 + fee + slip / 2)
        cost_sell = sell_price * (1 - fee - stamp - slip / 2)
        ret = cost_sell / cost_buy - 1
        trades.append({
            "code": code, "name": name,
            "T": dates[i],
            "buy_date": dates[buy_idx],
            "sell_date": dates[sell_idx],
            "buy": round(buy_price, 3),
            "sell": round(sell_price, 3),
            "ret": round(ret, 4),
            "multi_sig": bool(df_ind["MULTI_SIG"].iloc[i]),
            "low_jc": bool(df_ind["LOW_JC"].iloc[i]),
            "big_yang": bool(df_ind["BIG_YANG"].iloc[i]),
            "high_turn": bool(df_ind["HIGH_TURN"].iloc[i]),
            "low_zone": bool(df_ind["LOW_ZONE"].iloc[i]),
            "vol_filter": bool(df_ind["VOL_FILTER"].iloc[i]),
            "atr_pos": round(float(df_ind["ATR_POS"].iloc[i]), 3),
            "mcap": round(float(df_ind["MARKET_CAP"].iloc[i]), 1),
        })
    return trades


def stats(trades):
    if not trades:
        return {"n": 0}
    rets = np.array([t["ret"] for t in trades])
    wins = rets > 0
    gains, losses = rets[rets > 0], rets[rets < 0]
    pl = float(gains.mean() / abs(losses.mean())) if len(gains) and len(losses) else None
    eq = np.cumprod(1 + rets)
    dd = float((eq / np.maximum.accumulate(eq) - 1).min())
    return {
        "n": len(trades),
        "win_rate": round(float(wins.mean()), 4),
        "avg_ret": round(float(rets.mean()), 4),
        "median_ret": round(float(np.median(rets)), 4),
        "pl_ratio": round(pl, 3) if pl else None,
        "max_dd": round(dd, 4),
    }
def group_stats(trades):
    groups = {
        "all": trades,
        "multi_sig": [t for t in trades if t["multi_sig"]],
        "low_jc": [t for t in trades if t["low_jc"]],
        "big_yang": [t for t in trades if t["big_yang"]],
        "high_turn": [t for t in trades if t["high_turn"]],
        "big_yang_and_multi": [t for t in trades if t["big_yang"] and t["multi_sig"]],
        "high_turn_and_multi": [t for t in trades if t["high_turn"] and t["multi_sig"]],
    }
    return {k: stats(v) for k, v in groups.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--hold", type=int, default=5)
    ap.add_argument("--fee", type=float, default=DEFAULT_FEE)
    ap.add_argument("--stamp", type=float, default=DEFAULT_STAMP)
    ap.add_argument("--slip", type=float, default=DEFAULT_SLIP)
    ap.add_argument("--out", default=OUT_PATH)
    args = ap.parse_args()

    end = args.end or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    print(f"[cfg] start={args.start} end={end} hold={args.hold}")

    stocks = fetch_stock_list()
    print(f"[list] {len(stocks)} 主板股票")

    def work(st):
        sym, code, name, nmc, trade = st
        if nmc <= 0 or trade <= 0:
            return None
        # CAPITAL 手 = 流通市值(万元)*10000 / (价格 * 100)
        capital_hand = nmc * 100 / trade
        if capital_hand <= 0:
            return None
        df = fetch_kline(sym, KLINE_DAYS)
        if df is None or len(df) < 150:
            return None
        df_ind = compute_indicators(df, capital_hand)
        return {
            h: evaluate(df_ind, h, args.fee, args.stamp, args.slip,
                        args.start, end, code, name)
            for h in (3, 5, 10)
        }

    results = {3: [], 5: [], 10: []}
    done = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = [ex.submit(work, s) for s in stocks]
        for fut in as_completed(futs):
            done += 1
            try:
                r = fut.result()
            except Exception as e:
                print(f"[err] {e}")
                continue
            if r:
                for h in (3, 5, 10):
                    results[h].extend(r[h])
            if done % 200 == 0:
                print(f"[progress] {done}/{len(stocks)}")

    sample_hold = args.hold if args.hold in (3, 5, 10) else 5

    out = {
        "meta": {
            "start": args.start, "end": end,
            "fee": args.fee, "stamp": args.stamp, "slip": args.slip,
            "kline_days": KLINE_DAYS,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "total_stocks": len(stocks),
            "formula": "《大回测寻龙》精确公式（B方案副本，逐句对齐通达信源码）",
        },
        "by_hold": {},
        "trades_sample": results.get(sample_hold, [])[:200],
    }
    for h in (3, 5, 10):
        ts = results[h]
        out["by_hold"][str(h)] = {
            "overall": stats(ts),
            "groups": group_stats(ts),
        }

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2, default=str)
    print(f"[done] -> {args.out}")


if __name__ == "__main__":
    main()
