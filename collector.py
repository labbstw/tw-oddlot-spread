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
  latency_ms INTEGER, n_codes INTEGER, server_time TEXT, n_stale INTEGER, error TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
SNAP_SQL = (f"INSERT INTO snapshots(ts_ms, code, kind, exch_date, exch_time, {', '.join(DATA_COLS)}) "
            f"VALUES ({', '.join('?' * (5 + len(DATA_COLS)))})")
POLL_SQL = ('INSERT INTO polls(ts_ms, kind, ok, latency_ms, n_codes, server_time, n_stale, error) '
            'VALUES (?,?,?,?,?,?,?,?)')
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
        self.sessions = {}

    def reconnect(self, kind):
        self.sessions.pop(kind, None)

    def fetch(self, kind):
        if kind not in self.sessions:
            s = requests.Session()
            s.headers['User-Agent'] = 'Mozilla/5.0'
            self.sessions[kind] = s
        # _ 參數和官方網頁一樣帶毫秒時間，避免拿到快取
        r = self.sessions[kind].get(f'{self.base}/{ENDPOINT[kind]}', timeout=self.timeout, params={
            'ex_ch': self.ex_ch, 'json': 1, 'delay': 0, '_': int(time.time() * 1000)})
        r.raise_for_status()
        try:
            data = r.json()
        except ValueError:
            raise ValueError(f'回應不是 JSON：{r.text[:60]!r}') from None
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


class Collector:
    """一輪抓整股與零股各一次。失敗會在同一輪重試一次，只寫入比上一筆新、而且有變動的報價。"""

    def __init__(self, cfg, symbols, writer, allow_stale):
        self.c, self.writer, self.allow_stale = cfg['collector'], writer, allow_stale
        self.feed = Feed(cfg, symbols)
        self.today = now().strftime('%Y%m%d')
        self.last, self.last_time, self.missing = {}, {}, set()
        self.fail_streak = {k: 0 for k in ENDPOINT}
        self.seen_today = allow_stale

    def poll(self, kind, deadline):
        for attempt in (1, 2):
            t0, ts_ms = time.monotonic(), int(time.time() * 1000)
            try:
                rows, server_time = self.feed.fetch(kind)
            except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
                msg = f'{type(e).__name__}: {e}'
                self.writer.q.put(('poll', (ts_ms, kind, 0, int((time.monotonic() - t0) * 1000), 0, None, 0,
                                            msg[:300])))
                self.feed.reconnect(kind)
                if attempt == 1 and time.monotonic() + self.c['retry_delay_seconds'] + 1 < deadline:
                    time.sleep(self.c['retry_delay_seconds'])
                    continue
                return False, msg
            # 用收到回應的時間當快照時間：在這之前我們還看不到這筆報價
            ts_ms = int(time.time() * 1000)
            stale = self.store(kind, rows, ts_ms)
            self.writer.q.put(('poll', (ts_ms, kind, 1, int((time.monotonic() - t0) * 1000), len(rows),
                                        server_time, stale, None)))
            return True, None

    def store(self, kind, rows, ts_ms):
        stale = 0
        for code in self.feed.codes:
            key = (kind, code)
            if code not in rows:
                if key not in self.missing:
                    self.missing.add(key)
                    log.warning('%s %s 沒有報價', kind, code)
                continue
            self.missing.discard(key)
            x = rows[code]
            if x.get('d') == self.today:
                self.seen_today = True
            elif not self.allow_stale:
                continue                      # 前一交易日的舊資料，不寫入
            stamp = (x.get('d') or '', x.get('t') or '')
            if stamp < self.last_time.get(key, ('', '')):
                stale += 1                    # 比已收到的還舊（網站不同主機的版本不一致），丟掉
                continue
            self.last_time[key] = stamp
            values = parse_row(x)
            if self.last.get(key) != values:
                self.last[key] = values
                self.writer.q.put(('snap', (ts_ms, code, kind, x.get('d'), x.get('t')) + values))
        return stale


def collect(cfg, symbols, path, end, allow_stale=False):
    """收集到 end 為止。回傳 'closed'（正常結束）或 'holiday'（休市）。"""
    c = cfg['collector']
    holiday_at = at(now(), c['holiday_check'])
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = Writer(path, {
        'started': now().isoformat(timespec='seconds'), 'codes': ','.join(s['code'] for s in symbols),
        'interval_seconds': str(c['interval_seconds']), 'qty_unit': 'whole=張, odd=股',
        'run_id': os.environ.get('GITHUB_RUN_ID', 'local')}, c['flush_seconds'])
    writer.start()
    col = Collector(cfg, symbols, writer, allow_stale)
    result = 'closed'
    log.info('開始收集 %d 檔，寫入 %s', len(symbols), path)
    tick = time.monotonic()
    try:
        while now() < end:
            if writer.failed:
                raise RuntimeError(f'寫入執行緒已停止：{writer.failed}')
            deadline = tick + c['interval_seconds']
            all_ok = True
            for kind in ENDPOINT:
                ok, msg = col.poll(kind, deadline)
                all_ok &= ok
                if ok:
                    if col.fail_streak[kind] >= 3:
                        log.info('%s 已恢復，先前連續失敗 %d 輪', kind, col.fail_streak[kind])
                    col.fail_streak[kind] = 0
                else:
                    col.fail_streak[kind] += 1
                    if col.fail_streak[kind] in (3, 12) or col.fail_streak[kind] % 60 == 0:
                        log.warning('%s 連續失敗 %d 輪：%s', kind, col.fail_streak[kind], msg[:200])
            # 要抓得到報價才能判定休市，連不上時繼續重試
            if all_ok and not col.seen_today and now() >= holiday_at:
                log.info('到 %s 仍沒有當天報價，判定休市', c['holiday_check'])
                result = 'holiday'
                break
            # 兩邊都連續失敗 1 分鐘以上才放慢，偶發失敗照常每 5 秒抓
            wait = c['interval_seconds']
            if min(col.fail_streak.values()) >= 12:
                wait = c['max_backoff_seconds']
            tick = max(tick + wait, time.monotonic())
            time.sleep(max(0, min(tick - time.monotonic(), (end - now()).total_seconds())))
    finally:
        writer.close()
    if writer.failed:
        raise RuntimeError(f'資料沒有完整寫入：{writer.failed}')
    log.info('結束：%s', {'closed': '已到收集結束時間', 'holiday': '休市'}[result])
    return result


def plan(at_time, cfg):
    """雲端接力用：('collect', 0) 現在就收；('wait', 秒) 先等再交棒給下一個執行；('done', 0) 不用跑。

    GitHub 排程常延遲好幾個小時，所以前一晚就開始接力等待，每個執行最多等 wait_limit 分鐘就交棒。
    """
    c = cfg['collector']
    handoff = at(at_time, c['handoff'])
    if at_time.weekday() < 5 and handoff <= at_time < at(at_time, c['end']):
        return 'collect', 0
    nxt = handoff if at_time < handoff else handoff + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    left = (nxt - at_time).total_seconds()
    if left > c['relay_max_hours'] * 3600:
        return 'done', 0
    return 'wait', int(min(left, c['wait_limit_minutes'] * 60))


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
    ap.add_argument('--plan', action='store_true', help='雲端接力用：印出 collect、wait 秒數或 done')
    args = ap.parse_args()
    if args.plan:
        mode, seconds = plan(now(), yaml.safe_load(Path(args.config).read_text(encoding='utf-8')))
        print(mode, seconds)
        return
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
