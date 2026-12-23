"""離線分析：扣除成本、考慮深度與延遲後，整股與零股之間還有沒有價差。沒有任何下單功能。

  python analyzer.py                 分析 data/ 裡所有富果資料，結果寫到 output/
  python analyzer.py --no-exdiv      除權息日期抓不到時才用：不排除除權息日，結果會標示

模式 1（理論上限）：方向 A 買整股、賣零股；方向 B 買零股、賣整股。第二腿晚 1 筆、2 筆快照成交。
模式 2（庫存模式）：當天賣零股，下一個交易日第一筆快照用整股賣價買回。
"""
import argparse
import bisect
import csv
import json
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

import dbtool
from collector import BOOK_COLS, ROOT, load_config

TPE = timezone(timedelta(hours=8))
LOT = 1000
TYPE_NAME = {'etf': 'ETF', 'stock': '金融股', 'preferred': '特別股（高風險、賣不掉機率高）'}
TWSE = 'https://www.twse.com.tw/rwd/zh/exRight'


# ---------- 成本與成交模擬 ----------

class Costs:
    """手續費與稅都無條件進位到元，往不利方向估。"""

    def __init__(self, cfg):
        f, a = cfg['fees'], cfg['assumptions']
        self.rate = f['commission_rate'] * f['broker_discount']
        self.min_lot, self.min_odd, self.tax_rate = f['min_fee_lot'], f['min_fee_odd'], f['tax_rate']
        self.max_odd = a['odd_max_shares_per_order']

    @staticmethod
    def up(x):
        return math.ceil(round(x, 6))

    def fee_lot(self, amount):
        return max(self.min_lot, self.up(amount * self.rate))

    def fee_odd(self, shares, price):
        """超過單筆上限要拆單，每筆各自算最低手續費。"""
        full, rest = divmod(shares, self.max_odd)
        return sum(max(self.min_odd, self.up(n * price * self.rate)) for n in [self.max_odd] * full + [rest] * (rest > 0))

    def tax(self, amount, kind):
        return self.up(amount * self.tax_rate[kind])


def fill_odd(levels, need, how):
    """依五檔量逐檔成交，回傳（股數, 每股價格）。

    零股是集合競價，掛到第幾檔才夠量就要用那一檔的價格：how='worst' 全部用最差那檔計價（預設，較保守），
    how='walk' 每檔各自計價。
    """
    got = amount = 0
    worst = None
    for price, qty in levels:
        if not price or not qty:              # 沒有掛單，或 0 代表市價委託
            continue
        n = int(min(need - got, qty))
        if n <= 0:
            break
        got, amount, worst = got + n, amount + n * price, price
    if not got:
        return 0, None
    return got, worst if how == 'worst' else amount / got


class Quote:
    __slots__ = ('ts', 'trial', 'bids', 'asks')

    def __init__(self, ts, trial, book):
        self.ts, self.trial = ts, trial
        self.bids = [(book[i], book[i + 1]) for i in range(0, 10, 2)]
        self.asks = [(book[i], book[i + 1]) for i in range(10, 20, 2)]


def net_a(first, second, kind, costs, cfg):
    """買 1 張整股（first 那輪），賣 1000 股零股（second 那輪）。賣不掉的以整股買價打折估值。"""
    ask = first['whole'].asks[0][0]
    if not ask:
        return None
    a = cfg['assumptions']
    sold, price = fill_odd(second['odd'].bids, LOT, a['odd_fill_price'])
    cost = ask * LOT + costs.fee_lot(ask * LOT)
    income = sold * price - costs.fee_odd(sold, price) - costs.tax(sold * price, kind) if sold else 0
    left = LOT - sold
    if left:
        ref = second['whole'].bids[0][0] or first['whole'].bids[0][0] or 0
        income += left * ref * a['unsold_haircut']
    return income - cost, sold


def net_b(first, second, kind, costs, cfg):
    """買 1000 股零股（first 那輪），賣 1 張整股（second 那輪）。買不滿 1000 股就湊不成一張，全部打折估值。"""
    a = cfg['assumptions']
    got, price = fill_odd(first['odd'].asks, LOT, a['odd_fill_price'])
    bid = second['whole'].bids[0][0]
    if not got or not bid:
        return None
    cost = got * price + costs.fee_odd(got, price)
    if got < LOT:
        return got * bid * a['unsold_haircut'] - cost, got
    return bid * LOT - costs.fee_lot(bid * LOT) - costs.tax(bid * LOT, kind) - cost, got


