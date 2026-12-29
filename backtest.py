import re
_chunks = []
_chunks.append(r'''
0|# backtest.py marker-indent safe
0|import json, os, argparse
0|from datetime import datetime, timedelta
0|from concurrent.futures import ThreadPoolExecutor, as_completed
0|import requests, numpy as np, pandas as pd
0|MAIN_BOARD_PREFIX = ("600", "601", "603", "605", "000", "001", "002", "003")
0|KLINE_DAYS = 1200
0|TIMEOUT = 10
0|MAX_WORKERS = 16
0|DEFAULT_FEE = 0.00025
0|DEFAULT_STAMP = 0.0005
0|DEFAULT_SLIP = 0.001
0|OUT_PATH = "data/backtest.json"
0|HEADERS = {"User-Agent": "Mozilla/5.0 (backtest)"}
0|
0|def fetch_stock_list():
1|stocks = []
1|for node in ("sh_a", "sz_a"):
2|page = 1
2|while True:
3|url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
3|f"Market_Center.getHQNodeData?page={page}&num=100&sort=symbol&asc=1&node={node}")
3|try:
4|r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
4|r.raise_for_status()
4|arr = r.json()
3|except Exception as e:
4|print(f"[list] {node} p{page} err: {e}")
4|break
3|if not arr:
4|break
3|for it in arr:
4|code = str(it.get("code", "")).zfill(6)
4|sym = it.get("symbol", "")
4|if code and sym and code.startswith(MAIN_BOARD_PREFIX):
5|try:
6|nmc = float(it.get("nmc") or 0)
6|trade = float(it.get("trade") or 0)
5|except Exception:
6|nmc, trade = 0.0, 0.0
5|stocks.append((sym, code, it.get("name", ""), nmc, trade))
2|page += 1
2|if page > 80:
3|break
1|seen, out = set(), []
1|for s in stocks:
2|if s[0] not in seen:
3|seen.add(s[0])
3|out.append(s)
1|return out
0|
0|def fetch_kline(symbol, days=KLINE_DAYS):
1|for d in (days, 800, 640):
2|url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
2|f"?param={symbol},day,,,{d},qfq")
2|try:
3|r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
3|r.raise_for_status()
3|j = r.json()
2|except Exception:
3|continue
2|data = j.get("data", {}).get(symbol, {})
2|bars = data.get("qfqday") or data.get("day") or []
2|if not bars:
3|continue
2|rows = []
2|for b in bars:
3|try:
4|rows.append({"date": b[0], "open": float(b[1]), "close": float(b[2]), "high": float(b[3]), "low": float(b[4]), "volume": float(b[5])})
3|except Exception:
4|continue
2|if rows:
3|df = pd.DataFrame(rows)
3|df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
3|return df
1|return None
0|
0|def barslast_vec(bool_arr):
1|n = len(bool_arr)
1|idx = np.where(bool_arr, np.arange(n), -1)
1|last = np.maximum.accumulate(idx)
1|return np.where(last >= 0, np.arange(n) - last, -1)
''')

