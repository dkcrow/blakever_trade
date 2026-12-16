#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断: 实时行情缺失/陈旧场景下的实际行为"""
import sys, io
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))

import reporting.core_asset_live_report as R
from reporting import core_asset_paper_trade as PT

print('=' * 70)
print('[场景1] L1 部分成功: 仅返回 5/38')
print('=' * 70)
orig = R._fetch_realtime_westock
R._fetch_realtime_westock = lambda codes: {
    c: {'price': 1.0, 'change_pct': 0.0, 'prev_close': 1.0} for c in codes[:5]}
p = R.fetch_realtime_prices(R.POOL)
print('>>> 返回 %d 只, 判定源=%s' % (len(p), R._realtime_source))
print('>>> 结论: 只要 L1 返回非空就判定成功, 缺失的 %d 只静默丢失' % (38 - len(p)))
print('>>> 不会尝试 L2 补齐, 排名仅用 %d 只计算' % len(p))
R._fetch_realtime_westock = orig

print()
print('=' * 70)
print('[场景2] 持仓标的实时价缺失 -> 估值用旧价')
print('=' * 70)
led = PT.load_ledger()
prices = {'513290': {'price': 1.905, 'change_pct': -1.4}}  # 588080 缺失
PT.mark_to_market(led, prices)
for c, pos in led['positions'].items():
    print('  %s %s last_price=%.4f change_pct=%s (成本%.4f)'
          % (c, pos['name'], pos['last_price'], pos.get('change_pct'), pos['cost_price']))
m = PT.compute_metrics(led)
print('  总资产 %.2f | 持仓市值 %.2f' % (m['total_value'], m['position_value']))
print('>>> 588080 静默沿用旧价, 邮件显示非最新价, 无任何提示')

print()
print('=' * 70)
print('[场景3] 持仓标的实时价缺失 -> 排名跳过 -> 是否误卖')
print('=' * 70)
led2 = PT.load_ledger()
ranked = ['513290', '513310', '512040']   # 588080 因无实时价被跳过排名
vote = {'513290': 7, '513310': 7, '512040': 5}
prices2 = {'513290': {'price': 1.905, 'change_pct': -1.4},
           '513310': {'price': 3.702, 'change_pct': 0.6},
           '512040': {'price': 1.235, 'change_pct': -0.72}}
before = set(led2['positions'].keys())
trades = PT.execute_trades(led2, ranked, vote, prices2, '2026-12-17', 'test', R.NAMES)
after = set(led2['positions'].keys())
print('  交易前持仓: %s' % sorted(before))
print('  交易后持仓: %s' % sorted(after))
print('  成交: %s' % [(t['action'], t['code'], t['reason']) for t in trades])
print('>>> 588080 因无实时价被跳过卖出(有保护), 但也未提示')

print()
print('=' * 70)
print('[场景4] westock quote 的 time 字段精度')
print('=' * 70)
r = R._westock_cmd('quote', 'sh588080')
lines = r.stdout.split('\n')
hdr = [x.strip() for x in lines[1].split('|')[1:-1]]
for line in lines:
    if line.startswith('| sh588080'):
        parts = [x.strip() for x in line.split('|')[1:-1]]
        d = dict(zip(hdr, parts))
        print('  time=%r price=%s prev_close=%s volume=%s'
              % (d.get('time'), d.get('price'), d.get('prev_close'), d.get('volume')))
        break
print('>>> time 字段仅日期无时分秒, 无法用时间戳判断行情新鲜度')
