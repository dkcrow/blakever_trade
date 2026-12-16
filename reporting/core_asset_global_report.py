#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心资产多窗口投票轮动 — 通用版 (美股 / 港股)

策略与 A 股 ETF 版完全一致: 7 窗口投票 [22~28], TOPK=4, MIN_PASS=4, SCORE_CAP=5.0,
双持等权 + 缓冲前 2。成分股池分别取七星美股版(26只) / 七星港股版(35只)。

用法:
    python reporting/core_asset_global_report.py --market us --label "美股午盘 [23:00]" --trade
    python reporting/core_asset_global_report.py --market hk --label "港股午盘 [14:00]" --trade

实时行情: L1 westock CLI(us/hk 前缀) -> L2 新浪(gb_/rt_hk_)逐只补齐
          覆盖率<90% 或 持仓缺价 -> 告警并禁止交易 (严禁 CSV 收盘价冒充实时价)
账本: reporting/core_asset_us_ledger.json / core_asset_hk_ledger.json (初始 100万 本币)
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
from core_asset_vote_backtest import mom_score

WINDOW_SET = [22, 23, 24, 25, 26, 27, 28]
TOPK = 4
MIN_PASS = len(WINDOW_SET) // 2 + 1     # 4
SCORE_CAP = 5.0
MAX_WIN = max(WINDOW_SET)               # 28
TARGET_NUM = 2
BUF_RANK = 2
MIN_COVERAGE = 0.90

REPORT_DIR = PROJECT_ROOT / 'reporting' / 'template'
REPORT_DIR.mkdir(parents=True, exist_ok=True)
SENDER = RECEIVER = '848786642@qq.com'
PASSWORD = 'ljbtvacrctjobfed'

C_UP, C_DOWN, C_FLAT, C_HEAD = '#DC3545', '#28A745', '#888', '#1F4E79'
_WESTOCK_CLI = Path.home() / '.local' / 'bin' / 'westock.exe'


# ================================================================
# 市场配置
# ================================================================
def market_config(market):
    if market == 'us':
        pool = ('NVDA,AMD,MU,LRCX,LITE,NFLX,GOOGL,NOW,ORCL,SNPS,EOG,NEM,CAT,GE,'
                'AMT,PANW,ZS,NET,IONQ,RKLB,SPCX,COHR,HOOD,WDC,ARM,STX').split(',')
        names = {
            'NVDA':'英伟达','AMD':'超威半导体','MU':'美光','LRCX':'泛林集团','LITE':'Lumentum',
            'NFLX':'奈飞','GOOGL':'谷歌','NOW':'ServiceNow','ORCL':'甲骨文','SNPS':'新思科技',
            'EOG':'EOG资源','NEM':'纽蒙特','CAT':'卡特彼勒','GE':'通用电气','AMT':'美国电塔',
            'PANW':'Palo Alto','ZS':'Zscaler','NET':'Cloudflare','IONQ':'IonQ','RKLB':'Rocket Lab',
            'SPCX':'SpaceX概念','COHR':'相干公司','HOOD':'Robinhood','WDC':'西部数据',
            'ARM':'Arm控股','STX':'希捷',
        }
        return dict(
            market='us', label_cn='美股版', pool=pool, names=names,
            data_dir=PROJECT_ROOT/'data'/'storage'/'stock_data'/'us',
            file_fmt='{code}.csv', prefix='us', currency='$', currency_cn='美元',
            ledger=PROJECT_ROOT/'reporting'/'core_asset_us_ledger.json',
            history=PROJECT_ROOT/'reporting'/'core_asset_us_ranking_history.json',
        )
    elif market == 'hk':
        # 与 backtest/hk_live_report.py 的 HK_POOL 完全一致 (35只)
        pool = ('00700,09988,01810,03690,09999,02513,00100,02162,02616,09969,02418,'
                '01357,00981,01347,00522,01093,01177,02338,02038,01378,00388,02388,'
                '02318,00939,02628,03988,09888,02899,03993,02618,01929,01113,06181,'
                '00669,09660').split(',')
        names = {
            '00700':'腾讯控股','09988':'阿里巴巴','01810':'小米集团','03690':'美团','09999':'网易',
            '02513':'智谱','00100':'MiniMax','02162':'康诺亚-B','02616':'基石药业-B',
            '09969':'诺诚健华','02418':'德银天下','01357':'美图公司','00981':'中芯国际',
            '01347':'华虹半导体','00522':'ASMPT','01093':'石药集团','01177':'中国生物制药',
            '02338':'潍柴动力','02038':'富智康集团','01378':'中国宏桥','00388':'港交所',
            '02388':'中银香港','02318':'中国平安','00939':'建设银行','02628':'中国人寿',
            '03988':'中国银行','09888':'百度','02899':'紫金矿业','03993':'洛阳钼业',
            '02618':'京东物流','01929':'周大福','01113':'长实集团','06181':'老铺黄金',
            '00669':'创科实业','09660':'地平线机器人',
        }
        return dict(
            market='hk', label_cn='港股版', pool=pool, names=names,
            data_dir=PROJECT_ROOT/'data'/'storage'/'stock_data'/'hk',
            file_fmt='hk{code}.csv', prefix='hk', currency='HK$', currency_cn='港元',
            ledger=PROJECT_ROOT/'reporting'/'core_asset_hk_ledger.json',
            history=PROJECT_ROOT/'reporting'/'core_asset_hk_ranking_history.json',
        )
    raise ValueError('unknown market: %s' % market)


CFG = None
_realtime_source = None


def _col(v, thr=0.005):
    if v is None:
        return C_FLAT
    return C_UP if v > thr else (C_DOWN if v < -thr else C_FLAT)


def _westock_cmd(*args, timeout=30):
    if _WESTOCK_CLI.exists():
        try:
            return subprocess.run([str(_WESTOCK_CLI), *args], capture_output=True,
                                  text=True, timeout=timeout)
        except Exception:
            pass
    js = Path.home()/'.workbuddy'/'plugins'/'marketplaces'/'experts'/'plugins'/\
         'stock-partner-team'/'skills'/'westock-data'/'scripts'/'index.js'
    return subprocess.run(['node', str(js), *args], capture_output=True, text=True,
                          timeout=timeout, cwd=str(js.parent))


