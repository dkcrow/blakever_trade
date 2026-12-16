#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""消融: SCORE_CAP 与 持仓数 对核心资产海外表现的影响"""
import sys
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'backtest'))
import core_asset_vs_global_backtest as G
from core_asset_vote_backtest import mom_score


def rank_core_custom(hist, today, score_cap, pool):
    scores = {}
    for code in pool:
        s = hist[code].dropna()
        if len(s) < G.MAX_WIN:
            continue
        tp = today.get(code)
        if tp is None or not np.isfinite(tp) or tp <= 0:
            continue
        prices = np.append(s.values[-G.MAX_WIN:], tp)
        sw = {}
        for w in G.WINDOW_SET:
            v = mom_score(prices, w)
            if v is not None:
                sw[w] = v
        if sw:
            scores[code] = sw
    vote = {c: 0 for c in scores}
    ssum = {c: 0.0 for c in scores}
    for w in G.WINDOW_SET:
        elig = []
        for c, sw in scores.items():
            if w in sw and 0.0 < sw[w] <= score_cap:
                elig.append((sw[w], c))
                ssum[c] += sw[w]
        elig.sort(key=lambda t: -t[0])
        for rank, (_, c) in enumerate(elig):
            if rank < G.TOPK:
                vote[c] += 1
    qual = [c for c in scores if vote[c] >= G.MIN_PASS]
    qual.sort(key=lambda c: (-vote[c], -ssum[c]))
    return qual


def run(open_df, close_df, pool, start, end, score_cap, target_num):
    dates = close_df.index[(close_df.index >= pd.Timestamp(start)) & (close_df.index <= pd.Timestamp(end))]
    pf = G.Portfolio()
    for d in dates:
        hist = close_df.loc[close_df.index < d]
        today = {c: float(close_df.at[d, c]) for c in pool
                 if c in close_df.columns and d in close_df.index and np.isfinite(close_df.at[d, c]) and close_df.at[d, c] > 0}
        ranked = rank_core_custom(hist, today, score_cap, pool)
        keep = set(ranked[:target_num])
        for code in list(pf.pos.keys()):
            if code not in keep and code in today:
                pf.sell(code, today[code], d)
        held = list(pf.pos.keys())
        slots = target_num - len(held)
        if slots > 0:
            to_buy = [c for c in ranked[:target_num] if c not in held][:slots]
            if to_buy:
                per = min(pf.total / target_num, pf.cash / len(to_buy))
                for c in to_buy:
                    pf.buy(c, per, today[c], d)
        ct = {c: float(close_df.at[d, c]) for c in pool
              if c in close_df.columns and d in close_df.index and np.isfinite(close_df.at[d, c])}
        pf.mark(ct)
        pf.record(d)
    return G.metrics(pf.nav, pf.init)


for market in ['us', 'hk']:
    open_df, close_df, pool = G.load_panel(market)
    print('\n' + '=' * 72)
    print('  %s 核心资产投票消融 (近3年 2023-12-15~2026-12-15)' % market)
    print('  %-28s %10s %9s %9s %8s' % ('配置', '累计%', '年化%', '回撤%', '夏普'))
    print('-' * 68)
    for cap, tn, label in [
        (5.0, 2, '原版 cap=5 双持'),
        (float('inf'), 2, '去掉cap 双持'),
        (5.0, 5, '原版cap 五持'),
        (float('inf'), 5, '去掉cap 五持'),
    ]:
        m = run(open_df, close_df, pool, '2023-12-15', '2026-12-15', cap, tn)
        print('  %-28s %+9.2f %+8.2f %8.2f %8.3f'
              % (label, m['total'], m['cagr'], m['dd'], m['sharpe']))
