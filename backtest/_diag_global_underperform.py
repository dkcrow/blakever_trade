#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断: 核心资产投票在美股/港股为何落后七星"""
import sys, json
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backtest'))
from core_asset_vs_global_backtest import (
    load_panel, load_hstech, rank_core, rank_sevenstar, SEVENSTAR_CFG,
    US_POOL, HK_POOL, WINDOW_SET, TOPK, MIN_PASS, SCORE_CAP, MAX_WIN,
)
from core_asset_vote_backtest import mom_score

for market, pool in [('us', US_POOL), ('hk', HK_POOL)]:
    open_df, close_df, pool = load_panel(market)
    hstech = load_hstech() if market == 'hk' else None
    start, end = '2023-12-15', '2026-12-15'
    dates = close_df.index[(close_df.index >= pd.Timestamp(start)) & (close_df.index <= pd.Timestamp(end))]

    core_qual_counts = []
    ss_qual_counts = []
    empty_core = 0
    for d in dates:
        hist = close_df.loc[close_df.index < d]
        today = {c: float(close_df.at[d, c]) for c in pool
                 if c in close_df.columns and d in close_df.index and np.isfinite(close_df.at[d, c]) and close_df.at[d, c] > 0}
        q_core = rank_core(hist, today)
        core_qual_counts.append(len(q_core))
        if not q_core:
            empty_core += 1
        cfg = SEVENSTAR_CFG[market]
        q_ss, panic = rank_sevenstar(hist, today, cfg, d, hstech)
        ss_qual_counts.append(len(q_ss))

    print('\n' + '=' * 70)
    print('  %s 池 诊断 (%s ~ %s, %d只, %d交易日)' % (market, start, end, len(pool), len(dates)))
    print('=' * 70)
    ca = np.array(core_qual_counts)
    sa = np.array(ss_qual_counts)
    print('核心资产达标数: 均值%.2f 中位%.0f max%d | 0只(空仓)%d天(%.1f%%) | >=2只%d天(%.1f%%)'
          % (ca.mean(), np.median(ca), ca.max(), empty_core,
             empty_core / len(dates) * 100, (ca >= 2).sum(), (ca >= 2).sum() / len(dates) * 100))
    print('七星合格数:    均值%.2f 中位%.0f max%d | 0只(空仓)%d天(%.1f%%) | >=5只%d天(%.1f%%)'
          % (sa.mean(), np.median(sa), sa.max(), (sa == 0).sum(),
             (sa == 0).sum() / len(dates) * 100, (sa >= 5).sum(), (sa >= 5).sum() / len(dates) * 100))

    # 达标数分布
    vals, cnts = np.unique(ca, return_counts=True)
    print('核心资产达标分布:', {int(v): int(c) for v, c in zip(vals, cnts)})

    # SCORE_CAP=5过滤影响: 统计个股mom得分分布
    d0 = dates[len(dates) // 2]
    hist = close_df.loc[close_df.index < d0]
    over_cap = 0
    valid = 0
    score_samples = []
    for c in pool:
        s = hist[c].dropna()
        if len(s) < MAX_WIN:
            continue
        tp = float(close_df.at[d0, c]) if np.isfinite(close_df.at[d0, c]) else None
        if tp is None or tp <= 0:
            continue
        prices = np.append(s.values[-MAX_WIN:], tp)
        sc = mom_score(prices, 25)
        if sc is not None:
            valid += 1
            score_samples.append(sc)
            if sc > SCORE_CAP:
                over_cap += 1
    print('样本日%s mom25得分: 有效%d只, >SCORE_CAP(5.0) %d只(%.1f%%), 中位%.2f max%.2f'
          % (str(d0.date()), valid, over_cap, over_cap / max(valid, 1) * 100,
             np.median(score_samples), np.max(score_samples)))
