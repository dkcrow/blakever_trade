#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""修复 ETF 日线为前复权 (东方财富 fqt=1)

背景: 现有 data/storage/stock_data/etf/*.csv 来自新浪 API, 为**未复权**数据。
ETF 份额折算(拆分)会造成单日虚假跳空, 例如:
    159967 2020-11-06 单日 -73.0%
    512100 2022-09-05 单日 +176.3%
    511220 2023-01-16 单日 -90.1%
    510210 2021-01-25 单日 -80.0%
    513100 2022-01-14 单日 -80.5%
这些跳空会严重污染动量打分与回撤计算。

本脚本:
  1. 备份原始 CSV 到 data/storage/stock_data/etf_raw_backup/
  2. 从东方财富拉取前复权日线 (fqt=1), 覆盖原文件
  3. 校验: 修复后不应存在 |日收益| > 30% 的跳空 (A股ETF涨跌幅限制10%/20%)

用法:
    python backtest/fix_etf_qfq.py --check-only
    python backtest/fix_etf_qfq.py --pool 172
"""
import sys, io, time, shutil, argparse
import warnings
from pathlib import Path

warnings.filterwarnings('ignore')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import numpy as np
import pandas as pd
import requests

DATA_DIR = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'etf'
BACKUP_DIR = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'etf_raw_backup'

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}

# 38只核心资产池 (聚宽85092)
CORE_POOL = [
    '518880', '159980', '159985', '501018', '161226', '159981',
    '513100', '159509', '513290', '513500', '159529', '513400',
    '513520', '513030', '513080', '513310', '513730',
    '159792', '513130', '513050', '159920', '513690',
    '510300', '510500', '510050', '510210', '159915',
    '588080', '512100', '563360', '563300',
    '512890', '159967', '512040', '159201',
    '511380', '511010', '511220',
]

QMT_EXTRA = [
    '512400', '588200', '588020',
    '515790', '563230', '515880', '512660', '561380', '159667', '159559',
    '159819', '159381', '159732', '159995', '512220', '511880',
]


def secid(code):
    """5开头=沪市(1), 其余=深市(0)"""
    return ('1.' if code.startswith('5') else '0.') + code


def fetch_qfq(code, beg='20050101', end='20261231'):
    url = 'https://push2his.eastmoney.com/api/qt/stock/kline/get'
    params = {
        'secid': secid(code),
        'fields1': 'f1,f2,f3,f4,f5,f6',
        'fields2': 'f51,f52,f53,f54,f55,f56,f57',
        'klt': '101', 'fqt': '1',
        'beg': beg, 'end': end,
    }
    r = requests.get(url, params=params, headers=HEADERS, timeout=25)
    d = r.json()
    data = d.get('data')
    if not data or not data.get('klines'):
        return None, None
    rows = []
    for line in data['klines']:
        p = line.split(',')
        # f51=date f52=open f53=close f54=high f55=low f56=volume f57=amount
        rows.append({
            'date': p[0], 'open': float(p[1]), 'close': float(p[2]),
            'high': float(p[3]), 'low': float(p[4]),
            'volume': int(float(p[5])), 'amount': float(p[6]),
        })
    df = pd.DataFrame(rows)
    df['date'] = pd.to_datetime(df['date'])
    df = df.set_index('date').sort_index()
    return df[['open', 'high', 'low', 'close', 'volume']], data.get('name')


def detect_jumps(df, thr=0.30):
    r = df['close'].pct_change()
    ex = r[(r < -thr) | (r > thr)]
    return [(str(d.date()), round(v * 100, 1)) for d, v in ex.items()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--check-only', action='store_true')
    ap.add_argument('--pool', default='core', choices=['core', 'qmt', 'all'])
    ap.add_argument('--thr', type=float, default=0.30)
    args = ap.parse_args()

    codes = list(CORE_POOL)
    if args.pool in ('qmt', 'all'):
        codes += [c for c in QMT_EXTRA if c not in codes]

    print('=== ETF 前复权检查 (%d只) ===' % len(codes))
    print('阈值: |日收益| > %.0f%% 视为未复权跳空\n' % (args.thr * 100))

    bad = []
    for c in codes:
        fp = DATA_DIR / ('%s.csv' % c)
        if not fp.exists():
            print('  %s MISSING' % c)
            continue
        df = pd.read_csv(fp, parse_dates=['date']).set_index('date').sort_index()
        j = detect_jumps(df, args.thr)
        if j:
            bad.append(c)
            print('  %s: %d处跳空 %s' % (c, len(j), j[:4]))

    print('\n未复权ETF: %d/%d' % (len(bad), len(codes)))
    if args.check_only or not bad:
        return

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    print('\n开始修复 (备份 -> %s)' % BACKUP_DIR)
    ok, fail = 0, 0
    for i, c in enumerate(bad):
        fp = DATA_DIR / ('%s.csv' % c)
        bk = BACKUP_DIR / ('%s.csv' % c)
        if not bk.exists():
            shutil.copy2(fp, bk)
        try:
            df, name = fetch_qfq(c)
            if df is None or len(df) < 100:
                print('  [%d/%d] %s FAIL: 无数据' % (i + 1, len(bad), c))
                fail += 1
                continue
            j = detect_jumps(df, args.thr)
            df.reset_index().to_csv(fp, index=False)
            print('  [%d/%d] %s %s: %d行 %s~%s 跳空%d处' %
                  (i + 1, len(bad), c, name or '', len(df),
                   df.index[0].date(), df.index[-1].date(), len(j)))
            ok += 1
        except Exception as e:
            print('  [%d/%d] %s FAIL: %s' % (i + 1, len(bad), c, e))
            fail += 1
        time.sleep(0.35)

    print('\n修复完成: 成功%d 失败%d' % (ok, fail))


if __name__ == '__main__':
    main()