def _expected_trading_date():
    """期望交易日(周末回退)。美股23:00任务对应美东当日交易, quote 的 time 即当日,
    故与港股一致取今天, 不做减一天(减一天会把当日行情全部误标 stale)。"""
    today = datetime.now()
    if today.weekday() == 5:
        today = today - timedelta(days=1)
    elif today.weekday() == 6:
        today = today - timedelta(days=2)
    return today.strftime('%Y-%m-%d')


# ================================================================
# 实时行情 — L1 westock / L2 新浪, 逐只补齐 + 校验
# ================================================================
def _fetch_westock(codes):
    prices = {}
    pre = CFG['prefix']
    tagged = [pre + c for c in codes]
    try:
        result = _westock_cmd('quote', ','.join(tagged), timeout=45)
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
                        col[h] = i
                    in_table = True
                continue
            if all(p.replace('-','').replace(':','').replace('.','') == '' for p in parts):
                continue
            if 'code' not in col or 'price' not in col:
                continue
            raw = parts[col['code']]
            try:
                p = float(parts[col['price']])
            except Exception:
                continue
            if p <= 0:
                continue
            chg, prev, qdate, vol = 0.0, 0.0, '', 0.0
            if 'change_percent' in col:
                try: chg = float(parts[col['change_percent']])
                except Exception: pass
            if 'prev_close' in col:
                try: prev = float(parts[col['prev_close']])
                except Exception: pass
            if 'time' in col:
                qdate = parts[col['time']].strip()
            if 'volume' in col:
                try: vol = float(parts[col['volume']])
                except Exception: pass
            key = raw[len(pre):] if raw.startswith(pre) else raw
            prices[key] = {'price': p, 'change_pct': round(chg, 2), 'prev_close': prev,
                           'quote_date': qdate, 'volume': vol, 'source': 'westock'}
    except Exception as e:
        print('  [RT] westock 异常: %s' % e)
    return prices


def _fetch_sina(codes):
    prices = {}
    market = CFG['market']
    for i in range(0, len(codes), 40):
        batch = codes[i:i+40]
        if market == 'us':
            tags = ['gb_%s' % c.lower() for c in batch]
            url = 'https://hq.sinajs.cn/list=%s' % ','.join(tags)
        else:
            tags = ['rt_hk%s' % c for c in batch]
            url = 'https://hq.sinajs.cn/list=%s' % ','.join(tags)
        try:
            req = urllib.request.Request(url, headers={'Referer':'https://finance.sina.com.cn',
                                                       'User-Agent':'Mozilla/5.0'})
            raw = urllib.request.urlopen(req, timeout=15).read().decode('gbk', errors='replace')
            for line in raw.strip().split('\n'):
                if market == 'us':
                    m = re.match(r'var hq_str_gb_(\w+)="(.+)"', line.strip())
                    if not m: continue
                    code, f = m.group(1).upper(), m.group(2).split(',')
                    if len(f) < 3: continue
                    try:
                        cur, chg = float(f[1]), float(f[2])
                        qdate = f[31].strip() if len(f) > 31 else ''
                    except (ValueError, IndexError):
                        continue
                    if cur > 0:
                        prices[code] = {'price':cur, 'change_pct':round(chg,2),
                                        'prev_close':0.0, 'quote_date':qdate,
                                        'volume':0.0, 'source':'sina'}
                else:
                    m = re.match(r'var hq_str_rt_hk(\d+)="(.+)"', line.strip())
                    if not m: continue
                    code, f = m.group(1), m.group(2).split(',')
                    if len(f) < 9: continue
                    try:
                        prev, cur, chg = float(f[3]), float(f[6]), float(f[8])
                        qdate = f[17].strip() if len(f) > 17 else ''
                        vol = float(f[12]) if len(f) > 12 else 0.0
                    except (ValueError, IndexError):
                        continue
                    if cur > 0:
                        prices[code] = {'price':cur, 'change_pct':round(chg,2),
                                        'prev_close':prev, 'quote_date':qdate,
                                        'volume':vol, 'source':'sina'}
        except Exception as e:
            print('  [RT] sina 异常: %s' % e)
    return prices


def fetch_realtime_prices(codes):
    global _realtime_source
    p1 = _fetch_westock(codes)
    missing = [c for c in codes if c not in p1]
    if p1:
        print('  [RT] L1-westock: %d/%d' % (len(p1), len(codes)))
    if missing:
        print('  [RT] L1 缺失 %d 只, L2-sina 补齐' % len(missing))
        p2 = _fetch_sina(missing)
        if p2:
            print('  [RT] L2-sina 补齐: %d/%d' % (len(p2), len(missing)))
        merged = dict(p1); merged.update(p2)
    else:
        merged = dict(p1)

    if not merged:
        _realtime_source = None
        print('  [RT] ⚠️ 全部渠道失败!')
        return {}

    coverage = len(merged) / float(len(codes))
    _realtime_source = ('westock' if not missing else ('westock+sina' if p1 else 'sina'))
    still_missing = [c for c in codes if c not in merged]
    print('  [RT] 源=%s | 覆盖 %d/%d (%.1f%%)'
          % (_realtime_source, len(merged), len(codes), coverage*100))

    expected = _expected_trading_date()
    stale = []
    for c, v in merged.items():
        qd = (v.get('quote_date') or '').strip()
        if qd and qd != expected:
            stale.append((c, qd))
    if stale:
        print('  [RT] ⚠️ 行情日期非 %s 的标的 %d 只: %s'
              % (expected, len(stale), ','.join('%s@%s' % x for x in stale[:8])))

    merged['_meta'] = {'source':_realtime_source, 'coverage':coverage,
                       'expected':len(codes), 'got':len(merged), 'missing':still_missing,
                       'stale':stale, 'expected_date':expected}
    return merged


