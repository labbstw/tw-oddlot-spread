"""用假的報價伺服器測 collector，不連外網。執行：python test_collector.py"""
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import collector


class Fake(BaseHTTPRequestHandler):
    count, date, mode = 0, None, 'normal'
    times = []

    def do_GET(self):
        cls = type(self)
        cls.count += 1
        n = cls.count
        if cls.mode == 'flaky' and 5 <= n <= 8:
            self.send_response(500 if n % 2 else 200)
            self.end_headers()
            self.wfile.write(b'<html>not json')
            return
        step = n // 8 if cls.mode != 'static' else 0      # 每 4 輪才變動一次
        sec = n % 60
        if cls.mode == 'jumpy' and n % 3 == 0:
            sec, step = 0, 99                             # 模擬網站給出比較舊的報價
        row = {'c': '0050', 'd': cls.date or collector.now().strftime('%Y%m%d'), 't': f'10:00:{sec:02d}',
               'b': f'{90 + step}_89.5_', 'g': '10_20_', 'a': '-', 'f': '-', 'z': '-', 'v': '100'}
        body = json.dumps({'rtcode': '0000', 'msgArray': [row], 'queryTime': {'sysDate': 'x', 'sysTime': 'y'}})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 't.db'
        self.cfg = {'collector': dict(base_url=f'http://127.0.0.1:{self.server.server_port}', interval_seconds=0.05,
                                      start='00:00', end='23:59', holiday_check='00:00', timeout_seconds=2,
                                      retry_delay_seconds=0.01, max_backoff_seconds=0.2, flush_seconds=0.1,
                                      handoff='07:45', wait_limit_minutes=330, relay_max_hours=14)}
        Fake.count, Fake.date, Fake.mode = 0, None, 'normal'

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def run_for(self, seconds, **kw):
        r = collector.collect(self.cfg, [{'code': '0050'}], self.db, collector.now() + timedelta(seconds=seconds), **kw)
        self.con = sqlite3.connect(self.db)
        self.addCleanup(self.con.close)
        return r

    def q(self, sql):
        return self.con.execute(sql).fetchall()

    def test_parse(self):
        v = dict(zip(collector.DATA_COLS, collector.parse_row(
            {'b': '58.2_58.1_58.0_', 'g': '601_1523_20_', 'a': '-', 'f': '-', 'z': '-', 'v': '1204'})))
        self.assertEqual((v['bid1_px'], v['bid1_qty'], v['bid3_qty'], v['bid4_px']), (58.2, 601, 20, None))
        self.assertEqual((v['ask1_px'], v['ask1_qty'], v['last_px'], v['cum_qty']), (None, None, None, 1204))

    def test_static_book_is_written_once(self):
        Fake.mode = 'static'
        self.assertEqual(self.run_for(1), 'closed')
        self.assertEqual(self.q('SELECT kind, COUNT(*) FROM snapshots GROUP BY 1 ORDER BY 1'), [('odd', 1), ('whole', 1)])
        self.assertGreater(self.q('SELECT COUNT(*) FROM polls')[0][0], 10)

    def test_changes_are_written(self):
        self.run_for(1)
        px = [r[0] for r in self.q("SELECT bid1_px FROM snapshots WHERE kind='odd' ORDER BY id")]
        self.assertGreater(len(px), 2)
        self.assertEqual(len(px), len(set(px)))

    def test_recovers_from_errors(self):
        Fake.mode = 'flaky'
        self.run_for(2)
        self.assertEqual(self.q('SELECT COUNT(*) FROM polls WHERE ok=0')[0][0], 4)
        # 失敗後同一輪立刻重試，不會拉長間隔
        ts = [r[0] for r in self.q("SELECT ts_ms FROM polls WHERE kind='odd' ORDER BY ts_ms")]
        self.assertLess(max(b - a for a, b in zip(ts, ts[1:])), 500)
        self.assertGreater(self.q('SELECT MAX(id) FROM polls WHERE ok=1')[0][0], self.q('SELECT MAX(id) FROM polls WHERE ok=0')[0][0])

    def test_older_quotes_are_dropped(self):
        Fake.mode = 'jumpy'
        self.run_for(1.5)
        times = [r[0] for r in self.q("SELECT exch_time FROM snapshots WHERE kind='odd' ORDER BY id")]
        self.assertEqual(times, sorted(times))
        self.assertNotIn(99 + 90.0, [r[0] for r in self.q('SELECT bid1_px FROM snapshots')])
        self.assertGreater(self.q('SELECT SUM(n_stale) FROM polls')[0][0], 0)

    def test_relay_plan(self):
        self.cfg['collector']['end'] = '13:31'
        tpe = collector.TPE
        def p(y, mo, d, h, mi):
            return collector.plan(collector.datetime(y, mo, d, h, mi, tzinfo=tpe), self.cfg)
        self.assertEqual(p(2026, 12, 20, 19, 13), ('wait', 330 * 60))      # 週日晚上：開始接力
        self.assertEqual(p(2026, 12, 21, 6, 13), ('wait', 92 * 60))       # 週一清晨：等到 07:45
        self.assertEqual(p(2026, 12, 21, 7, 45), ('collect', 0))
        self.assertEqual(p(2026, 12, 21, 13, 0), ('collect', 0))          # 盤中才啟動也要收
        self.assertEqual(p(2026, 12, 21, 13, 42), ('done', 0))            # 收盤後
        self.assertEqual(p(2026, 12, 24, 19, 13), ('wait', 330 * 60))     # 週四晚上
        self.assertEqual(p(2026, 12, 25, 19, 13), ('done', 0))            # 週五晚上不接力
        self.assertEqual(p(2026, 12, 26, 10, 0), ('done', 0))             # 週六

    def test_server_down(self):
        self.cfg['collector']['base_url'] = 'http://127.0.0.1:9'
        self.cfg['collector']['timeout_seconds'] = 0.2
        self.assertEqual(self.run_for(1), 'closed')      # 連不上不可誤判成休市
        self.assertEqual(self.q('SELECT COUNT(*) FROM snapshots'), [(0,)])
        self.assertGreater(self.q('SELECT COUNT(*) FROM polls WHERE ok=0')[0][0], 0)

    def test_holiday(self):
        Fake.date = '20200101'
        self.assertEqual(self.run_for(5), 'holiday')
        self.assertEqual(self.q('SELECT COUNT(*) FROM snapshots'), [(0,)])

    def test_writer_failure_is_reported(self):
        with mock.patch.object(collector, 'SNAP_SQL', 'INSERT INTO nope VALUES (?)'), \
                mock.patch.object(collector.time, 'sleep', lambda s: None):
            with self.assertRaises(RuntimeError):
                self.run_for(3)

    def test_too_many_symbols(self):
        p = Path(self.tmp.name) / 'c.yaml'
        p.write_text('max_symbols: 1\nsymbols: [{code: "1"}, {code: "2"}, {code: "3", enabled: false}]', encoding='utf-8')
        with self.assertLogs('collector', 'WARNING') as logs:
            _, symbols = collector.load_config(p)
        self.assertEqual([s['code'] for s in symbols], ['1'])
        self.assertIn('2', logs.output[0])


if __name__ == '__main__':
    unittest.main()
