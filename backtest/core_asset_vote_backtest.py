#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产多窗口投票轮动 (聚宽 post/85092 金聂政) — 本地回测移植版

原策略要点 (严格对齐):
  * 固定窗口集 WINDOW_SET=[22,23,24,25,26,27,28]
  * 每窗口只用原版单腿动量分 MOM(w): 近 w+1 个点(含当日价) 的
    线性加权(1->2) log 最小二乘回归, score = 年化斜率(e^(slope*250)-1) x 加权R2
  * 窗口内仅 0 < final <= SCORE_CAP(5.0) 的标的"合格", 合格者按 final 降序
    前 TOPK=4 名各得 1 票
  * 跨窗口票数相加, vote >= MIN_PASS(=len//2+1=4) 才可买入
  * 排序: vote 降序, 并列按各窗口 final 之和(ssum)降序
  * 持仓 target_num=2 等权, 缓冲 buf_rank=2 (跌出前2才卖)
  * 可空仓 (无合格标的时持币, 不买防御ETF)
  * 成本: 单边滑点 0.1% (FixedSlippage 0.001), 佣金万2 双边, 最低 5 元
  * 调度: run_daily(trade, '9:30') -> 决策用"截至前一日的历史收盘 + 当日开盘价",
    成交价亦为当日开盘价 (含滑点)

与聚宽原版的唯一差异: 本地无 9:30 实时价, 以当日 open 近似 last_price。

用法:
    python backtest/core_asset_vote_backtest.py --start 2019-12-16 --end 2026-12-15
    python backtest/core_asset_vote_backtest.py --start 2021-12-15 --end 2026-12-15 --no-slippage
"""
import sys, os, io, json, math, argparse
import warnings
from pathlib import Path

warnings.filterwarnings('ignore')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import numpy as np
import pandas as pd

DATA_DIR = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'etf'
INDEX_DIR = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'index'
RESULTS_DIR = PROJECT_ROOT / 'backtest' / 'results_core_asset'
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

# ================================================================
# ETF池 (聚宽原版 38 只, 与七星172池一致)
# ================================================================
RAW_CODES = [
    # 大宗商品 6
    '518880', '159980', '159985', '501018', '161226', '159981',
    # 国际 11
    '513100', '159509', '513290', '513500', '159529', '513400',
    '513520', '513030', '513080', '513310', '513730',
    # 香港 5
    '159792', '513130', '513050', '159920', '513690',
    # 指数 9
    '510300', '510500', '510050', '510210', '159915',
    '588080', '512100', '563360', '563300',
    # 风格 4
    '512890', '159967', '512040', '159201',
    # 债券 3
    '511380', '511010', '511220',
]

# 聚宽代码 -> 本地CSV文件名 (纯数字)
POOL = RAW_CODES

NAMES = {
    '518880': '黄金ETF', '159980': '有色ETF', '159985': '豆粕ETF',
    '501018': '南方原油', '161226': '白银LOF', '159981': '能源化工ETF',
    '513100': '纳指ETF', '159509': '纳指科技ETF', '513290': '纳指生物ETF',
    '513500': '标普500ETF', '159529': '标普消费ETF', '513400': '道琼斯ETF',
    '513520': '日经225ETF', '513030': '德国30ETF', '513080': '法国ETF',
    '513310': '中韩半导体ETF', '513730': '东南亚ETF',
    '159792': '港股互联ETF', '513130': '恒生科技ETF', '513050': '中概互联网ETF',
    '159920': '恒生ETF', '513690': '港股红利ETF',
    '510300': '沪深300ETF', '510500': '中证500ETF', '510050': '上证50ETF',
    '510210': '上证ETF', '159915': '创业板ETF', '588080': '科创50ETF',
    '512100': '中证1000ETF', '563360': 'A500ETF', '563300': '中证2000ETF',
    '512890': '红利低波ETF', '159967': '创业板成长ETF', '512040': '价值ETF',
    '159201': '自由现金流ETF',
    '511380': '可转债ETF', '511010': '国债ETF', '511220': '城投债ETF',
}

# ================================================================
# 策略参数 (与聚宽原版一致)
# ================================================================
WINDOW_SET = [22, 23, 24, 25, 26, 27, 28]
TOPK = 4
MIN_PASS = len(WINDOW_SET) // 2 + 1          # 7//2+1 = 4
SCORE_CAP = 5.0
MAX_WIN = max(WINDOW_SET)                    # 28


# ================================================================
# 动量打分 (逐行对齐原版 mom_score)
# ================================================================
def mom_score(prices, m_days):
    """近 m_days 日收盘 + 当日价 -> 线性加权(1->2) log 回归 MOM 分"""
    n = m_days + 1
    if m_days < 1 or len(prices) < n:
        return None
    seg = np.asarray(prices[-n:], dtype=float)
    if np.any(seg <= 0) or np.any(np.isnan(seg)):
        return None
    y = np.log(seg)
    x = np.arange(n, dtype=float)
    wts = 1.0 + x / (n - 1)                   # 等价 linspace(1, 2, n)
    sw = wts.sum()
    sx = (wts * x).sum()
    sy = (wts * y).sum()
    sxx = (wts * x * x).sum()
    sxy = (wts * x * y).sum()
    denom = sw * sxx - sx * sx
    if abs(denom) < 1e-12:
        return None
    slope = (sw * sxy - sx * sy) / denom
    intercept = (sxx * sy - sx * sxy) / denom
    ybar = sy / sw
    rss = (wts * (y - (slope * x + intercept)) ** 2).sum()
    tss = (wts * (y - ybar) ** 2).sum()
    r2 = 1.0 - rss / tss if tss > 1e-12 else 0.0
    ann = np.exp(slope) ** 250 - 1.0
    return ann * r2


def blend(prices, win):
    """原版单腿动量分 (只用 MOM(win))"""
    return mom_score(prices, win)


# ================================================================
# 数据加载
# ================================================================
def load_matrices(codes):
    """返回 (open_df, close_df), index=date, columns=code"""
    opens, closes = {}, {}
    for c in codes:
        fp = DATA_DIR / ('%s.csv' % c)
        if not fp.exists():
            print('  [WARN] 缺失: %s' % c)
            continue
        df = pd.read_csv(fp, parse_dates=['date'])
        df.columns = [x.lower().strip() for x in df.columns]
        df = df.drop_duplicates(subset=['date']).set_index('date').sort_index()
        if 'close' not in df.columns:
            continue
        closes[c] = df['close']
        opens[c] = df['open'] if 'open' in df.columns else df['close']
    close_df = pd.DataFrame(closes).sort_index()
    open_df = pd.DataFrame(opens).reindex(close_df.index)
    return open_df, close_df


def load_benchmark():
    fp = INDEX_DIR / 'sh000300.csv'
    if not fp.exists():
        return None
    df = pd.read_csv(fp)
    df.columns = [c.lower().strip() for c in df.columns]
    df['date'] = pd.to_datetime(df['date'])
    return df.set_index('date').sort_index()['close']


# ================================================================
# 简易组合 (滑点 + 佣金)
# ================================================================
class SimplePortfolio:
    def __init__(self, cash, commission_rate=0.0002, min_commission=5.0, slippage=0.001):
        self.initial_cash = cash
        self.cash = cash
        self.commission_rate = commission_rate
        self.min_commission = min_commission
        self.slippage = slippage
        self.positions = {}       # code -> {shares, cost_price, last_price}
        self.trade_log = []
        self.daily_values = []

    @property
    def total_value(self):
        return self.cash + sum(p['shares'] * p.get('last_price', p['cost_price'])
                               for p in self.positions.values())

    def update_prices(self, price_map):
        for c, p in price_map.items():
            if c in self.positions and p and p > 0:
                self.positions[c]['last_price'] = p

    def buy_to_value(self, code, target_value, raw_price, date, reason=''):
        """order_target_value 语义: 买入至目标市值 (仅用于未持有标的)"""
        if raw_price <= 0 or target_value <= 0:
            return False
        exec_price = raw_price * (1 + self.slippage)
        # 预留佣金
        budget = min(target_value, self.cash / (1 + self.commission_rate + 1e-9))
        shares = int(budget / exec_price // 100) * 100
        if shares <= 0:
            return False
        trade_val = shares * exec_price
        commission = max(trade_val * self.commission_rate, self.min_commission)
        if trade_val + commission > self.cash + 0.01:
            shares -= 100
            if shares <= 0:
                return False
            trade_val = shares * exec_price
            commission = max(trade_val * self.commission_rate, self.min_commission)
        self.cash -= (trade_val + commission)
        self.positions[code] = {
            'shares': shares, 'cost_price': exec_price,
            'last_price': raw_price, 'buy_date': str(date),
        }
        self.trade_log.append({
            'date': str(date), 'code': code, 'name': NAMES.get(code, code),
            'action': 'BUY', 'price': round(exec_price, 4), 'shares': shares,
            'amount': round(trade_val, 2), 'commission': round(commission, 2),
            'reason': reason, 'total_value': round(self.total_value, 2),
        })
        return True

    def sell_all(self, code, raw_price, date, reason=''):
        if code not in self.positions or raw_price <= 0:
            return False
        pos = self.positions[code]
        shares = pos['shares']
        exec_price = raw_price * (1 - self.slippage)
        trade_val = shares * exec_price
        commission = max(trade_val * self.commission_rate, self.min_commission)
        self.cash += (trade_val - commission)
        pnl_pct = (exec_price - pos['cost_price']) / pos['cost_price'] if pos['cost_price'] > 0 else 0
        del self.positions[code]
        self.trade_log.append({
            'date': str(date), 'code': code, 'name': NAMES.get(code, code),
            'action': 'SELL', 'price': round(exec_price, 4), 'shares': shares,
            'amount': round(trade_val, 2), 'commission': round(commission, 2),
            'pnl_pct': round(pnl_pct, 4), 'reason': reason,
            'total_value': round(self.total_value, 2),
        })
        return True

    def record(self, date):
        v = self.total_value
        self.daily_values.append({'date': str(date), 'value': round(v, 2),
                                  'returns': round((v - self.initial_cash) / self.initial_cash, 6)})


# ================================================================
# 排名: 多窗口投票
# ================================================================
def get_rank(hist_closes, today_prices, verbose=False):
    """hist_closes: DataFrame 截至前一交易日的收盘; today_prices: dict 当日价"""
    scores = {}
    for code in POOL:
        if code not in hist_closes.columns:
            continue
        s = hist_closes[code].dropna()
        if len(s) < MAX_WIN:
            continue
        p = today_prices.get(code)
        if p is None or not np.isfinite(p) or p <= 0:
            continue
        prices = np.append(s.values[-MAX_WIN:], p)
        sw = {}
        for win in WINDOW_SET:
            final = blend(prices, win)
            if final is not None:
                sw[win] = final
        if sw:
            scores[code] = sw

    vote = {c: 0 for c in scores}
    ssum = {c: 0.0 for c in scores}
    for win in WINDOW_SET:
        elig = []
        for code, sw in scores.items():
            if win not in sw:
                continue
            final = sw[win]
            if 0.0 < final <= SCORE_CAP:
                elig.append((final, code))
                ssum[code] += final
        elig.sort(key=lambda t: -t[0])
        for rank, (_f, code) in enumerate(elig):
            if rank < TOPK:
                vote[code] += 1

    qualified = [c for c in scores if vote[c] >= MIN_PASS]
    qualified.sort(key=lambda e: (-vote[e], -ssum[e]))
    if verbose:
        print('    选票: %s' % {NAMES.get(e, e): v for e, v in vote.items() if v > 0})
    return qualified, vote


# ================================================================
# 回测主循环
# ================================================================
def run_backtest(start, end, cash=1000000, target_num=2, buf_rank=2,
                 slippage=0.001, commission=0.0002, verbose=False, log_every=0,
                 exec_price='open'):
    """exec_price: 'open' = 当日开盘价决策+成交 (对齐聚宽 9:30 调度, 默认)
                   'close' = 当日收盘价决策+成交 (对齐七星本地引擎口径, 稳健性检验)"""
    open_df, close_df = load_matrices(POOL)
    dates = close_df.index
    dates = dates[(dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))]
    if len(dates) == 0:
        print('[FATAL] 无交易日')
        return None

    pf = SimplePortfolio(cash, commission_rate=commission, slippage=slippage)
    print('=' * 72)
    print('  核心资产多窗口投票轮动 | %s ~ %s | 初始资金 ¥%s' %
          (dates[0].date(), dates[-1].date(), format(cash, ',')))
    print('  池: %d只 | 窗口集: %s | MIN_PASS=%d | TOPK=%d | SCORE_CAP=%.1f' %
          (len(POOL), WINDOW_SET, MIN_PASS, TOPK, SCORE_CAP))
    print('  持仓: %d只等权 | 缓冲: 前%d | 滑点: %.2f%%单边 | 佣金: %.2f%%(最低5元)' %
          (target_num, buf_rank, slippage * 100, commission * 100))
    print('=' * 72)

    for i, d in enumerate(dates):
        d_ts = pd.Timestamp(d)
        # 截至前一日的历史收盘
        hist = close_df.loc[close_df.index < d_ts]
        # 决策/成交价: open 对齐聚宽9:30, close 对齐七星本地口径
        today = {}
        src = open_df if exec_price == 'open' else close_df
        for c in POOL:
            if c in src.columns and d_ts in src.index:
                v = src.at[d_ts, c]
                if np.isfinite(v) and v > 0:
                    today[c] = float(v)
        # 收盘价用于估值
        close_today = {}
        for c in POOL:
            if c in close_df.columns and d_ts in close_df.index:
                v = close_df.at[d_ts, c]
                if np.isfinite(v) and v > 0:
                    close_today[c] = float(v)

        ranked, vote = get_rank(hist, today, verbose=verbose)
        keep_set = set(ranked[:buf_rank])
        top_list = ranked[:target_num]

        # 卖出: 跌出缓冲位
        for code in list(pf.positions.keys()):
            if code not in keep_set and code in today:
                pf.sell_all(code, today[code], d.date(), reason='跌出缓冲位')

        # 买入
        held = list(pf.positions.keys())
        slots = target_num - len(held)
        if slots > 0:
            to_buy = [e for e in top_list if e not in held][:slots]
            if to_buy:
                per_val = min(pf.total_value / target_num, pf.cash / len(to_buy))
                for code in to_buy:
                    if code in today:
                        pf.buy_to_value(code, per_val, today[code], d.date(),
                                        reason='投票%d票' % vote.get(code, 0))

        pf.update_prices(close_today)
        pf.record(d.date())

        if log_every and i % log_every == 0:
            held_s = ', '.join('%s(%s)' % (NAMES.get(c, c), vote.get(c, 0)) for c in pf.positions)
            print('  [%s] 净值 %.4f | 持仓: %s' % (d.date(), pf.total_value / cash, held_s or '空仓'))

    return build_results(pf, dates, cash, start, end, target_num, buf_rank, slippage, commission)


def build_results(pf, dates, cash, start, end, target_num, buf_rank, slippage, commission):
    dv = pf.daily_values
    values = np.array([x['value'] for x in dv], dtype=float)
    final_val = values[-1]
    total_ret = final_val / cash - 1
    n_days = len(values)
    cagr = (final_val / cash) ** (252.0 / n_days) - 1 if n_days > 0 else 0

    peak = np.maximum.accumulate(values)
    dd = (peak - values) / peak
    max_dd = float(dd.max())
    max_dd_end = str(dv[int(dd.argmax())]['date'])

    daily_ret = np.diff(values) / values[:-1]
    sharpe = float(daily_ret.mean() / daily_ret.std() * np.sqrt(252)) if daily_ret.std() > 0 else 0
    calmar = float(cagr / max_dd) if max_dd > 0 else 0

    trades = pf.trade_log
    sells = [t for t in trades if t['action'] == 'SELL']
    wins = [t for t in sells if t.get('pnl_pct', 0) > 0]
    losses = [t for t in sells if t.get('pnl_pct', 0) <= 0]
    win_rate = len(wins) / len(sells) * 100 if sells else 0

    # 年度收益
    dfv = pd.DataFrame(dv)
    dfv['date'] = pd.to_datetime(dfv['date'])
    dfv = dfv.set_index('date')
    yearly = {}
    for y, g in dfv.groupby(dfv.index.year):
        start_v = g['value'].iloc[0]
        prev = dfv[dfv.index < g.index[0]]
        base = prev['value'].iloc[-1] if len(prev) else cash
        yearly[int(y)] = round((start_v / base - 1) * 100, 2)
    # 修正: 用年末值
    yearly = {}
    for y, g in dfv.groupby(dfv.index.year):
        prev = dfv[dfv.index < g.index[0]]
        base = prev['value'].iloc[-1] if len(prev) else cash
        yearly[int(y)] = round((g['value'].iloc[-1] / base - 1) * 100, 2)

    # 基准
    bench = load_benchmark()
    bench_ret = None
    if bench is not None:
        b = bench[(bench.index >= pd.Timestamp(start)) & (bench.index <= pd.Timestamp(end))]
        if len(b) > 1:
            bench_ret = round((b.iloc[-1] / b.iloc[0] - 1) * 100, 2)

    # 空仓天数
    empty_days = sum(1 for d in dv if len(pf.positions) == 0)

    res = {
        'strategy': '核心资产多窗口投票轮动 (聚宽85092)',
        'backtest_period': '%s ~ %s' % (dates[0].date(), dates[-1].date()),
        'trading_days': n_days,
        'initial_cash': cash,
        'final_value': round(final_val, 2),
        'total_return_pct': round(total_ret * 100, 2),
        'cagr_pct': round(cagr * 100, 2),
        'max_drawdown_pct': round(max_dd * 100, 2),
        'max_dd_end': max_dd_end,
        'sharpe_ratio': round(sharpe, 4),
        'calmar_ratio': round(calmar, 4),
        'total_trades': len(trades),
        'buy_trades': sum(1 for t in trades if t['action'] == 'BUY'),
        'sell_trades': len(sells),
        'win_rate_pct': round(win_rate, 2),
        'avg_win_pct': round(sum(t['pnl_pct'] for t in wins) / len(wins) * 100, 2) if wins else 0,
        'avg_loss_pct': round(sum(t['pnl_pct'] for t in losses) / len(losses) * 100, 2) if losses else 0,
        'yearly_returns_pct': yearly,
        'benchmark_hs300_pct': bench_ret,
        'params': {
            'window_set': WINDOW_SET, 'topk': TOPK, 'min_pass': MIN_PASS,
            'score_cap': SCORE_CAP, 'target_num': target_num, 'buf_rank': buf_rank,
            'slippage': slippage, 'commission': commission,
        },
        'daily_values': dv,
        'trade_log': trades,
    }

    print('\n' + '=' * 72)
    print('  回测结果摘要')
    print('=' * 72)
    print('  区间:       %s (%d个交易日)' % (res['backtest_period'], n_days))
    print('  终值:       ¥%s' % format(res['final_value'], ','))
    print('  累计收益:   %+.2f%%' % res['total_return_pct'])
    print('  年化(CAGR): %+.2f%%' % res['cagr_pct'])
    print('  最大回撤:   %.2f%% (至 %s)' % (res['max_drawdown_pct'], max_dd_end))
    print('  夏普:       %.4f | 卡尔马: %.4f' % (sharpe, calmar))
    print('  交易:       %d笔 (买%d/卖%d) | 胜率 %.1f%%' %
          (len(trades), res['buy_trades'], len(sells), win_rate))
    if wins:
        print('  平均盈利:   +%.2f%%' % res['avg_win_pct'])
    if losses:
        print('  平均亏损:   %.2f%%' % res['avg_loss_pct'])
    if bench_ret is not None:
        print('  沪深300:    %+.2f%%' % bench_ret)
    print('  年度收益:   %s' % ' | '.join('%d:%+.1f%%' % (k, v) for k, v in sorted(yearly.items())))
    print('=' * 72)
    return res


def main():
    ap = argparse.ArgumentParser(description='核心资产多窗口投票轮动 本地回测')
    ap.add_argument('--start', default='2019-12-16')
    ap.add_argument('--end', default='2026-12-15')
    ap.add_argument('--cash', type=float, default=1000000)
    ap.add_argument('--target-num', type=int, default=2)
    ap.add_argument('--buf-rank', type=int, default=2)
    ap.add_argument('--no-slippage', action='store_true', help='关闭滑点(与七星同口径对比)')
    ap.add_argument('--commission', type=float, default=0.0002)
    ap.add_argument('--verbose', action='store_true')
    ap.add_argument('--log-every', type=int, default=0)
    ap.add_argument('--exec-price', default='open', choices=['open', 'close'],
                    help='open=对齐聚宽9:30(默认) / close=对齐七星本地口径')
    ap.add_argument('--tag', default='')
    args = ap.parse_args()

    res = run_backtest(
        args.start, args.end, cash=args.cash,
        target_num=args.target_num, buf_rank=args.buf_rank,
        slippage=0.0 if args.no_slippage else 0.001,
        commission=args.commission,
        verbose=args.verbose, log_every=args.log_every,
        exec_price=args.exec_price,
    )
    if res is None:
        sys.exit(1)

    tag = args.tag or ('%s_%s' % (args.exec_price, 'ns' if args.no_slippage else 'slip'))
    summary = {k: v for k, v in res.items() if k not in ('daily_values', 'trade_log')}
    sp = RESULTS_DIR / ('core_asset_%s_%s_%s_summary.json' % (args.start, args.end, tag))
    with open(sp, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2, default=str)
    tp = RESULTS_DIR / ('core_asset_%s_%s_%s_trades.json' % (args.start, args.end, tag))
    with open(tp, 'w', encoding='utf-8') as f:
        json.dump(res['trade_log'], f, ensure_ascii=False, indent=2, default=str)
    dp = RESULTS_DIR / ('core_asset_%s_%s_%s_nav.json' % (args.start, args.end, tag))
    with open(dp, 'w', encoding='utf-8') as f:
        json.dump(res['daily_values'], f, ensure_ascii=False, indent=2, default=str)
    print('\n摘要: %s' % sp)
    print('交易: %s' % tp)


if __name__ == '__main__':
    main()