# ================================================================
# 数据加载 + 排名
# ================================================================
def load_close():
    pool = CFG['pool']
    series = {}
    for code in pool:
        fp = CFG['data_dir'] / CFG['file_fmt'].format(code=code)
        if not fp.exists():
            continue
        df = pd.read_csv(fp)
        dcol = next((c for c in df.columns if c.lower().strip()=='date'), None)
        ccol = next((c for c in df.columns if c.lower().strip()=='close'), None)
        if not dcol or not ccol:
            continue
        df[dcol] = pd.to_datetime(df[dcol])
        s = pd.to_numeric(df[ccol], errors='coerce')
        s.index = df[dcol]
        series[code] = s.dropna().sort_index()
    return pd.DataFrame(series)


def compute_ranking(close_df, realtime):
    pool = CFG['pool']
    names = CFG['names']
    today_ts = pd.Timestamp(datetime.now().strftime('%Y-%m-%d'))
    last_kline = close_df.index[-1]
    hist = close_df.loc[close_df.index < today_ts] if last_kline >= today_ts else close_df

    scores, detail = {}, {}
    for code in pool:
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
            detail[code] = {'price':cur, 'change_pct':rt.get('change_pct',0.0),
                            'last_close':float(s.iloc[-1]),
                            'win_scores':{str(k):round(v,4) for k,v in sw.items()},
                            'mean_score':round(float(np.mean(list(sw.values()))),4)}

    vote = {c:0 for c in scores}
    ssum = {c:0.0 for c in scores}
    for win in WINDOW_SET:
        elig = []
        for code, sw in scores.items():
            if win not in sw: continue
            f = sw[win]
            if 0.0 < f <= SCORE_CAP:
                elig.append((f, code)); ssum[code] += f
        elig.sort(key=lambda t: -t[0])
        for rank, (_f, code) in enumerate(elig):
            if rank < TOPK: vote[code] += 1

    qualified = [c for c in scores if vote[c] >= MIN_PASS]
    qualified.sort(key=lambda e: (-vote[e], -ssum[e]))
    rows = []
    for c in qualified:
        d = detail[c]
        rows.append({'code':c,'name':names.get(c,c),'vote':vote[c],'ssum':round(ssum[c],4),
                     'price':d['price'],'change_pct':d['change_pct'],
                     'last_close':d['last_close'],'mean_score':d['mean_score'],
                     'win_scores':d['win_scores']})
    watch = []
    for c in scores:
        if vote[c] > 0 and c not in qualified:
            d = detail[c]
            watch.append({'code':c,'name':names.get(c,c),'vote':vote[c],
                          'ssum':round(ssum[c],4),'price':d['price'],
                          'change_pct':d['change_pct'],'mean_score':d['mean_score'],
                          'win_scores':d['win_scores']})
    watch.sort(key=lambda x: (-x['vote'], -x['ssum']))
    return rows, watch, detail, vote, len(scores)


# ================================================================
# 模拟交易 (市场独立账本)
# ================================================================
INITIAL_CASH = 1000000.0
SLIPPAGE, COMMISSION, MIN_COMMISSION, LOT = 0.001, 0.0002, 5.0, 1  # 美港股最小1股


def default_ledger():
    return {'initial_cash':INITIAL_CASH,'cash':INITIAL_CASH,'positions':{},'trades':[],
            'nav_history':[],'last_trade_date':None,'prev_qualified':[],
            'created':datetime.now().strftime('%Y-%m-%d %H:%M:%S')}


def load_ledger(reset=False):
    fp = CFG['ledger']
    if reset or not fp.exists():
        led = default_ledger(); save_ledger(led); return led
    try:
        led = json.loads(fp.read_text(encoding='utf-8'))
        for k, v in default_ledger().items():
            led.setdefault(k, v)
        return led
    except Exception as e:
        print('  [LEDGER] 读取失败, 重建: %s' % e)
        return default_ledger()


def save_ledger(led):
    CFG['ledger'].write_text(json.dumps(led, ensure_ascii=False, indent=2, default=str),
                             encoding='utf-8')


def position_value(led):
    return sum(p['shares'] * p.get('last_price', p['cost_price'])
               for p in led['positions'].values())


def total_value(led):
    return led['cash'] + position_value(led)


def mark_to_market(led, prices):
    for code, pos in led['positions'].items():
        rt = prices.get(code) or {}
        p = rt.get('price')
        if p and p > 0:
            pos['last_price'] = float(p)
            pos['change_pct'] = float(rt.get('change_pct', 0.0))
        else:
            pos.setdefault('last_price', pos['cost_price'])
            pos.setdefault('change_pct', 0.0)


