#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后视镜偏差(池选择偏差)诊断

检验: 38只池是2026年事后选定的, 其中17只在回测起点2019-12-16后才上市。
本脚本做反事实回测: 只用起点时已存在的21只标的重跑, 对比完整38只的表现。
若剔除晚上市标的后表现大幅塌陷 -> 高收益高度依赖事后选池(后视镜)。
"""
import sys, io, json
from pathlib import Path
import warnings
warnings.filterwarnings('ignore')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))

import pandas as pd
import numpy as np
import core_asset_vote_backtest as C

START, END = '2019-12-16', '2026-12-15'
o, c = C.load_matrices(C.RAW_CODES)
start_ts = pd.Timestamp(START)

late = []
early = []
for code in C.RAW_CODES:
    s = c[code].dropna()
    (late if s.index[0] > start_ts else early).append(code)

print('\n起点前已上市: %d只 | 起点后上市: %d只' % (len(early), len(late)))


def metrics(res):
    if res is None:
        return None
    return dict(累计=res['total_return_pct'], 年化=res.get('cagr_pct', 0),
                回撤=res['max_drawdown_pct'], 夏普=res.get('sharpe_ratio', 0),
                交易=res['total_trades'])


def run(pool, tag):
    C.POOL = pool
    res = C.run_backtest(START, END, slippage=0.001, verbose=False)
    m = metrics(res)
    print('\n[%s] 池%d只: 累计%+.2f%% | 年化%.2f%% | 回撤%.2f%% | 夏普%.3f | 交易%d' %
          (tag, len(pool), m['累计'], m['年化'], m['回撤'], m['夏普'], m['交易']))
    return res, m


print('\n' + '=' * 72)
print('反事实回测 A: 完整38只池 (基准)')
print('=' * 72)
res_full, m_full = run(C.RAW_CODES, '完整38只')

print('\n' + '=' * 72)
print('反事实回测 B: 仅起点前已上市的21只 (剔除晚上市, 无后视镜)')
print('=' * 72)
res_early, m_early = run(early, '仅早期21只')

print('\n' + '=' * 72)
print('反事实回测 C: 仅起点后上市的17只 (纯后视镜标的)')
print('=' * 72)
res_late, m_late = run(late, '仅晚期17只')

print('\n' + '=' * 72)
print('汇总对比')
print('=' * 72)
print('%-16s %12s %10s %10s %8s %8s' % ('池', '累计收益%', '年化%', '回撤%', '夏普', '交易'))
for name, m in [('完整38只', m_full), ('仅早期21只', m_early), ('仅晚期17只', m_late)]:
    print('%-16s %+12.2f %10.2f %10.2f %8.3f %8d' %
          (name, m['累计'], m['年化'], m['回撤'], m['夏普'], m['交易']))

print('\n结论提示:')
print('  若"仅早期21只"仍显著为正 -> 策略核心不依赖后视镜选池')
print('  若"仅早期21只"大幅塌陷 -> 高收益高度依赖事后纳入的标的')