_chunks.append(r'''
0|def compute_indicators(df, capital_hand):
1|d = df.copy()
1|c, h, l, o, v = d["close"], d["high"], d["low"], d["open"], d["volume"]
1|prev_c = c.shift(1)
1|tr = np.maximum.reduce([(h - l).values, (h - prev_c).abs().values, (l - prev_c).abs().values])
1|d["ATR20"] = pd.Series(tr, index=d.index).rolling(20).mean()
1|d["ATR_MAX"] = d["ATR20"].rolling(100).max().shift(1)
1|d["ATR_MIN"] = d["ATR20"].rolling(100).min().shift(1)
1|d["ATR_POS"] = (d["ATR20"] - d["ATR_MIN"]) / (d["ATR_MAX"] - d["ATR_MIN"] + 0.001)
1|d["T"] = 7 - 4 * d["ATR_POS"]
1|d["N_var"] = np.where(d["ATR_POS"] < 0.5, 3, 2).astype(int)
1|d["BASE"] = 1.4 + 1.1 * d["ATR_POS"]
1|d["BS"] = d["BASE"] * 0.9
1|d["H1"] = np.maximum(c, o)
1|d["L1"] = np.minimum(c, o)
1|d["HH"] = d["H1"].rolling(120).max().shift(1)
1|cond_u = (c < d["HH"] * (1 - d["T"] / 100))
1|ev2_u = cond_u & cond_u.shift(1).fillna(False)
1|ev3_u = ev2_u & cond_u.shift(2).fillna(False)
1|every_u = np.where(d["N_var"].values == 2, ev2_u.values, ev3_u.values)
1|bl_u = barslast_vec(every_u)
1|pos = np.arange(len(bl_u))
1|src_u = np.clip(pos - np.maximum(bl_u, 0), 0, len(bl_u) - 1)
1|hh_arr = d["HH"].values
1|ph_arr = hh_arr.copy()
1|mask_u = bl_u >= 0
1|ph_arr[mask_u] = hh_arr[src_u[mask_u]]
1|d["PH"] = ph_arr
1|cond_p = (c >= d["PH"] * (1 - d["T"] / 100))
1|ev2_p = cond_p & cond_p.shift(1).fillna(False)
1|ev3_p = ev2_p & cond_p.shift(2).fillna(False)
1|every_p = np.where(d["N_var"].values == 2, ev2_p.values, ev3_p.values)
1|d["PRESSURE"] = np.where(every_p, d["PH"], d["HH"])
1|d["LL"] = d["L1"].rolling(120).min().shift(1)
1|cond_l = (c > d["LL"] * (1 + d["T"] / 100))
1|ev2_l = cond_l & cond_l.shift(1).fillna(False)
1|ev3_l = ev2_l & cond_l.shift(2).fillna(False)
1|every_l = np.where(d["N_var"].values == 2, ev2_l.values, ev3_l.values)
1|bl_l = barslast_vec(every_l)
1|src_l = np.clip(pos - np.maximum(bl_l, 0), 0, len(bl_l) - 1)
1|ll_arr = d["LL"].values
1|pl_arr = ll_arr.copy()
1|mask_l = bl_l >= 0
1|pl_arr[mask_l] = ll_arr[src_l[mask_l]]
1|d["PL"] = pl_arr
1|cond_s = (c <= d["PL"] * (1 + d["T"] / 100))
1|ev2_s = cond_s & cond_s.shift(1).fillna(False)
1|ev3_s = ev2_s & cond_s.shift(2).fillna(False)
1|every_s = np.where(d["N_var"].values == 2, ev2_s.values, ev3_s.values)
1|d["SUPPORT"] = np.where(every_s, d["PL"], d["LL"])
1|d["MA13"] = c.ewm(span=13, adjust=False).mean()
1|d["MA55"] = c.ewm(span=55, adjust=False).mean()
1|d["JC"] = (d["MA13"] > d["MA55"]) & (d["MA13"].shift(1) <= d["MA55"].shift(1))
1|d["TUR"] = v / capital_hand * 100
1|d["AVGTUR"] = d["TUR"].rolling(20).mean()
1|d["MARKET_CAP"] = capital_hand * c / 1000000
1|d["BASE_MULT"] = np.where(d["MARKET_CAP"] <= 50, 2.5, np.where(d["MARKET_CAP"] <= 200, 2.0, np.where(d["MARKET_CAP"] <= 800, 1.5, 1.2)))
1|d["STDTUR"] = d["TUR"].rolling(20).std()
1|d["CV"] = d["STDTUR"] / d["AVGTUR"].replace(0, np.nan)
1|d["DYN_MULT"] = d["BASE_MULT"] + 2 * d["CV"]
1|d["HIGH_TURN"] = d["TUR"] > d["AVGTUR"] * d["DYN_MULT"]
1|d["BIG_YANG"] = (c > o) & ((c - o) > d["BS"] * d["ATR20"])
1|d["MULTI_TRIG"] = d["BIG_YANG"] | d["HIGH_TURN"]
1|d["VOL_MA20"] = v.rolling(20).mean()
1|d["VOL_MULT"] = np.where(d["MARKET_CAP"] <= 50, 1.5, np.where(d["MARKET_CAP"] <= 200, 1.3, np.where(d["MARKET_CAP"] <= 800, 1.2, 1.1)))
1|d["VOL_FILTER"] = v > d["VOL_MA20"] * d["VOL_MULT"]
1|d["Q"] = d["PRESSURE"] - d["SUPPORT"]
1|d["LOW_ZONE"] = c <= d["SUPPORT"] + d["Q"] * 0.2
1|d["HIGH_ZONE"] = c >= d["PRESSURE"] - d["Q"] * 0.2
1|d["MULTI_SIG"] = d["LOW_ZONE"] & (~d["HIGH_ZONE"]) & d["MULTI_TRIG"] & d["VOL_FILTER"]
1|d["MA20"] = c.rolling(20).mean()
1|d["MA20_UP"] = d["MA20"] >= d["MA20"].shift(1)
1|d["PRICE_COND"] = c > d["MA20"]
1|d["LOW_JC"] = d["JC"] & d["LOW_ZONE"] & d["VOL_FILTER"]
1|d["HIT"] = (d["MULTI_SIG"] | d["LOW_JC"]) & d["PRICE_COND"] & d["MA20_UP"]
1|return d
0|
0|def evaluate(df_ind, hold, fee, stamp, slip, start, end, code, name):
1|trades = []
1|dates = df_ind["date"].tolist()
1|n = len(dates)
1|hit = df_ind["HIT"].values
1|for i in range(n - 1 - hold):
2|if not hit[i]:
3|continue
2|if dates[i] < start or dates[i] > end:
3|continue
2|buy_idx, sell_idx = i + 1, i + 1 + hold
2|if sell_idx >= n or dates[sell_idx] > end:
3|continue
2|buy_price = df_ind["open"].iloc[buy_idx]
2|sell_price = df_ind["close"].iloc[sell_idx]
2|if buy_price <= 0 or sell_price <= 0:
3|continue
2|t1 = df_ind.iloc[buy_idx]
2|prev_c = df_ind["close"].iloc[i]
2|if abs(t1["high"] - t1["low"]) < 1e-6 and t1["open"] > prev_c * 1.09:
3|continue
2|cost_buy = buy_price * (1 + fee + slip / 2)
2|cost_sell = sell_price * (1 - fee - stamp - slip / 2)
2|ret = cost_sell / cost_buy - 1
2|trades.append({"code": code, "name": name, "T": dates[i], "buy_date": dates[buy_idx], "sell_date": dates[sell_idx], "buy": round(buy_price, 3), "sell": round(sell_price, 3), "ret": round(ret, 4), "multi_sig": bool(df_ind["MULTI_SIG"].iloc[i]), "low_jc": bool(df_ind["LOW_JC"].iloc[i]), "big_yang": bool(df_ind["BIG_YANG"].iloc[i]), "high_turn": bool(df_ind["HIGH_TURN"].iloc[i]), "low_zone": bool(df_ind["LOW_ZONE"].iloc[i]), "vol_filter": bool(df_ind["VOL_FILTER"].iloc[i]), "atr_pos": round(float(df_ind["ATR_POS"].iloc[i]), 3), "mcap": round(float(df_ind["MARKET_CAP"].iloc[i]), 1)})
1|return trades
''')