def execute_trades(led, ranked, vote, prices, date_str, label, names):
    trades = []
    keep_set = set(ranked[:BUF_RANK])
    top_list = ranked[:TARGET_NUM]
    for code in list(led['positions'].keys()):
        if code in keep_set: continue
        rt = prices.get(code) or {}
        raw = float(rt.get('price') or 0)
        if raw <= 0:
            print('  [TRADE] %s 无实时价, 跳过卖出' % code); continue
        pos = led['positions'][code]
        exec_price = raw * (1 - SLIPPAGE)
        trade_val = pos['shares'] * exec_price
        comm = max(trade_val * COMMISSION, MIN_COMMISSION)
        led['cash'] += trade_val - comm
        pnl_pct = (exec_price - pos['cost_price'])/pos['cost_price'] if pos['cost_price']>0 else 0
        pnl_amt = (exec_price - pos['cost_price'])*pos['shares'] - comm
        trades.append({'date':date_str,'time':datetime.now().strftime('%H:%M'),'label':label,
                       'action':'SELL','code':code,'name':names.get(code,code),
                       'price':round(exec_price,4),'raw_price':round(raw,4),
                       'shares':pos['shares'],'amount':round(trade_val,2),
                       'commission':round(comm,2),'pnl_pct':round(pnl_pct,4),
                       'pnl_amt':round(pnl_amt,2),'vote':vote.get(code,0),
                       'reason':'跌出缓冲位(前%d)'%BUF_RANK,
                       'buy_date':pos.get('buy_date',''),
                       'total_value':round(total_value(led),2)})
        del led['positions'][code]

    held = list(led['positions'].keys())
    slots = TARGET_NUM - len(held)
    if slots > 0:
        to_buy = [c for c in top_list if c not in held][:slots]
        if to_buy:
            per_val = min(total_value(led)/TARGET_NUM, led['cash']/len(to_buy))
            for code in to_buy:
                rt = prices.get(code) or {}
                raw = float(rt.get('price') or 0)
                if raw <= 0:
                    print('  [TRADE] %s 无实时价, 跳过买入' % code); continue
                exec_price = raw * (1 + SLIPPAGE)
                budget = min(per_val, led['cash']/(1+COMMISSION+1e-9))
                shares = int(budget / exec_price // LOT) * LOT
                if shares <= 0: continue
                trade_val = shares * exec_price
                comm = max(trade_val*COMMISSION, MIN_COMMISSION)
                if trade_val + comm > led['cash'] + 0.01:
                    shares -= LOT
                    if shares <= 0: continue
                    trade_val = shares*exec_price
                    comm = max(trade_val*COMMISSION, MIN_COMMISSION)
                led['cash'] -= (trade_val + comm)
                led['positions'][code] = {
                    'name':names.get(code,code),'shares':shares,
                    'cost_price':round(exec_price,4),'last_price':round(raw,4),
                    'change_pct':float(rt.get('change_pct',0.0)),
                    'buy_date':date_str,'buy_time':datetime.now().strftime('%H:%M'),
                    'vote':vote.get(code,0)}
                trades.append({'date':date_str,'time':datetime.now().strftime('%H:%M'),
                       'label':label,'action':'BUY','code':code,'name':names.get(code,code),
                       'price':round(exec_price,4),'raw_price':round(raw,4),
                       'shares':shares,'amount':round(trade_val,2),
                       'commission':round(comm,2),'pnl_pct':None,'pnl_amt':None,
                       'vote':vote.get(code,0),
                       'reason':'投票%d票 达标买入'%vote.get(code,0),
                       'total_value':round(total_value(led),2)})
    led.setdefault('trades', []).extend(trades)
    return trades


def record_nav(led, date_str, label):
    tv = total_value(led)
    entry = {'date':date_str,'time':datetime.now().strftime('%H:%M'),'label':label,
             'value':round(tv,2),'cash':round(led['cash'],2),
             'ret_pct':round((tv/led['initial_cash']-1)*100,4),
             'holdings':[{'code':c,'name':p['name'],'shares':p['shares'],
                          'price':p.get('last_price'),'cost':p['cost_price']}
                         for c,p in led['positions'].items()]}
    if led['nav_history'] and led['nav_history'][-1]['date']==date_str:
        led['nav_history'][-1] = entry
    else:
        led['nav_history'].append(entry)
    return entry


def compute_metrics(led):
    tv, init, nav = total_value(led), led['initial_cash'], led['nav_history']
    sells = [t for t in led['trades'] if t['action']=='SELL']
    wins = [t for t in sells if (t.get('pnl_pct') or 0) > 0]
    m = {'total_value':round(tv,2),'cash':round(led['cash'],2),
         'position_value':round(position_value(led),2),
         'total_ret_pct':round((tv/init-1)*100,2),'nav_days':len(nav),
         'trade_count':len(led['trades']),'sell_count':len(sells),
         'win_rate_pct':round(len(wins)/len(sells)*100,1) if sells else None,
         'max_dd_pct':0.0,'cagr_pct':None,'sharpe':None}
    if len(nav) >= 2:
        vals = np.array([x['value'] for x in nav], dtype=float)
        pk = np.maximum.accumulate(vals)
        m['max_dd_pct'] = round(float(((pk-vals)/pk).max())*100,2)
        try:
            d0 = datetime.strptime(nav[0]['date'],'%Y-%m-%d')
            d1 = datetime.strptime(nav[-1]['date'],'%Y-%m-%d')
            days = (d1-d0).days
            if days >= 30:
                m['cagr_pct'] = round(((tv/init)**(365.0/days)-1)*100,2)
        except Exception: pass
        dr = np.diff(vals)/vals[:-1]
        if len(dr) > 2 and dr.std() > 0:
            m['sharpe'] = round(float(dr.mean()/dr.std()*np.sqrt(252)),3)
    return m


def fmt_pct(v, plus=True):
    if v is None: return '—'
    return ('%+.2f%%' if plus else '%.2f%%') % v


# ================================================================
# HTML 报告
# ================================================================
def _rank_table(data, title, note, prev_ranks, held_codes):
    if not data:
        return ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                '<h3 style="font-size:14px;color:%s;margin:0 0 10px;">%s</h3>'
                '<p style="color:#888;font-size:12px;">无标的</p></div>' % (C_HEAD, title))
    body = ''
    for i, r in enumerate(data):
        held = ' ●持' if r['code'] in held_codes else ''
        chg = r['change_pct']
        body += ('<tr style="background:%s;"><td>%d</td><td>%s</td><td>%s</td>'
                 '<td align="center"><b>%d</b>/%d</td><td align="right">%.4f</td>'
                 '<td align="right">%.3f</td><td align="right" style="color:%s;">%+.2f%%</td>'
                 '<td align="right">%.4f</td><td>%s</td></tr>'
                 % ('#E2EFDA' if i < TARGET_NUM else '#fff', i+1, r['name'], r['code'],
                    r['vote'], len(WINDOW_SET), r['ssum'], r['price'], _col(chg), chg,
                    r['mean_score'], held))
    return ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
            '<h3 style="font-size:14px;color:%s;margin:0 0 6px;">%s</h3>'
            '<p style="color:#888;font-size:11px;margin:0 0 8px;">%s</p>'
            '<div style="overflow-x:auto;"><table style="width:100%%;border-collapse:collapse;font-size:12px;">'
            '<tr style="background:%s;color:#fff;"><th>#</th><th>名称</th><th>代码</th><th>得票</th>'
            '<th align="right">ssum</th><th align="right">现价</th><th align="right">涨跌</th>'
            '<th align="right">均分</th><th>状态</th></tr>%s</table></div></div>'
            % (C_HEAD, title, note, C_HEAD, body))


