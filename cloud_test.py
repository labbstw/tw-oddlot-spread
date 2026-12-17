"""雲端連線測試：每 5 秒抓一次證交所公開的整股與零股五檔，統計成功率。只讀報價，不登入、不下單。"""
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import requests

CODES = ['0050', '0056', '00878', '2881', '2882', '2891', '2886', '2882B', '2881B', '2891B']
EX_CH = '|'.join(f'tse_{c}.tw' for c in CODES)
URLS = {
    'whole': 'https://mis.twse.com.tw/stock/api/getStockInfo.jsp',
    'odd': 'https://mis.twse.com.tw/stock/api/getOddInfo.jsp',
}
TPE = timezone(timedelta(hours=8))
INTERVAL = 5


def levels(text):
    return [x for x in (text or '').split('_') if x and x != '-']


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    minutes = float(os.environ.get('MINUTES') or 5)
    session = requests.Session()
    session.headers['User-Agent'] = 'Mozilla/5.0'
    results, latency = defaultdict(Counter), defaultdict(list)
    last, samples, book_changes = {}, {}, Counter()
    started = datetime.now(TPE)
    end = time.monotonic() + minutes * 60
    tick = time.monotonic()
    while time.monotonic() < end:
        for kind, url in URLS.items():
            t0 = time.monotonic()
            try:
                r = session.get(url, params={'ex_ch': EX_CH, 'json': 1, 'delay': 0}, timeout=10)
                latency[kind].append(time.monotonic() - t0)
                if r.status_code != 200:
                    results[kind][f'HTTP {r.status_code}'] += 1
                    continue
                rows = {x['c']: x for x in r.json().get('msgArray', []) if x.get('c')}
            except (requests.RequestException, ValueError) as e:
                results[kind][type(e).__name__] += 1
                continue
            got = [c for c in CODES if c in rows]
            results[kind]['成功，10 檔齊全' if len(got) == len(CODES) else f'只有 {len(got)} 檔'] += 1
            for c in got:
                x = rows[c]
                book = tuple(x.get(k) for k in 'abfg')
                if (kind, c) in last and last[kind, c] != book:
                    book_changes[kind, c] += 1
                last[kind, c] = book
                samples[kind, c] = x
        tick += INTERVAL
        time.sleep(max(0, tick - time.monotonic()))

    lines = ['# 雲端連線測試', '',
             f'台灣時間 {started:%Y-%m-%d %H:%M:%S} 起 {minutes:g} 分鐘，每 {INTERVAL} 秒一次', '',
             '| 類別 | 結果 | 延遲中位數 | 延遲最大 |', '|---|---|---|---|']
    for kind in URLS:
        lat = latency[kind]
        stat = '、'.join(f'{k}：{v} 次' for k, v in results[kind].items())
        lines.append(f'| {kind} | {stat} | ' + (f'{statistics.median(lat):.2f}s | {max(lat):.2f}s |' if lat else '- | - |'))
    lines += ['', '| 代號 | 類別 | 資料時間 | 買檔數 | 賣檔數 | 買一 | 賣一 | 五檔變動次數 |', '|---|---|---|---|---|---|---|---|']
    for c in CODES:
        for kind in URLS:
            x = samples.get((kind, c))
            if not x:
                lines.append(f'| {c} | {kind} | 無資料 | | | | | |')
                continue
            bid, ask = levels(x.get('b')), levels(x.get('a'))
            lines.append(f"| {c} | {kind} | {x.get('d')} {x.get('t')} | {len(bid)} | {len(ask)} | "
                         f"{bid[0] if bid else '-'} | {ask[0] if ask else '-'} | {book_changes[kind, c]} |")
    text = '\n'.join(lines)
    print(text)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(text + '\n')
    with open('sample.json', 'w', encoding='utf-8') as f:
        json.dump({f'{k}_{c}': v for (k, c), v in samples.items()}, f, ensure_ascii=False, indent=1)
    ok = all(results[k]['成功，10 檔齊全'] for k in URLS)
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
