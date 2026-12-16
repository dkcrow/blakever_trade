#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产投票 美股/港股版 实时行情兜底与守卫测试"""
import sys, io
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'reporting'))
import core_asset_global_report as R


def run(market):
    R.CFG = R.market_config(market)
    codes = R.CFG['pool']
    print('\n=== %s 兜底测试 ===' % R.CFG['label_cn'])

    # 场景1: L1 部分成功(3只), L2 补齐其余 -> 覆盖100%
    p1 = {c: {'price': 1.0, 'quote_date': R._expected_trading_date()} for c in codes[:3]}
    R._fetch_westock = lambda cs: dict(p1)
    R._fetch_sina = lambda cs: {c: {'price': 2.0, 'change_pct': 0.0,
                                    'quote_date': R._expected_trading_date()} for c in cs}
    r = R.fetch_realtime_prices(codes)
    m = r.pop('_meta')
    ok = (m['coverage'] == 1.0 and 'sina' in m['source'])
    print('场景1 L1部分成功补齐: 源=%s 覆盖%.0f%% -> %s'
          % (m['source'], m['coverage']*100, 'PASS' if ok else 'FAIL'))

    # 场景2: L1+L2 都只覆盖3只 -> 覆盖率低
    R._fetch_westock = lambda cs: dict(p1)
    R._fetch_sina = lambda cs: {c: {'price': 2.0} for c in cs[:3]}
    r = R.fetch_realtime_prices(codes)
    m = r.pop('_meta')
    ok = m['coverage'] < R.MIN_COVERAGE
    print('场景2 覆盖率不足: 覆盖%.1f%% -> %s'
          % (m['coverage']*100, 'PASS' if ok else 'FAIL'))

    # 场景3: 持仓标的缺价检出
    full = {c: {'price': 1.0, 'quote_date': R._expected_trading_date()} for c in codes}
    held = list(R.load_ledger()['positions'].keys())
    if held:
        R._fetch_westock = lambda cs: {c: v for c, v in full.items() if c not in held}
        R._fetch_sina = lambda cs: {}
        r = R.fetch_realtime_prices(codes)
        r.pop('_meta')
        missing = [c for c in held if not (r.get(c) or {}).get('price')]
        ok = set(missing) == set(held)
        print('场景3 持仓缺价检出: %s -> %s' % (missing, 'PASS' if ok else 'FAIL'))


if __name__ == '__main__':
    for market in ['us', 'hk']:
        run(market)
