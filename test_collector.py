"""用假的報價伺服器測 collector 與資料加密，不連外網。執行：python test_collector.py"""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

import collector
import dbtool


class Fake(BaseHTTPRequestHandler):
    """模擬富果 intraday/quote。mode 決定行為，calls 記錄每次請求。"""
    mode, date, calls = 'normal', None, []

    def do_GET(self):
        cls = type(self)
        url = urlparse(self.path)
        odd = parse_qs(url.query).get('type') == ['oddlot']
        cls.calls.append((time.monotonic(), url.path, odd, self.headers.get('X-API-KEY')))
        n = len(cls.calls)
        if cls.mode == 'badkey':
            return self.reply(401, {'message': 'Unauthorized'})
        if cls.mode == 'notfound':
            return self.reply(404, {'message': 'Resource Not Found'})
        if cls.mode == 'limited' and n == 5:
            return self.reply(429, {'message': 'Rate limit exceeded'})
        if cls.mode == 'noodd' and odd:
            return self.reply(403, {'message': 'Forbidden'})
        if cls.mode == 'redirect':
            self.send_response(302)
            self.send_header('Location', '/elsewhere')
            self.end_headers()
            return
        if cls.mode == 'flaky' and 5 <= n <= 8:
            return self.reply(500 if n % 2 else 200, None)
        step, us = (0 if cls.mode == 'static' else n // 8), 1_700_000_000_000_000 + n
        if cls.mode == 'jumpy' and n % 3 == 0:
            step, us = 99, 1                               # 比已收到還舊的報價
        self.reply(200, {
            'symbol': url.path.rsplit('/', 1)[1], 'date': cls.date or collector.now().strftime('%Y-%m-%d'),
            'bids': [{'price': 90 + step, 'size': 10}, {'price': 89.5, 'size': 20}], 'asks': [],
            'total': {'tradeVolume': 100}, 'lastUpdated': us})

    def reply(self, code, obj):
        body = b'<html>not json' if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Fake)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'oddlot_t.db'
        self.cfg = {'collector': dict(base_url=f'http://127.0.0.1:{self.server.server_port}', requests_per_minute=2400,
                                      start='00:00', end='23:59', holiday_check='00:00', timeout_seconds=2,
                                      retry_delay_seconds=0.01, rate_limit_wait_seconds=0.4, max_backoff_seconds=0.2,
                                      flush_seconds=0.1, handoff='07:45', wait_limit_minutes=330, relay_max_hours=14)}
        Fake.mode, Fake.date, Fake.calls = 'normal', None, []
        env = mock.patch.dict(os.environ, {'FUGLE_API_KEY': 'fake-key', 'DATA_PASSWORD': 'fake-password'})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def run_for(self, seconds, codes=('0050',), **kw):
        r = collector.collect(self.cfg, [{'code': c} for c in codes], self.db,
                              collector.now() + timedelta(seconds=seconds), **kw)
        self.open()
        return r

    def open(self):
        self.con = sqlite3.connect(self.db)
        self.addCleanup(self.con.close)

    def q(self, sql):
        return self.con.execute(sql).fetchall()

    def test_parse(self):
        v = dict(zip(collector.DATA_COLS, collector.parse_quote({
            'bids': [{'price': 58.2, 'size': 601}, {'price': 58.1, 'size': 1523}], 'asks': [], 'isTrial': True,
            'lastTrade': {'price': 58.2, 'size': 3}, 'lastTrial': {'price': 58.3, 'size': 7},
            'total': {'tradeVolume': 1204}})))
        self.assertEqual((v['bid1_px'], v['bid1_qty'], v['bid2_qty'], v['bid3_px'], v['ask1_px']),
                         (58.2, 601, 1523, None, None))
        self.assertEqual((v['last_px'], v['cum_qty'], v['trial_flag'], v['trial_px'], v['halted']), (58.2, 1204, 1, 58.3, 0))

    def test_requests(self):
        self.run_for(0.5, codes=('0050', '2882B'))
        self.assertEqual([(p, odd) for _, p, odd, _ in Fake.calls[:4]], [
            ('/intraday/quote/0050', False), ('/intraday/quote/0050', True),
            ('/intraday/quote/2882B', False), ('/intraday/quote/2882B', True)])
        self.assertEqual({k for *_, k in Fake.calls}, {'fake-key'})

    def test_rate_is_limited_even_with_retries(self):
        self.cfg['collector']['requests_per_minute'] = 600      # 每秒 10 次
        Fake.mode = 'flaky'
        self.run_for(2)
        self.assertLessEqual(len(Fake.calls), 2 * 10 + 4)
        self.assertGreater(len(Fake.calls), 12)

    def test_429_pauses(self):
        Fake.mode = 'limited'
        self.run_for(1.5)
        t = [c[0] for c in Fake.calls]
        # 第 5 次是整股，零股緊接著查完後才暫停
        self.assertGreater(max(b - a for a, b in zip(t[4:7], t[5:7])), 0.3)
        self.assertEqual(self.q('SELECT COUNT(*) FROM polls WHERE status = 429'), [(1,)])
        self.assertGreater(len(t), 8)

    def test_bad_key_stops(self):
        Fake.mode = 'badkey'
        with self.assertRaises(collector.BadKey):
            self.run_for(5)
        self.assertEqual(len(Fake.calls), 1)

    def test_missing_key(self):
        with mock.patch.dict(os.environ, {'FUGLE_API_KEY': ''}), mock.patch.object(collector, 'ROOT', Path(self.tmp.name)):
            with self.assertRaises(SystemExit):
                self.run_for(1)

    def test_env_file(self):
        (Path(self.tmp.name) / '.env').write_text('# x\nDATA_PASSWORD = "a=b"\n', encoding='utf-8')
        with mock.patch.dict(os.environ, {'DATA_PASSWORD': ''}), mock.patch.object(collector, 'ROOT', Path(self.tmp.name)):
            self.assertEqual(collector.secret('DATA_PASSWORD'), 'a=b')

    def test_odd_forbidden_keeps_whole(self):
        Fake.mode = 'noodd'
        self.run_for(1)
        self.assertEqual(self.q('SELECT DISTINCT kind FROM snapshots'), [('whole',)])
        self.assertEqual(self.q("SELECT DISTINCT status FROM polls WHERE kind = 'odd'"), [(403,)])

    def test_redirect_is_not_followed(self):
        Fake.mode = 'redirect'
        self.run_for(0.5)
        self.assertFalse([p for _, p, *_ in Fake.calls if 'elsewhere' in p])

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
        self.assertGreater(self.q('SELECT MAX(id) FROM polls WHERE ok=1')[0][0],
                           self.q('SELECT MAX(id) FROM polls WHERE ok=0')[0][0])

    def test_older_quotes_are_dropped(self):
        Fake.mode = 'jumpy'
        self.run_for(1.5)
        # 第一筆剛好是舊報價時會先寫入，之後就不能再倒退
        us = [r[0] for r in self.q("SELECT exch_us FROM snapshots WHERE kind='whole' ORDER BY id")]
        self.assertEqual(us, sorted(us))
        self.assertGreater(self.q('SELECT SUM(stale) FROM polls')[0][0], 0)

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
        self.cfg['collector'].update(base_url='http://127.0.0.1:9', timeout_seconds=0.2)
        self.assertEqual(self.run_for(1), 'closed')      # 連不上不可誤判成休市
        self.assertEqual(self.q('SELECT COUNT(*) FROM snapshots'), [(0,)])
        self.assertGreater(self.q('SELECT COUNT(*) FROM polls WHERE ok=0')[0][0], 0)

    def test_holiday(self):
        for mode, date in (('normal', '2020-01-01'), ('notfound', None)):
            with self.subTest(mode):
                Fake.mode, Fake.date = mode, date
                self.assertEqual(self.run_for(5), 'holiday')
                self.assertEqual(self.q('SELECT COUNT(*) FROM snapshots'), [(0,)])

    def test_writer_failure_is_reported(self):
        with mock.patch.object(collector, 'SNAP_SQL', 'INSERT INTO nope VALUES (?)'), \
                mock.patch.object(collector.time, 'sleep', lambda s: None), self.assertLogs('collector'):
            with self.assertRaises(RuntimeError):
                self.run_for(3)

    def test_too_many_symbols(self):
        p = Path(self.tmp.name) / 'c.yaml'
        p.write_text('max_symbols: 1\nsymbols: [{code: "1"}, {code: "2"}, {code: "3", enabled: false}]', encoding='utf-8')
        with self.assertLogs('collector', 'WARNING') as logs:
            _, symbols = collector.load_config(p)
        self.assertEqual([s['code'] for s in symbols], ['1'])
        self.assertIn('2', logs.output[0])

    def test_pack_is_encrypted_and_pull_restores_it(self):
        self.run_for(0.5)
        want = self.q('SELECT * FROM snapshots')
        data, out = Path(self.tmp.name), io.StringIO()
        with mock.patch.object(dbtool, 'DATA', data), contextlib.redirect_stdout(out):
            dbtool.pack(None)
            dbtool.status(mock.Mock(days=10))
            blob = (data / 'oddlot_t.db.gz.enc').read_bytes()
            self.assertNotIn(b'\x1f\x8b\x08', blob[:40])
            with self.assertRaises(dbtool.InvalidTag):
                dbtool.decrypt(blob, b'wrong')

            def gh(cmd, **kw):
                if cmd[2] == 'view':
                    return mock.Mock(returncode=0, stdout=json.dumps(
                        {'assets': [{'name': 'oddlot_x.db.gz.enc', 'updatedAt': '1'}, {'name': 'old.db.gz', 'updatedAt': '1'}]}))
                (data / 'oddlot_x.db.gz.enc').write_bytes(blob)
            with mock.patch.object(dbtool.subprocess, 'run', gh):
                dbtool.pull(None)
        con = sqlite3.connect(data / 'oddlot_x.db')
        self.addCleanup(con.close)
        self.assertEqual(con.execute('SELECT * FROM snapshots').fetchall(), want)
        self.assertIn('| 0050 |', out.getvalue())


if __name__ == '__main__':
    unittest.main()
