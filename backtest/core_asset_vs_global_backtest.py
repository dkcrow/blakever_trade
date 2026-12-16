#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
核心资产投票 美股版/港股版  vs  七星美股版/港股版  同口径回测对比

公平性设计(关键):
  - 同池: 两策略都用核心资产版的池(美股26只/港股35只) = 七星实盘脚本的池
  - 同数据: 同一份本地CSV(前复权/已同步)
  - 同成本: 统一滑点0.1% + 佣金万2(最低5), 初始100万
  - 同决策价: 统一用收盘价决策+收盘价成交; 核心资产额外附开盘价口径
  - 唯一差异: 选股逻辑
      核心资产 = 7窗口投票(TOPK=4/MIN_PASS=4/SCORE_CAP=5.0) + 双持等权 + 缓冲前2
      七星     = 单窗口25日动量 + 原生持仓数(美股7/港股5) + 港股score>=0.5与恐慌过滤

用法:
  python backtest/core_asset_vs_global_backtest.py --market us
  python backtest/core_asset_vs_global_backtest.py --market hk
"""
import sys, os, math, json, argparse, warnings
from pathlib import Path
from datetime import datetime

import numpy as np
import pandas as pd
warnings.filterwarnings('ignore')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = PROJECT_ROOT / 'backtest' / 'results_core_asset'
OUT_DIR.mkdir(parents=True, exist_ok=True)

# 复用核心资产的动量函数(7窗口投票同款公式)
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))
from core_asset_vote_backtest import mom_score

WINDOW_SET = [22, 23, 24, 25, 26, 27, 28]
TOPK = 4
MIN_PASS = 4
SCORE_CAP = 5.0
MAX_WIN = 28

US_POOL = ('NVDA,AMD,MU,LRCX,LITE,NFLX,GOOGL,NOW,ORCL,SNPS,EOG,NEM,CAT,GE,'
           'AMT,PANW,ZS,NET,IONQ,RKLB,SPCX,COHR,HOOD,WDC,ARM,STX').split(',')
HK_POOL = ('00700,09988,01810,03690,09999,02513,00100,02162,02616,09969,02418,'
           '01357,00981,01347,00522,01093,01177,02338,02038,01378,00388,02388,'
           '02318,00939,02628,03988,09888,02899,03993,02618,01929,01113,06181,'
           '00669,09660').split(',')

# 七星原生配置(权威引擎)
SEVENSTAR_CFG = {
    'us': dict(holdings_num=7, lookback=25, score_threshold=0.0, panic=False),
    'hk': dict(holdings_num=5, lookback=25, score_threshold=0.5, panic=True),
}

PERIODS = [
    ('近1年', '2025-12-15', '2026-12-15'),
    ('近3年', '2023-12-15', '2026-12-15'),
    ('近5年', '2021-12-15', '2026-12-15'),
]


def load_panel(market):
    """返回 (open_df, close_df), index=date, columns=code"""
    if market == 'us':
        pool = US_POOL
        d = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'us'
        fmt = '{code}.csv'
    else:
        pool = HK_POOL
        d = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'hk'
        fmt = 'hk{code}.csv'
    opens, closes = {}, {}
    for c in pool:
        fp = d / fmt.format(code=c)
        if not fp.exists():
            continue
        df = pd.read_csv(fp)
        df.columns = [x.strip().lower() for x in df.columns]
        dc = next((x for x in df.columns if x == 'date'), None)
        if dc is None:
            continue
        df[dc] = pd.to_datetime(df[dc])
        df = df.drop_duplicates(subset=[dc]).set_index(dc).sort_index()
        if 'close' not in df.columns:
            continue
        closes[c] = pd.to_numeric(df['close'], errors='coerce')
        opens[c] = pd.to_numeric(df['open'], errors='coerce') if 'open' in df.columns else closes[c]
    close_df = pd.DataFrame(closes).sort_index()
    open_df = pd.DataFrame(opens).reindex(close_df.index)
    return open_df, close_df, pool


def load_hstech():
    """恒生科技指数收盘(港股恐慌过滤用), 数据边界外forward-fill"""
    fp = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'index' / 'hkHSTECH.csv'
    if not fp.exists():
        return None
    df = pd.read_csv(fp)
    df.columns = [x.strip().lower() for x in df.columns]
    df['date'] = pd.to_datetime(df['date'])
    s = df.set_index('date').sort_index()['close'].astype(float)
    return s


class Portfolio:
    def __init__(self, cash=1e6, slippage=0.001, commission=0.0002, min_comm=5.0):
        self.init = cash
        self.cash = cash
        self.slippage = slippage
        self.commission = commission
        self.min_comm = min_comm
        self.pos = {}          # code -> {shares, cost, last}
        self.trades = []
        self.nav = []

    @property
    def total(self):
        return self.cash + sum(p['shares'] * p['last'] for p in self.pos.values())

    def buy(self, code, target_val, price, date):
        if price <= 0 or target_val <= 0:
            return
        # 整手: 美股/港股按100股, 但个股高价股允许按1股起(用ceil向下取整到1股)
        exec_p = price * (1 + self.slippage)
        budget = min(target_val, self.cash / (1 + self.commission + 1e-9))
        shares = int(budget / exec_p)
        if shares <= 0:
            return
        val = shares * exec_p
        comm = max(val * self.commission, self.min_comm)
        while val + comm > self.cash + 0.01 and shares > 0:
            shares -= 1
            val = shares * exec_p
            comm = max(val * self.commission, self.min_comm)
        if shares <= 0:
            return
        self.cash -= (val + comm)
        self.pos[code] = {'shares': shares, 'cost': exec_p, 'last': price}
        self.trades.append((str(date)[:10], 'BUY', code, round(exec_p, 4), shares))

    def sell(self, code, price, date, reason=''):
        if code not in self.pos or price <= 0:
            return
        p = self.pos.pop(code)
        exec_p = price * (1 - self.slippage)
        val = p['shares'] * exec_p
        comm = max(val * self.commission, self.min_comm)
        self.cash += (val - comm)
        self.trades.append((str(date)[:10], 'SELL', code, round(exec_p, 4), p['shares']))

    def mark(self, price_map):
        for c, p in price_map.items():
            if c in self.pos and np.isfinite(p) and p > 0:
                self.pos[c]['last'] = p

    def record(self, date):
        self.nav.append((str(date)[:10], self.total))


def rank_core(hist, today):
    """核心资产投票: 7窗口投票, 返回达标list(按vote,ssum降序)"""
    scores = {}
    for code in hist.columns:
        s = hist[code].dropna()
        if len(s) < MAX_WIN:
            continue
        tp = today.get(code)
        if tp is None or not np.isfinite(tp) or tp <= 0:
            continue
        prices = np.append(s.values[-MAX_WIN:], tp)
        sw = {}
        for w in WINDOW_SET:
            v = mom_score(prices, w)
            if v is not None:
                sw[w] = v
        if sw:
            scores[code] = sw
    vote = {c: 0 for c in scores}
    ssum = {c: 0.0 for c in scores}
    for w in WINDOW_SET:
        elig = []
        for c, sw in scores.items():
            if w in sw and 0.0 < sw[w] <= SCORE_CAP:
                elig.append((sw[w], c))
                ssum[c] += sw[w]
        elig.sort(key=lambda t: -t[0])
        for rank, (_, c) in enumerate(elig):
            if rank < TOPK:
                vote[c] += 1
    qual = [c for c in scores if vote[c] >= MIN_PASS]
    qual.sort(key=lambda c: (-vote[c], -ssum[c]))
    return qual


def rank_sevenstar(hist, today, cfg, date, hstech):
    """七星: 单窗口25日动量, score降序; 港股含score>=0.5与恐慌过滤"""
    panic = False
    if cfg['panic'] and hstech is not None:
        h = hstech[hstech.index <= date]
        if len(h) >= 25:
            panic = float(h.iloc[-1]) < float(h.iloc[-25:].mean())
    if panic:
        return [], True
    ranked = []
    lb = cfg['lookback']
    for code in hist.columns:
        s = hist[code].dropna()
        if len(s) < lb + 10:
            continue
        tp = today.get(code)
        if tp is None or not np.isfinite(tp) or tp <= 0:
            continue
        scores = mom_score(np.append(s.values[-lb:], tp), lb)
        if scores is None:
            continue
        if scores < cfg['score_threshold']:
            continue
        ranked.append((scores, code))
    ranked.sort(key=lambda t: -t[0])
    return [c for _, c in ranked], panic


def metrics(nav, init):
    if not nav:
        return {}
    v = np.array([x[1] for x in nav], dtype=float)
    n = len(v)
    total = (v[-1] / init - 1) * 100
    cagr = ((v[-1] / init) ** (252.0 / max(n, 1)) - 1) * 100
    pk = np.maximum.accumulate(v)
    dd = ((pk - v) / pk).max() * 100
    rets = np.diff(v) / v[:-1]
    sharpe = rets.mean() / rets.std() * math.sqrt(252) if rets.std() > 0 else 0.0
    calmar = cagr / dd if dd > 0 else 0.0
    return dict(total=total, cagr=cagr, dd=dd, sharpe=sharpe, calmar=calmar, days=n)


def run_strategy(open_df, close_df, pool, start, end, strategy, exec_price='close', hstech=None):
    """strategy: 'core' or 'sevenstar'"""
    dates = close_df.index[(close_df.index >= pd.Timestamp(start)) & (close_df.index <= pd.Timestamp(end))]
    src = close_df if exec_price == 'close' else open_df
    pf = Portfolio()
    cfg = None
    panic_days = 0
    for d in dates:
        hist = close_df.loc[close_df.index < d]
        today = {c: float(src.at[d, c]) for c in pool
                 if c in src.columns and d in src.index and np.isfinite(src.at[d, c]) and src.at[d, c] > 0}
        if strategy == 'core':
            ranked = rank_core(hist, today)
            keep = set(ranked[:2])
            targets = ranked[:2]
        else:
            if cfg is None:
                cfg = SEVENSTAR_CFG['us'] if len(pool) <= 30 else SEVENSTAR_CFG['hk']
            ranked, panic = rank_sevenstar(hist, today, cfg, d, hstech)
            if panic:
                panic_days += 1
            keep = set(ranked[:cfg['holdings_num']])
            targets = ranked[:cfg['holdings_num']]

        # 卖出: 跌出keep
        for code in list(pf.pos.keys()):
            if code not in keep and code in today:
                pf.sell(code, today[code], d)

        # 买入补位
        held = list(pf.pos.keys())
        slots = (2 if strategy == 'core' else cfg['holdings_num']) - len(held)
        if slots > 0:
            to_buy = [c for c in targets if c not in held][:slots]
            if to_buy:
                per = min(pf.total / (2 if strategy == 'core' else cfg['holdings_num']),
                          pf.cash / len(to_buy))
                for c in to_buy:
                    pf.buy(c, per, today[c], d)

        # 收盘价挂市值
        ct = {c: float(close_df.at[d, c]) for c in pool
              if c in close_df.columns and d in close_df.index and np.isfinite(close_df.at[d, c])}
        pf.mark(ct)
        pf.record(d)

    m = metrics(pf.nav, pf.init)
    m['trades'] = len(pf.trades)
    m['panic_days'] = panic_days
    m['final'] = pf.nav[-1][1] if pf.nav else pf.init
    return m, pf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--market', required=True, choices=['us', 'hk'])
    args = ap.parse_args()
    market = args.market
    label = '美股版' if market == 'us' else '港股版'

    print('=' * 78)
    print('  核心资产投票 vs 七星 — %s 同口径回测对比' % label)
    print('=' * 78)
    print('  同池 / 同数据 / 同成本(滑点0.1%+佣金万2) / 收盘价决策成交')
    print('  核心资产: 7窗口投票+双持  |  七星: 25日动量+原生持仓数')

    open_df, close_df, pool = load_panel(market)
    hstech = load_hstech() if market == 'hk' else None
    print('  池: %d只 | 数据区间: %s ~ %s' %
          (len(pool), close_df.index[0].date(), close_df.index[-1].date()))
    if hstech is not None:
        print('  恒生科技指数: %s ~ %s (边界外forward-fill)' %
              (hstech.index[0].date(), hstech.index[-1].date()))

    all_rows = []
    for pname, start, end in PERIODS:
        print('\n' + '-' * 78)
        print('  [%s] %s ~ %s' % (pname, start, end))
        print('  %-22s %11s %9s %9s %8s %8s %7s' %
              ('策略', '累计收益%', '年化%', '最大回撤%', '夏普', '卡尔马', '交易'))
        print('  ' + '-' * 74)
        row = {'period': pname, 'start': start, 'end': end, 'market': market}

        runs = [
            ('核心资产投票(收盘价)', 'core', 'close'),
            ('七星%s(原生)' % label, 'sevenstar', 'close'),
            ('核心资产投票(开盘价)', 'core', 'open'),
        ]
        for disp, strat, ep in runs:
            m, _ = run_strategy(open_df, close_df, pool, start, end, strat, exec_price=ep, hstech=hstech)
            print('  %-22s %+10.2f %+8.2f %8.2f %8.3f %8.3f %7d' %
                  (disp, m['total'], m['cagr'], m['dd'], m['sharpe'], m['calmar'], m['trades']))
            key = {'核心资产投票(收盘价)': 'core_close',
                   '七星%s(原生)' % label: 'sevenstar',
                   '核心资产投票(开盘价)': 'core_open'}[disp]
            row[key] = m
            if key == 'sevenstar' and m.get('panic_days'):
                print('      └ 港股恐慌过滤触发 %d 天(空仓持币)' % m['panic_days'])
        all_rows.append(row)

    out = OUT_DIR / ('vs_sevenstar_%s.json' % market)
    with open(str(out), 'w', encoding='utf-8') as f:
        json.dump(all_rows, f, ensure_ascii=False, indent=2, default=float)
    print('\n结果已保存: %s' % out)
    print('\n口径说明: 七星原生配置 美股持仓7只/无盈利保护/无-score门槛; 港股持仓5只/score>=0.5/恒科恐慌过滤。')
    print('          为公平对比统一了池与成本; 七星官方引擎(独立池/独立成本)的历史数字会有差异。')


if __name__ == '__main__':
    main()
