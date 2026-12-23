"""analyzer 的測試，期望值都是手算的，不連外網。執行：python test_analyzer.py"""
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import analyzer
import collector
import dbtool

CFG = {
    'fees': {'commission_rate': 0.001425, 'broker_discount': 0.28, 'min_fee_lot': 20, 'min_fee_odd': 1,
             'tax_rate': {'stock': 0.003, 'preferred': 0.003, 'etf': 0.001}},
    'assumptions': {'odd_max_shares_per_order': 999, 'exclude_open_minutes': 5, 'exclude_close_minutes': 5,
                    'exclude_exdiv_days': 1, 'leg_lag_snapshots': 1, 'stress_lag_snapshots': 2, 'unsold_haircut': 0.97,
                    'odd_fill_price': 'worst', 'min_days': 10}}
SYMBOLS = [{'code': '1', 'name': '甲', 'type': 'stock'}]
COSTS = analyzer.Costs(CFG)


def book(bids, asks):
    pad = lambda x: [v for lv in (list(x) + [(None, None)] * 5)[:5] for v in lv]
    return pad(bids) + pad(asks)


def row(wb, wa, ob, oa, ts=0, trial=0):
    return {'ts': ts, 'whole': analyzer.Quote(ts, trial, book([(wb, 5)], [(wa, 5)])),
            'odd': analyzer.Quote(ts, trial, book(ob, oa))}


def ms(day, hhmmss):
    return int(datetime.fromisoformat(f'{day}T{hhmmss}+08:00').timestamp() * 1000)


class MoneyTest(unittest.TestCase):
    def test_costs(self):
        self.assertEqual(COSTS.fee_lot(42000), 20)            # 16.758 → 最低 20
        self.assertEqual(COSTS.fee_lot(100000), 40)           # 39.9 → 40
        self.assertEqual(COSTS.fee_odd(1000, 42), 18)         # 999 股 16.74→17，剩 1 股最低 1
        self.assertEqual(COSTS.tax(42000, 'stock'), 126)
        self.assertEqual(COSTS.tax(42000, 'etf'), 42)

    def test_fill(self):
        lv = [(10, 300), (9, 500), (8, 900)]
        self.assertEqual(analyzer.fill_odd(lv, 1000, 'worst'), (1000, 8))
        self.assertEqual(analyzer.fill_odd(lv, 1000, 'walk'), (1000, 9.1))
        self.assertEqual(analyzer.fill_odd(lv[:2], 1000, 'worst'), (800, 9))
        self.assertEqual(analyzer.fill_odd([(0, 5000), (None, None)], 1000, 'worst'), (0, None))   # 市價委託不算

    def test_a_full(self):
        r = row(41.9, 42, [(42.5, 2000)], [(42.6, 10)])
        # 買 42000+20；賣 42500，手續費 999 股 16.94→17 加 1，稅 127.5→128
        self.assertEqual(analyzer.net_a(r, r, 'stock', COSTS, CFG), (42500 - 18 - 128 - 42020, 1000))

    def test_a_unsold_is_discounted(self):
        r = row(40, 42, [(42.5, 400)], [])
        # 賣 400 股 17000，手續費 6.78→7，稅 51；剩 600 股 × 40 × 0.97 = 23280
        net, sold = analyzer.net_a(r, r, 'stock', COSTS, CFG)
        self.assertEqual(sold, 400)
        self.assertAlmostEqual(net, 17000 - 7 - 51 + 23280 - 42020)

    def test_b(self):
        r = row(43, 43.1, [], [(42, 5000)])
        # 買 42000+18；賣 43000，手續費 17.157→最低 20，稅 129
        self.assertEqual(analyzer.net_b(r, r, 'stock', COSTS, CFG), (43000 - 20 - 129 - 42018, 1000))
        thin = row(43, 43.1, [], [(42, 100)])                  # 湊不成一張，只能打折估值
        self.assertAlmostEqual(analyzer.net_b(thin, thin, 'stock', COSTS, CFG)[0], 100 * 43 * .97 - 4200 - 2)

    def test_second_leg_uses_later_quote(self):
        t0, t1 = row(41.9, 42, [(42.5, 2000)], []), row(41.0, 41.1, [(41.5, 2000)], [])
        self.assertLess(analyzer.net_a(t0, t1, 'stock', COSTS, CFG)[0], 0)


class ExdivTest(unittest.TestCase):
    def bad(self, days, ex):
        return sorted(analyzer.excluded_days(days, [ex], 1))

    def test_neighbours(self):
        d = ['2026-12-21', '2026-12-22', '2026-12-23', '2026-12-24', '2026-12-25', '2026-12-28']
        self.assertEqual(self.bad(d, '2026-12-23'), d[1:4])
        self.assertEqual(self.bad(d, '2026-12-28'), d[4:])               # 隔週末
        self.assertEqual(self.bad(d, '2026-12-29'), d[5:])               # 預告的明天除息
        self.assertEqual(self.bad(d, '2027-01-07'), [])
        self.assertEqual(self.bad(['2026-02-11', '2026-02-23'], '2026-02-23'), ['2026-02-11', '2026-02-23'])   # 連假
        self.assertEqual(analyzer.roc_date('115年07月01日'), '2026-07-01')


