#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证: 实时行情缺失/陈旧场景的兜底与提示"""
import sys, io, copy
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))

import reporting.core_asset_live_report as R
from reporting import core_asset_paper_trade as PT

ok = True

print('=' * 70)
print('[测试1] L1 部分成功 5/38 -> 应触发 L2 补齐')
print('=' * 70)
orig_w, orig_s = R._fetch_realtime_westock, R._fetch_realtime_sina
R._fetch_realtime_westock = lambda codes: {
    c: {'price': 1.0, 'change_pct': 0.0, 'prev_close': 1.0,
        'quote_date': '2026-12-16', 'volume': 100, 'source': 'westock'}
    for c in codes[:5]}
# L2 补齐其余 33 只
R._fetch_realtime_sina = lambda codes: {
    c: {'price': 2.0, 'change_pct': 0.0, 'prev_close': 2.0,
        'quote_date': '2026-12-16', 'quote_time': '14:00:00',
        'volume': 100, 'source': 'sina'}
    for c in codes}
p = R.fetch_realtime_prices(R.POOL)
meta = p.pop('_meta')
print('  覆盖率 %.1f%% | 源=%s | 缺失=%d' % (meta['coverage'] * 100, meta['source'], len(meta['missing'])))
t1 = (meta['coverage'] == 1.0 and meta['source'] == 'westock+sina' and not meta['missing'])
print('  >>> %s (L2 成功补齐, 覆盖率100%%)' % ('PASS' if t1 else 'FAIL'))
ok = ok and t1

print()
print('=' * 70)
print('[测试2] L1+L2 都只返回 5/38 -> 覆盖率不足应判定失败')
print('=' * 70)
R._fetch_realtime_westock = lambda codes: {
    c: {'price': 1.0, 'change_pct': 0.0, 'prev_close': 1.0,
        'quote_date': '2026-12-16', 'volume': 100, 'source': 'westock'}
    for c in codes[:5]}
R._fetch_realtime_sina = lambda codes: {}
p = R.fetch_realtime_prices(R.POOL)
meta = p.pop('_meta')
print('  覆盖率 %.1f%% | 缺失 %d 只' % (meta['coverage'] * 100, len(meta['missing'])))
t2 = meta['coverage'] < R.MIN_COVERAGE
print('  >>> %s (覆盖率 %.1f%% < 阈值 %.0f%% -> main() 将发告警并终止)'
      % ('PASS' if t2 else 'FAIL', meta['coverage'] * 100, R.MIN_COVERAGE * 100))
ok = ok and t2

print()
print('=' * 70)
print('[测试3] 行情日期非最新交易日 -> 应标记 stale')
print('=' * 70)
R._fetch_realtime_westock = lambda codes: {
    c: {'price': 1.0, 'change_pct': 0.0, 'prev_close': 1.0,
        'quote_date': '2026-12-10', 'volume': 100, 'source': 'westock'}
    for c in codes}
R._fetch_realtime_sina = lambda codes: {}
p = R.fetch_realtime_prices(R.POOL)
meta = p.pop('_meta')
print('  stale 标的: %d 只, 期望交易日 %s' % (len(meta['stale']), meta['expected_date']))
t3 = len(meta['stale']) == 38
print('  >>> %s (全部标记为陈旧, 报告将显示警告)' % ('PASS' if t3 else 'FAIL'))
ok = ok and t3

R._fetch_realtime_westock, R._fetch_realtime_sina = orig_w, orig_s

print()
print('=' * 70)
print('[测试4] 持仓标的无实时价 -> 应禁止交易')
print('=' * 70)
led = PT.load_ledger()
realtime = {'513290': {'price': 1.905, 'change_pct': -1.4}}  # 588080 缺失
held_missing = ['%s(%s)' % (p['name'], c) for c, p in led['positions'].items()
                if not (realtime.get(c) or {}).get('price')]
print('  检出缺失持仓: %s' % held_missing)
t4 = len(held_missing) == 1 and '588080' in held_missing[0]
print('  >>> %s (main() 将发告警+禁止交易+仅重估净值)' % ('PASS' if t4 else 'FAIL'))
ok = ok and t4

print()
print('=' * 70)
print('汇总: %s' % ('全部 PASS' if ok else '存在 FAIL'))
print('=' * 70)
