#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产多窗口投票轮动 — 模拟交易(纸面账户)模块

仅在 --trade 模式下由 core_asset_live_report.py 调用。
账户状态持久化于 reporting/core_asset_paper_ledger.json。

成本口径与回测完全一致: 单边滑点 0.1%, 佣金万2 双边, 最低 5 元。
成交价 = 当次执行时刻的实时价 (14:00 任务即 14:00 实时价), 非收盘价。

交易规则 (与回测 run_backtest 完全一致):
  keep_set = ranked[:BUF_RANK]   跌出缓冲位才卖
  top_list = ranked[:TARGET_NUM] 补足空位
  per_val  = min(总资产/TARGET_NUM, 可用现金/待买数)
"""
import json
from pathlib import Path
from datetime import datetime

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEDGER_FILE = PROJECT_ROOT / 'reporting' / 'core_asset_paper_ledger.json'

INITIAL_CASH = 1000000.0
TARGET_NUM = 2
BUF_RANK = 2
SLIPPAGE = 0.001
COMMISSION = 0.0002
MIN_COMMISSION = 5.0
LOT = 100


# ================================================================
# 账本读写
# ================================================================
def default_ledger():
    return {
        'initial_cash': INITIAL_CASH,
        'cash': INITIAL_CASH,
        'positions': {},
        'trades': [],
        'nav_history': [],
        'last_trade_date': None,
        'prev_qualified': [],
        'created': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def load_ledger(reset=False):
    if reset or not LEDGER_FILE.exists():
        led = default_ledger()
        save_ledger(led)
        return led
    try:
        led = json.loads(LEDGER_FILE.read_text(encoding='utf-8'))
        for k, v in default_ledger().items():
            led.setdefault(k, v)
        return led
    except Exception as e:
        print('  [LEDGER] 读取失败, 重建: %s' % e)
        return default_ledger()


def save_ledger(led):
    LEDGER_FILE.write_text(json.dumps(led, ensure_ascii=False, indent=2, default=str),
                           encoding='utf-8')


# ================================================================
# 估值
# ================================================================
def mark_to_market(led, prices):
    """用实时价重估持仓市值"""
    for code, pos in led['positions'].items():
        rt = prices.get(code) or {}
        p = rt.get('price')
        if p and p > 0:
            pos['last_price'] = float(p)
            pos['change_pct'] = float(rt.get('change_pct', 0.0))
        else:
            pos.setdefault('last_price', pos['cost_price'])
            pos.setdefault('change_pct', 0.0)


def position_value(led):
    return sum(p['shares'] * p.get('last_price', p['cost_price'])
               for p in led['positions'].values())


def total_value(led):
    return led['cash'] + position_value(led)


# ================================================================
# 交易执行 (严格对齐回测 SimplePortfolio)
# ================================================================
def execute_trades(led, ranked, vote, prices, date_str, label, names):
    """ranked: 达标代码有序列表; vote: code->票数; prices: code->{'price':..}
    返回本次成交列表"""
    trades = []
    keep_set = set(ranked[:BUF_RANK])
    top_list = ranked[:TARGET_NUM]

    # ---- 卖出: 跌出缓冲位 ----
    for code in list(led['positions'].keys()):
        if code in keep_set:
            continue
        rt = prices.get(code) or {}
        raw = float(rt.get('price') or 0)
        if raw <= 0:
            print('  [TRADE] %s 无实时价, 跳过卖出' % code)
            continue
        pos = led['positions'][code]
        exec_price = raw * (1 - SLIPPAGE)
        trade_val = pos['shares'] * exec_price
        comm = max(trade_val * COMMISSION, MIN_COMMISSION)
        led['cash'] += trade_val - comm
        pnl_pct = (exec_price - pos['cost_price']) / pos['cost_price'] if pos['cost_price'] > 0 else 0
        pnl_amt = (exec_price - pos['cost_price']) * pos['shares'] - comm
        trades.append({
            'date': date_str, 'time': datetime.now().strftime('%H:%M'), 'label': label,
            'action': 'SELL', 'code': code, 'name': names.get(code, code),
            'price': round(exec_price, 4), 'raw_price': round(raw, 4),
            'shares': pos['shares'], 'amount': round(trade_val, 2),
            'commission': round(comm, 2), 'pnl_pct': round(pnl_pct, 4),
            'pnl_amt': round(pnl_amt, 2), 'vote': vote.get(code, 0),
            'reason': '跌出缓冲位(前%d)' % BUF_RANK,
            'buy_date': pos.get('buy_date', ''),
            'total_value': round(total_value(led), 2),
        })
        del led['positions'][code]

    # ---- 买入: 补足空位 ----
    held = list(led['positions'].keys())
    slots = TARGET_NUM - len(held)
    if slots > 0:
        to_buy = [c for c in top_list if c not in held][:slots]
        if to_buy:
            per_val = min(total_value(led) / TARGET_NUM, led['cash'] / len(to_buy))
            for code in to_buy:
                rt = prices.get(code) or {}
                raw = float(rt.get('price') or 0)
                if raw <= 0:
                    print('  [TRADE] %s 无实时价, 跳过买入' % code)
                    continue
                exec_price = raw * (1 + SLIPPAGE)
                budget = min(per_val, led['cash'] / (1 + COMMISSION + 1e-9))
                shares = int(budget / exec_price // LOT) * LOT
                if shares <= 0:
                    continue
                trade_val = shares * exec_price
                comm = max(trade_val * COMMISSION, MIN_COMMISSION)
                if trade_val + comm > led['cash'] + 0.01:
                    shares -= LOT
                    if shares <= 0:
                        continue
                    trade_val = shares * exec_price
                    comm = max(trade_val * COMMISSION, MIN_COMMISSION)
                led['cash'] -= (trade_val + comm)
                led['positions'][code] = {
                    'name': names.get(code, code),
                    'shares': shares,
                    'cost_price': round(exec_price, 4),
                    'last_price': round(raw, 4),
                    'change_pct': float(rt.get('change_pct', 0.0)),
                    'buy_date': date_str,
                    'buy_time': datetime.now().strftime('%H:%M'),
                    'vote': vote.get(code, 0),
                }
                trades.append({
                    'date': date_str, 'time': datetime.now().strftime('%H:%M'), 'label': label,
                    'action': 'BUY', 'code': code, 'name': names.get(code, code),
                    'price': round(exec_price, 4), 'raw_price': round(raw, 4),
                    'shares': shares, 'amount': round(trade_val, 2),
                    'commission': round(comm, 2), 'pnl_pct': None, 'pnl_amt': None,
                    'vote': vote.get(code, 0),
                    'reason': '投票%d票 达标买入' % vote.get(code, 0),
                    'total_value': round(total_value(led), 2),
                })
    # 关键: 成交明细必须持久化到账本, 否则"最近20条交易记录"永远为空
    led.setdefault('trades', []).extend(trades)
    return trades


def record_nav(led, date_str, label):
    tv = total_value(led)
    entry = {
        'date': date_str,
        'time': datetime.now().strftime('%H:%M'),
        'label': label,
        'value': round(tv, 2),
        'cash': round(led['cash'], 2),
        'ret_pct': round((tv / led['initial_cash'] - 1) * 100, 4),
        'holdings': [
            {'code': c, 'name': p['name'], 'shares': p['shares'],
             'price': p.get('last_price'), 'cost': p['cost_price']}
            for c, p in led['positions'].items()
        ],
    }
    if led['nav_history'] and led['nav_history'][-1]['date'] == date_str:
        led['nav_history'][-1] = entry   # 同日重跑覆盖, 不重复计日
    else:
        led['nav_history'].append(entry)
    return entry


# ================================================================
# 绩效
# ================================================================
def compute_metrics(led):
    tv = total_value(led)
    init = led['initial_cash']
    nav = led['nav_history']
    sells = [t for t in led['trades'] if t['action'] == 'SELL']
    wins = [t for t in sells if (t.get('pnl_pct') or 0) > 0]

    m = {
        'total_value': round(tv, 2),
        'cash': round(led['cash'], 2),
        'position_value': round(position_value(led), 2),
        'total_ret_pct': round((tv / init - 1) * 100, 2),
        'nav_days': len(nav),
        'trade_count': len(led['trades']),
        'sell_count': len(sells),
        'win_rate_pct': round(len(wins) / len(sells) * 100, 1) if sells else None,
        'max_dd_pct': 0.0,
        'cagr_pct': None,
        'sharpe': None,
    }
    if len(nav) >= 2:
        vals = np.array([x['value'] for x in nav], dtype=float)
        pk = np.maximum.accumulate(vals)
        m['max_dd_pct'] = round(float(((pk - vals) / pk).max()) * 100, 2)
        try:
            d0 = datetime.strptime(nav[0]['date'], '%Y-%m-%d')
            d1 = datetime.strptime(nav[-1]['date'], '%Y-%m-%d')
            days = (d1 - d0).days
            if days >= 30:
                m['cagr_pct'] = round(((tv / init) ** (365.0 / days) - 1) * 100, 2)
        except Exception:
            pass
        dr = np.diff(vals) / vals[:-1]
        if len(dr) > 2 and dr.std() > 0:
            m['sharpe'] = round(float(dr.mean() / dr.std() * np.sqrt(252)), 3)
    return m


def fmt_pct(v, plus=True):
    if v is None:
        return '—'
    return ('%+.2f%%' % v) if plus else ('%.2f%%' % v)
