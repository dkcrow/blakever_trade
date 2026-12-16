#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产多窗口投票轮动 — 实盘推荐排行报告

策略: 聚宽 post/85092 金聂政「ETF轮动优化，7年全正收益共18倍」
机制: 38池 / 窗口集[22~28] / TOPK=4 / MIN_PASS=4 / SCORE_CAP=5.0 / 双持等权+缓冲前2

本脚本仅生成【推荐排行】, 不执行任何交易。
实时行情三级兜底: L1 westock CLI → L2 新浪财经 → 全失败则发告警邮件(严禁用CSV收盘价冒充实时价)

用法:
    python reporting/core_asset_live_report.py --label "早盘推荐 [10:00]"
    python reporting/core_asset_live_report.py --label "午盘推荐 [14:00]" --no-email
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

DATA_DIR = PROJECT_ROOT / 'data' / 'storage' / 'stock_data' / 'etf'
REPORT_DIR = PROJECT_ROOT / 'reporting' / 'template'
REPORT_DIR.mkdir(parents=True, exist_ok=True)
HISTORY_FILE = PROJECT_ROOT / 'reporting' / 'core_asset_ranking_history.json'

SENDER = '848786642@qq.com'
RECEIVER = '848786642@qq.com'
PASSWORD = 'ljbtvacrctjobfed'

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
    # 未达标但有票的(观察区)
    watch = []
    for c in scores:
        if vote[c] > 0 and c not in qualified:
            d = detail[c]
            watch.append({
                'code': c, 'name': NAMES.get(c, c), 'vote': vote[c],
                'ssum': round(ssum[c], 4), 'price': d['price'],
                'change_pct': d['change_pct'], 'mean_score': d['mean_score'],
            })
    watch.sort(key=lambda x: (-x['vote'], -x['ssum']))

    return rows, watch, detail, vote, len(scores)