class PipelineTest(unittest.TestCase):
    """寫一個真的資料庫，從頭跑到統計表。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(dbtool, 'DATA', Path(self.tmp.name))
        p.start()
        self.addCleanup(p.stop)

    def write(self, day, polls):
        """polls：[(時間, 整股買, 整股賣, 零股買, 是否試算, 零股是否查成功)]"""
        con = sqlite3.connect(Path(self.tmp.name) / f"oddlot_{day.replace('-', '')}_x.db")
        con.executescript(collector.SCHEMA)
        con.execute("INSERT INTO meta VALUES ('source', 'fugle')")
        last = {}
        for n, (t, wb, wa, ob, trial, ok) in enumerate(polls):
            for kind, b in (('whole', book([(wb, 9)], [(wa, 9)])), ('odd', book([(ob, 5000)], [(ob + .1, 5000)]))):
                good = ok or kind == 'whole'
                if good and last.get(kind) != (b, trial):             # 和 collector 一樣，沒變動不寫
                    last[kind] = (b, trial)
                    con.execute(collector.SNAP_SQL, (ms(day, t), n, '1', kind, day, 0, *b, None, None, None, trial, None, None, 0))
                con.execute(collector.POLL_SQL, (ms(day, t), n, '1', kind, int(good), 200, 1, 0, 0, None))
        con.commit()
        con.close()

    def test_everything(self):
        good, flat = (41.9, 42, 42.5), (41.9, 42, 42.0)
        self.write('2026-12-21', [
            ('08:59:00', *good, 1, True),        # 試算
            ('09:01:00', *good, 0, True),        # 開盤 5 分鐘內
            ('10:00:00', *good, 0, True),        # 訊號，晚 1 筆仍正，晚 2 筆轉負
            ('10:00:22', *good, 0, True),        # 訊號，晚 1 筆轉負（同一段機會）
            ('10:00:44', *flat, 0, False),       # 零股查詢失敗，整輪不用
            ('10:01:06', *flat, 0, True),
            ('10:01:28', *flat, 0, True),
            ('10:01:50', *flat, 0, True),
            ('13:26:00', *good, 0, True)])       # 收盤前 5 分鐘
        self.write('2026-12-22', [('08:59:00', 30, 30.1, 30, 1, True), ('09:00:05', 40.9, 41, 41, 0, True)])
        days = analyzer.load_days()
        res = analyzer.analyze(days, CFG, SYMBOLS, {})
        tabs = analyzer.tables(res, SYMBOLS)
        a = next(r for r in tabs['summary'] if r['way'] == 'A')
        self.assertEqual((a['checks'], a['signals'], a['episodes']), (3, 2, 1))   # 最後 2 筆沒有第二腿
        self.assertEqual((a['net0_median'], a['net1_positive'], a['net2_positive']), (334, 1, 0))
        # 賣 42000 - 17 - 1 - 126 - 42020 = -164（999 股手續費 16.74→17）
        self.assertEqual((a['net1_worst'], a['net2_worst']), (-164, -164))
        self.assertEqual([r['next_open_ask'] for r in tabs['overnight']], [41])    # 用正式撮合後第一筆，不用試算
        inv = next(r for r in tabs['inventory'] if r['entry'] == 'signal')
        self.assertEqual((inv['rows'], inv['best']), (2, 42500 - 18 - 128 - 41000 - 20))
        self.assertEqual(tabs['depth'][0]['bid_median'], 5000)
        out = Path(self.tmp.name) / 'out'
        analyzer.write_csv(out, tabs)
        self.assertIn('signals', (out / 'summary.csv').read_text(encoding='utf-8-sig').splitlines()[0])

    def test_exdiv_removes_day_and_overnight(self):
        polls = [(f'10:0{i}:00', 41.9, 42, 42.5, 0, True) for i in range(5)]
        for d in ('2026-12-21', '2026-12-22', '2026-12-23'):
            self.write(d, [('09:00:05', 41.9, 42, 42.5, 0, True)] + polls)
        res = analyzer.analyze(analyzer.load_days(), CFG, SYMBOLS, {'1': ['2026-12-24']})
        self.assertEqual({t['day'] for t in res['trades']}, {'2026-12-21', '2026-12-22'})
        self.assertEqual([r['day'] for r in res['overnight']], ['2026-12-21'])


if __name__ == '__main__':
    unittest.main()
