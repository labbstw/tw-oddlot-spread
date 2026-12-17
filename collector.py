"""每 5 秒記錄整股與盤中零股五檔，五檔或成交有變動才寫入 SQLite。

資料來源是證交所基本市況報導網站的公開報價，不需登入。本程式沒有任何下單功能。

  python collector.py              持續執行：非交易時段休眠，每個交易日自動開始
  python collector.py --one-day    只收今天，收盤或休市就結束（雲端排程使用）
  python collector.py --minutes 1 --allow-stale     收盤後測試用，不檢查時段與資料日期
"""
import argparse
import logging
import os
import queue
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
TPE = timezone(timedelta(hours=8))
ENDPOINT = {'whole': 'getStockInfo.jsp', 'odd': 'getOddInfo.jsp'}
BOOK_COLS = [f'{side}{i}_{f}' for side in ('bid', 'ask') for i in range(1, 6) for f in ('px', 'qty')]
# trial_*：官方網頁沒有公開欄位說明，依欄位行為推定為試算，分析前要再確認
DATA_COLS = BOOK_COLS + ['last_px', 'last_qty', 'cum_qty', 'trial_flag', 'trial_px', 'trial_qty']
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
  exch_date TEXT, exch_time TEXT, {', '.join(c + ' REAL' for c in DATA_COLS)});