NET = {'A': net_a, 'B': net_b}


# ---------- 讀資料 ----------

def load_days():
    """回傳 {日期: {代號: [每輪 {'whole': Quote, 'odd': Quote}]}}，只收同一輪整股、零股都查成功的。"""
    days = defaultdict(lambda: defaultdict(list))
    for path in dbtool.databases():
        if not path.name.startswith('oddlot_'):
            continue
        con = sqlite3.connect(path)
        if not dbtool.is_fugle(con):
            con.close()
            continue
        books = defaultdict(lambda: ([], []))
        for ts, code, kind, day, trial, *book in con.execute(
                f"SELECT ts_ms, code, kind, exch_date, trial_flag, {', '.join(BOOK_COLS)} FROM snapshots ORDER BY id"):
            keys, quotes = books[code, kind]
            keys.append(ts)
            quotes.append((day, Quote(ts, trial, book)))
        polls = defaultdict(dict)
        for ts, rnd, code, kind in con.execute('SELECT ts_ms, round, code, kind FROM polls WHERE ok = 1 ORDER BY id'):
            polls[code, rnd][kind] = ts
        con.close()
        for (code, _), got in polls.items():
            if len(got) < 2:
                continue
            row, day = {}, None
            for kind, ts in got.items():
                keys, quotes = books[code, kind]
                # 快照時間和查詢紀錄時間是先後兩次取時，可能差 1 毫秒
                i = bisect.bisect_right(keys, ts) - 1
                if i < 0:
                    break
                day, row[kind] = quotes[i]
            if len(row) == 2:
                row['ts'] = max(got.values())
                days[day][code].append(row)
    for codes in days.values():
        for rows in codes.values():
            rows.sort(key=lambda r: r['ts'])
    return {d: dict(days[d]) for d in sorted(days)}


def minute(ts):
    t = datetime.fromtimestamp(ts / 1000, TPE)
    return t.hour * 60 + t.minute + t.second / 60


def usable(row):
    return not row['whole'].trial and not row['odd'].trial


def in_window(rows, a):
    lo, hi = 9 * 60 + a['exclude_open_minutes'], 13 * 60 + 30 - a['exclude_close_minutes']
    return [r for r in rows if lo <= minute(r['ts']) < hi and usable(r)]


# ---------- 除權息 ----------

def roc_date(text):
    y, rest = text.strip().split('年')
    m, d = rest.rstrip('日').split('月')
    return date(int(y) + 1911, int(m), int(d)).isoformat()


def fetch_exdiv(first_day, codes):
    """證交所的除權息計算結果表（過去）與預告表（未來）。回傳 {代號: [日期]}。"""
    out = defaultdict(set)
    start = date.fromisoformat(first_day) - timedelta(days=15)
    for url, params in ((f'{TWSE}/TWT49U', {'startDate': f'{start:%Y%m%d}', 'endDate': f'{datetime.now(TPE):%Y%m%d}'}),
                        (f'{TWSE}/TWT48U', {})):
        r = requests.get(url, params={**params, 'response': 'json'}, timeout=30)
        r.raise_for_status()
        data = r.json()
        # 沒有任何除權息時 stat 會是查無資料的說明文字，不是 OK
        if data.get('stat') != 'OK' and '沒有符合條件' not in str(data.get('stat')):
            raise ValueError(f"證交所除權息表回應：{data.get('stat')}")
        for row in data.get('data') or []:
            if row[1].strip() in codes:
                out[row[1].strip()].add(roc_date(row[0]))
    return {k: sorted(v) for k, v in out.items()}


