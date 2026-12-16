#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产多窗口投票轮动 — 实盘推荐排行 + 模拟交易报告

策略: 聚宽 post/85092 金聂政「ETF轮动优化，7年全正收益共18倍」
机制: 38池 / 窗口集[22~28] / TOPK=4 / MIN_PASS=4 / SCORE_CAP=5.0 / 双持等权+缓冲前2

模式:
  默认      仅生成【推荐排行】, 不执行任何交易
  --trade   执行【模拟交易】(纸面账户, 初始 ¥100万), 账本持久化
            每个交易日基于排名变动产生买卖, 成交价=执行时刻实时价(含滑点0.1%+佣金万2)

实时行情三级兜底: L1 westock CLI → L2 新浪财经 → 全失败则发告警邮件(严禁用CSV收盘价冒充实时价)

用法:
    python reporting/core_asset_live_report.py --label "早盘推荐 [10:00]"
    python reporting/core_asset_live_report.py --label "午盘推荐 [14:00]" --trade
"""
import os, sys, io, json, math, re, subprocess, argparse, urllib.request, warnings
from pathlib import Path
from datetime import datetime, timedelta

warnings.filterwarnings('ignore')
if hasattr(sys.stdout, 'buffer'):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / 'backtest'))

import numpy as np
import pandas as pd

from core_asset_vote_backtest import (
    POOL, NAMES, WINDOW_SET, TOPK, MIN_PASS, SCORE_CAP, MAX_WIN,
    mom_score, load_matrices,
)
from reporting import core_asset_paper_trade as PT

DATA_DIR = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'etf'
REPORT_DIR = PROJECT_ROOT / 'reporting' / 'template'
REPORT_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_FILE = PROJECT_ROOT / 'reporting' / 'core_asset_ranking_history.json'

SENDER = '848786642@qq.com'
RECEIVER = '848786642@qq.com'
PASSWORD = 'ljbtvacrctjobfed'

# 配色: A股惯例 涨=红 跌=绿
C_UP = '#DC3545'
C_DOWN = '#28A745'
C_FLAT = '#888'
C_HEAD = '#1F4E79'

_WESTOCK_CLI = Path.home() / '.local' / 'bin' / 'westock.exe'
_WESTOCK_SCRIPT = str(_WESTOCK_CLI) if _WESTOCK_CLI.exists() else str(
    Path.home() / '.workbuddy' / 'plugins' / 'marketplaces' / 'experts' / 'plugins'
    / 'stock-partner-team' / 'skills' / 'westock-data' / 'scripts' / 'index.js')

_realtime_source = None


def get_latest_trading_date():
    today = datetime.now()
    if today.weekday() == 5:
        today = today - timedelta(days=1)
    elif today.weekday() == 6:
        today = today - timedelta(days=2)
    return today.strftime('%Y-%m-%d')


def _col(v, thr=0.005):
    """涨跌配色 (A股: 涨红跌绿)"""
    if v is None:
        return C_FLAT
    return C_UP if v > thr else (C_DOWN if v < -thr else C_FLAT)


# ================================================================
# 实时行情 — 三级兜底
# ================================================================
def _westock_cmd(*args, timeout=30):
    if _WESTOCK_CLI.exists():
        try:
            return subprocess.run([str(_WESTOCK_CLI), *args],
                                  capture_output=True, text=True, timeout=timeout)
        except Exception:
            pass
    return subprocess.run(['node', _WESTOCK_SCRIPT, *args],
                          capture_output=True, text=True, timeout=timeout,
                          cwd=str(Path(_WESTOCK_SCRIPT).parent))


def _to_prefixed(code):
    return ('sh' if code.startswith('5') else 'sz') + code


def _fetch_realtime_westock(codes):
    prices = {}
    prefixed = [_to_prefixed(c) for c in codes]
    try:
        result = _westock_cmd('quote', ','.join(prefixed), timeout=40)
        if result is None or result.returncode != 0:
            return prices
        in_table, col = False, {}
        for line in result.stdout.split('\n'):
            line = line.strip()
            if not line.startswith('|'):
                continue
            parts = [p.strip() for p in line.split('|')[1:-1]]
            if not in_table:
                if 'code' in parts and 'price' in parts:
                    for i, h in enumerate(parts):
                        if h == 'code':
                            col['code'] = i
                        elif h == 'price':
                            col['price'] = i
                        elif h == 'change_percent':
                            col['chg'] = i
                        elif h == 'prev_close':
                            col['prev'] = i
                    in_table = True
                continue
            if all(p.replace('-', '').replace(':', '') == '' for p in parts):
                continue
            if 'code' in col and 'price' in col:
                raw = parts[col['code']]
                try:
                    p = float(parts[col['price']])
                except Exception:
                    continue
                if p <= 0:
                    continue
                chg = 0.0
                if 'chg' in col:
                    try:
                        chg = float(parts[col['chg']])
                    except Exception:
                        pass
                prev = 0.0
                if 'prev' in col:
                    try:
                        prev = float(parts[col['prev']])
                    except Exception:
                        pass
                key = raw[2:] if raw[:2] in ('sh', 'sz') else raw
                prices[key] = {'price': p, 'change_pct': round(chg, 2), 'prev_close': prev}
    except Exception as e:
        print('  [RT] westock 异常: %s' % e)
    return prices


def _fetch_realtime_sina(codes):
    prices = {}
    prefixed = [_to_prefixed(c) for c in codes]
    for i in range(0, len(prefixed), 50):
        batch = prefixed[i:i + 50]
        url = 'http://hq.sinajs.cn/list=%s' % ','.join(batch)
        try:
            req = urllib.request.Request(url, headers={'Referer': 'https://finance.sina.com.cn'})
            raw = urllib.request.urlopen(req, timeout=12).read().decode('gbk')
            for line in raw.strip().split('\n'):
                m = re.search(r'hq_str_(\w+)="(.*)"', line)
                if not m:
                    continue
                key = m.group(1)
                f = m.group(2).split(',')
                if len(f) < 4:
                    continue
                try:
                    cur = float(f[3])
                    prev = float(f[2])
                except (ValueError, IndexError):
                    continue
                if cur > 0 and prev > 0:
                    prices[key[2:]] = {'price': cur, 'change_pct': round((cur - prev) / prev * 100, 2),
                                       'prev_close': prev}
        except Exception as e:
            print('  [RT] sina 异常: %s' % e)
    return prices


def fetch_realtime_prices(codes):
    global _realtime_source
    p = _fetch_realtime_westock(codes)
    if p:
        _realtime_source = 'westock'
        print('  [RT] L1-westock OK: %d/%d' % (len(p), len(codes)))
        return p
    print('  [RT] L1-westock 失败, 尝试 L2-sina...')
    p = _fetch_realtime_sina(codes)
    if p:
        _realtime_source = 'sina'
        print('  [RT] L2-sina OK: %d/%d' % (len(p), len(codes)))
        return p
    _realtime_source = None
    print('  [RT] ⚠️ 全部渠道失败!')
    return {}


# ================================================================
# 排名计算
# ================================================================
def compute_ranking(close_df, realtime):
    """hist=截至前一日收盘, 当日价用实时价"""
    today = datetime.now().strftime('%Y-%m-%d')
    today_ts = pd.Timestamp(today)

    # 判定当日K线是否已入库: 若最后一根K线==今天, 则历史需排除今天
    last_kline = close_df.index[-1]
    if last_kline >= today_ts:
        hist = close_df.loc[close_df.index < today_ts]
    else:
        hist = close_df

    detail = {}
    scores = {}
    for code in POOL:
        if code not in hist.columns:
            continue
        s = hist[code].dropna()
        if len(s) < MAX_WIN:
            continue
        rt = realtime.get(code)
        if rt is None or rt.get('price', 0) <= 0:
            continue
        cur = rt['price']
        prices = np.append(s.values[-MAX_WIN:], cur)
        sw = {}
        for win in WINDOW_SET:
            f = mom_score(prices, win)
            if f is not None:
                sw[win] = f
        if sw:
            scores[code] = sw
            detail[code] = {
                'price': cur, 'change_pct': rt.get('change_pct', 0.0),
                'last_close': float(s.iloc[-1]),
                'win_scores': {str(k): round(v, 4) for k, v in sw.items()},
                'mean_score': round(float(np.mean(list(sw.values()))), 4),
            }

    vote = {c: 0 for c in scores}
    ssum = {c: 0.0 for c in scores}
    for win in WINDOW_SET:
        elig = []
        for code, sw in scores.items():
            if win not in sw:
                continue
            f = sw[win]
            if 0.0 < f <= SCORE_CAP:
                elig.append((f, code))
                ssum[code] += f
        elig.sort(key=lambda t: -t[0])
        for rank, (_f, code) in enumerate(elig):
            if rank < TOPK:
                vote[code] += 1

    qualified = [c for c in scores if vote[c] >= MIN_PASS]
    qualified.sort(key=lambda e: (-vote[e], -ssum[e]))

    rows = []
    for c in qualified:
        d = detail[c]
        rows.append({
            'code': c, 'name': NAMES.get(c, c),
            'vote': vote[c], 'ssum': round(ssum[c], 4),
            'price': d['price'], 'change_pct': d['change_pct'],
            'last_close': d['last_close'],
            'mean_score': d['mean_score'],
            'win_scores': d['win_scores'],
        })
    watch = []
    for c in scores:
        if vote[c] > 0 and c not in qualified:
            d = detail[c]
            watch.append({
                'code': c, 'name': NAMES.get(c, c), 'vote': vote[c],
                'ssum': round(ssum[c], 4), 'price': d['price'],
                'change_pct': d['change_pct'], 'mean_score': d['mean_score'],
                'win_scores': d['win_scores'],
            })
    watch.sort(key=lambda x: (-x['vote'], -x['ssum']))

    return rows, watch, detail, vote, len(scores)


# ================================================================
# HTML 报告 (对齐七星QMT邮件版式)
# ================================================================
def _rank_table(data, title, note, prev_ranks, held_codes):
    if not data:
        return ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">%s</h3>'
                '<p style="color:#888;font-size:12px;margin:0;">无</p></div>' % (C_HEAD, title))

    body = ''
    for i, r in enumerate(data):
        is_hold = r['code'] in held_codes
        bg = '#FEF9E7' if is_hold else ('#FFF' if i % 2 == 0 else '#F8F9FA')
        ws = r.get('win_scores')
        wcell = ''
        if ws:
            wcell = ' '.join(
                '<span style="display:inline-block;min-width:40px;text-align:center;'
                'padding:1px 3px;margin:1px;border-radius:3px;font-size:10px;'
                'background:%s;">%s:%.2f</span>'
                % ('#C8E6C9' if 0 < v <= SCORE_CAP else '#ECEFF1', k, v)
                for k, v in sorted(ws.items(), key=lambda x: int(x[0])))
        # 排名变动
        prev = prev_ranks.get(r['code'])
        cur = i + 1
        if prev is None:
            rc, rc_c = '新', C_UP
        elif prev > cur:
            rc, rc_c = '↑%d' % (prev - cur), C_UP
        elif prev < cur:
            rc, rc_c = '↓%d' % (cur - prev), C_DOWN
        else:
            rc, rc_c = '—', C_FLAT

        body += (
            '<tr style="background:%s;white-space:nowrap;">'
            '<td style="padding:4px 6px;text-align:center;font-weight:bold;">%d</td>'
            '<td style="padding:4px 6px;">%s%s</td>'
            '<td style="padding:4px 6px;text-align:center;color:#888;font-size:11px;">%s</td>'
            '<td style="padding:4px 6px;text-align:center;font-weight:bold;color:#1565C0;">%d/%d</td>'
            '<td style="padding:4px 6px;text-align:right;font-weight:bold;">%.4f</td>'
            '<td style="padding:4px 6px;text-align:right;">%.4f</td>'
            '<td style="padding:4px 6px;text-align:right;color:%s;font-weight:bold;">%+.2f%%</td>'
            '<td style="padding:4px 6px;text-align:center;color:%s;font-weight:bold;">%s</td>'
            '<td style="padding:4px 6px;font-size:10px;">%s</td></tr>'
            % (bg, cur, r['name'], ' <span style="color:#E65100;font-size:10px;">●持</span>' if is_hold else '',
               r['code'], r['vote'], len(WINDOW_SET), r['ssum'], r['price'],
               _col(r['change_pct']), r['change_pct'], rc_c, rc, wcell))

    return (
        '<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
        '<h3 style="font-size:15px;color:%s;margin:0 0 4px 0;">%s</h3>'
        '<div style="font-size:11px;color:#888;margin:0 0 8px 0;">%s</div>'
        '<div style="overflow-x:auto;"><table style="width:100%%;border-collapse:collapse;font-size:12px;">'
        '<tr style="background:%s;color:#fff;">'
        '<th nowrap style="padding:6px;text-align:center;">排名</th>'
        '<th nowrap style="padding:6px;text-align:left;">名称</th>'
        '<th nowrap style="padding:6px;text-align:center;">代码</th>'
        '<th nowrap style="padding:6px;text-align:center;">得票</th>'
        '<th nowrap style="padding:6px;text-align:right;">ssum</th>'
        '<th nowrap style="padding:6px;text-align:right;">现价</th>'
        '<th nowrap style="padding:6px;text-align:right;">涨跌幅</th>'
        '<th nowrap style="padding:6px;text-align:center;">变动</th>'
        '<th nowrap style="padding:6px;text-align:left;">各窗口得分(绿=合格 0&lt;f≤%.1f)</th>'
        '</tr>%s</table></div></div>'
        % (C_HEAD, title, note, C_HEAD, SCORE_CAP, body))


def build_html(rows, watch, vote, n_scored, label, rt_ok, today, paper=None):
    warn = ''
    if not rt_ok:
        warn = ('<div style="background:#C62828;color:#fff;padding:12px 18px;border-radius:6px;'
                'margin-bottom:12px;text-align:center;font-weight:bold;font-size:13px;">'
                '⚠️ 实时行情全部渠道获取失败 — 本报告价格不可信，监控已失效</div>')

    held_codes = set(paper['ledger']['positions'].keys()) if paper else set()
    prev_ranks = paper.get('prev_ranks', {}) if paper else {}

    # ---- 模拟账户概况 ----
    acct_html = ''
    if paper:
        m = paper['metrics']
        ret_c = _col(m['total_ret_pct'], 0)
        acct_html = (
            '<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
            '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">💼 模拟账户（初始 ¥%s）</h3>'
            '<table style="width:100%%;border-collapse:collapse;font-size:12px;">'
            '<tr>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">总资产</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;font-weight:bold;">¥%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">累计收益</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;font-weight:bold;color:%s;">%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">可用现金</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">¥%s</td>'
            '</tr><tr>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">持仓市值</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">¥%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">最大回撤</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;color:%s;">%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">年化/夏普</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%s / %s</td>'
            '</tr><tr>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">净值天数</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%d</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">累计交易</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%d 笔</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">胜率</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%s</td>'
            '</tr></table></div>'
            % (C_HEAD, format(int(m['total_value'] * 0 + paper['ledger']['initial_cash']), ','),
               format(m['total_value'], ',.2f'), ret_c, PT.fmt_pct(m['total_ret_pct']),
               format(m['cash'], ',.2f'), format(m['position_value'], ',.2f'),
               C_DOWN if m['max_dd_pct'] > 0 else C_FLAT,
               ('%.2f%%' % m['max_dd_pct']) if m['max_dd_pct'] else '0.00%',
               PT.fmt_pct(m['cagr_pct']) if m['cagr_pct'] is not None else '—',
               ('%.3f' % m['sharpe']) if m['sharpe'] is not None else '—',
               m['nav_days'], m['trade_count'],
               ('%.1f%%' % m['win_rate_pct']) if m['win_rate_pct'] is not None else '—'))

    # ---- 本次交易 ----
    trade_html = ''
    if paper and paper.get('trades'):
        items = ''
        for t in paper['trades']:
            if t['action'] == 'BUY':
                items += ('<div style="background:#D4EDDA;padding:8px 12px;border-radius:4px;'
                          'margin:5px 0;font-size:12px;border-left:4px solid #28A745;">'
                          '<b>买入</b> %s(%s) @ ¥%.4f × %d股 = ¥%s | 得票%d | %s</div>'
                          % (t['name'], t['code'], t['price'], t['shares'],
                             format(t['amount'], ',.2f'), t['vote'], t['reason']))
            else:
                pc = _col(t.get('pnl_pct'))
                items += ('<div style="background:#FCE4D6;padding:8px 12px;border-radius:4px;'
                          'margin:5px 0;font-size:12px;border-left:4px solid #DC3545;">'
                          '<b>卖出</b> %s(%s) @ ¥%.4f × %d股 = ¥%s | 盈亏 '
                          '<b style="color:%s;">%+.2f%% (¥%+.2f)</b> | %s</div>'
                          % (t['name'], t['code'], t['price'], t['shares'],
                             format(t['amount'], ',.2f'), pc,
                             (t.get('pnl_pct') or 0) * 100, t.get('pnl_amt') or 0, t['reason']))
        trade_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                      '<h3 style="font-size:15px;color:%s;margin:0 0 8px 0;">⚡ 本次交易</h3>%s</div>'
                      % (C_HEAD, items))
    elif paper:
        trade_html = ('<div style="background:#E8EAF6;padding:10px 15px;border-radius:6px;'
                      'margin-bottom:12px;font-size:12px;border-left:4px solid #3F51B5;">'
                      '<b>本次无交易</b> — 持仓与目标一致，无需调整</div>')

    # ---- 当前持仓 ----
    hold_html = ''
    if paper:
        pos = paper['ledger']['positions']
        if pos:
            body = ''
            for code, p in pos.items():
                lp = p.get('last_price', p['cost_price'])
                mv = p['shares'] * lp
                pnl = (lp - p['cost_price']) / p['cost_price'] * 100 if p['cost_price'] > 0 else 0
                body += (
                    '<tr style="white-space:nowrap;">'
                    '<td style="padding:3px 8px;">%s</td>'
                    '<td style="padding:3px 8px;">%s</td>'
                    '<td style="padding:3px 8px;text-align:right;">¥%.4f</td>'
                    '<td style="padding:3px 8px;text-align:right;">¥%.4f</td>'
                    '<td style="padding:3px 8px;text-align:right;color:%s;font-weight:bold;">%+.2f%%</td>'
                    '<td style="padding:3px 8px;text-align:right;">%s</td>'
                    '<td style="padding:3px 8px;text-align:right;">¥%s</td>'
                    '<td style="padding:3px 8px;text-align:right;color:%s;font-weight:bold;">%+.2f%%</td>'
                    '<td style="padding:3px 8px;white-space:nowrap;">%s</td></tr>'
                    % (code, p['name'], p['cost_price'], lp,
                       _col(p.get('change_pct')), p.get('change_pct', 0.0),
                       format(p['shares'], ','), format(mv, ',.2f'), _col(pnl), pnl,
                       p.get('buy_date', '')))
            hold_html = (
                '<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                '<h3 style="font-size:14px;color:%s;margin:0 0 10px;">📌 当前持仓 (%d只)</h3>'
                '<div style="overflow-x:auto;"><table style="font-size:12px;width:100%%;border-collapse:collapse;">'
                '<tr><th style="background:%s;color:#fff;padding:5px;text-align:left;">代码</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:left;">名称</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:right;">成本</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:right;">现价</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:right;">当日涨跌</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:right;">份额</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:right;">市值</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:right;">浮动盈亏</th>'
                '<th style="background:%s;color:#fff;padding:5px;text-align:left;">买入日</th></tr>'
                '%s</table></div></div>'
                % (C_HEAD, len(pos), C_HEAD, C_HEAD, C_HEAD, C_HEAD, C_HEAD,
                   C_HEAD, C_HEAD, C_HEAD, C_HEAD, body))
        else:
            hold_html = ('<div style="background:#FFF3CD;padding:10px 15px;border-radius:6px;'
                         'margin-bottom:12px;font-size:12px;color:#856404;">'
                         '<b>当前空仓持币</b> — 无标的达到 MIN_PASS=%d 票门槛或尚未建仓</div>' % MIN_PASS)

    # ---- 推荐 ----
    top = rows[:2]
    if top:
        items = ''.join(
            '<div style="flex:1;background:#E8F5E9;border:1px solid #4CAF50;border-radius:6px;'
            'padding:12px;margin-right:8px;">'
            '<div style="font-size:12px;color:#666;">目标持仓 %d</div>'
            '<div style="font-size:17px;font-weight:600;color:#1B5E20;margin:4px 0;">%s</div>'
            '<div style="font-size:13px;color:#333;">%s &nbsp; 现价 <b>%.3f</b> &nbsp; '
            '<span style="color:%s;">%+.2f%%</span></div>'
            '<div style="font-size:12px;color:#666;margin-top:4px;">得票 <b>%d</b>/%d &nbsp; '
            '窗口均分 %.4f &nbsp; ssum %.4f</div></div>'
            % (i + 1, r['name'], r['code'], r['price'], _col(r['change_pct']), r['change_pct'],
               r['vote'], len(WINDOW_SET), r['mean_score'], r['ssum'])
            for i, r in enumerate(top))
        top_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                    '<h3 style="font-size:15px;color:#1B5E20;margin:0 0 10px 0;">★ 目标持仓（双持等权）</h3>'
                    '<div style="display:flex;">%s</div></div>' % items)
    else:
        top_html = ('<div style="background:#FFF3CD;border:1px solid #FFC107;padding:12px;'
                    'border-radius:6px;margin-bottom:12px;color:#856404;">'
                    '<b>当前无标的达到 MIN_PASS=%d 票门槛 → 目标空仓持币</b></div>' % MIN_PASS)

    main_tbl = _rank_table(rows, 'ETF投票排名 · 达标（vote ≥ %d）' % MIN_PASS,
                           '排序: 得票降序 → ssum(各窗口合格分之和)降序 | ●持 = 当前模拟持仓',
                           prev_ranks, held_codes)
    watch_tbl = _rank_table(watch, '观察区（0 &lt; vote &lt; %d）' % MIN_PASS,
                            '有票但未达门槛, 不买入', prev_ranks, held_codes)

    # ---- 最近20条交易 ----
    recent_html = ''
    if paper:
        recent = paper['ledger']['trades'][-20:][::-1]
        if recent:
            body = ''
            for t in recent:
                bg = '#E2EFDA' if t['action'] == 'BUY' else '#FCE4D6'
                if t['action'] == 'SELL':
                    pnl_str = '%+.2f%%' % ((t.get('pnl_pct') or 0) * 100)
                    pnl_c = _col(t.get('pnl_pct'))
                else:
                    pnl_str, pnl_c = '—', C_FLAT
                body += (
                    '<tr style="background:%s;white-space:nowrap;">'
                    '<td style="padding:4px 8px;">%s %s</td>'
                    '<td style="padding:4px 8px;font-weight:bold;">%s</td>'
                    '<td style="padding:4px 8px;">%s</td>'
                    '<td style="padding:4px 8px;color:#888;font-size:11px;">%s</td>'
                    '<td style="padding:4px 8px;text-align:right;">%.4f</td>'
                    '<td style="padding:4px 8px;text-align:right;">%s</td>'
                    '<td style="padding:4px 8px;font-size:11px;color:#555;">%s</td>'
                    '<td style="padding:4px 8px;text-align:right;font-weight:bold;color:%s;">%s</td></tr>'
                    % (bg, t['date'], t.get('time', ''),
                       '买入' if t['action'] == 'BUY' else '卖出',
                       t['name'], t['code'], t['price'], format(t['shares'], ','),
                       t['reason'], pnl_c, pnl_str))
            recent_html = (
                '<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">最近20条交易记录</h3>'
                '<table style="width:100%%;border-collapse:collapse;font-size:12px;">'
                '<tr style="background:%s;color:#fff;">'
                '<th nowrap style="padding:6px 8px;">日期</th>'
                '<th nowrap style="padding:6px 8px;">方向</th>'
                '<th nowrap style="padding:6px 8px;">ETF</th>'
                '<th nowrap style="padding:6px 8px;">代码</th>'
                '<th nowrap style="padding:6px 8px;text-align:right;">价格</th>'
                '<th nowrap style="padding:6px 8px;text-align:right;">份额</th>'
                '<th nowrap style="padding:6px 8px;text-align:left;">理由</th>'
                '<th nowrap style="padding:6px 8px;text-align:right;">盈亏</th></tr>%s</table></div>'
                % (C_HEAD, C_HEAD, body))
        else:
            recent_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                           '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">最近20条交易记录</h3>'
                           '<p style="color:#888;font-size:12px;margin:0;">暂无交易</p></div>' % C_HEAD)

    mode_str = '模拟交易(纸面账户)' if paper else '仅推荐排行(不交易)'
    return """<html><body style="font-family:'Microsoft YaHei',sans-serif;max-width:880px;margin:0 auto;padding:20px;background:#f8f9fa;">