def build_html(rows, watch, vote, n_scored, label, rt_ok, today, paper=None, meta=None):
    cur = CFG['currency']
    warn = ''
    if not rt_ok:
        warn = ('<div style="background:#C62828;color:#fff;padding:12px 18px;border-radius:6px;'
                'margin-bottom:12px;text-align:center;font-weight:bold;font-size:13px;">'
                '⚠️ 实时行情全部渠道获取失败 — 本报告价格不可信，监控已失效</div>')

    quality_html = ''
    if meta:
        cov = meta.get('coverage',0)*100
        stale, missing = meta.get('stale') or [], meta.get('missing') or []
        ok_cov = meta.get('coverage',0) >= MIN_COVERAGE
        bg, bd = ('#E8F5E9','#4CAF50') if (ok_cov and not stale) else ('#FFF3CD','#FFC107')
        extra = ''
        if stale:
            extra += ('<div style="margin-top:6px;color:#C62828;">⚠️ 行情日期非最新交易日(%s)的标的 %d 只: %s</div>'
                      % (meta.get('expected_date',''), len(stale), ', '.join('%s@%s'%x for x in stale[:8])))
        if missing:
            extra += ('<div style="margin-top:6px;color:#C62828;">⚠️ 未获取到行情 %d 只: %s</div>'
                      % (len(missing), ', '.join(missing[:12])))
        quality_html = ('<div style="background:%s;border:1px solid %s;padding:10px 14px;'
            'border-radius:6px;margin-bottom:12px;font-size:12px;"><b>📡 行情数据质量</b> &nbsp; '
            '来源 <b>%s</b> &nbsp;|&nbsp; 覆盖率 <b>%d/%d (%.1f%%)</b> &nbsp;|&nbsp; '
            '期望交易日 %s &nbsp;|&nbsp; 拉取时刻 %s%s</div>'
            % (bg, bd, meta.get('source','-'), meta.get('got',0), meta.get('expected',0), cov,
               meta.get('expected_date',''), datetime.now().strftime('%H:%M:%S'), extra))

    held_codes = set(paper['ledger']['positions'].keys()) if paper else set()
    prev_ranks = paper.get('prev_ranks',{}) if paper else {}

    acct_html = ''
    if paper:
        m = paper['metrics']
        ret_c = _col(m['total_ret_pct'])
        acct_html = (
            '<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
            '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">💼 模拟账户（初始 %s%s）</h3>'
            '<table style="width:100%%;border-collapse:collapse;font-size:12px;"><tr>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">总资产</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;font-weight:bold;">%s%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">累计收益</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;font-weight:bold;color:%s;">%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">可用现金</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%s%s</td></tr><tr>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">持仓市值</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%s%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">最大回撤</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;color:%s;">%s</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">年化/夏普</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%s / %s</td></tr><tr>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">净值天数</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%d</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">累计交易</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%d 笔</td>'
            '<td style="padding:6px 8px;background:#F8F9FA;border:1px solid #eee;">胜率</td>'
            '<td style="padding:6px 8px;border:1px solid #eee;">%s</td></tr></table></div>'
            % (C_HEAD, cur, format(int(paper['ledger']['initial_cash']),','),
               cur, format(m['total_value'],',.2f'), ret_c, fmt_pct(m['total_ret_pct']),
               cur, format(m['cash'],',.2f'), cur, format(m['position_value'],',.2f'),
               C_DOWN if m['max_dd_pct']>0 else C_FLAT,
               ('%.2f%%'%m['max_dd_pct']) if m['max_dd_pct'] else '0.00%',
               fmt_pct(m['cagr_pct']) if m['cagr_pct'] is not None else '—',
               ('%.3f'%m['sharpe']) if m['sharpe'] is not None else '—',
               m['nav_days'], m['trade_count'],
               ('%.1f%%'%m['win_rate_pct']) if m['win_rate_pct'] is not None else '—'))

    trade_html = ''
    if paper and paper.get('trades'):
        items = ''
        for t in paper['trades']:
            if t['action']=='BUY':
                items += ('<div style="background:#D4EDDA;padding:8px 12px;border-radius:4px;'
                    'margin:5px 0;font-size:12px;border-left:4px solid #28A745;"><b>买入</b> '
                    '%s(%s) @ %s%.4f × %d股 = %s%s | 得票%d | %s</div>'
                    % (t['name'],t['code'],cur,t['price'],t['shares'],cur,
                       format(t['amount'],',.2f'),t['vote'],t['reason']))
            else:
                pc = _col(t.get('pnl_pct'))
                items += ('<div style="background:#FCE4D6;padding:8px 12px;border-radius:4px;'
                    'margin:5px 0;font-size:12px;border-left:4px solid #DC3545;"><b>卖出</b> '
                    '%s(%s) @ %s%.4f × %d股 = %s%s | 盈亏 <b style="color:%s;">%+.2f%% (%s%+.2f)</b> | %s</div>'
                    % (t['name'],t['code'],cur,t['price'],t['shares'],cur,
                       format(t['amount'],',.2f'),pc,(t.get('pnl_pct') or 0)*100,
                       cur,t.get('pnl_amt') or 0,t['reason']))
        trade_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                      '<h3 style="font-size:15px;color:%s;margin:0 0 8px 0;">⚡ 本次交易</h3>%s</div>'
                      % (C_HEAD, items))
    elif paper:
        trade_html = ('<div style="background:#E8EAF6;padding:10px 15px;border-radius:6px;'
                      'margin-bottom:12px;font-size:12px;border-left:4px solid #3F51B5;">'
                      '<b>本次无交易</b> — 持仓与目标一致，无需调整</div>')

    hold_html = ''
    if paper:
        pos = paper['ledger']['positions']
        if pos:
            body = ''
            for code, p in pos.items():
                lp = p.get('last_price', p['cost_price'])
                mv = p['shares']*lp
                pnl = (lp-p['cost_price'])/p['cost_price']*100 if p['cost_price']>0 else 0
                body += ('<tr style="white-space:nowrap;"><td style="padding:3px 8px;">%s</td>'
                    '<td style="padding:3px 8px;">%s</td>'
                    '<td style="padding:3px 8px;text-align:right;">%s%.4f</td>'
                    '<td style="padding:3px 8px;text-align:right;">%s%.4f</td>'
                    '<td style="padding:3px 8px;text-align:right;color:%s;font-weight:bold;">%+.2f%%</td>'
                    '<td style="padding:3px 8px;text-align:right;">%s</td>'
                    '<td style="padding:3px 8px;text-align:right;">%s%s</td>'
                    '<td style="padding:3px 8px;text-align:right;color:%s;font-weight:bold;">%+.2f%%</td>'
                    '<td style="padding:3px 8px;white-space:nowrap;">%s</td></tr>'
                    % (code,p['name'],cur,p['cost_price'],cur,lp,_col(p.get('change_pct')),
                       p.get('change_pct',0.0),format(p['shares'],','),cur,format(mv,',.2f'),
                       _col(pnl),pnl,p.get('buy_date','')))
            hold_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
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
                % (C_HEAD,len(pos),C_HEAD,C_HEAD,C_HEAD,C_HEAD,C_HEAD,C_HEAD,C_HEAD,C_HEAD,C_HEAD,body))
        else:
            hold_html = ('<div style="background:#FFF3CD;padding:10px 15px;border-radius:6px;'
                'margin-bottom:12px;font-size:12px;color:#856404;"><b>当前空仓持币</b> — '
                '无标的达到 MIN_PASS=%d 票门槛或尚未建仓</div>' % MIN_PASS)

    top = rows[:2]
    if top:
        items = ''.join(
            '<div style="flex:1;background:#E8F5E9;border:1px solid #4CAF50;border-radius:6px;'
            'padding:12px;margin-right:8px;"><div style="font-size:12px;color:#666;">目标持仓 %d</div>'
            '<div style="font-size:17px;font-weight:600;color:#1B5E20;margin:4px 0;">%s</div>'
            '<div style="font-size:13px;color:#333;">%s &nbsp; 现价 <b>%s%.3f</b> &nbsp; '
            '<span style="color:%s;">%+.2f%%</span></div>'
            '<div style="font-size:12px;color:#666;margin-top:4px;">得票 <b>%d</b>/%d &nbsp; '
            '均分 %.4f &nbsp; ssum %.4f</div></div>'
            % (i+1,r['name'],r['code'],cur,r['price'],_col(r['change_pct']),r['change_pct'],
               r['vote'],len(WINDOW_SET),r['mean_score'],r['ssum'])
            for i,r in enumerate(top))
        top_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                    '<h3 style="font-size:15px;color:#1B5E20;margin:0 0 10px 0;">★ 目标持仓（双持等权）</h3>'
                    '<div style="display:flex;">%s</div></div>' % items)
    else:
        top_html = ('<div style="background:#FFF3CD;border:1px solid #FFC107;padding:12px;'
            'border-radius:6px;margin-bottom:12px;color:#856404;"><b>当前无标的达到 MIN_PASS=%d '
            '票门槛 → 目标空仓持币</b></div>' % MIN_PASS)

    main_tbl = _rank_table(rows, '%s投票排名 · 达标（vote ≥ %d）' % (CFG['label_cn'],MIN_PASS),
                           '排序: 得票降序 → ssum(各窗口合格分之和)降序 | ●持 = 当前模拟持仓',
                           prev_ranks, held_codes)
    watch_tbl = _rank_table(watch, '观察区（0 &lt; vote &lt; %d）' % MIN_PASS,
                            '有票但未达门槛, 不买入', prev_ranks, held_codes)

    recent_html = ''
    if paper:
        recent = paper['ledger']['trades'][-20:][::-1]
        if recent:
            body = ''
            for t in recent:
                bg = '#E2EFDA' if t['action']=='BUY' else '#FCE4D6'
                if t['action']=='SELL':
                    pnl_str, pnl_c = '%+.2f%%'%((t.get('pnl_pct') or 0)*100), _col(t.get('pnl_pct'))
                else:
                    pnl_str, pnl_c = '—', C_FLAT
                body += ('<tr style="background:%s;white-space:nowrap;"><td style="padding:4px 8px;">%s %s</td>'
                    '<td style="padding:4px 8px;font-weight:bold;">%s</td><td style="padding:4px 8px;">%s</td>'
                    '<td style="padding:4px 8px;color:#888;font-size:11px;">%s</td>'
                    '<td style="padding:4px 8px;text-align:right;">%s%.4f</td>'
                    '<td style="padding:4px 8px;text-align:right;">%s</td>'
                    '<td style="padding:4px 8px;font-size:11px;color:#555;">%s</td>'
                    '<td style="padding:4px 8px;text-align:right;font-weight:bold;color:%s;">%s</td></tr>'
                    % (bg,t['date'],t.get('time',''),'买入' if t['action']=='BUY' else '卖出',
                       t['name'],t['code'],cur,t['price'],format(t['shares'],','),t['reason'],
                       pnl_c,pnl_str))
            recent_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">最近20条交易记录</h3>'
                '<table style="width:100%%;border-collapse:collapse;font-size:12px;">'
                '<tr style="background:%s;color:#fff;"><th nowrap style="padding:6px 8px;">日期</th>'
                '<th nowrap style="padding:6px 8px;">方向</th><th nowrap style="padding:6px 8px;">标的</th>'
                '<th nowrap style="padding:6px 8px;">代码</th>'
                '<th nowrap style="padding:6px 8px;text-align:right;">价格</th>'
                '<th nowrap style="padding:6px 8px;text-align:right;">份额</th>'
                '<th nowrap style="padding:6px 8px;text-align:left;">理由</th>'
                '<th nowrap style="padding:6px 8px;text-align:right;">盈亏</th></tr>%s</table></div>'
                % (C_HEAD,C_HEAD,body))
        else:
            recent_html = ('<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;">'
                '<h3 style="font-size:15px;color:%s;margin:0 0 10px 0;">最近20条交易记录</h3>'
                '<p style="color:#888;font-size:12px;margin:0;">暂无交易</p></div>' % C_HEAD)

    mode_str = '模拟交易(纸面账户)' if paper else '仅推荐排行(不交易)'
    return """<html><body style="font-family:'Microsoft YaHei',sans-serif;max-width:880px;margin:0 auto;padding:20px;background:#f8f9fa;">
<div style="text-align:center;margin-bottom:20px;">
    <h1 style="font-size:22px;color:#1F4E79;margin:0 0 5px 0;">核心资产多窗口投票轮动 · %s · [%s]</h1>
    <p style="font-size:12px;color:#888;margin:0;">%s (Asia/Shanghai) | 实时行情源: <b>%s</b> | 模式: <b>%s</b> | 币种: %s</p>
</div>
%s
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
持仓 %d 只等权，缓冲前 %d 名（跌出才卖），无合格标的时空仓持币。成分股池取七星%s成分股(%d只)。
模拟交易成本：单边滑点 0.1%% + 佣金万2（最低5 %s），成交价=执行时刻实时价。
</div>
<div style="background:#fff;padding:15px;border-radius:8px;margin-bottom:12px;font-size:12px;color:#555;">
<b>行情兜底机制</b>：L1 westock CLI(腾讯自选股) → L2 新浪财经 API 逐只补齐缺失标的。
覆盖率低于 %.0f%% 判定监控失效并发告警邮件、终止任务；持仓标的若无实时价则<b>禁止交易</b>
（宁可不交易，也不用陈旧价格决策）。严禁使用本地 CSV 收盘价冒充实时价。
</div>
<div style="text-align:center;font-size:10px;color:#aaa;margin-top:25px;padding-top:15px;border-top:1px solid #eee;">
    核心资产多窗口投票轮动 · %s · Blakever Trade · %s<br>
    策略来源: 聚宽 post/85092 金聂政 | %s %d池 / 窗口集%s / TOPK=%d / MIN_PASS=%d / SCORE_CAP=%.1f<br>
    本报告仅供研究参考，不构成投资建议。
</div>
</body></html>""" % (
        CFG['label_cn'], label, today, (_realtime_source or '失败'), mode_str, CFG['currency_cn'],
        warn, quality_html, acct_html, trade_html, hold_html, top_html,
        main_tbl, watch_tbl, recent_html,
        SCORE_CAP, TOPK, MIN_PASS, len(WINDOW_SET), TARGET_NUM, BUF_RANK,
        CFG['market'].upper(), len(CFG['pool']), CFG['currency'],
        MIN_COVERAGE*100, CFG['label_cn'], today, CFG['label_cn'], len(CFG['pool']),
        WINDOW_SET, TOPK, MIN_PASS, SCORE_CAP)