_chunks.append(r'''
0|def stats(trades):
1|if not trades:
2|return {"n": 0}
1|rets = np.array([t["ret"] for t in trades])
1|wins = rets > 0
1|gains, losses = rets[rets > 0], rets[rets < 0]
1|pl = float(gains.mean() / abs(losses.mean())) if len(gains) and len(losses) else None
1|eq = np.cumprod(1 + rets)
1|dd = float((eq / np.maximum.accumulate(eq) - 1).min())
1|return {"n": len(trades), "win_rate": round(float(wins.mean()), 4), "avg_ret": round(float(rets.mean()), 4), "median_ret": round(float(np.median(rets)), 4), "pl_ratio": round(pl, 3) if pl else None, "max_dd": round(dd, 4)}
0|
0|def group_stats(trades):
1|groups = {"all": trades, "multi_sig": [t for t in trades if t["multi_sig"]], "low_jc": [t for t in trades if t["low_jc"]], "big_yang": [t for t in trades if t["big_yang"]], "high_turn": [t for t in trades if t["high_turn"]], "big_yang_and_multi": [t for t in trades if t["big_yang"] and t["multi_sig"]], "high_turn_and_multi": [t for t in trades if t["high_turn"] and t["multi_sig"]]}
1|return {k: stats(v) for k, v in groups.items()}
0|
0|def main():
1|ap = argparse.ArgumentParser()
1|ap.add_argument("--start", default="2022-01-01")
1|ap.add_argument("--end", default="")
1|ap.add_argument("--hold", type=int, default=5)
1|ap.add_argument("--fee", type=float, default=DEFAULT_FEE)
1|ap.add_argument("--stamp", type=float, default=DEFAULT_STAMP)
1|ap.add_argument("--slip", type=float, default=DEFAULT_SLIP)
1|ap.add_argument("--out", default=OUT_PATH)
1|args = ap.parse_args()
1|end = args.end or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
1|print(f"[cfg] start={args.start} end={end} hold={args.hold}")
1|stocks = fetch_stock_list()
1|print(f"[list] {len(stocks)} stocks")
1|def work(st):
2|sym, code, name, nmc, trade = st
2|if nmc <= 0 or trade <= 0:
3|return None
2|capital_hand = nmc * 100 / trade
2|if capital_hand <= 0:
3|return None
2|df = fetch_kline(sym, KLINE_DAYS)
2|if df is None or len(df) < 150:
3|return None
2|df_ind = compute_indicators(df, capital_hand)
2|return {h: evaluate(df_ind, h, args.fee, args.stamp, args.slip, args.start, end, code, name) for h in (3, 5, 10)}
1|results = {3: [], 5: [], 10: []}
1|done = 0
1|with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
2|futs = [ex.submit(work, s) for s in stocks]
2|for fut in as_completed(futs):
3|done += 1
3|try:
4|r = fut.result()
3|except Exception as e:
4|print(f"[err] {e}")
4|continue
3|if r:
4|for h in (3, 5, 10):
5|results[h].extend(r[h])
3|if done % 200 == 0:
4|print(f"[progress] {done}/{len(stocks)}")
1|sample_hold = args.hold if args.hold in (3, 5, 10) else 5
1|out = {"meta": {"start": args.start, "end": end, "fee": args.fee, "stamp": args.stamp, "slip": args.slip, "kline_days": KLINE_DAYS, "generated_at": datetime.now().isoformat(timespec="seconds"), "total_stocks": len(stocks)}, "by_hold": {}, "trades_sample": results.get(sample_hold, [])[:200]}
1|for h in (3, 5, 10):
2|ts = results[h]
2|out["by_hold"][str(h)] = {"overall": stats(ts), "groups": group_stats(ts)}
1|os.makedirs(os.path.dirname(args.out), exist_ok=True)
1|with open(args.out, "w", encoding="utf-8") as f:
2|json.dump(out, f, ensure_ascii=False, indent=2, default=str)
1|print(f"[done] -> {args.out}")
0|
0|if __name__ == "__main__":
1|main()
''')
_src = "".join(_chunks)
_src = re.sub(r'(?m)^[ \t]*(\d+)\|[ \t]*', lambda m: '    ' * int(m.group(1)), _src)
exec(_src, {'__name__': '__main__'})