def excluded_days(all_days, exdates, n):
    """除權息日前後各 n 個交易日。交易日以收到的資料為準，另以平日天數補足還沒收到的部分。"""
    known, bad = sorted(set(all_days)), {}
    for ex in exdates:
        for d in known:
            a, b = min(d, ex), max(d, ex)
            between = [x for x in known if a < x < b]
            x, weekdays = date.fromisoformat(a) + timedelta(days=1), 0
            while x < date.fromisoformat(b):
                weekdays += x.weekday() < 5
                x += timedelta(days=1)
            # 連假會讓平日天數多算，所以兩端都在資料範圍內時，改看中間實際有幾個交易日
            near = weekdays < n or (ex <= known[-1] and ex >= known[0] and len(between) < n)
            if d == ex or near:
                bad[d] = ex
    return bad


# ---------- 分析 ----------

def analyze(days, cfg, symbols, exdiv):
    a, costs = cfg['assumptions'], Costs(cfg)
    lags = (0, a['leg_lag_snapshots'], a['stress_lag_snapshots'])
    info = {s['code']: s for s in symbols}
    trades, inventory, depth, overnight, skipped = [], [], [], [], []
    names = list(days)
    for code, s in info.items():
        bad = excluded_days(names, exdiv.get(code, []), a['exclude_exdiv_days'])
        for i, day in enumerate(names):
            if day in bad:
                skipped.append({'day': day, 'code': code, 'exdiv': bad[day]})
                continue
            every = days[day].get(code, [])
            rows = in_window(every, a)
            following = names[i + 1] if i + 1 < len(names) else None
            buyback = None
            if following and following not in bad:
                first = next((r for r in days[following].get(code, []) if usable(r) and r['whole'].asks[0][0]), None)
                if first and minute(first['ts']) < 9 * 60 + 5:       # 太晚才開始收集的日子不能代表開盤
                    buyback = first['whole'].asks[0][0]
            if rows and buyback and rows[-1]['whole'].asks[0][0]:
                last = rows[-1]['whole'].asks[0][0]
                overnight.append({'day': day, 'next_day': following, 'code': code, 'type': s['type'],
                                  'last_ask': last, 'next_open_ask': buyback, 'gap_pct': (buyback / last - 1) * 100})
            for j, r in enumerate(rows):
                bid_total = int(sum(q or 0 for p, q in r['odd'].bids if p))
                ask_total = int(sum(q or 0 for p, q in r['odd'].asks if p))
                depth.append((code, bid_total, ask_total))
                if j + lags[2] >= len(rows):
                    continue                          # 第二腿會落在排除時段，不計
                base = {'day': day, 'time': datetime.fromtimestamp(r['ts'] / 1000, TPE).strftime('%H:%M:%S'),
                        'code': code, 'type': s['type']}
                signal_a = False
                for way, fn in NET.items():
                    res = [fn(r, rows[j + k], s['type'], costs, cfg) for k in lags]
                    if None in res:
                        continue
                    t = {**base, 'way': way, 'seq': j, 'net0': res[0][0], 'net1': res[1][0], 'net2': res[2][0],
                         'shares0': res[0][1], 'shares1': res[1][1], 'whole_bid': r['whole'].bids[0][0],
                         'whole_ask': r['whole'].asks[0][0], 'odd_bid': r['odd'].bids[0][0],
                         'odd_ask': r['odd'].asks[0][0], 'odd_bid_total': bid_total, 'odd_ask_total': ask_total}
                    trades.append(t)
                    if way == 'A':
                        signal_a = res[0][0] > 0
                if buyback:
                    sold, price = fill_odd(r['odd'].bids, LOT, a['odd_fill_price'])
                    if sold:
                        cash = sold * price - costs.fee_odd(sold, price) - costs.tax(sold * price, s['type'])
                        inventory.append({**base, 'next_day': following, 'signal': int(signal_a), 'sold': sold,
                                          'sell_price': price, 'buyback_price': buyback,
                                          'net': cash - buyback * sold - costs.fee_lot(buyback * sold)})
    return {'trades': trades, 'inventory': inventory, 'depth': depth, 'overnight': overnight, 'skipped': skipped}


def quantile(values, p):
    v = sorted(values)
    return v[min(len(v) - 1, int(p * len(v)))] if v else None


def episodes(rows):
    """連續幾輪都有訊號算同一次機會。"""
    last, n = None, 0
    for t in rows:
        key = (t['day'], t['code'], t['way'])
        if last is None or last[0] != key or t['seq'] != last[1] + 1:
            n += 1
        last = (key, t['seq'])
    return n