def send_email(subject, html, label):
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    msg = MIMEMultipart('mixed')
    msg['Subject'], msg['From'], msg['To'] = subject, SENDER, RECEIVER
    msg['Date'] = datetime.now().strftime('%a, %d %b %Y %H:%M:%S +0800')
    msg.attach(MIMEText(html, 'html', 'utf-8'))
    from reporting.smtp_helper import send_message
    send_message(msg, sender=SENDER, receiver=RECEIVER, password=PASSWORD)
    print('  [MAIL] 已发送: %s' % subject)


def send_failure_alert(label, meta=None, held_missing=None):
    now = datetime.now()
    subject = '[核心资产投票·%s] ⚠️ 实时行情失效 - %s' % (CFG['label_cn'], now.strftime('%Y-%m-%d %H:%M'))
    rows = '<tr><td style="padding:8px;border:1px solid #ddd;">L1: westock CLI</td><td style="padding:8px;border:1px solid #ddd;color:#C62828;">❌ 失败</td></tr>'
    rows += '<tr><td style="padding:8px;border:1px solid #ddd;">L2: 新浪财经 API</td><td style="padding:8px;border:1px solid #ddd;color:#C62828;">❌ 失败</td></tr>'
    detail = ''
    if meta and meta.get('missing'):
        detail += '<p>缺失标的: %s</p>' % ', '.join(meta['missing'])
    if meta and meta.get('stale'):
        detail += '<p>行情陈旧: %s</p>' % ', '.join('%s@%s'%x for x in meta['stale'][:10])
    if held_missing:
        detail += '<p><b>持仓缺价(已禁止交易): %s</b></p>' % ', '.join(held_missing)
    body = ('<html><body style="font-family:\'Microsoft YaHei\',sans-serif;max-width:600px;margin:20px auto;">'
            '<h2 style="color:#C62828;">⚠️ 实时行情获取失败 — 监控已失效</h2>'
            '<p>任务于 <b>%s</b> 执行时行情不可信：</p>'
            '<table style="border-collapse:collapse;width:100%%;"><tr style="background:#FFEBEE;">'
            '<td style="padding:8px;border:1px solid #ddd;"><b>渠道</b></td>'
            '<td style="padding:8px;border:1px solid #ddd;"><b>状态</b></td></tr>%s</table>%s'
            '<div style="background:#FFF3CD;border:1px solid #FFC107;padding:12px;">'
            '<b>严禁使用CSV收盘价冒充实时价，本次不生成排行、不执行任何模拟交易。</b></div></body></html>'
            % (now.strftime('%Y-%m-%d %H:%M'), rows, detail))
    try:
        send_email(subject, body, label); return True
    except Exception as e:
        print('  [ALERT] 告警邮件失败: %s' % e); return False


