"""資料庫工具。

  python dbtool.py pull       從 GitHub 下載新的每日資料並解密（需要已登入的 gh 與 .env 的 DATA_PASSWORD）
  python dbtool.py status     顯示大小、筆數、各檔筆數、最近時間與收集品質
  python dbtool.py pack       把資料庫壓縮並加密成 .db.gz.enc（雲端存檔使用）
"""
import argparse
import gzip
import json
import os
import sqlite3
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from collector import secret

DATA = Path(__file__).resolve().parent / 'data'
REPO = 'labbstw/tw-oddlot-spread'
TPE = timezone(timedelta(hours=8))
MAGIC = b'ODDLOT1\n'


def password():
    value = secret('DATA_PASSWORD')
    if not value:
        sys.exit('找不到 DATA_PASSWORD，請設定環境變數或填進 .env')
    return value.encode()


def cipher(pw, salt):
    return AESGCM(Scrypt(salt=salt, length=32, n=2 ** 15, r=8, p=1).derive(pw))


def encrypt(data, pw):
    salt, nonce = os.urandom(16), os.urandom(12)
    return MAGIC + salt + nonce + cipher(pw, salt).encrypt(nonce, data, MAGIC)


def decrypt(blob, pw):
    n = len(MAGIC)
    if blob[:n] != MAGIC:
        raise ValueError('不是本工具加密的檔案')
    salt, nonce = blob[n:n + 16], blob[n + 16:n + 28]
    return cipher(pw, salt).decrypt(nonce, blob[n + 28:], MAGIC)


def clock(ms):
    return datetime.fromtimestamp(ms / 1000, TPE).strftime('%m-%d %H:%M:%S') if ms else '-'


def databases():
    return sorted([*DATA.glob('oddlot_*.db'), *DATA.glob('test_*.db')])


def is_fugle(con):
    try:
        return con.execute("SELECT value FROM meta WHERE key = 'source'").fetchone() == ('fugle',)
    except sqlite3.OperationalError:
        return False


def median(values):
    values = list(values)
    return statistics.median(values) if values else None


def show(value, digits=1):
    return '-' if value is None else f'{value:.{digits}f}'


def status(args):
    days, codes, old = [], {}, []
    for f in databases():
        con = sqlite3.connect(f)
        if not is_fugle(con):
            old.append(f.name)
            con.close()
            continue
        snaps = con.execute('SELECT COUNT(*) FROM snapshots').fetchone()[0]
        polls, bad, stale, limited, first, last = con.execute(
            'SELECT COUNT(*), SUM(ok = 0), SUM(stale), SUM(status = 429), MIN(ts_ms), MAX(ts_ms) FROM polls').fetchone()
        gaps = []
        for code, in con.execute('SELECT DISTINCT code FROM polls').fetchall():
            item = codes.setdefault(code, {'whole': 0, 'odd': 0, 'bad': 0, 'last': 0, 'pair': []})
            for kind, n, ts in con.execute('SELECT kind, COUNT(*), MAX(ts_ms) FROM snapshots WHERE code = ? GROUP BY 1',
                                           (code,)):
                item[kind] += n
                item['last'] = max(item['last'], ts)
            item['bad'] += con.execute('SELECT COUNT(*) FROM polls WHERE ok = 0 AND code = ?', (code,)).fetchone()[0]
            got = {k: dict(con.execute('SELECT round, ts_ms FROM polls WHERE ok = 1 AND code = ? AND kind = ?', (code, k)))
                   for k in ('whole', 'odd')}
            item['pair'] += [(got['odd'][r] - ts) / 1000 for r, ts in got['whole'].items() if r in got['odd']]
            ts = sorted(got['odd'].values())
            gaps += [(b - a) / 1000 for a, b in zip(ts, ts[1:])]
        con.close()
        days.append(f'| {f.name} | {f.stat().st_size / 1e6:.1f} | {snaps:,} | {polls:,} | {bad or 0} | {limited or 0} | '
                    f'{stale or 0} | {clock(first)} | {clock(last)} | {show(median(gaps))} 秒 | {show(max(gaps, default=None))} 秒 |')
    if days:
        print(f'富果資料 {len(days)} 個檔案\n')
        print('| 檔案 | MB | 快照 | 查詢次數 | 失敗 | 超過次數 | 丟棄舊報價 | 開始 | 結束 | 一輪間隔 | 最大間隔 |\n' + '|---' * 11 + '|')
        print('\n'.join(days[-args.days:]))
        print('\n| 代號 | 整股筆數 | 零股筆數 | 查詢失敗 | 整股零股相差 | 最近一筆 |\n' + '|---' * 6 + '|')
        for code, i in sorted(codes.items()):
            print(f"| {code} | {i['whole']:,} | {i['odd']:,} | {i['bad']} | {show(median(i['pair']), 2)} 秒 | {clock(i['last'])} |")
    else:
        print('還沒有富果的資料。')
    if old:
        print(f"\n另有 {len(old)} 個證交所來源的舊檔，報價延遲太久，不納入分析：{'、'.join(old)}")


def pack(args):
    pw = password()
    for f in databases():
        tmp, out = f.with_suffix('.tmp'), f.with_name(f.name + '.gz.enc')
        src, dst = sqlite3.connect(f), sqlite3.connect(tmp)
        src.backup(dst)          # 收集中也能取得一致的副本
        dst.close()
        src.close()
        out.write_bytes(encrypt(gzip.compress(tmp.read_bytes()), pw))
        tmp.unlink()
        print(out)


def pull(args):
    pw = password()
    DATA.mkdir(exist_ok=True)
    seen_file = DATA / 'assets.json'
    seen = json.loads(seen_file.read_text()) if seen_file.exists() else {}
    r = subprocess.run(['gh', 'release', 'view', 'data', '-R', REPO, '--json', 'assets'],
                       capture_output=True, text=True, encoding='utf-8')
    if r.returncode:
        sys.exit(f'讀取雲端清單失敗：{r.stderr.strip()}')
    fresh = [a for a in json.loads(r.stdout)['assets']
             if a['name'].endswith('.db.gz.enc') and seen.get(a['name']) != a['updatedAt']]
    for a in fresh:
        enc = DATA / a['name']
        subprocess.run(['gh', 'release', 'download', 'data', '-R', REPO, '-p', a['name'], '-D', str(DATA), '--clobber'],
                       check=True)
        try:
            data = gzip.decompress(decrypt(enc.read_bytes(), pw))
        except InvalidTag:
            sys.exit(f"{a['name']} 解密失敗：.env 的 DATA_PASSWORD 和 GitHub Secrets 的不一樣，或檔案損壞")
        finally:
            enc.unlink()
        name = a['name'][:-len('.gz.enc')]
        tmp = DATA / (name + '.part')
        tmp.write_bytes(data)
        tmp.replace(DATA / name)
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