def stats(rows):
    """rows：同一組的所有時點。訊號＝當下看到扣成本後為正；net1／net2＝訊號出現後第二腿晚成交的結果。"""
    sig = [t for t in rows if t['net0'] > 0]
    out = {'checks': len(rows), 'signals': len(sig), 'episodes': episodes(sig), 'signal_days': len({t['day'] for t in sig}),
           'best_net0': max((t['net0'] for t in rows), default=None),
           'median_net0_all': statistics.median(t['net0'] for t in rows) if rows else None,
           'unfilled_pct': 100 * sum(t['shares1'] < LOT for t in rows) / len(rows) if rows else None}
    for k in ('net0', 'net1', 'net2'):
        v = [t[k] for t in sig]
        out |= {f'{k}_positive': sum(x > 0 for x in v), f'{k}_mean': statistics.mean(v) if v else None,
                f'{k}_median': statistics.median(v) if v else None, f'{k}_worst': min(v, default=None)}
    return out


def tables(res, symbols):
    names = {s['code']: s['name'] for s in symbols}
    order = {s['code']: i for i, s in enumerate(symbols)}

    def group(keys, rows=res['trades']):
        g = defaultdict(list)
        for t in rows:
            g[tuple(k(t) if callable(k) else t[k] for k in keys)].append(t)
        return g

    def half_hour(t):
        return f"{t['time'][:2]}:{'00' if t['time'][3:5] < '30' else '30'}"

    out = {
        'summary': [{'code': c, 'name': names[c], 'type': ty, 'way': w, **stats(r)} for (c, ty, w), r in
                    sorted(group(['code', 'type', 'way']).items(), key=lambda x: (order[x[0][0]], x[0][2]))],
        'by_type': [{'type': ty, 'way': w, **stats(r)} for (ty, w), r in sorted(group(['type', 'way']).items())],
        'by_day': [{'day': d, 'code': c, 'way': w, **stats(r)} for (d, c, w), r in
                   sorted(group(['day', 'code', 'way']).items())],
        'by_time': [{'time': h, 'way': w, **stats(r)} for (h, w), r in sorted(group([half_hour, 'way']).items())],
        'signals': [t for t in res['trades'] if t['net0'] > 0],
        'overnight': res['overnight'], 'excluded_exdiv': res['skipped'],
    }
    depth = defaultdict(list)
    for code, b, a in res['depth']:
        depth[code].append((b, a))
    out['depth'] = [{'code': c, 'name': names[c], **{f'{side}_{n}': quantile([x[i] for x in v], p)
                     for i, side in enumerate(('bid', 'ask')) for n, p in (('p10', .1), ('median', .5), ('p90', .9))},
                     'bid_under_1000_pct': 100 * sum(x[0] < LOT for x in v) / len(v),
                     'ask_under_1000_pct': 100 * sum(x[1] < LOT for x in v) / len(v)}
                    for c, v in sorted(depth.items(), key=lambda x: order[x[0]])]
    inv = []
    for code in order:
        for label, rows in (('all', [t for t in res['inventory'] if t['code'] == code]),
                            ('signal', [t for t in res['inventory'] if t['code'] == code and t['signal']])):
            if rows:
                v = [t['net'] for t in rows]
                daily = defaultdict(list)
                for t in rows:
                    daily[t['day']].append(t['net'])
                means = [statistics.mean(x) for x in daily.values()]
                inv.append({'code': code, 'name': names[code], 'entry': label, 'rows': len(v), 'days': len(daily),
                            'positive_pct': 100 * sum(x > 0 for x in v) / len(v), 'mean': statistics.mean(v),
                            'median': statistics.median(v), 'worst': min(v), 'best': max(v),
                            'positive_days': sum(m > 0 for m in means),
                            'partial_pct': 100 * sum(t['sold'] < LOT for t in rows) / len(rows)})
    out['inventory'] = inv
    return out


