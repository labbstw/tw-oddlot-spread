"""用富果行情 API 記錄整股與盤中零股五檔，五檔或成交有變動才寫入 SQLite。

每檔的整股和零股連續查詢，兩筆相差很短；免費方案每分鐘 60 次，10 檔約 22 秒一輪。
金鑰從環境變數或 .env 的 FUGLE_API_KEY 讀取。本程式只讀報價，沒有任何下單功能。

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
KINDS = {'whole': {}, 'odd': {'type': 'oddlot'}}
BOOK_COLS = [f'{side}{i}_{f}' for side in ('bid', 'ask') for i in range(1, 6) for f in ('px', 'qty')]
DATA_COLS = BOOK_COLS + ['last_px', 'last_qty', 'cum_qty', 'trial_flag', 'trial_px', 'trial_qty', 'halted']
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, round INTEGER NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
  exch_date TEXT, exch_us INTEGER, {', '.join(c + ' REAL' for c in DATA_COLS)});
CREATE INDEX IF NOT EXISTS ix_snap ON snapshots(code, kind, ts_ms);
CREATE TABLE IF NOT EXISTS polls(
  id INTEGER PRIMARY KEY, ts_ms INTEGER NOT NULL, round INTEGER NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL,
  ok INTEGER NOT NULL, status INTEGER, latency_ms INTEGER, exch_us INTEGER, stale INTEGER, error TEXT);
CREATE INDEX IF NOT EXISTS ix_poll ON polls(code, kind, ts_ms);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
SNAP_SQL = (f"INSERT INTO snapshots(ts_ms, round, code, kind, exch_date, exch_us, {', '.join(DATA_COLS)}) "
            f"VALUES ({', '.join('?' * (6 + len(DATA_COLS)))})")
POLL_SQL = ('INSERT INTO polls(ts_ms, round, code, kind, ok, status, latency_ms, exch_us, stale, error) '
            'VALUES (?,?,?,?,?,?,?,?,?,?)')
log = logging.getLogger('collector')


class BadKey(RuntimeError):
    """金鑰無效，重試沒有用。"""


class HttpError(ValueError):
    def __init__(self, status, text):
        super().__init__(f'HTTP {status} {text}')
        self.status = status


def now():
    return datetime.now(TPE)


def secret(name):
    """環境變數優先，其次是專案資料夾的 .env。"""
    if os.environ.get(name, '').strip():
        return os.environ[name].strip()
    env = ROOT / '.env'
    for line in env.read_text(encoding='utf-8-sig').splitlines() if env.exists() else ():
        key, sep, value = line.partition('=')
        if sep and key.strip() == name:
            return value.strip().strip('"\'')
    return ''


def parse_quote(x):
    """一筆報價轉成 DATA_COLS 順序的值。整股量的單位是張，零股量的單位是股。

    最佳一檔價格 0 代表市價委託（富果文件），照原樣記錄，分析時不可當成成交價。
    """
    values = []
    for side in ('bids', 'asks'):
        levels = x.get(side) or []
        for i in range(5):
            level = levels[i] if i < len(levels) else {}
            values += [level.get('price'), level.get('size')]
    trade, trial = x.get('lastTrade') or {}, x.get('lastTrial') or {}
    return tuple(values + [
        trade.get('price'), trade.get('size'), (x.get('total') or {}).get('tradeVolume'), int(bool(x.get('isTrial'))),
        trial.get('price'), trial.get('size'), int(bool((x.get('tradingHalt') or {}).get('isHalted')))])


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
    """富果日內行情查詢，並控制呼叫頻率。"""

    def __init__(self, cfg, symbols):
        c = cfg['collector']
        self.key = secret('FUGLE_API_KEY')
        if not self.key:
            raise SystemExit('找不到 FUGLE_API_KEY，請設定環境變數或填進 .env')
        self.base, self.timeout = c['base_url'].rstrip('/'), c['timeout_seconds']
        self.slot = 60 / c['requests_per_minute']
        self.codes = [s['code'] for s in symbols]
        self.next_at = time.monotonic()
        self.session = None

    def ready_in(self):
        return max(0, self.next_at - time.monotonic())

    def fetch(self, code, kind):
        # 每次呼叫（含重試）都占一格額度，下一檔要等額度補回來才查
        self.next_at = max(self.next_at, time.monotonic()) + self.slot
        if self.session is None:
            self.session = requests.Session()
            self.session.headers['X-API-KEY'] = self.key
        r = self.session.get(f'{self.base}/intraday/quote/{code}', params=KINDS[kind], timeout=self.timeout,
                             allow_redirects=False)      # 不跟隨轉址，避免金鑰送到別的網站
        if r.status_code == 401:
            raise BadKey('富果回應 401：FUGLE_API_KEY 無效')
        if r.status_code != 200:
            raise HttpError(r.status_code, r.text[:100])
        x = r.json()
        if not isinstance(x, dict) or x.get('symbol') != code:
            raise ValueError('回應內容不是這一檔的報價')
        return x


def at(day, hhmm):
    h, m = map(int, hhmm.split(':'))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def wait_until(target):
    log.info('休眠到 %s', target.strftime('%Y-%m-%d %H:%M:%S'))
    while (left := (target - now()).total_seconds()) > 0:
        time.sleep(min(left, 30))


class Collector:
    """一輪依序查每一檔，同一檔的整股和零股連續查。只寫入比上一筆新、而且有變動的報價。"""

    def __init__(self, cfg, symbols, writer, allow_stale):
        self.c, self.writer, self.allow_stale = cfg['collector'], writer, allow_stale
        self.feed = Feed(cfg, symbols)
        self.today = now().strftime('%Y-%m-%d')
        self.last, self.last_us, self.warned = {}, {}, set()
        self.round = self.fails = 0
        self.seen_today = allow_stale
        self.answered = False       # 伺服器有正常回應過，才可以判定休市

    def poll(self, code, kind):
        for attempt in (1, 2):
            t0, ts_ms = time.monotonic(), int(time.time() * 1000)
            try:
                x = self.feed.fetch(code, kind)
                us, stale = self.store(code, kind, x)
            except (requests.RequestException, ValueError, TypeError, AttributeError) as e:
                status, msg = getattr(e, 'status', None), f'{type(e).__name__}: {e}'
                self.record(ts_ms, code, kind, 0, status, t0, None, 0, msg[:300])
                self.failed(code, kind, status, msg)
                if attempt == 1 and status not in (403, 404, 429):
                    self.feed.session = None
                    time.sleep(self.c['retry_delay_seconds'])
                    continue
                return
            self.record(int(time.time() * 1000), code, kind, 1, 200, t0, us, stale, None)
            if self.fails >= 20:
                log.info('已恢復，先前連續失敗 %d 次', self.fails)
            self.fails, self.answered = 0, True
            return

    def record(self, ts_ms, code, kind, ok, status, t0, us, stale, error):
        self.writer.q.put(('poll', (ts_ms, self.round, code, kind, ok, status, int((time.monotonic() - t0) * 1000),
                                    us, stale, error)))

    def failed(self, code, kind, status, msg):
        self.fails += 1
        if status == 404:
            self.answered = True                  # 文件：代號不存在或非交易日
        if status == 429:
            self.feed.next_at = time.monotonic() + self.c['rate_limit_wait_seconds']
        elif self.fails >= 20:                    # 連續失敗 20 次才放慢，偶發失敗照常查
            self.feed.next_at = time.monotonic() + self.c['max_backoff_seconds']
        if status and (code, kind, status) not in self.warned:
            self.warned.add((code, kind, status))
            log.warning('%s %s 失敗：%s', code, kind, msg[:200])
        elif self.fails in (6, 20) or self.fails % 200 == 0:
            log.warning('連續失敗 %d 次：%s', self.fails, msg[:200])

    def store(self, code, kind, x):
        """回傳（交易所更新時間，是否為舊報價）。"""
        values, us, key = parse_quote(x), x.get('lastUpdated'), (code, kind)
        # 用收到回應的時間當快照時間：在這之前我們還看不到這筆報價
        ts_ms = int(time.time() * 1000)
        if x.get('date') == self.today:
            self.seen_today = True
        elif not self.allow_stale:
            return us, 0                          # 前一交易日的資料，不寫入
        if us is not None:
            if us < self.last_us.get(key, 0):
                return us, 1                      # 比已收到的還舊，丟掉
            self.last_us[key] = us
        if self.last.get(key) != values:
            self.last[key] = values
            self.writer.q.put(('snap', (ts_ms, self.round, code, kind, x.get('date'), us) + values))
        return us, 0


def collect(cfg, symbols, path, end, allow_stale=False):
    """收集到 end 為止。回傳 'closed'（正常結束）或 'holiday'（休市）。"""
    c = cfg['collector']
    holiday_at = at(now(), c['holiday_check'])
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = Writer(path, {
        'source': 'fugle', 'started': now().isoformat(timespec='seconds'),
        'codes': ','.join(s['code'] for s in symbols), 'requests_per_minute': str(c['requests_per_minute']),
        'qty_unit': 'whole=張, odd=股', 'run_id': os.environ.get('GITHUB_RUN_ID', 'local')}, c['flush_seconds'])
    col = Collector(cfg, symbols, writer, allow_stale)
    writer.start()
    result = 'closed'
    log.info('開始收集 %d 檔，寫入 %s', len(symbols), path)
    try:
        while now() < end and result == 'closed':
            col.round += 1
            for code in col.feed.codes:
                left = (end - now()).total_seconds()
                time.sleep(max(0, min(col.feed.ready_in(), left)))
                if now() >= end:
                    break
                if writer.failed:
                    raise RuntimeError(f'寫入執行緒已停止：{writer.failed}')
                for kind in KINDS:
                    col.poll(code, kind)
            # 要有正常回應才能判定休市，連不上時繼續重試
            if col.answered and not col.seen_today and now() >= holiday_at:
                log.info('到 %s 仍沒有當天報價，判定休市', c['holiday_check'])
                result = 'holiday'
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


def db_path(out, day, prefix='oddlot'):
    return Path(out) / f"{prefix}_{day:%Y%m%d}_{os.environ.get('GITHUB_RUN_ID', 'local')}.db"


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
        collect(cfg, symbols, db_path(args.out, now(), 'test'), now() + timedelta(minutes=args.minutes), args.allow_stale)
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
    except BadKey as e:
        sys.exit(str(e))