def save_history(rows, label):
    fp = CFG['history']
    try:
        data = json.loads(fp.read_text(encoding='utf-8')) if fp.exists() else []
    except Exception:
        data = []
    data.append({'time':datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 'label':label,
                 'market':CFG['market'], 'rows':rows[:10]})
    fp.write_text(json.dumps(data[-200:], ensure_ascii=False, indent=2, default=str),
                  encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description='核心资产投票轮动 美股版/港股版 排行+模拟交易')
    ap.add_argument('--market', required=True, choices=['us','hk'])
    ap.add_argument('--label', default='推荐排行')
    ap.add_argument('--no-email', action='store_true')
    ap.add_argument('--trade', action='store_true')
    ap.add_argument('--reset-ledger', action='store_true')
    args = ap.parse_args()

    global CFG
    CFG = market_config(args.market)
    now = datetime.now()
    today = _expected_trading_date()
    print('=' * 74)
    print('  核心资产多窗口投票轮动 · %s · %s' % (CFG['label_cn'], args.label))
    print('  %s | 参考交易日 %s | 模式: %s'
          % (now.strftime('%Y-%m-%d %H:%M'), today, '模拟交易' if args.trade else '仅排行'))
    print('=' * 74)

    print('\n[1/5] 加载本地K线...')
    close_df = load_close()
    print('  池 %d 只 | K线最新 %s' % (close_df.shape[1], close_df.index[-1].date()))

    print('\n[2/5] 获取实时行情(L1 westock -> L2 sina + 覆盖率校验)...')
    realtime = fetch_realtime_prices(CFG['pool'])
    meta = realtime.pop('_meta', None)
    if not realtime:
        print('\n[FATAL] 实时行情全部失败, 告警并终止')
        send_failure_alert(args.label); sys.exit(1)
    if meta and meta['coverage'] < MIN_COVERAGE:
        print('\n[FATAL] 覆盖率 %.1f%% 低于阈值 %.0f%%, 告警并终止'
              % (meta['coverage']*100, MIN_COVERAGE*100))
        send_failure_alert(args.label, meta=meta); sys.exit(1)

    print('\n[3/5] 计算多窗口投票排名...')
    rows, watch, detail, vote, n_scored = compute_ranking(close_df, realtime)
    print('\n  %-4s %-16s %-10s %6s %9s %10s %8s' % ('#','标的','代码','得票','ssum','现价','涨跌'))
    print('  ' + '-' * 70)
    for i, r in enumerate(rows):
        print('  %-4d %-16s %-10s %4d/%d %9.4f %10.3f %+7.2f%%'
              % (i+1,r['name'],r['code'],r['vote'],len(WINDOW_SET),
                 r['ssum'],r['price'],r['change_pct']))
    if not rows:
        print('  (无达标标的 → 目标空仓)')
    if watch:
        print('\n  观察区: ' + ', '.join('%s(%d票)'%(w['name'],w['vote']) for w in watch[:8]))

    paper = None
    if args.trade:
        print('\n[4/5] 执行模拟交易...')
        led = load_ledger(reset=args.reset_ledger)
        held_missing = ['%s %s(%s)'%(p['name'],c,c) for c,p in led['positions'].items()
                        if not (realtime.get(c) or {}).get('price')]
        if held_missing:
            print('  [GUARD] 持仓标的实时价缺失, 禁止交易:')
            for x in held_missing: print('    - %s' % x)
            if not args.no_email: send_failure_alert(args.label, held_missing=held_missing)
            mark_to_market(led, realtime)
            record_nav(led, now.strftime('%Y-%m-%d'), args.label)
            save_ledger(led)
            sys.exit(1)
        mark_to_market(led, realtime)
        if led['positions'] and not led.get('trades'):
            print('  [WARN] 账本异常: 有 %d 只持仓但成交记录为空, 建议 --reset-ledger' % len(led['positions']))
        prev_ranks = {}
        for i, c in enumerate(led.get('prev_qualified') or []):
            prev_ranks[c] = i+1
        date_str = now.strftime('%Y-%m-%d')
        if led.get('last_trade_date') == date_str:
            print('  [TRADE] 今日已执行过, 仅重估净值')
            trades = []
        else:
            ranked_codes = [r['code'] for r in rows]
            trades = execute_trades(led, ranked_codes, vote, realtime, date_str,
                                    args.label, CFG['names'])
            led['last_trade_date'] = date_str
        led['prev_qualified'] = [r['code'] for r in rows]
        record_nav(led, date_str, args.label)
        save_ledger(led)
        metrics = compute_metrics(led)
        cur = CFG['currency']
        for t in trades:
            if t['action']=='BUY':
                print('  [BUY ] %s(%s) @%s%.4f ×%d = %s%s | %s'
                      % (t['name'],t['code'],cur,t['price'],t['shares'],cur,
                         format(t['amount'],',.2f'),t['reason']))
            else:
                print('  [SELL] %s(%s) @%s%.4f ×%d = %s%s | 盈亏 %+.2f%%'
                      % (t['name'],t['code'],cur,t['price'],t['shares'],cur,
                         format(t['amount'],',.2f'),(t.get('pnl_pct') or 0)*100))
        if not trades: print('  [TRADE] 本次无交易')
        print('  账户: 总资产 %s%s | 现金 %s%s | 累计 %s | 持仓 %d 只'
              % (cur,format(metrics['total_value'],',.2f'),cur,format(metrics['cash'],',.2f'),
                 fmt_pct(metrics['total_ret_pct']),len(led['positions'])))
        paper = {'ledger':led,'trades':trades,'metrics':metrics,'prev_ranks':prev_ranks}
    else:
        print('\n[4/5] 跳过模拟交易(仅排行)')

    print('\n[5/5] 生成报告...')
    html = build_html(rows, watch, vote, n_scored, args.label, bool(realtime),
                      now.strftime('%Y-%m-%d %H:%M'), paper=paper, meta=meta)
    fp = REPORT_DIR / ('核心资产投票%s报告_%s.html'
                       % (CFG['label_cn'], now.strftime('%Y%m%d_%H%M')))
    fp.write_text(html, encoding='utf-8')
    print('  报告: %s' % fp)
    save_history(rows, args.label)

    if not args.no_email:
        top_s = ' / '.join(r['name'] for r in rows[:2]) if rows else '空仓'
        if paper:
            m = paper['metrics']
            subject = '[核心资产投票·%s·模拟] %s · %s | 净值 %s%s (%s)' % (
                CFG['label_cn'], args.label, top_s, CFG['currency'],
                format(m['total_value'],',.0f'), fmt_pct(m['total_ret_pct']))
        else:
            subject = '[核心资产投票·%s] %s · %s' % (CFG['label_cn'], args.label, top_s)
        try:
            send_email(subject, html, args.label)
        except Exception as e:
            print('  [MAIL] 发送失败: %s' % e)

    print('\n' + '='*74)
    print('  完成 | 达标 %d 只 | 行情源 %s' % (len(rows), _realtime_source))
    print('='*74)


if __name__ == '__main__':
    main()
