"""資料庫工具。

  python dbtool.py pull       從 GitHub 下載新的每日資料（需要已登入的 gh）
  python dbtool.py status     顯示大小、筆數、各檔筆數、最近時間與收集品質
  python dbtool.py pack       把資料庫壓縮成 .db.gz（雲端存檔使用）
"""
import argparse
import gzip
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA = Path(__file__).resolve().parent / 'data'
REPO = 'labbstw/tw-oddlot-spread'
TPE = timezone(timedelta(hours=8))


def clock(ms):
    return datetime.fromtimestamp(ms / 1000, TPE).strftime('%m-%d %H:%M:%S') if ms else '-'


def lag_seconds(con):
    """零股快照收到的時間減去證交所資料時間（秒）。"""
    for ts, t in con.execute("SELECT ts_ms, exch_time FROM snapshots WHERE kind = 'odd' AND exch_time LIKE '__:__:__'"):
        d = datetime.fromtimestamp(ts / 1000, TPE)
        h, m, s = map(int, t.split(':'))
        yield (d - d.replace(hour=h, minute=m, second=s, microsecond=0)).total_seconds()


def databases():
    return sorted(DATA.glob('oddlot_*.db'))


def status(args):
    files = databases()
    if not files:
        print('還沒有資料。')
        return
    total, per_code, days = 0, {}, []
    for f in files:
        con = sqlite3.connect(f)
        n = con.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0]
        total += n
        for code, kind, cnt, last in con.execute('SELECT code, kind, COUNT(*), MAX(ts_ms) FROM snapshots GROUP BY 1, 2'):
            item = per_code.setdefault(code, {'whole': 0, 'odd': 0, 'last': 0})
            item[kind] += cnt
            item['last'] = max(item['last'], last)
        ok = [r[0] for r in con.execute("SELECT ts_ms FROM polls WHERE ok = 1 AND kind = 'odd' ORDER BY ts_ms")]
        bad = con.execute('SELECT COUNT(*) FROM polls WHERE ok = 0').fetchone()[0]
        polls = con.execute('SELECT COUNT(*) FROM polls').fetchone()[0]
        gap = max((b - a for a, b in zip(ok, ok[1:])), default=0) / 1000
        try:
            stale = con.execute('SELECT SUM(n_stale) FROM polls').fetchone()[0] or 0
        except sqlite3.OperationalError:
            stale = '-'                  # 2026-12-18 以前的資料沒有這個欄位
        lags = sorted(lag_seconds(con))
        lag = f'{lags[len(lags) // 2]:.0f} 秒' if lags else '-'
        days.append((f.name, f.stat().st_size / 1e6, n, polls, bad, clock(ok[0]) if ok else '-',
                     clock(ok[-1]) if ok else '-', gap, stale, lag))
        con.close()
    print(f'資料庫 {len(files)} 個，共 {sum(d[1] for d in days):.1f} MB，快照 {total:,} 筆\n')
    print('| 檔案 | MB | 快照 | 抓取次數 | 失敗 | 丟棄舊報價 | 開始 | 結束 | 零股最大間隔 | 零股延遲中位數 |\n'
          '|---|---|---|---|---|---|---|---|---|---|')
    for d in days[-args.days:]:
        print(f'| {d[0]} | {d[1]:.1f} | {d[2]:,} | {d[3]:,} | {d[4]} | {d[8]} | {d[5]} | {d[6]} | {d[7]:.1f} 秒 | {d[9]} |')
    print('\n| 代號 | 整股筆數 | 零股筆數 | 最近一筆 |\n|---|---|---|---|')
    for code, item in sorted(per_code.items()):
        print(f"| {code} | {item['whole']:,} | {item['odd']:,} | {clock(item['last'])} |")


def pack(args):
    for f in databases():
        tmp, out = f.with_suffix('.tmp'), f.with_name(f.name + '.gz')
        src, dst = sqlite3.connect(f), sqlite3.connect(tmp)
        src.backup(dst)          # 收集中也能取得一致的副本
        dst.close()
        src.close()
        with open(tmp, 'rb') as a, gzip.open(out, 'wb') as b:
            shutil.copyfileobj(a, b)
        tmp.unlink()
        print(out)


def pull(args):
    DATA.mkdir(exist_ok=True)
    seen_file = DATA / 'assets.json'
    seen = json.loads(seen_file.read_text()) if seen_file.exists() else {}
    r = subprocess.run(['gh', 'release', 'view', 'data', '-R', REPO, '--json', 'assets'],
                       capture_output=True, text=True, encoding='utf-8')
    if r.returncode:
        sys.exit(f'讀取雲端清單失敗：{r.stderr.strip()}')
    fresh = [a for a in json.loads(r.stdout)['assets']
             if a['name'].endswith('.db.gz') and seen.get(a['name']) != a['updatedAt']]
    for a in fresh:
        gz = DATA / a['name']
        subprocess.run(['gh', 'release', 'download', 'data', '-R', REPO, '-p', a['name'], '-D', str(DATA), '--clobber'],
                       check=True)
        tmp = DATA / (a['name'] + '.part')
        with gzip.open(gz, 'rb') as src, open(tmp, 'wb') as dst:
            shutil.copyfileobj(src, dst)
        tmp.replace(DATA / a['name'][:-3])
        gz.unlink()
        seen[a['name']] = a['updatedAt']
        seen_file.write_text(json.dumps(seen, indent=1))
    print(f'下載 {len(fresh)} 個新檔案')


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(description='資料庫工具')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('status')
    p.add_argument('--days', type=int, default=10, help='顯示最近幾個檔案')
    p.set_defaults(func=status)
    sub.add_parser('pack').set_defaults(func=pack)
    sub.add_parser('pull').set_defaults(func=pull)
    args = ap.parse_args()
    args.func(args)