<div style="text-align:center;margin-bottom:20px;">
    <h1 style="font-size:22px;color:#1F4E79;margin:0 0 5px 0;">核心资产多窗口投票轮动 · [%s]</h1>
    <p style="font-size:12px;color:#888;margin:0;">%s (Asia/Shanghai) | 实时行情源: <b>%s</b> | 模式: <b>%s</b></p>
</div>
%s
%s
%s
%s
%s
%s
%s
%s
<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;font-size:12px;color:#555;">
<b>策略说明</b>：每窗口 w 用近 w+1 个点(含当日实时价)做线性加权(1→2) log 最小二乘回归，
得分 = 年化斜率(e^(slope×250)−1) × 加权R²。仅 0 &lt; 得分 ≤ %.1f 为"合格"，
每窗口合格者按得分降序前 %d 名各记 1 票；跨窗口票数相加，<b>得票 ≥ %d（%d 窗口过半）</b>才可买入。
持仓 %d 只等权，缓冲前 %d 名（跌出才卖），无合格标的时空仓持币。
模拟交易成本：单边滑点 0.1%% + 佣金万2（最低5元），成交价=执行时刻实时价。
</div>
<div style="text-align:center;font-size:10px;color:#aaa;margin-top:25px;padding-top:15px;border-top:1px solid #eee;">
    核心资产多窗口投票轮动 · Blakever Trade · %s<br>
    策略来源: 聚宽 post/85092 金聂政 | 38池 / 窗口集%s / TOPK=%d / MIN_PASS=%d / SCORE_CAP=%.1f<br>
    本报告仅供研究参考，不构成投资建议。
