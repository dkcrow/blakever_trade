#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断: 核心资产投票策略 持仓数分布 / 数据复权 / 回撤来源"""
import sys, io, json
from pathlib import Path
import warnings
warnings.filterwarnings('ignore')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))

import numpy as np
import pandas as pd
import core_asset_vote_backtest as M

open_df, close_df = M.load_matrices(M.POOL)
print('池加载: %d 只, 日期 %s ~ %s' % (close_df.shape[1], close_df.index[0].date(), close_df.index[-1].date()))

# 1) 数据复权检查: 异常跳空
print('\n=== 异常跳空 (单日 >11%) ===')
for c in close_df.columns:
    r = close_df[c].pct_change()
    ex = r[(r < -0.11) | (r > 0.11)]
    if len(ex):
        print('  %s %s: %s' % (c, M.NAMES.get(c, c), [(str(d.date()), round(v * 100, 1)) for d, v in ex.items()][:5]))

# 2) 逐日重放, 统计真实持仓数
start, end = '2019-12-16', '2026-12-15'
dates = close_df.index
dates = dates[(dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))]
pf = M.SimplePortfolio(1000000, commission_rate=0.0002, slippage=0.001)
records = []
for d in dates:
    d_ts = pd.Timestamp(d)
    hist = close_df.loc[close_df.index < d_ts]
    today = {}
    for c in M.POOL:
        if c in open_df.columns and d_ts in open_df.index:
            v = open_df.at[d_ts, c]
            if np.isfinite(v) and v > 0:
                today[c] = float(v)
    ranked, vote = M.get_rank(hist, today)
    keep_set = set(ranked[:2])
    top_list = ranked[:2]
    for code in list(pf.positions.keys()):
        if code not in keep_set and code in today:
            pf.sell_all(code, today[code], d.date(), reason='x')
    held = list(pf.positions.keys())
    slots = 2 - len(held)
    if slots > 0:
        to_buy = [e for e in top_list if e not in held][:slots]
        if to_buy:
            per_val = min(pf.total_value / 2, pf.cash / len(to_buy))
            for code in to_buy:
                if code in today:
                    pf.buy_to_value(code, per_val, today[code], d.date(), reason='x')
    close_today = {}
    for c in M.POOL:
        if c in close_df.columns and d_ts in close_df.index:
            v = close_df.at[d_ts, c]
            if np.isfinite(v) and v > 0:
                close_today[c] = float(v)
    pf.update_prices(close_today)
    pf.record(d.date())
    records.append({'date': d.date(), 'n_pos': len(pf.positions),
                    'pos': ','.join(M.NAMES.get(c, c) for c in pf.positions),
                    'value': pf.total_value,
                    'n_qualified': len(ranked), 'n_scored': None})

df = pd.DataFrame(records)
print('\n=== 持仓数分布 (%d 交易日) ===' % len(df))
vc = df['n_pos'].value_counts().sort_index()
for k, v in vc.items():
    print('  持仓%d只: %d天 (%.1f%%)' % (k, v, v / len(df) * 100))

print('\n=== 合格标的数分布 ===')
print('  平均合格数: %.2f | 0合格天数: %d (%.1f%%)' %
      (df['n_qualified'].mean(), (df['n_qualified'] == 0).sum(),
       (df['n_qualified'] == 0).sum() / len(df) * 100))

# 3) 回撤定位
vals = df['value'].values
peak = np.maximum.accumulate(vals)
dd = (peak - vals) / peak
i = int(dd.argmax())
j = int(np.argmax(vals[:i + 1]))
print('\n=== 最大回撤 ===')
print('  峰值日 %s 值 %.0f -> 谷底日 %s 值 %.0f, 回撤 %.2f%%' %
      (df['date'].iloc[j], vals[j], df['date'].iloc[i], vals[i], dd[i] * 100))
print('  谷底前后持仓: ')
for k in range(max(0, i - 5), min(len(df), i + 3)):
    print('    %s 持仓%d: %s | 净值%.4f' % (df['date'].iloc[k], df['n_pos'].iloc[k], df['pos'].iloc[k], vals[k] / 1e6))

# 4) 年度
df['date'] = pd.to_datetime(df['date'])
df = df.set_index('date')
print('\n=== 年度收益 / 年度持仓均值 ===')
for y, g in df.groupby(df.index.year):
    prev = df[df.index < g.index[0]]
    base = prev['value'].iloc[-1] if len(prev) else 1e6
    print('  %d: %+.1f%% | 平均持仓%.2f只 | 空仓%.1f%%' %
          (y, (g['value'].iloc[-1] / base - 1) * 100, g['n_pos'].mean(),
           (g['n_pos'] == 0).mean() * 100))

# 5) 现金占比影响: 单持仓 vs 双持仓
print('\n=== 每日现金占比(近似) ===')
print('  平均持仓数: %.2f' % df['n_pos'].mean())