def write_csv(out_dir, tabs):
    out_dir.mkdir(exist_ok=True)
    for name, rows in tabs.items():
        path = out_dir / f'{name}.csv'
        with open(path, 'w', newline='', encoding='utf-8-sig') as f:      # 帶 BOM，Excel 才不會亂碼
            if rows:
                w = csv.DictWriter(f, rows[0].keys())
                w.writeheader()
                w.writerows({k: round(v, 3) if isinstance(v, float) else v for k, v in r.items()} for r in rows)
            else:
                f.write('（沒有資料）\n')


def money(x):
    return '-' if x is None else f'{x:,.0f}'


def show(tabs, days, cfg, exdiv_ok):
    a, n = cfg['assumptions'], len(days)
    print(f"資料 {n} 個交易日：{min(days)} 到 {max(days)}")
    if not exdiv_ok:
        print('⚠️ 沒有排除除權息日')
    for r in tabs['excluded_exdiv']:
        print(f"排除 {r['code']} {r['day']}（除權息日 {r['exdiv']}）")
    print('\n模式 1：每次 1,000 股，金額為扣除成本後的元')
    print('| 代號 | 方向 | 檢查次數 | 看到為正 | 幾段機會 | 當下最好 | 晚1筆仍為正 | 晚1筆中位 | 晚1筆最差 | 晚2筆仍為正 | 晚2筆最差 | 零股量不足 |')
    print('|---' * 12 + '|')
    way = {'A': '買整賣零', 'B': '買零賣整'}
    for r in tabs['summary']:
        print(f"| {r['code']} | {way[r['way']]} | {r['checks']:,} | {r['signals']} | {r['episodes']} | {money(r['best_net0'])} | "
              f"{r['net1_positive']} | {money(r['net1_median'])} | {money(r['net1_worst'])} | {r['net2_positive']} | "
              f"{money(r['net2_worst'])} | {r['unfilled_pct']:.1f}% |")
    print('\n模式 2：當天賣零股，下一個交易日開盤買回')
    if not tabs['inventory']:
        print('還沒有連續兩個可用的交易日，無法計算。')
    else:
        print('| 代號 | 進場 | 筆數 | 天數 | 平均為正的天數 | 平均 | 中位 | 最差 | 最好 |\n' + '|---' * 9 + '|')
        for r in tabs['inventory']:
            print(f"| {r['code']} | {'所有時點' if r['entry'] == 'all' else '只在有訊號時'} | {r['rows']:,} | {r['days']} | "
                  f"{r['positive_days']} | {money(r['mean'])} | {money(r['median'])} | {money(r['worst'])} | {money(r['best'])} |")
        print('同一天的筆數共用同一個買回價，實際獨立樣本只有「天數」那麼多。')
    if n < a['min_days']:
        print(f"\n只有 {n} 個交易日，少於 {a['min_days']} 天，不下結論。")


def main():
    ap = argparse.ArgumentParser(description='整股與零股價差離線分析')
    ap.add_argument('--config', default=ROOT / 'config.yaml')
    ap.add_argument('--out', type=Path, default=ROOT / 'output')
    ap.add_argument('--no-exdiv', action='store_true', help='不排除除權息日（結果會標示）')
    args = ap.parse_args()
    cfg, symbols = load_config(args.config)
    days = load_days()
    if not days:
        sys.exit('data/ 裡沒有富果的正式資料，請先執行 update_data.bat')
    exdiv = {}
    if not args.no_exdiv:
        try:
            exdiv = fetch_exdiv(min(days), {s['code'] for s in symbols})
        except (requests.RequestException, ValueError, IndexError) as e:
            sys.exit(f'抓不到證交所除權息日期（{e}）。請稍後再試；要先看結果可加 --no-exdiv')
    res = analyze(days, cfg, symbols, exdiv)
    tabs = tables(res, symbols)
    write_csv(args.out, tabs)
    (args.out / 'run.json').write_text(json.dumps({
        'made': datetime.now(TPE).isoformat(timespec='seconds'), 'days': list(days), 'exdiv_checked': not args.no_exdiv,
        'fees': cfg['fees'], 'assumptions': cfg['assumptions']}, ensure_ascii=False, indent=1), encoding='utf-8')
    show(tabs, days, cfg, not args.no_exdiv)
    print(f'\nCSV 已寫到 {args.out}')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    main()