# ================================================================
# HTML 报告
# ================================================================
def build_html(rows, watch, vote, n_scored, label, rt_ok, today):
    warn = ''
    if not rt_ok:
        warn = ('<div style="background:#FFEBEE;border:2px solid #C62828;padding:12px;'
                'border-radius:6px;margin:14px 0;color:#C62828;">'
                '<b>⚠️ 实时行情全部渠道获取失败 — 本报告价格不可信，监控已失效</b></div>')

    top = rows[:2]
    top_html = ''
    if top:
        items = ''.join(
            '<div style="flex:1;background:#E8F5E9;border:1px solid #4CAF50;border-radius:6px;'
            'padding:12px;margin-right:8px;">'
            '<div style="font-size:12px;color:#666;">推荐持仓 %d</div>'
            '<div style="font-size:17px;font-weight:600;color:#1B5E20;margin:4px 0;">%s</div>'
            '<div style="font-size:13px;color:#333;">%s &nbsp; 现价 <b>%.3f</b> &nbsp; '
            '<span style="color:%s;">%+.2f%%</span></div>'
            '<div style="font-size:12px;color:#666;margin-top:4px;">得票 <b>%d</b>/%d &nbsp; '
            '窗口均分 %.4f &nbsp; ssum %.4f</div></div>'
            % (i + 1, r['name'], r['code'], r['price'],
               '#C62828' if r['change_pct'] >= 0 else '#2E7D32', r['change_pct'],
               r['vote'], len(WINDOW_SET), r['mean_score'], r['ssum'])
            for i, r in enumerate(top))
        top_html = ('<h3 style="margin:18px 0 8px;color:#1B5E20;">★ 推荐持仓（双持等权）</h3>'
                    '<div style="display:flex;">%s</div>' % items)
    else:
        top_html = ('<div style="background:#FFF3CD;border:1px solid #FFC107;padding:12px;'
                    'border-radius:6px;margin:14px 0;"><b>当前无标的达到 MIN_PASS=%d 票门槛 '
                    '→ 建议空仓持币</b></div>' % MIN_PASS)

    def tbl(data, title, note):
        if not data:
            return ('<h3 style="margin:18px 0 8px;">%s</h3>'
                    '<p style="color:#888;font-size:13px;">无</p>' % title)
        body = ''
        for i, r in enumerate(data):
            ws = r.get('win_scores')
            wcell = ''
            if ws:
                wcell = ' '.join(
                    '<span style="display:inline-block;min-width:44px;text-align:center;'
                    'padding:1px 3px;margin:1px;border-radius:3px;font-size:11px;'
                    'background:%s;">%s:%.2f</span>'
                    % ('#C8E6C9' if 0 < v <= SCORE_CAP else '#ECEFF1', k, v)
                    for k, v in sorted(ws.items(), key=lambda x: int(x[0])))
            else:
                wcell = '<span style="color:#888;">%.4f</span>' % r['mean_score']
            body += (
                '<tr style="background:%s;">'
                '<td style="padding:6px;border:1px solid #ddd;text-align:center;">%d</td>'
                '<td style="padding:6px;border:1px solid #ddd;"><b>%s</b><br>'
                '<span style="color:#888;font-size:11px;">%s</span></td>'
                '<td style="padding:6px;border:1px solid #ddd;text-align:center;">'
                '<b style="color:#1565C0;">%d</b>/%d</td>'
                '<td style="padding:6px;border:1px solid #ddd;text-align:right;">%.4f</td>'
                '<td style="padding:6px;border:1px solid #ddd;text-align:right;">%.3f</td>'
                '<td style="padding:6px;border:1px solid #ddd;text-align:right;color:%s;">%+.2f%%</td>'
                '<td style="padding:6px;border:1px solid #ddd;">%s</td></tr>'
                % ('#F5F5F5' if i % 2 else '#fff', i + 1, r['name'], r['code'],
                   r['vote'], len(WINDOW_SET), r['ssum'], r['price'],
                   '#C62828' if r['change_pct'] >= 0 else '#2E7D32', r['change_pct'], wcell))
        return (
            '<h3 style="margin:18px 0 8px;">%s</h3>'
            '<p style="color:#666;font-size:12px;margin:0 0 6px;">%s</p>'
            '<table style="border-collapse:collapse;width:100%%;font-size:13px;">'
            '<tr style="background:#1565C0;color:#fff;">'
            '<th style="padding:7px;border:1px solid #ddd;width:36px;">#</th>'
            '<th style="padding:7px;border:1px solid #ddd;">ETF</th>'
            '<th style="padding:7px;border:1px solid #ddd;width:56px;">得票</th>'
            '<th style="padding:7px;border:1px solid #ddd;width:70px;">ssum</th>'
            '<th style="padding:7px;border:1px solid #ddd;width:70px;">现价</th>'
            '<th style="padding:7px;border:1px solid #ddd;width:70px;">涨跌</th>'
            '<th style="padding:7px;border:1px solid #ddd;">各窗口得分(绿=合格 0&lt;f≤%.1f)</th>'
            '</tr>%s</table>' % (title, note, SCORE_CAP, body))

    main_tbl = tbl(rows, '达标排行（vote ≥ %d）' % MIN_PASS,
                   '排序: 得票降序 → ssum(各窗口合格分之和)降序')
    watch_tbl = tbl(watch, '观察区（0 &lt; vote &lt; %d）' % MIN_PASS,
                    '有票但未达门槛, 不建议买入')

    return """<html><body style="font-family:'Microsoft YaHei',sans-serif;max-width:920px;margin:18px auto;color:#222;">
<h2 style="color:#1565C0;margin-bottom:4px;">核心资产多窗口投票轮动 · %s</h2>
<p style="color:#666;font-size:13px;margin:2px 0;">%s | 实时行情源: <b>%s</b> | 参与打分 %d 只 | 达标 %d 只</p>
<p style="color:#888;font-size:12px;margin:2px 0;">策略来源: 聚宽 post/85092 金聂政 | 38池 / 窗口集%s / TOPK=%d / MIN_PASS=%d / SCORE_CAP=%.1f / 双持等权+缓冲前2</p>
%s
%s
%s
%s
<div style="background:#F5F5F5;border-left:4px solid #1565C0;padding:10px 14px;margin:18px 0;font-size:12px;color:#555;">
<b>策略说明</b>：每窗口 w 用近 w+1 个点(含当日实时价)做线性加权(1→2) log 最小二乘回归，
得分 = 年化斜率(e^(slope×250)−1) × 加权R²。仅 0 &lt; 得分 ≤ %.1f 为"合格"，
每窗口合格者按得分降序前 %d 名各记 1 票；跨窗口票数相加，<b>得票 ≥ %d（%d 窗口过半）</b>才可买入。
本报告<b>仅为推荐排行，不执行交易</b>。9:30 开盘决策口径，回测按当日开盘价成交。
</div>
<p style="color:#999;font-size:11px;border-top:1px solid #eee;padding-top:8px;">
核心资产多窗口投票轮动 · Blakever Trade · 自动生成，请勿回复</p>
</body></html>""" % (
        label, today, (_realtime_source or '失败'), n_scored, len(rows),
        WINDOW_SET, TOPK, MIN_PASS, SCORE_CAP, warn, top_html, main_tbl, watch_tbl,
        SCORE_CAP, TOPK, MIN_PASS, len(WINDOW_SET))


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
            '<p>核心资产投票排行任务于 <b>%s</b> 执行时，所有实时行情渠道均失败：</p>'
            '<ul><li>L1: westock CLI ❌</li><li>L2: 新浪财经 API ❌</li></ul>'
            '<div style="background:#FFF3CD;border:1px solid #FFC107;padding:12px;border-radius:4px;">'
            '<b>严禁使用CSV收盘价冒充实时价，本次不生成排行报告。</b></div>'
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
    ap = argparse.ArgumentParser(description='核心资产多窗口投票轮动 实盘推荐排行')
    ap.add_argument('--label', default='推荐排行')
    ap.add_argument('--no-email', action='store_true')
    args = ap.parse_args()

    today = get_latest_trading_date()
    now = datetime.now()
    print('=' * 74)
    print('  核心资产多窗口投票轮动 · %s' % args.label)
    print('  %s | 最新交易日 %s' % (now.strftime('%Y-%m-%d %H:%M'), today))
    print('=' * 74)

    print('\n[1/4] 加载本地K线(前复权)...')
    _open_df, close_df = load_matrices(POOL)
    last = close_df.index[-1]
    print('  池 %d 只 | K线最新 %s' % (close_df.shape[1], last.date()))

    print('\n[2/4] 获取实时行情(三级兜底)...')
    realtime = fetch_realtime_prices(POOL)
    if not realtime:
        print('\n[FATAL] 实时行情全部失败, 发送告警并终止')
        send_failure_alert(args.label)
        sys.exit(1)

    print('\n[3/4] 计算多窗口投票排名...')
    rows, watch, detail, vote, n_scored = compute_ranking(close_df, realtime)

    print('\n  %-4s %-16s %-8s %6s %9s %9s %8s' % ('#', 'ETF', '代码', '得票', 'ssum', '现价', '涨跌'))
    print('  ' + '-' * 70)
    for i, r in enumerate(rows):
        print('  %-4d %-16s %-8s %4d/%d %9.4f %9.3f %+7.2f%%' %
              (i + 1, r['name'], r['code'], r['vote'], len(WINDOW_SET),
               r['ssum'], r['price'], r['change_pct']))
    if not rows:
        print('  (无达标标的 → 建议空仓)')
    if watch:
        print('\n  观察区: ' + ', '.join('%s(%d票)' % (w['name'], w['vote']) for w in watch[:8]))

    print('\n[4/4] 生成报告...')
    html = build_html(rows, watch, vote, n_scored, args.label,
                      bool(realtime), now.strftime('%Y-%m-%d %H:%M'))
    fp = REPORT_DIR / ('核心资产投票报告_%s.html' % now.strftime('%Y%m%d_%H%M'))
    fp.write_text(html, encoding='utf-8')
    print('  报告: %s' % fp)

    save_history(rows, args.label)

    if not args.no_email:
        top_s = ' / '.join(r['name'] for r in rows[:2]) if rows else '空仓'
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