</div>
</body></html>""" % (
        label, today, (_realtime_source or '失败'), mode_str,
        warn, acct_html, trade_html, hold_html, top_html, main_tbl, watch_tbl, recent_html,
        SCORE_CAP, TOPK, MIN_PASS, len(WINDOW_SET), PT.TARGET_NUM, PT.BUF_RANK,
        today, WINDOW_SET, TOPK, MIN_PASS, SCORE_CAP)


def send_email(subject, html, label):
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    msg = MIMEMultipart('mixed')
    msg['Subject'] = subject
    msg['From'] = SENDER
    msg['To'] = RECEIVER
    msg['Date'] = datetime.now().strftime('%a, %d %b %Y %H:%M:%S +0800')
    msg.attach(MIMEText(html, 'html', 'utf-8'))
    from reporting.smtp_helper import send_message
    send_message(msg, sender=SENDER, receiver=RECEIVER, password=PASSWORD)
    print('  [MAIL] 已发送: %s' % subject)


def send_failure_alert(label):
    now = datetime.now()
    subject = '[核心资产投票] ⚠️ 实时行情获取失败 监控已失效 - %s' % now.strftime('%Y-%m-%d %H:%M')
    body = ('<html><body style="font-family:\'Microsoft YaHei\',sans-serif;max-width:600px;margin:20px auto;">'
            '<h2 style="color:#C62828;">⚠️ 实时行情获取失败 — 监控已失效</h2>'
            '<p>核心资产投票任务于 <b>%s</b> 执行时，所有实时行情渠道均失败：</p>'
            '<table style="border-collapse:collapse;width:100%%;margin:10px 0;">'
            '<tr style="background:#FFEBEE;"><td style="padding:8px;border:1px solid #ddd;"><b>渠道</b></td>'
            '<td style="padding:8px;border:1px solid #ddd;"><b>状态</b></td></tr>'
            '<tr><td style="padding:8px;border:1px solid #ddd;">L1: westock CLI (腾讯自选股)</td>'
            '<td style="padding:8px;border:1px solid #ddd;color:#C62828;">❌ 失败</td></tr>'
            '<tr><td style="padding:8px;border:1px solid #ddd;">L2: 新浪财经 API</td>'
            '<td style="padding:8px;border:1px solid #ddd;color:#C62828;">❌ 失败</td></tr></table>'
            '<div style="background:#FFF3CD;border:1px solid #FFC107;padding:12px;border-radius:4px;">'
            '<b>严禁使用CSV收盘价冒充实时价，本次不生成排行报告，未执行任何模拟交易。</b></div>'
            '<p style="color:#888;font-size:11px;">核心资产投票 · Blakever Trade · 自动告警</p>'
            '</body></html>' % now.strftime('%Y-%m-%d %H:%M'))
    try:
        send_email(subject, body, label)
        return True
    except Exception as e:
        print('  [ALERT] 告警邮件失败: %s' % e)
        return False


def save_history(rows, label):
    try:
        hist = {}
        if HISTORY_FILE.exists():
            hist = json.loads(HISTORY_FILE.read_text(encoding='utf-8'))
        key = '%s|%s' % (datetime.now().strftime('%Y-%m-%d %H:%M'), label)
        hist[key] = [{'code': r['code'], 'name': r['name'], 'vote': r['vote'],
                      'ssum': r['ssum'], 'price': r['price']} for r in rows]
        keys = sorted(hist.keys())
        if len(keys) > 200:
            for k in keys[:-200]:
                del hist[k]
        HISTORY_FILE.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as e:
        print('  [WARN] 历史保存失败: %s' % e)


def main():
    ap = argparse.ArgumentParser(description='核心资产多窗口投票轮动 实盘推荐排行 + 模拟交易')
    ap.add_argument('--label', default='推荐排行')
    ap.add_argument('--no-email', action='store_true')
    ap.add_argument('--trade', action='store_true', help='执行模拟交易(纸面账户)')
    ap.add_argument('--reset-ledger', action='store_true', help='重置模拟账户为初始100万')
    args = ap.parse_args()

    today = get_latest_trading_date()
    now = datetime.now()
    print('=' * 74)
    print('  核心资产多窗口投票轮动 · %s' % args.label)
    print('  %s | 最新交易日 %s | 模式: %s'
          % (now.strftime('%Y-%m-%d %H:%M'), today,
             '模拟交易' if args.trade else '仅排行'))
    print('=' * 74)

    print('\n[1/5] 加载本地K线(前复权)...')
    _open_df, close_df = load_matrices(POOL)
    last = close_df.index[-1]
    print('  池 %d 只 | K线最新 %s' % (close_df.shape[1], last.date()))

    print('\n[2/5] 获取实时行情(三级兜底)...')
    realtime = fetch_realtime_prices(POOL)
    if not realtime:
        print('\n[FATAL] 实时行情全部失败, 发送告警并终止')
        send_failure_alert(args.label)
        sys.exit(1)

    print('\n[3/5] 计算多窗口投票排名...')
    rows, watch, detail, vote, n_scored = compute_ranking(close_df, realtime)

    print('\n  %-4s %-16s %-8s %6s %9s %9s %8s' % ('#', 'ETF', '代码', '得票', 'ssum', '现价', '涨跌'))
    print('  ' + '-' * 70)
    for i, r in enumerate(rows):
        print('  %-4d %-16s %-8s %4d/%d %9.4f %9.3f %+7.2f%%' %
              (i + 1, r['name'], r['code'], r['vote'], len(WINDOW_SET),
               r['ssum'], r['price'], r['change_pct']))
    if not rows:
        print('  (无达标标的 → 目标空仓)')
    if watch:
        print('\n  观察区: ' + ', '.join('%s(%d票)' % (w['name'], w['vote']) for w in watch[:8]))

    # ---- 模拟交易 ----
    paper = None
    if args.trade:
        print('\n[4/5] 执行模拟交易...')
        led = PT.load_ledger(reset=args.reset_ledger)
        PT.mark_to_market(led, realtime)

        # 一致性守卫: 有持仓但无成交记录 = 账本损坏, 提示重置
        if led['positions'] and not led.get('trades'):
            print('  [WARN] 账本异常: 有 %d 只持仓但成交记录为空, 建议加 --reset-ledger 重建'
                  % len(led['positions']))

        prev_ranks = {}
        for i, c in enumerate(led.get('prev_qualified') or []):
            prev_ranks[c] = i + 1

        date_str = now.strftime('%Y-%m-%d')
        already = (led.get('last_trade_date') == date_str)
        if already:
            print('  [TRADE] 今日(%s)已执行过模拟交易, 本次仅重估净值不重复下单' % date_str)
            trades = []
        else:
            ranked_codes = [r['code'] for r in rows]
            trades = PT.execute_trades(led, ranked_codes, vote, realtime,
                                       date_str, args.label, NAMES)
            led['last_trade_date'] = date_str

        led['prev_qualified'] = [r['code'] for r in rows]
        PT.record_nav(led, date_str, args.label)
        PT.save_ledger(led)
        metrics = PT.compute_metrics(led)

        for t in trades:
            if t['action'] == 'BUY':
                print('  [BUY ] %s(%s) @%.4f ×%d = ¥%s | %s'
                      % (t['name'], t['code'], t['price'], t['shares'],
                         format(t['amount'], ',.2f'), t['reason']))
            else:
                print('  [SELL] %s(%s) @%.4f ×%d = ¥%s | 盈亏 %+.2f%%'
                      % (t['name'], t['code'], t['price'], t['shares'],
                         format(t['amount'], ',.2f'), (t.get('pnl_pct') or 0) * 100))
        if not trades:
            print('  [TRADE] 本次无交易')
        print('  账户: 总资产 ¥%s | 现金 ¥%s | 累计 %s | 持仓 %d 只'
              % (format(metrics['total_value'], ',.2f'),
                 format(metrics['cash'], ',.2f'),
                 PT.fmt_pct(metrics['total_ret_pct']), len(led['positions'])))
        paper = {'ledger': led, 'trades': trades, 'metrics': metrics,
                 'prev_ranks': prev_ranks}
    else:
        print('\n[4/5] 跳过模拟交易(仅排行模式)')

    print('\n[5/5] 生成报告...')
    html = build_html(rows, watch, vote, n_scored, args.label,
                      bool(realtime), now.strftime('%Y-%m-%d %H:%M'), paper=paper)
    fp = REPORT_DIR / ('核心资产投票报告_%s.html' % now.strftime('%Y%m%d_%H%M'))
    fp.write_text(html, encoding='utf-8')
    print('  报告: %s' % fp)

    save_history(rows, args.label)

    if not args.no_email:
        top_s = ' / '.join(r['name'] for r in rows[:2]) if rows else '空仓'
        if paper:
            m = paper['metrics']
            subject = '[核心资产投票·模拟] %s · %s | 净值 ¥%s (%s)' % (
                args.label, top_s, format(m['total_value'], ',.0f'),
                PT.fmt_pct(m['total_ret_pct']))
        else:
            subject = '[核心资产投票] %s · %s' % (args.label, top_s)
        try:
            send_email(subject, html, args.label)
        except Exception as e:
            print('  [MAIL] 发送失败: %s' % e)

    print('\n' + '=' * 74)
    print('  完成 | 达标 %d 只 | 行情源 %s' % (len(rows), _realtime_source))
    print('=' * 74)


if __name__ == '__main__':
    main()
