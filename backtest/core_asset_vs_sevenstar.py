#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产投票轮动 vs 七星172 vs 七星QMT — 同区间同口径对比

统一口径:
  * 初始资金 ¥1,000,000
  * 佣金 万2 双边 (最低5元)
  * 七星侧关闭滑点 (七星引擎本身不含滑点), 核心资产侧同时给出含滑点/不含滑点两版
  * 全部使用前复权数据 (已由 fix_etf_qfq.py 修复)

用法:
    python backtest/core_asset_vs_sevenstar.py --start 2021-12-15 --end 2026-12-15
"""
import sys, io, json, argparse
import warnings
from pathlib import Path

warnings.filterwarnings('ignore')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))

import numpy as np
import pandas as pd


def metrics_from_nav(daily_values, cash):
    values = np.array([d['value'] for d in daily_values], dtype=float)
    n = len(values)
    final = values[-1]
    total_ret = final / cash - 1
    cagr = (final / cash) ** (252.0 / n) - 1 if n > 0 else 0
    peak = np.maximum.accumulate(values)
    dd = (peak - values) / peak
    max_dd = float(dd.max())
    dr = np.diff(values) / values[:-1]
    sharpe = float(dr.mean() / dr.std() * np.sqrt(252)) if dr.std() > 0 else 0
    calmar = float(cagr / max_dd) if max_dd > 0 else 0
    dfv = pd.DataFrame(daily_values)
    dfv['date'] = pd.to_datetime(dfv['date'])
    dfv = dfv.set_index('date')
    yearly = {}
    for y, g in dfv.groupby(dfv.index.year):
        prev = dfv[dfv.index < g.index[0]]
        base = prev['value'].iloc[-1] if len(prev) else cash
        yearly[int(y)] = round((g['value'].iloc[-1] / base - 1) * 100, 2)
    return {
        'final_value': round(final, 2),
        'total_return_pct': round(total_ret * 100, 2),
        'cagr_pct': round(cagr * 100, 2),
        'max_drawdown_pct': round(max_dd * 100, 2),
        'sharpe': round(sharpe, 4),
        'calmar': round(calmar, 4),
        'trading_days': n,
        'yearly': yearly,
    }


def run_core_asset(start, end, cash, slippage):
    import core_asset_vote_backtest as M
    import io as _io, contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = M.run_backtest(start, end, cash=cash, slippage=slippage)
    if res is None:
        return None
    m = metrics_from_nav(res['daily_values'], cash)
    m['trades'] = res['total_trades']
    m['win_rate_pct'] = res['win_rate_pct']
    m['nav'] = res['daily_values']
    return m


def run_seven_star(start, end, cash, mode):
    """mode: '172' 或 'qmt'"""
    import strategies.etf.seven_star_base as base_module
    from strategies.etf.seven_star_base import LocalDataSource, SevenStar172Filter

    if mode == 'qmt':
        from reporting.generate_qmt_report import QMT_POOL, QMT_NAMES
        base_module.ETF_POOL = QMT_POOL
        base_module.ETF_NAMES.update(QMT_NAMES)
        params = {
            'lookback_days': 25, 'holdings_num': 1, 'min_money': 5000,
            'enable_profit_protection': True, 'profit_protection_lookback': 1,
            'profit_protection_threshold': 0.05,
            'loss': 0.01, 'min_score_threshold': -999999, 'max_score_threshold': 999999,
            'enable_volume_check': False, 'use_short_momentum_filter': False,
            'enable_premium_filter': True, 'premium_threshold': 0.20,
            'enable_regime_switch': True, 'enable_avoid_a_share': True,
            'enable_intraday_drawdown': True, 'intraday_drawdown_threshold': 0.02,
            'weak_period_ma_lookback': 10, 'weak_period_max_days': 20,
            'enable_hs300_state_machine': False, 'enable_panic_regime': False,
            'enable_no_down_day_buy': False,
        }
    else:
        from strategies.etf.seven_star_172 import DEFAULT_PARAMS
        params = dict(DEFAULT_PARAMS)

    from strategies.etf.seven_star_172 import BacktestEngine172
    ds = LocalDataSource(str(PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'etf'))
    engine = BacktestEngine172(ds, engine_params=params, etf_filter=SevenStar172Filter())
    engine.commission_rate = 0.0002
    import io as _io, contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        res = engine.run(start, end, cash)
    if res is None:
        return None
    m = metrics_from_nav(res['daily_values'], cash)
    m['trades'] = res['total_trades']
    m['win_rate_pct'] = res['win_rate_pct']
    m['nav'] = res['daily_values']
    return m


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2021-12-15')
    ap.add_argument('--end', default='2026-12-15')
    ap.add_argument('--cash', type=float, default=1000000)
    ap.add_argument('--skip-172', action='store_true')
    ap.add_argument('--skip-qmt', action='store_true')
    args = ap.parse_args()

    results = {}
    print('=' * 96)
    print('  核心资产投票 vs 七星172 vs 七星QMT | %s ~ %s | ¥%s | 前复权数据' %
          (args.start, args.end, format(args.cash, ',')))
    print('=' * 96)

    print('\n[1/4] 核心资产投票 (含滑点0.1%单边)...')
    results['核心资产投票(含滑点)'] = run_core_asset(args.start, args.end, args.cash, 0.001)

    print('[2/4] 核心资产投票 (无滑点, 与七星同口径)...')
    results['核心资产投票(无滑点)'] = run_core_asset(args.start, args.end, args.cash, 0.0)

    if not args.skip_172:
        print('[3/4] 七星172 (原版38池/单持/全过滤)...')
        try:
            results['七星172'] = run_seven_star(args.start, args.end, args.cash, '172')
        except Exception as e:
            print('  FAIL: %s' % e)

    if not args.skip_qmt:
        print('[4/4] 七星QMT (50池/单持/精简过滤)...')
        try:
            results['七星QMT'] = run_seven_star(args.start, args.end, args.cash, 'qmt')
        except Exception as e:
            print('  FAIL: %s' % e)

    # 汇总表
    print('\n' + '=' * 96)
    print('  对比汇总 (%s ~ %s)' % (args.start, args.end))
    print('=' * 96)
    hdr = '%-24s %10s %10s %10s %8s %8s %7s %7s' % (
        '策略', '累计收益', '年化CAGR', '最大回撤', '夏普', '卡尔马', '交易', '胜率')
    print(hdr)
    print('-' * 96)
    for name, m in results.items():
        if m is None:
            print('%-24s  (失败)' % name)
            continue
        print('%-24s %+9.2f%% %+9.2f%% %9.2f%% %8.3f %8.3f %7d %6.1f%%' % (
            name, m['total_return_pct'], m['cagr_pct'], m['max_drawdown_pct'],
            m['sharpe'], m['calmar'], m['trades'], m['win_rate_pct']))

    print('\n年度收益对比:')
    years = sorted({y for m in results.values() if m for y in m['yearly']})
    print('%-24s %s' % ('策略', ' '.join('%8d' % y for y in years)))
    for name, m in results.items():
        if m is None:
            continue
        print('%-24s %s' % (name, ' '.join(
            ('%+7.1f%%' % m['yearly'].get(y, 0)).rjust(8) for y in years)))

    # 保存
    out = PROJECT_ROOT / 'backtest' / 'results_core_asset'
    out.mkdir(parents=True, exist_ok=True)
    save = {k: {kk: vv for kk, vv in v.items() if kk != 'nav'} for k, v in results.items() if v}
    fp = out / ('vs_sevenstar_%s_%s.json' % (args.start, args.end))
    with open(fp, 'w', encoding='utf-8') as f:
        json.dump(save, f, ensure_ascii=False, indent=2, default=str)
    print('\n已保存: %s' % fp)


if __name__ == '__main__':
    main()