CREATE INDEX IF NOT EXISTS ix_snap ON snapshots(code, kind, ts_ms);
CREATE TABLE IF NOT EXISTS polls(
  id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, kind TEXT NOT NULL, ok INTEGER NOT NULL,
  latency_ms INTEGER, n_codes INTEGER, server_time TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
SNAP_SQL = (f"INSERT INTO snapshots(ts_ms, code, kind, exch_date, exch_time, {', '.join(DATA_COLS)}) "
            f"VALUES ({', '.join('?' * (5 + len(DATA_COLS)))})")
POLL_SQL = 'INSERT INTO polls(ts_ms, kind, ok, latency_ms, n_codes, server_time, error) VALUES (?,?,?,?,?,?,?)'
log = logging.getLogger('collector')


def now():
    return datetime.now(TPE)


def number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def parse_row(x):
    """一檔報價轉成 DATA_COLS 順序的值。整股量的單位是張，零股量的單位是股。"""
    values = []
    for px_key, qty_key in (('b', 'g'), ('a', 'f')):
        px = [number(v) for v in (x.get(px_key) or '').split('_')]
        qty = [number(v) for v in (x.get(qty_key) or '').split('_')]
        for i in range(5):
            p = px[i] if i < len(px) else None
            values += [p, qty[i] if p is not None and i < len(qty) else None]
    return tuple(values + [number(x.get(k)) for k in ('z', 'tv', 'v', 'ts', 'pz', 'ps')])


def load_config(path):
    cfg = yaml.safe_load(Path(path).read_text(encoding='utf-8'))
    symbols = [s for s in cfg['symbols'] if s.get('enabled', True)]
    codes = [s['code'] for s in symbols]
    if len(set(codes)) != len(codes):
        raise SystemExit('config.yaml 的股票代號重複')
    limit = cfg['max_symbols']
    if len(symbols) > limit:
        log.warning('啟用 %d 檔，超過上限 %d 檔。以下不會收集：%s', len(symbols), limit, '、'.join(codes[limit:]))
        symbols = symbols[:limit]
    return cfg, symbols


class Writer(threading.Thread):
    """獨立寫入執行緒，批次寫入，不拖慢抓報價。"""

    def __init__(self, path, meta, flush_seconds):
        super().__init__(name='writer', daemon=True)
        self.path, self.meta, self.flush_seconds = path, meta, flush_seconds
        self.q = queue.Queue()
        self.failed = None
        self.stopping = threading.Event()

    def run(self):
        con = None
        try:
            con = sqlite3.connect(self.path, timeout=30)
            con.execute('PRAGMA journal_mode=WAL')
            con.executescript(SCHEMA)
            con.executemany('INSERT OR REPLACE INTO meta VALUES (?,?)', self.meta.items())
            con.commit()
            while True:
                done = self.stopping.wait(self.flush_seconds)
                batch = []
                while True:
                    try:
                        batch.append(self.q.get_nowait())
                    except queue.Empty:
                        break
                if batch:
                    self.write(con, batch)
                if done:
                    break
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        except Exception as e:
            self.failed = e
            log.exception('寫入執行緒停止')
        finally:
            if con:
                con.close()

    def write(self, con, batch):
        for attempt in range(1, 6):
            try:
                with con:
                    con.executemany(POLL_SQL, [r for k, r in batch if k == 'poll'])
                    con.executemany(SNAP_SQL, [r for k, r in batch if k == 'snap'])
                return
            except sqlite3.OperationalError as e:
                log.warning('寫入失敗（第 %d 次）：%s', attempt, e)
                time.sleep(attempt)
        raise RuntimeError('連續 5 次寫入失敗')

    def close(self):
        self.stopping.set()
        self.join()


class Feed:
    def __init__(self, cfg, symbols):
        c = cfg['collector']
        self.base, self.timeout = c['base_url'].rstrip('/'), c['timeout_seconds']
        self.codes = [s['code'] for s in symbols]
        self.ex_ch = '|'.join(f"{s.get('market', 'tse')}_{s['code']}.tw" for s in symbols)
        self.reconnect()

    def reconnect(self):
        self.session = requests.Session()
        self.session.headers['User-Agent'] = 'Mozilla/5.0'

    def fetch(self, kind):
        r = self.session.get(f'{self.base}/{ENDPOINT[kind]}', timeout=self.timeout,
                             params={'ex_ch': self.ex_ch, 'json': 1, 'delay': 0})
        r.raise_for_status()
        data = r.json()
        rows = {x['c']: x for x in data.get('msgArray') or [] if x.get('c') in self.codes}
        if not rows:
            raise ValueError(f"沒有報價，rtcode={data.get('rtcode')} {data.get('rtmessage')}")
        q = data.get('queryTime') or {}
        return rows, f"{q.get('sysDate', '')} {q.get('sysTime', '')}".strip()


def at(day, hhmm):
    h, m = map(int, hhmm.split(':'))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def wait_until(target):
    log.info('休眠到 %s', target.strftime('%Y-%m-%d %H:%M:%S'))
    while (left := (target - now()).total_seconds()) > 0:
        time.sleep(min(left, 30))


def collect(cfg, symbols, path, end, allow_stale=False):
    """收集到 end 為止。回傳 'closed'（正常結束）或 'holiday'（休市）。"""
    c = cfg['collector']
    today = now().strftime('%Y%m%d')
    holiday_at = at(now(), c['holiday_check'])
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = Writer(path, {
        'started': now().isoformat(timespec='seconds'), 'codes': ','.join(s['code'] for s in symbols),
        'interval_seconds': str(c['interval_seconds']), 'qty_unit': 'whole=張, odd=股',
        'run_id': os.environ.get('GITHUB_RUN_ID', 'local')}, c['flush_seconds'])
    writer.start()
    feed = Feed(cfg, symbols)
    last, missing, errors, seen_today, result = {}, set(), 0, allow_stale, 'closed'
    log.info('開始收集 %d 檔，寫入 %s', len(symbols), path)
    tick = time.monotonic()
    try:
        while now() < end:
            if writer.failed:
                raise RuntimeError(f'寫入執行緒已停止：{writer.failed}')
            failed = False
            for kind in ENDPOINT:
                t0, ts_ms = time.monotonic(), int(time.time() * 1000)
                try:
                    rows, server_time = feed.fetch(kind)
                except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
                    failed = True
                    writer.q.put(('poll', (ts_ms, kind, 0, int((time.monotonic() - t0) * 1000), 0, None,
                                           f'{type(e).__name__}: {e}'[:300])))
                    log.warning('%s 抓取失敗：%s', kind, f'{type(e).__name__}: {e}'[:200])
                    continue
                latency = int((time.monotonic() - t0) * 1000)
                # 用收到回應的時間當快照時間：在這之前我們還看不到這筆報價
                ts_ms = int(time.time() * 1000)
                writer.q.put(('poll', (ts_ms, kind, 1, latency, len(rows), server_time, None)))
                for code in feed.codes:
                    if code not in rows:
                        if (kind, code) not in missing:
                            missing.add((kind, code))
                            log.warning('%s %s 沒有報價', kind, code)
                        continue
                    missing.discard((kind, code))
                    x = rows[code]
                    if x.get('d') == today:
                        seen_today = True
                    elif not allow_stale:
                        continue            # 前一交易日的舊資料，不寫入
                    values = parse_row(x)
                    if last.get((kind, code)) != values:
                        last[kind, code] = values
                        writer.q.put(('snap', (ts_ms, code, kind, x.get('d'), x.get('t')) + values))
            # 要抓得到報價才能判定休市，連不上時繼續重試
            if not failed and not seen_today and now() >= holiday_at:
                log.info('到 %s 仍沒有當天報價，判定休市', c['holiday_check'])
                result = 'holiday'
                break
            if failed:
                errors += 1
                wait = min(c['interval_seconds'] * 2 ** min(errors - 1, 6), c['max_backoff_seconds'])
                feed.reconnect()
                if errors > 1:
                    log.warning('連續失敗 %d 次，%d 秒後重新連線', errors, wait)
            else:
                if errors:
                    log.info('已恢復，先前連續失敗 %d 次', errors)
                errors, wait = 0, c['interval_seconds']
            tick = max(tick + wait, time.monotonic())
            time.sleep(max(0, min(tick - time.monotonic(), (end - now()).total_seconds())))
    finally:
        writer.close()
    if writer.failed:
        raise RuntimeError(f'資料沒有完整寫入：{writer.failed}')
    log.info('結束：%s', {'closed': '已到收集結束時間', 'holiday': '休市'}[result])
    return result


def db_path(out, day):
    return Path(out) / f"oddlot_{day:%Y%m%d}_{os.environ.get('GITHUB_RUN_ID', 'local')}.db"


def main():
    ap = argparse.ArgumentParser(description='整股與盤中零股五檔收集')
    ap.add_argument('--config', default=ROOT / 'config.yaml')
    ap.add_argument('--out', default=ROOT / 'data')
    ap.add_argument('--one-day', action='store_true', help='只收今天就結束')
    ap.add_argument('--max-minutes', type=float, help='程式最多執行幾分鐘（雲端有 6 小時上限）')
    ap.add_argument('--minutes', type=float, help='測試用：立刻收集幾分鐘，不管交易時段')
    ap.add_argument('--allow-stale', action='store_true', help='測試用：接受非當天的報價')
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding='utf-8')
    Path(args.out).mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', handlers=[
        logging.StreamHandler(sys.stdout), logging.FileHandler(Path(args.out) / 'collector.log', encoding='utf-8')])
    logging.Formatter.converter = lambda *a: now().timetuple()
    cfg, symbols = load_config(args.config)
    c = cfg['collector']
    hard_stop = now() + timedelta(minutes=args.max_minutes) if args.max_minutes else None

    if args.minutes:
        collect(cfg, symbols, db_path(args.out, now()), now() + timedelta(minutes=args.minutes), args.allow_stale)
        return
    while True:
        day = now()
        start, end = at(day, c['start']), at(day, c['end'])
        if hard_stop and hard_stop < end:
            log.warning('執行時間上限是 %s，早於收集結束時間，會漏掉尾盤', hard_stop.strftime('%H:%M:%S'))
            end = hard_stop
        if day.weekday() < 5 and day < end:
            if day < start:
                wait_until(start)
            else:
                log.warning('啟動時間晚於 %s，開盤到現在的資料沒有收到', c['start'])
            collect(cfg, symbols, db_path(args.out, day), end, args.allow_stale)
        else:
            log.info('今天不是交易日，或已過收集時段')
        if args.one_day:
            return
        wait_until(at(day + timedelta(days=1), c['start']) - timedelta(minutes=1))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        log.info('手動停止')
