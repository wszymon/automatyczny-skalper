# STANDARD LIBRARY: JSON serialization, numerical checks, SQLite storage, statistics, threads, timestamps and browser launching. The alias st refers to statistics.
import json, math, sqlite3, statistics as st, threading, time, webbrowser
# Path provides filesystem paths that work across operating systems.
from pathlib import Path
# Date/time helpers are imported but not used by the current implementation.
from datetime import datetime, timezone
# urllib sends public HTTP requests to Bybit; Request allows custom HTTP headers.
from urllib.request import urlopen, Request
# Encode query parameters safely for inclusion in a URL.
from urllib.parse import urlencode
# Build an asynchronous context manager for server startup and shutdown.
from contextlib import asynccontextmanager
# EXTERNAL DEPENDENCY: FastAPI defines HTTP endpoints and returns HTTP errors.
from fastapi import FastAPI, HTTPException
# Return the HTML dashboard directly instead of JSON.
from fastapi.responses import HTMLResponse
# EXTERNAL DEPENDENCY: Uvicorn runs the local ASGI web server.
import uvicorn

# Resolve the application folder, regardless of the current working directory.
ROOT = Path(__file__).resolve().parent
# Supported USDT spot markets. Preserve the legacy BTC database.
SYMBOLS = ('BTCUSDT','ETHUSDT','LINKUSDT','SOLUSDT','XRPUSDT','DOGEUSDT','HYPEUSDT')
ACTIVE_SYMBOL = 'BTCUSDT'
MARKET_EPOCH = 0


def db_path(symbol):
    if symbol not in SYMBOLS: raise ValueError('Unsupported instrument')
    return ROOT / ('skalper.sqlite3' if symbol=='BTCUSDT' else f'skalper_{symbol}.sqlite3')
# Public Bybit Global API base URL; no credentials or order endpoints are used.
API = 'https://api.bybit.com'
# Simulation assumptions: 0.1% fee per side, 0.02% adverse slippage per side, 25% of available cash allocated per entry.
FEE, SLIP, FRACTION = .001, .0002, .25
# Internal strategy identifiers mapped to human-readable labels.
NAMES = {'ema': 'EMA Pullback', 'bb': 'Bollinger + RSI', 'vol': 'Volume Breakout', 'multi': 'Multi-Indicator Trend'}
# A reentrant lock serializes shared-state access by the market worker and HTTP handlers.
LOCK = threading.RLock()
# This event signals the background worker to stop.
STOP = threading.Event()
# Latest bid/ask quote, local receipt time, error message and chart history; zero prices mean no quote has arrived yet.
market = {'bid': 0, 'ask': 0, 'time': 0, 'error': 'Oczekiwanie na dane', 'charts': {}}


# PERSISTENCE: save one wallet, keyed by strategy and timeframe. Its complete state is serialized as JSON.
def save(key, p, symbol=None):
    # Explicit symbol during loading; live saves occur under LOCK.
    with sqlite3.connect(db_path(symbol or ACTIVE_SYMBOL)) as con:
        # Insert a new wallet row or replace the existing row with the same primary key. SQL placeholders bind values safely.
        con.execute('INSERT OR REPLACE INTO wallets VALUES (?,?)', (key, json.dumps(p)))


# Load persisted wallets, creating missing ones on first launch.
def load(symbol):
    with sqlite3.connect(db_path(symbol)) as con:
        # Create the storage table if it does not already exist.
        con.execute('CREATE TABLE IF NOT EXISTS wallets (id TEXT PRIMARY KEY, data TEXT)')
        # Read all rows into a dictionary keyed by wallet ID.
        old = dict(con.execute('SELECT id,data FROM wallets'))
    # Prepare the in-memory wallet collection.
    result = {}
    # Each strategy has a separate wallet for each of the two timeframes.
    for name in NAMES:
        for interval in (1, 5):
            # Combine the strategy identifier and timeframe into a unique key, such as ema-1.
            key = f'{name}-{interval}'
            # Restore saved data or initialize 1000 USDT cash, no position, empty history, equity peak, drawdown, last candle and inactive status.
            p = json.loads(old[key]) if key in old else dict(cash=1000., pos=None, history=[], peak=1000., dd=0., last=0, status='off')
            # Migrate older persisted LONG positions and trades without discarding history.
            if p['pos']: p['pos'].setdefault('side','LONG')
            for trade in p['history']: trade.setdefault('side','LONG')
            # After restart, do not resume entries automatically; any saved open position is scheduled for closing when market data returns.
            p['status'] = 'stopping' if p['pos'] else 'off'
            # Register the wallet in memory and persist its initialized state.
            result[key] = p
            save(key, p, symbol)
    # Return all eight independent wallets.
    return result


# Initialize persistent wallet state when the Python module is loaded.
wallets = load(ACTIVE_SYMBOL)


# MARKET DATA: call a public Bybit V5 market endpoint. Extra keyword arguments become query parameters.
def api(path, symbol, **params):
    # Every request uses an explicit, validated instrument snapshot.
    if symbol not in SYMBOLS: raise ValueError('Unsupported instrument')
    url = API + '/v5/market/' + path + '?' + urlencode(dict(category='spot', symbol=symbol, **params))
    # Send the GET request with a custom user agent and an eight-second timeout.
    with urlopen(Request(url, headers={'User-Agent': 'PaperScalper/0.1'}), timeout=8) as response:
        # Decode the response body from JSON into Python objects.
        data = json.load(response)
    # Bybit may report an application-level error even when HTTP succeeds.
    if data['retCode'] != 0:
        # Raise its error message so the worker can display it in the dashboard.
        raise RuntimeError(data['retMsg'])
    # Return the complete successful API response.
    return data


# Request historical candles for the selected timeframe (in minutes).
def candles(interval,symbol):
    # Fetch up to 300 recent candles to provide indicator warm-up history.
    data = api('kline', symbol, interval=str(interval), limit=300)
    # Use the exchange response timestamp in milliseconds to determine candle completion.
    now = int(data['time'])
    # Keep only closed candles and sort from oldest to newest. Each row is [start_ms, open, high, low, close, volume].
    return sorted([list(map(float, row[:6])) for row in data['result']['list'] if int(row[0])+interval*60000 <= now])


# INDICATORS: exponential moving average (EMA) of a price series over n periods.
def ema(xs, n):
    # Seed the EMA with the oldest available value.
    v = xs[0]
    # Process subsequent observations chronologically.
    for x in xs[1:]:
        # Apply the EMA smoothing factor 2/(n+1), giving recent prices greater weight.
        v += 2/(n+1)*(x-v)
    # Return the latest EMA value.
    return v


# Wilder's smoothing, used by RSI, ATR and ADX; the default period is 14.
def wild(xs, n=14):
    # Initialize with the arithmetic mean of the first n observations.
    v = sum(xs[:n])/n
    # Apply the recursive Wilder average to the remaining observations.
    for x in xs[n:]:
        # Retain (n-1)/n of the previous smoothed value and add 1/n of the new observation.
        v = (v*(n-1)+x)/n
    return v


# Relative Strength Index (RSI), measuring upward versus downward price movement.
def rsi(xs):
    # Calculate the difference between each closing price and its predecessor.
    d = [b-a for a,b in zip(xs,xs[1:])]
    # Smooth gains and absolute losses independently; negative changes do not contribute to gains.
    up, down = wild([max(x,0) for x in d]), wild([max(-x,0) for x in d])
    # Convert the smoothed gain/loss ratio to a 0–100 scale; return neutral 50 when both averages are zero.
    return 100*up/(up+down) if up+down else 50


# True range for each candle after the first one.
def tr(c):
    # Take the maximum of the current high-low range and the two gaps from the previous close; Wilder smoothing of these values gives ATR.
    return [max(b[2]-b[3], abs(b[2]-a[4]), abs(b[3]-a[4])) for a,b in zip(c,c[1:])]


# Average Directional Index (ADX), a trend-strength measure rather than a direction signal.
def adx(c):
    # Collect positive and negative directional movement (+DM and -DM).
    plus, minus = [], []
    # Compare each candle with its immediate predecessor.
    for a,b in zip(c,c[1:]):
        # u is the increase in high; d is the decrease in low.
        u,d = b[2]-a[2], a[3]-b[3]
        # Retain positive upward movement only when it dominates downward movement.
        plus.append(u if u>max(d,0) else 0)
        # Retain positive downward movement only when it dominates upward movement.
        minus.append(d if d>max(u,0) else 0)
    # Collect directional index (DX) values after the 14-period warm-up.
    dx = []
    # For every available historical prefix, calculate the smoothed directional movements.
    for i in range(14,len(plus)+1):
        p,m = wild(plus[:i]), wild(minus[:i])
        # Calculate DX as the normalized absolute difference of smoothed movements. The common true-range divisor cancels in this ratio; use zero if both are zero.
        dx.append(100*abs(p-m)/(p+m) if p+m else 0)
    # Apply Wilder smoothing to DX to obtain the latest ADX.
    return wild(dx)


# Bollinger Bands using the last 20 closes and two population standard deviations.
def bands(xs):
    # m is the middle moving average; d is twice the population standard deviation.
    m = st.mean(xs[-20:]); d = 2*st.pstdev(xs[-20:])
    # Return the lower band, middle band and upper band, in that order.
    return m-d,m,m+d


# MULTI-INDICATOR TREND: independent implementation of the signal-producing
# parts of historical SSL Hybrid and QQE MOD (Mihkel00), not a full Pine port.
# SSL reference: https://github.com/JakebZeigler/TradingView/blob/master/Clones/SSL%20Hybrid.pine
# QQE reference: https://github.com/edyatl/qqe-mod
# The continuation and exit-arrow plots are not used in this entry model.
def ema_series(xs,n):
    out=[xs[0]]
    alpha=2/(n+1)
    for x in xs[1:]: out.append(out[-1]+alpha*(x-out[-1]))
    return out


def weighted(xs):
    n=len(xs)
    return sum(i*v for i,v in enumerate(xs,1))/(n*(n+1)/2)


def hull(xs,n=60):
    # HMA: weighted average of the difference of the half/full length WMAs.
    root=int(math.sqrt(n)+.5)
    y=[]
    for end in range(len(xs)-root+1,len(xs)+1):
        y.append(2*weighted(xs[end-n//2:end])-weighted(xs[end-n:end]))
    return weighted(y)


def rsi_series(xs,n=6):
    delta=[b-a for a,b in zip(xs,xs[1:])]
    up=sum(max(d,0) for d in delta[:n])/n
    down=sum(max(-d,0) for d in delta[:n])/n
    out=[100*up/(up+down) if up+down else 50.]
    for d in delta[n:]:
        up=(up*(n-1)+max(d,0))/n
        down=(down*(n-1)+max(-d,0))/n
        out.append(100*up/(up+down) if up+down else 50.)
    return out


def qqe_trailing(smoothed,factor):
    # RSI volatility is smoothed twice over 11 periods (2*6-1).
    delta=[abs(b-a) for a,b in zip(smoothed,smoothed[1:])]
    distance=ema_series(ema_series(delta,11),11)
    value=smoothed[1]
    lower=[value-factor*distance[0]]
    upper=[value+factor*distance[0]]
    trend=1
    line=[lower[0]]
    for i in range(1,len(distance)):
        a,b=smoothed[i],smoothed[i+1]
        l,u=lower[-1],upper[-1]
        gap=factor*distance[i]
        lower.append(max(l,b-gap) if a>l and b>l else b-gap)
        upper.append(min(u,b+gap) if a<u and b<u else b+gap)
        if i>=2:
            # Pine cross compares the current and previous shifted bands.
            cross_upper=(b>u and a<=upper[-3]) or (b<u and a>=upper[-3])
            cross_lower=(b>l and a<=lower[-3]) or (b<l and a>=lower[-3])
            if cross_upper: trend=1
            elif cross_lower: trend=-1
        line.append(lower[-1] if trend==1 else upper[-1])
    return line


def qqe_colors(xs):
    # Both original RSI inputs use length 6 and smoothing 5.
    smoothed=ema_series(rsi_series(xs,6),5)
    primary=qqe_trailing(smoothed,3.)
    # The second factor (1.61) affects the plotted secondary trailing line,
    # not the blue/red histogram condition; its threshold is +/-3.
    result=[]
    for end in (len(primary)-1,len(primary)):
        sample=[v-50 for v in primary[end-50:end]]
        middle=st.mean(sample); width=.35*st.pstdev(sample)
        momentum=smoothed[end]-50
        result.append(1 if momentum>3 and momentum>middle+width else
                      -1 if momentum<-3 and momentum<middle-width else 0)
    return result


def multi_signal(c):
    # The original baseline color uses HMA 60 +/- EMA(true range,60)*0.2.
    # A new trade requires the first closed candle of full directional agreement.
    xs=[r[4] for r in c]
    baseline=[hull(xs[:-1]),hull(xs)]
    ranges=ema_series(tr(c),60)
    ema200=ema_series(xs,200)
    macd=[a-b for a,b in zip(ema_series(xs,12),ema_series(xs,26))]
    macd_signal=ema_series(macd,9)
    filters=[]
    for j in (-2,-1):
        price=xs[j]; base=baseline[j]
        filters.append(1 if price>ema200[j] and price>base+.2*ranges[j] and macd[j]>macd_signal[j] else
                       -1 if price<ema200[j] and price<base-.2*ranges[j] and macd[j]<macd_signal[j] else 0)
    if not filters[-1]: return None
    qqe=qqe_colors(xs)
    agree=[f if f==q else 0 for f,q in zip(filters,qqe)]
    if not agree[-1] or agree[-1]==agree[0]: return None
    # Fixed stop beyond the HMA baseline with a 0.1 ATR buffer (WMA 14).
    # This stop/first-agreement rule is our test convention, not a Pine default.
    buffer=.1*weighted(tr(c)[-14:])
    if agree[-1]==1: return 'LONG', baseline[-1]-buffer, None, 2
    return 'SHORT', baseline[-1]+buffer, None, 2


# STRATEGIES: return (side, stop price, fixed target, reward/risk multiple), or None.
def signal(name,c):
    # Require enough closed candles to warm up EMA 200 and the other indicators.
    if len(c)<220: return None
    if name=='multi': return multi_signal(c)
    x = [r[4] for r in c]; a,b = c[-2:]; price = x[-1]
    low = min(r[3] for r in c[-5:]); high = max(r[2] for r in c[-5:])
    atr = wild(tr(c))
    if atr <= 0: return None
    # Strategy 1: follow the trend after a pullback to the fast EMA.
    if name=='ema':
        e9,e21,e200 = (ema(x,n) for n in (9,21,200))
        previous_e9 = ema(x[:-1],9); strength = rsi(x)
        # LONG: bullish EMA alignment, pullback and rebound, RSI 50-70.
        if price>e9>e21>e200 and a[3]<=previous_e9 and a[4]<=previous_e9 and 50<strength<70:
            return 'LONG', low-.1*atr, None, 1.5
        # SHORT: bearish EMA alignment, upward pullback and rejection, RSI 30-50.
        if price<e9<e21<e200 and a[2]>=previous_e9 and a[4]>=previous_e9 and 30<strength<50:
            return 'SHORT', high+.1*atr, None, 1.5
    # Strategy 2: mean reversion inside a relatively weak trend.
    elif name=='bb':
        lower,mid,upper = bands(x); prev_lower,_,prev_upper = bands(x[:-1])
        previous_rsi,current_rsi = rsi(x[:-1]),rsi(x)
        # LONG: recover from below the lower band and cross RSI 30 upward.
        if a[4]<prev_lower and previous_rsi<30<=current_rsi and lower<price<mid and adx(c)<25:
            return 'LONG', low-.1*atr, mid, None
        # SHORT: return from above the upper band and cross RSI 70 downward.
        if a[4]>prev_upper and previous_rsi>70>=current_rsi and mid<price<upper and adx(c)<25:
            return 'SHORT', high+.1*atr, mid, None
    # Strategy 3: break above or below a narrow twenty-candle range on strong volume.
    elif name=='vol':
        prev=c[-21:-1]; hi=max(r[2] for r in prev); lo=min(r[3] for r in prev)
        if hi-lo <= 4*atr and b[5]>=1.5*st.mean(r[5] for r in prev) and b[5]>0:
            if price>hi: return 'LONG', hi-.5*atr, None, 2
            if price<lo: return 'SHORT', lo+.5*atr, None, 2
    # A lack of a qualifying signal means the wallet stays flat.
    return None


# PAPER TRADING: both directions are synthetic positions on public spot quotes.
# There are no actual orders, borrowing, leverage, funding fees or exchange liquidation rules.
def enter(p,sig,bid,ask,now):
    # Never replace an existing position with a new signal.
    if p['pos']: return False
    side,sl,tp,rr=sig
    # Buy at ask with adverse slippage; sell short at bid with adverse slippage.
    if side=='LONG':
        entry=ask*(1+SLIP)
        tp=entry+rr*(entry-sl) if rr else tp
        if not 0<sl<bid<entry<tp: return False
    elif side=='SHORT':
        entry=bid*(1-SLIP)
        tp=entry-rr*(sl-entry) if rr else tp
        if not 0<tp<entry<ask<sl: return False
    else:
        return False
    # Reserve 25% of available cash, including an entry fee, in either direction.
    cost=p['cash']*FRACTION; qty=cost/(entry*(1+FEE))
    if qty<=0 or not math.isfinite(qty): return False
    p['cash']-=cost
    p['pos']=dict(side=side, entry=entry, qty=qty, cost=cost, sl=sl, tp=tp, time=now)
    return True


# Compute an executable simulated exit price and cash released after both fees.
def exit_value(q,bid,ask):
    # Positions from earlier versions omit side and are always LONG.
    if q.get('side','LONG')=='SHORT':
        exit_price=ask*(1+SLIP)
        # Return reserved cash plus gross short P/L minus entry and exit fees.
        pnl=q['qty']*(q['entry']-exit_price)-q['qty']*(q['entry']+exit_price)*FEE
        return exit_price, q['cost']+pnl
    exit_price=bid*(1-SLIP)
    return exit_price, q['qty']*exit_price*(1-FEE)


# Close a simulated position and store its direction and realized net P/L.
def close(p,bid,ask,reason,now):
    q=p['pos']; exit_price,released=exit_value(q,bid,ask)
    p['cash']+=released
    p['history'].append(dict(side=q.get('side','LONG'), entry=q['entry'], exit=exit_price, pnl=released-q['cost'], reason=reason, opened=q['time'], closed=now))
    p['pos']=None


# Mark open positions at their executable closing quote, including exit costs.
def equity(p,bid,ask):
    q=p['pos']
    return p['cash']+(exit_value(q,bid,ask)[1] if q else 0)


# Update each wallet using closed-candle signals and current bid/ask quotes.
def update(key,p,c,bid,ask,now):
    q=p['pos']; status=p['status']
    if q:
        # LONG closes by selling at bid; SHORT closes by buying back at ask.
        short=q.get('side','LONG')=='SHORT'
        hit_sl=ask>=q['sl'] if short else bid<=q['sl']
        hit_tp=ask<=q['tp'] if short else bid>=q['tp']
        if status=='stopping' or hit_sl or hit_tp:
            close(p,bid,ask,'manual STOP' if status=='stopping' else ('SL' if hit_sl else 'TP'),now)
            if status=='stopping': p['status']='off'
            # Never reopen on a candle already known at exit.
            if c: p['last']=c[-1][0]
    if p['status']=='active' and c and c[-1][0]>p['last']:
        # The first candle after START is a baseline; evaluate only newly closed candles.
        first=p['last']==0; p['last']=c[-1][0]
        interval=int(key.split('-')[1]); age=now-c[-1][0]/1000-60*interval
        if not first and not p['pos'] and 0<=age<=20:
            s=signal(key.split('-')[0],c)
            if s: enter(p,s,bid,ask,now)
    # Update peak equity and maximum drawdown, then persist the wallet.
    e=equity(p,bid,ask); p['peak']=max(p['peak'],e); p['dd']=max(p['dd'],1-e/p['peak'])
    save(key,p)


# HISTORICAL BACKTEST: a separate worker and independent simulated wallets.
# No live wallet, database history or market status is modified by this code.
BT_LIMIT=120000
BT_TARGET=100
BT_SPREAD=.0001  # Assumed full bid/ask spread, 0.01%, not historical L1 data.
BT_LOCK=threading.Lock()
# Each run owns its cancellation event and result dictionaries. Old runs
# cannot publish into a newly selected instrument's session.
BT_SESSION=None


def bt_quote(mid):
    half=BT_SPREAD/2
    return mid*(1-half),mid*(1+half)


def bt_replay(name,rows,interval,cancel):
    # Chronological walk-forward replay. Signals use only a closed candle;
    # the earliest possible fill is the following candle's open.
    trades=[]
    p=dict(cash=1000.,pos=None)
    pending=None
    for i in range(299,len(rows)):
        if i%100==0 and (STOP.is_set() or cancel.is_set()): raise RuntimeError('Backtest stopped')
        c=rows[i]
        ts=c[0]/1000
        bid,ask=bt_quote(c[1])
        if pending and not p['pos']:
            if enter(p,pending,bid,ask,ts):
                p['pos']['mid_entry']=c[1]
        pending=None
        q=p['pos']
        if q:
            short=q['side']=='SHORT'
            # Translate the candle OHLC into an approximate executable quote.
            factor=1+BT_SPREAD/2 if short else 1-BT_SPREAD/2
            o,h,l=(c[j]*factor for j in (1,2,3))
            stop_at_open=o>=q['sl'] if short else o<=q['sl']
            target_at_open=o<=q['tp'] if short else o>=q['tp']
            stop_hit=h>=q['sl'] if short else l<=q['sl']
            target_hit=l<=q['tp'] if short else h>=q['tp']
            fill=None; reason=None; ambiguous=False; closed=ts+interval*60
            # Adverse gaps fill at the opening quote. Favorable gaps receive
            # no improvement. If both barriers occur intrabar, count SL first.
            if stop_at_open:
                fill=o; reason='SL'; closed=ts
            elif target_at_open:
                fill=q['tp']; reason='TP'; closed=ts
            elif stop_hit:
                fill=q['sl']; reason='SL'; ambiguous=target_hit
            elif target_hit:
                fill=q['tp']; reason='TP'
            if fill is not None:
                mid_exit=fill/factor
                eb,ea=bt_quote(mid_exit)
                ex,released=exit_value(q,eb,ea)
                qty=q['qty']
                fees=qty*(q['entry']+ex)*FEE
                direction=-1 if short else 1
                gross=direction*(mid_exit-q['mid_entry'])*qty
                pnl=released-q['cost']
                risk=qty*abs(q['entry']-q['sl'])
                trades.append(dict(side=q['side'],entry=q['entry'],exit=ex,qty=qty,
                    sl=q['sl'],tp=q['tp'],opened=q['time'],closed=closed,reason=reason,
                    pnl=pnl,fees=fees,price_cost=gross-fees-pnl,gross=gross,
                    risk=risk,ambiguous=ambiguous,mid_entry=q['mid_entry'],mid_exit=mid_exit))
                # Use a fixed test bankroll to detect the same sequence of trades
                # independently of compounding. The final sample is rebased below.
                p=dict(cash=1000.,pos=None)
                continue
        if not p['pos'] and i+1<len(rows):
            pending=signal(name,rows[i-299:i+1])
    return trades, bool(p['pos'])


def bt_report(raw,open_excluded,rows,interval):
    # Rebase the last 100 completed trades to a fresh 1000 USDT account.
    # Scale each fixed-bankroll fill by the preceding compounded balance.
    cash=1000.; peak=cash; max_dd=0.; max_dd_cash=0.
    curve=[cash]; drawdown=[0.]; trades=[]
    win_run=loss_run=max_wins=max_losses=0
    for source in raw[-BT_TARGET:]:
        t=source.copy(); scale=max(cash,0)/1000.
        if scale<=0: break
        for field in ('qty','pnl','fees','price_cost','gross','risk'):
            t[field]*=scale
        t['return_pct']=100*t['pnl']/cash
        t['r']=t['pnl']/t['risk'] if t['risk'] else 0.
        cash+=t['pnl']; t['equity']=cash
        peak=max(peak,cash)
        dd=100*(peak-cash)/peak
        max_dd=max(max_dd,dd); max_dd_cash=max(max_dd_cash,peak-cash)
        curve.append(cash); drawdown.append(dd); trades.append(t)
        win_run=win_run+1 if t['pnl']>0 else 0
        loss_run=loss_run+1 if t['pnl']<0 else 0
        max_wins=max(max_wins,win_run); max_losses=max(max_losses,loss_run)
    n=len(trades)
    pnls=[t['pnl'] for t in trades]
    winners=[v for v in pnls if v>0]; losers=[-v for v in pnls if v<0]
    gain=sum(winners); loss=sum(losers)
    durations=[max(0,t['closed']-t['opened'])/60 for t in trades]
    first=trades[0]['opened'] if n else None
    last=trades[-1]['closed'] if n else None
    hours=(last-first)/3600 if n else 0
    mean=lambda seq: st.mean(seq) if seq else None
    stats=dict(count=n,capital=cash,net=cash-1000,roi=(cash/1000-1)*100,
        wins=len(winners),losses=len(losers),flat=n-len(winners)-len(losers),
        win_rate=100*len(winners)/n if n else None,
        pf=gain/loss if loss else None,pf_infinite=bool(gain and not loss),
        gain=gain,loss=loss,avg=mean(pnls),median=st.median(pnls) if n else None,
        best=max(pnls) if n else None,worst=min(pnls) if n else None,
        avg_win=mean(winners),avg_loss=mean(losers),
        payoff=mean(winners)/mean(losers) if winners and losers else None,
        avg_r=mean([t['r'] for t in trades]),
        std_return=st.pstdev([t['return_pct'] for t in trades]) if n else None,
        dd=max_dd,dd_cash=max_dd_cash,max_wins=max_wins,max_losses=max_losses,
        recovery=(cash-1000)/max_dd_cash if max_dd_cash else None,
        fees=sum(t['fees'] for t in trades),price_cost=sum(t['price_cost'] for t in trades),
        gross=sum(t['gross'] for t in trades),avg_min=mean(durations),
        median_min=st.median(durations) if n else None,max_min=max(durations) if n else None,
        per_hour=n/hours if hours>0 else None,exposure=100*sum(durations)/(60*hours) if hours>0 else None,
        tp=sum(t['reason']=='TP' for t in trades),sl=sum(t['reason']=='SL' for t in trades),
        ambiguous=sum(t['ambiguous'] for t in trades),
        first=first,last=last,scan_start=rows[0][0]/1000,
        scan_end=rows[-1][0]/1000+60*interval,candles=len(rows),
        open_excluded=open_excluded,
        buy_hold=100*(trades[-1]['mid_exit']/trades[0]['mid_entry']-1) if n else None)
    for side in ('LONG','SHORT'):
        group=[t for t in trades if t['side']==side]
        prefix=side.lower()
        stats[prefix+'_count']=len(group)
        stats[prefix+'_net']=sum(t['pnl'] for t in group)
        stats[prefix+'_win_rate']=100*sum(t['pnl']>0 for t in group)/len(group) if group else None
    return dict(stats=stats,curve=curve,drawdown=drawdown,trades=trades)


def bt_status(session,interval,status,message):
    with BT_LOCK:
        for name in NAMES:
            session['progress'][f'{name}-{interval}']=dict(status=status,message=message)


def bt_run(session):
    cancel=session['cancel']; symbol=session['symbol']
    # Freeze the requested endpoint at the start; all strategies see the
    # same candle snapshot within each timeframe. Fetch pages newest first.
    snapshot=int(time.time()*1000)
    try:
        for interval in (1,5):
            if (STOP.is_set() or cancel.is_set()): break
            step=interval*60000
            end=snapshot//step*step-1
            rows=[]; desired=10000; exhausted=False
            try:
                while True:
                    bt_status(session,interval,'running',f'Pobieranie historii: {len(rows)} świec')
                    while len(rows)<desired and not exhausted:
                        if (STOP.is_set() or cancel.is_set()): return
                        response=api('kline',symbol,interval=str(interval),limit=1000,end=end)
                        page=sorted([list(map(float,x[:6])) for x in response['result']['list']
                            if int(x[0])+step<=min(snapshot,int(response['time'])) and int(x[0])<=end])
                        if not page:
                            exhausted=True; break
                        # Do not silently bridge missing candles. Keep only the
                        # latest contiguous segment, and report its actual size.
                        if rows and int(page[-1][0])+step!=int(rows[0][0]):
                            exhausted=True; break
                        cut=0
                        for j in range(len(page)-1,0,-1):
                            if int(page[j][0])-int(page[j-1][0])!=step:
                                cut=j; exhausted=True; break
                        page=page[cut:]
                        rows=page+rows
                        end=int(page[0][0])-1
                        if cancel.wait(.15) or STOP.is_set(): return
                    if len(rows)<301: raise RuntimeError('Za mało ciągłych danych OHLCV do testu')
                    reports={}
                    for name in NAMES:
                        if STOP.is_set() or cancel.is_set(): return
                        key=f'{name}-{interval}'
                        with BT_LOCK:
                            session['progress'][key]=dict(status='running',message=f'Analiza {len(rows)} świec')
                        raw,opened=bt_replay(name,rows,interval,cancel)
                        reports[key]=bt_report(raw,opened,rows,interval)
                        with BT_LOCK:
                            session['results'][key]=reports[key]
                            session['progress'][key]=dict(status='running',message=f'Znaleziono {len(raw)} zamkniętych transakcji')
                    if all(v['stats']['count']>=BT_TARGET for v in reports.values()) or exhausted or len(rows)>=BT_LIMIT:
                        with BT_LOCK:
                            for key,value in reports.items():
                                count=value['stats']['count']
                                session['progress'][key]=dict(status='ready' if count>=BT_TARGET else 'partial',
                                    message=f'{count}/{BT_TARGET} transakcji; {len(rows)} świec')
                        break
                    desired=min(BT_LIMIT,desired*2)
            except Exception as error:
                bt_status(session,interval,'error',str(error))
    finally:
        with BT_LOCK: session['running']=False


def launch_backtests(replace=False):
    # Call while holding LOCK (or at startup before serving requests).
    global BT_SESSION
    with BT_LOCK:
        if BT_SESSION and BT_SESSION['running'] and not replace: return False
        if BT_SESSION: BT_SESSION['cancel'].set()
        session=dict(symbol=ACTIVE_SYMBOL,epoch=MARKET_EPOCH,cancel=threading.Event(),
                     running=True,results={},progress={})
        for name in NAMES:
            for i in (1,5):
                session['progress'][f'{name}-{i}']=dict(status='queued',message='Oczekuje na test')
        BT_SESSION=session
    threading.Thread(target=bt_run,args=(session,),daemon=True,name='historical-backtest').start()
    return True


def bt_thumbnails():
    with BT_LOCK:
        if not BT_SESSION: return {}
        results=BT_SESSION['results']
        return {key:dict(**status,stats=results[key]['stats'],curve=results[key]['curve'])
                if key in results else status.copy() for key,status in BT_SESSION['progress'].items()}


# BACKGROUND WORKER: periodically retrieve public market data and update all simulated wallets.
def worker():
    # Snapshot the selected instrument and generation before network I/O.
    cached={}; fetched=0; cached_epoch=-1
    while not STOP.is_set():
        with LOCK:
            symbol=ACTIVE_SYMBOL; epoch=MARKET_EPOCH
        if epoch!=cached_epoch:
            cached={}; fetched=0; cached_epoch=epoch
        try:
            if time.time()-fetched>=8:
                cached={i:candles(i,symbol) for i in (1,5)}; fetched=time.time()
            row=api('tickers',symbol)['result']['list'][0]
            if row.get('symbol')!=symbol: raise ValueError('Ticker symbol mismatch')
            bid,ask=float(row['bid1Price']),float(row['ask1Price']); now=time.time()
            if not 0<bid<=ask or not math.isfinite(ask): raise ValueError('Invalid quote')
            with LOCK:
                # A switch during a network request invalidates the entire old snapshot.
                if epoch!=MARKET_EPOCH: continue
                market.update(bid=bid,ask=ask,time=now,error='',charts={i:c[-100:] for i,c in cached.items()})
                for key,p in wallets.items(): update(key,p,cached.get(int(key.split('-')[1]),[]),bid,ask,now)
        except Exception as e:
            with LOCK:
                if epoch==MARKET_EPOCH: market['error']=str(e)
        STOP.wait(2)


# SERVER LIFECYCLE: FastAPI runs this context manager when the application starts and shuts down.
@asynccontextmanager
async def lifespan(app):
    # Reset the stop event and launch a daemon worker thread.
    STOP.clear(); t=threading.Thread(target=worker,daemon=True); t.start()
    launch_backtests()
    # Yield control so FastAPI can serve requests while the worker runs.
    yield
    # Signal the worker to stop and wait up to one second for it to finish.
    STOP.set()
    with BT_LOCK:
        if BT_SESSION: BT_SESSION['cancel'].set()
    t.join(timeout=1)


# Create the FastAPI application with the custom lifecycle handler.
app=FastAPI(lifespan=lifespan)


# HTTP POST endpoint for starting or stopping one strategy on either or both timeframes.
@app.post('/control/{name}/{action}/{interval}')
def control(name:str,action:str,interval:str,epoch:int):
    # Validate the strategy, action and timeframe; invalid input returns HTTP 400.
    if name not in NAMES or action not in ('start','stop') or interval not in ('1','5','both'): raise HTTPException(400,'Invalid control')
    # Protect all changes to the shared wallet state.
    with LOCK:
        if epoch!=MARKET_EPOCH: raise HTTPException(409,'Instrument changed; refresh the panel')
        # Iterate over both supported timeframes.
        for i in (1,5):
            # Skip the timeframe not requested unless the user selected both.
            if interval!='both' and interval!=str(i): continue
            # Select the wallet belonging to this strategy and timeframe.
            key=f'{name}-{i}'; p=wallets[key]
            # START activates an inactive wallet and resets the candle marker; the next observed candle is used as a baseline.
            if action=='start' and p['status']=='off': p.update(status='active',last=0)
            # STOP prevents further entries and attempts to close any open simulated position.
            if action=='stop':
                # Close immediately only if a position exists and the last successful quote is less than ten seconds old.
                if p['pos'] and not market['error'] and time.time()-market['time']<10:
                    # Use the latest executable quote for either direction.
                    close(p,market['bid'],market['ask'],'manual STOP',time.time())
                    # Recalculate peak cash equity and maximum drawdown after closing.
                    e=p['cash']; p['peak']=max(p['peak'],e); p['dd']=max(p['dd'],1-e/p['peak'])
                # If a position still exists, enter stopping state until the worker receives a usable quote; otherwise mark inactive.
                p['status']='stopping' if p['pos'] else 'off'
            # Persist the result for each affected timeframe.
            save(key,p)
    # Return a JSON success response after processing the command.
    return {'ok':True}


# HTTP GET endpoint providing the dashboard with the latest quote, wallet statistics and recent transactions.
@app.get('/state')
def state():
    # Create a consistent snapshot while holding the shared-state lock.
    with LOCK:
        # Prepare the response dictionary for individual wallet statistics.
        out={}
        # Calculate statistics separately for every strategy/timeframe wallet.
        for k,p in wallets.items():
            # Count profitable closed trades and sum positive and negative realized P/L separately.
            h=p['history']; wins=sum(t['pnl']>0 for t in h); gain=sum(max(t['pnl'],0) for t in h); loss=sum(max(-t['pnl'],0) for t in h)
            # Estimate current equity when a quote exists, or return cash when flat; return None if an open position has no quote yet. A cached quote can be stale.
            value=equity(p,market['bid'],market['ask']) if (market['bid'] and market['ask']) or not p['pos'] else None
            # Expose status, equity, trade count, wins, drawdown percent, profit factor (gross profit / gross loss), position and last 20 trades. PF is None when there are no losses.
            out[k]=dict(status=p['status'], equity=value, trades=len(h), wins=wins, dd=p['dd']*100, pf=gain/loss if loss else None, position=p['pos'], history=h[-20:])
        # Return the market snapshot and wallet statistics as JSON.
        return dict(symbol=ACTIVE_SYMBOL,epoch=MARKET_EPOCH,market=market.copy(),wallets=out,backtests=bt_thumbnails())


# Switch instruments atomically with respect to live wallet updates.
# Flat active wallets are stopped; open positions must be closed first.
@app.post('/instrument/{symbol}')
def select_instrument(symbol:str,epoch:int):
    global ACTIVE_SYMBOL,MARKET_EPOCH,wallets
    if symbol not in SYMBOLS: raise HTTPException(400,'Unsupported instrument')
    with LOCK:
        if epoch!=MARKET_EPOCH: raise HTTPException(409,'Instrument changed; refresh the panel')
        if symbol==ACTIVE_SYMBOL: return dict(symbol=symbol,epoch=MARKET_EPOCH)
        if any(p['pos'] for p in wallets.values()):
            raise HTTPException(409,'Najpierw zamknij wszystkie otwarte pozycje obecnego instrumentu.')
        # Load the new database before changing the active market.
        incoming=load(symbol)
        for key,p in wallets.items():
            p.update(status='off',last=0)
            save(key,p)
        ACTIVE_SYMBOL=symbol
        MARKET_EPOCH+=1
        wallets=incoming
        market.update(bid=0,ask=0,time=0,error='Oczekiwanie na dane',charts={})
        # Cancel old computation and start an isolated historical run.
        launch_backtests(replace=True)
        return dict(symbol=symbol,epoch=MARKET_EPOCH)


@app.get('/backtests/{key}')
def historical_report(key:str,epoch:int):
    with LOCK:
        if epoch!=MARKET_EPOCH: raise HTTPException(409,'Instrument changed')
        if key not in wallets: raise HTTPException(404,'Unknown wallet')
        with BT_LOCK:
            session=BT_SESSION
            return dict(symbol=ACTIVE_SYMBOL,epoch=MARKET_EPOCH,
                        progress=session['progress'].get(key,dict(status='queued',message='Oczekuje')) if session else dict(status='queued',message='Oczekuje'),
                        report=session['results'].get(key) if session else None)


@app.post('/backtests/run')
def historical_refresh(epoch:int):
    with LOCK:
        if epoch!=MARKET_EPOCH: raise HTTPException(409,'Instrument changed')
        return dict(started=launch_backtests())


# DASHBOARD: responsive cards, embedded educational artwork, OHLCV chart and color-coded wallet statistics.
# The compressed illustration is embedded so the application needs no additional files or CDN.
STRATEGY_ART = (
    '/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDABELDA8MChEPDg8TEhEUGSobGRcXGTMkJh4qPDU/Pjs1OjlDS2BRQ0daSDk6U3FUWmNma2xrQFB2fnRo'
    'fWBpa2f/2wBDARITExkWGTEbGzFnRTpFZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2dnZ2f/wAARCAHQBLAD'
    'ASIAAhEBAxEB/8QAGwAAAgMBAQEAAAAAAAAAAAAAAAQBAwUCBgf/xABXEAABAwIDAwcHBgoHBQgCAwEBAAIDBBEFEiExQVEGExRhcZGxFSI0gZKT'
    '0TJTVHKhwRYjJDNEUlVzstI1QkNidJThJUWCovAmY2SDhKOz8QfCFzdGw//EABoBAQEBAQEBAQAAAAAAAAAAAAABAgMEBQb/xAAyEQACAgEEAQIF'
    'AgUFAQEAAAAAAQIRIQMSMVFBBDITImFxkYGhBUKx4fAUIyQzUjTB/9oADAMBAAIRAxEAPwDzjpvJ8LWRj8e4AvcRe19gCW6bUX/Pye0u8UNq146h'
    '4BKr1zk06TwjzQimrayy7ptR8/J7RR02o+fk9oqhCzufZul0X9NqPn5PaKOm1Hz8ntFUIU3PsUui/p1T8/L7RR02p+fl9oqhCbn2KXRf02p+fl9o'
    'o6bUfPSe0qEJufY2rov6bUHbNJ7SOmVHz8ntFUIV3vsbV0X9NqPn5PaKOm1Pz8vtFUK+akqII2STQSRsf8lzmlodv0JTdLsUug6bU/Py+0UdNqPn'
    '5PaKosrqOkqK6oEFLEZZCCQ0WuQNTtTe+xtXQdNqPnpfaKOm1Hz0vtFaA5LY0f8Ad0vrLfil6bBsQrHysp6V8joXZZA23mnXQ69RU3vsu1dFHTaj'
    '5+X2ijptR8/L7RVBaRcEWttunKrCa2jpm1FRTSRxPIAe4AA3FxvV3Psm1dFXTqn5+X2ijptT8/L7RU0NBVYjK6OjhfM9rcxa22gva+vaqpoZKeZ8'
    'MzCySMlrmnaCNyb32XauizptR8/J7RR02p+fl9oringkqZmQwsL5HnK1o2k8FonkzjABvh81gL6AH703vsm1dCHTaj5+T2ijptR8/J7RVb2Oje5r'
    '2lrmmxBFiDwIXKbn2Nq6Lum1Hz8ntFHTaj5+X2irWYXVvwt+INiBpWHKX5hob22bd67qcGraWGllliAZVWERDwb3AI7NoU3t+S7V0L9NqPn5faKO'
    'm1Hz8ntFWYnhtThVSIKxgjkLQ4AOB0JttHYlLJvfY2rovFbUfPSe0VPTaj5+T2iqLIKu59kpdF/Tan5+X2io6bUfPy+0VzSU8lZVR08IBlkcGtBI'
    'FyetWYhQz4bVupqlgZKwAkAg2uLjUJvfZdq6Oem1B/tpfaKBWVHz0ntFUoTc+yUui7ptR89L7RR02o+fk9oqlCb32KXRd02o+el9oo6bUfPye0VS'
    'hN77FLou6bUfPye0UdNqPn5PaKpQm99jaui7ptR8/J7RR0yo+fk9oqlCb32Nq6Lum1Hz8ntFHTaj5+T2iqUJvfY2rou6bUfPye0UdMqD/bye0VSh'
    'Tc+xS6LxW1A/tpPaTDZenxPjkA55oJY8C17bQUhuTOFm9dGO3wK3CTbpvDMyikrSyhiqq+jE01Kcgbo942uO/VKdNqRsnl9orip9Jl+ufFVKym2+'
    'T1Ob8MY6dU/SJfaKOnVP0iX2il0LO59k3PsY6dU/SJfaKOm1P0iX2il0JufY3PsY6dU/SJfaKOnVP0iX2il0JufY3PsY6bU/SJfaKOm1P0iX2il0'
    'JufY3PsY6bU/Py+0UdNqfn5faKXQm59jc+xjptT9Ik9oo6bU/SJfaKqhiknlEcTHSSONmtaCST1AJqswivoIhJVUk0TCbZnN0v2pufY3Psq6bU/S'
    'JfaKOnVX0iX2il11FG+aVkcbS57yGtA3kmwCm59jc+y7p1V9Il9oo6dVfSJfaKf/AAVxv9nS+034rLnhkp5nQzRujkabOa4WIPYm99jc+y3p1V9I'
    'l9oo6dU/SJfaKXCewvB6zFTKKOMPMQDnXcG2B7exNzXkbn2U9NqfpEvtFHTqn6RL7RV0GE1dRhc2IRsaaeEkPcXgEEW3bd4U1OC11NhsNdLBlp5r'
    'ZXXBOuy43X3JvfY3Pso6fUj9Il9oo6dU/SJfaKXQrufY3PsY6dU/SJfaKOnVP0iX2il0Jb7G59jHTqn6RL7RR02p+kS+0UuhNz7G59jHTqn6RL7R'
    'UdOqfpEvtFUXQm59jc+y/ptT8/L7RR02p+fl9oqhMUNDU4hPzVJC6WQAktFr2G/VTc+xufZHTan5+X2ip6bU/SJfaKdl5NYvDGZH4fMGgXNgD9gN'
    '1nwU81VO2GCN8kjjYNaLkpvfY3Ps76dU/SJfaKOnVP0iX2inajkzi9JAZpqF4jAuS0g2HEgG6VpsMq6qklqoIHSQQ35x4Is2wud/BN7fkbn2cdOq'
    'fpEvtFHTqn6RL7RVF1Cu59jc+xjp1T9Il9oo6dU/SJfaKXQm59jc+xjp1T9Il9oo6dU/SJfaKXQm59jc+xjp1T9Il9oo6bU/SJfaKXQpufY3PsY6'
    'bU/SJfaKOnVP0iX2il0JufY3PsY6dU/SJfaKOnVP0iX2il0JufY3PsZbX1QNxUS+0m4pvKcT4pgDO1pMbwLE23FZadwg/wC0Y+w+BWoybdPhli23'
    'TeGN1deaG9JRnIG6PkHynnfruSPlCr+kze8KqqDeok+ufEqteRRR5lBIY8oVf0mb3hU+Uqv6VN7wpZCbV0apdDHlCr+kze8KPKNX9Jm94UuhNq6F'
    'LoY8oVZ21M3vCjyhV/SZvbKXQm1dCl0MeUas/pM3vCgV9X9Jm94UuhNq6FLoZ8o1f0mb3hUeUav6TN7wqiKOSeURxRukkcbNa1pJPYAmarDK2iYH'
    '1VJNC0mwc9hAJ4XTbHobV0R5Sq/pU3vCjyhVn9Jm94UvlTNDh1XiMjmUcDpnMF3BttB6ym1dDanwjnyhV/Sp/eFSMSrB+lT+8KoLHCQxlpDwbFu+'
    '97W70xXYbV4dI1lZA6FzxdocRcjZfQpUehtXQeUqz6VP7wqPKVZ9Km94Uq7RPVWEVlHQ09ZPGBBUW5shwN7i+wbNE2x6G1dFflGs+lTe8KnylWfS'
    'p/eFKlF02robV0M+Uqz6VN7wo8pVn0qf3hSyE2roUuhkYlWD9Kn94UeUqw/pU3vClrIvZKXQ2roZOI1n0qf3hQMRrPpU3vCu6DDKzEw/oVO+fm7Z'
    'spHm3vbaeorurwHFKGEz1NFLHE3a4gEDtsdEpdDauinylV/SpveFScSrPpU/vClRqiyUuhtXQz5TrB+lT+8KPKVYf0qb3hS1lF7JtXQ2roa8pVn0'
    'qb3hQMTrPpU/vCu8LwqrxeZ8dHGHvY3M4FwFhe29JnQkbwbFNsehtXQycSrPpU3vCpGJ1n0qf3hSu1Fk2roVHoa8pVn0qf3hR5SrPpU3vClSbIFy'
    'bAEnqF02robV0M+Uav6TN7woOI1dvSZvbKWQm1dDauhoYjV/SZveFHlKr+kze8KWQm1dEpdDPlGr+kze8KPKNX9Jm94UsoTauhtXQ15Sq/pM3vCj'
    'ynWfSpveFKoTauhtXQ15Rq/pM3tlHlKr+kze8KWQm1dDauhnylV/SZveFHlKr+kze2UshNq6G1dDPlKr+kze2U/R1flMdEq/Oc4Hmpbag9fFY4Gi'
    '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'
    'rKiMmN4AeCSRs1R1Ru1VJn//2Q=='
)

# A raw HTML string preserves JavaScript escape sequences.
HTML = r'''<!doctype html>
<html lang="pl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Automatyczny Skalper</title>
<style>
:root{color-scheme:dark;--bg:#0b1220;--panel:#131e30;--line:#2a3a51;--muted:#a0aec3;--text:#e7edf6;--green:#4ade80;--red:#fb7185;--blue:#60a5fa;--amber:#fbbf24}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1360px;margin:auto;padding:24px}h1,h2,h3,p{margin:0}h1{font-size:clamp(24px,4vw,34px);letter-spacing:-.04em}h2{font-size:20px}h3{font-size:15px}small,.muted{color:var(--muted)}header{margin-bottom:20px}
.eyebrow{font-size:11px;letter-spacing:.13em;color:var(--blue);font-weight:700;text-transform:uppercase}.panel,.strategy{background:var(--panel);border:1px solid var(--line);border-radius:16px;margin:16px 0;padding:18px;box-shadow:0 8px 24px #0002}
.head,.controls,.market,.wallet-head{display:flex;gap:12px;align-items:center;flex-wrap:wrap;justify-content:space-between}.controls{justify-content:flex-start}.market{justify-content:flex-start;margin-top:12px}.quote{background:#0b1525;border:1px solid var(--line);border-radius:10px;padding:10px 15px;min-width:130px}.quote strong{display:block;font-size:20px}.pill{border:1px solid currentColor;border-radius:999px;padding:3px 9px;font-size:12px;font-weight:650;white-space:nowrap}
.pos{color:var(--green)}.neg{color:var(--red)}.warn{color:var(--amber)}.neutral{color:var(--muted)}.info{color:var(--blue)}
button,select{background:#1d2c42;color:var(--text);border:1px solid #41536d;border-radius:8px;padding:9px 13px;font:inherit;cursor:pointer}button.start{background:#103c30;color:var(--green);border-color:#267c56}button.stop{background:#49232e;color:#fda4af;border-color:#8b4051}button:disabled{opacity:.55;cursor:wait}button:hover:not(:disabled),select:hover{filter:brightness(1.2)}button:focus-visible,select:focus-visible,input:focus-visible{outline:2px solid var(--blue);outline-offset:3px}
.chart-controls{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:14px 0}.chart-controls label{display:flex;gap:8px;align-items:center;color:var(--muted)}input[type=range]{width:110px;accent-color:var(--blue)}
.chart-wrap{width:100%;overflow-x:auto;border:1px solid var(--line);border-radius:12px;background:#0b1525}#chart{display:block;width:100%;min-width:580px;height:auto}.legend{display:flex;flex-wrap:wrap;gap:15px;font-size:12px;margin-top:8px;color:var(--muted)}
.strategy{border-top:3px solid var(--accent)}.strategy-title{display:flex;gap:8px;align-items:center}.strategy-dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:var(--accent)}.strategy-body{display:grid;grid-template-columns:minmax(0,300px) minmax(0,1fr);gap:18px;margin-top:16px}
figure{margin:0;min-width:0}figcaption{margin-top:8px;font-size:12px;color:var(--muted)}.strategy-art{width:100%;aspect-ratio:400/464;background-image:url("data:image/jpeg;base64,__STRATEGY_ART__");background-size:300% 100%;background-repeat:no-repeat;border-radius:10px;border:1px solid var(--line);background-origin:border-box}
.strategy-art.ema{background-position:0% 0}.strategy-art.bb{background-position:50% 0}.strategy-art.vol{background-position:100% 0}
.wallets{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;align-items:start}.wallet{background:#0d1829;border:1px solid var(--line);border-radius:12px;padding:13px;min-width:0}.wallet-head{margin-bottom:12px}.wallet-head h3{font-size:17px}.metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.metric{background:#152236;border-radius:8px;padding:9px;min-width:0}.metric span{display:block;color:var(--muted);font-size:11px}.metric strong{display:block;font-size:clamp(14px,1.6vw,20px);overflow-wrap:anywhere}
.position{margin-top:12px;border:1px solid var(--line);padding:10px;border-radius:9px}.position .levels{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin-top:8px;font-size:12px}.levels b{display:block;overflow-wrap:anywhere}.history-title{margin-top:14px}.history{margin-top:6px;font-size:12px}.trade{border-top:1px solid var(--line);padding:7px 0;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px}.trade span{overflow-wrap:anywhere}.trade strong{text-align:right}.foot{font-size:12px;color:var(--muted)}
@media(max-width:1100px){.wallets{grid-template-columns:1fr}}@media(max-width:720px){main{padding:12px}.panel,.strategy{padding:12px}.strategy-body{grid-template-columns:1fr}.strategy-art{max-width:370px}.wallets{grid-template-columns:1fr}}
.strategy-art.multi{background-image:none;background-color:#0b1525;display:grid;place-items:center;aspect-ratio:400/320}
.strategy-art.multi svg{width:100%;height:auto}.bt-thumb{width:100%;margin-top:12px;text-align:left;background:#101e31;border-color:#344760;display:block}.bt-thumb svg{width:100%;height:38px;display:block;margin:4px 0}.bt-thumb small{display:block}.bt-thumb strong{display:block}
dialog{background:#131e30;color:var(--text);border:1px solid #41536d;border-radius:16px;width:min(1100px,96vw);max-height:92vh;padding:18px;overflow:auto}dialog::backdrop{background:#000b}.bt-report svg{display:block;width:100%;height:auto;background:#0b1525;border-radius:10px}.bt-table{overflow:auto;max-height:360px;margin-top:12px}.bt-table table{border-collapse:collapse;width:100%;font-size:12px;white-space:nowrap}.bt-table th,.bt-table td{padding:7px 10px;text-align:right;border-bottom:1px solid var(--line)}.bt-table th{position:sticky;top:0;background:#202e43}.bt-table th:first-child,.bt-table td:first-child{text-align:left}
</style>
</head>
<body>
<main>
<header><div class="eyebrow">Paper trading / <span id="header-symbol">BTCUSDT</span> SPOT quotes / LONG + SHORT</div><h1>Automatyczny Skalper <small>v0.1.4</small></h1><p class="muted">Symulacja LONG / SHORT • 8 niezależnych portfeli • bez prawdziwych zleceń</p></header>
<section class="panel">
<div class="head"><h2 id="market-symbol">BTC / USDT</h2><span id="market-status" class="pill neutral">Oczekiwanie na dane</span></div>
<div class="chart-controls"><label>Instrument <select id="instrument" disabled><option value="BTCUSDT">BTC / USDT – Bitcoin</option><option value="ETHUSDT">ETH / USDT – Ethereum</option><option value="LINKUSDT">LINK / USDT – Chainlink</option><option value="SOLUSDT">SOL / USDT – Solana</option><option value="XRPUSDT">XRP / USDT – XRP</option><option value="DOGEUSDT">DOGE / USDT – Dogecoin</option><option value="HYPEUSDT">HYPE / USDT – Hyperliquid</option></select></label><small id="instrument-note">Osobne portfele i historia dla każdej pary. Zmiana wymaga zamkniętych pozycji.</small></div>
<div class="market"><div class="quote"><small>Bid / sprzedaż</small><strong id="bid" class="neg">—</strong></div><div class="quote"><small>Ask / zakup</small><strong id="ask" class="pos">—</strong></div><div class="quote"><small>Spread</small><strong id="spread">—</strong></div><small id="quote-time"></small></div>
<div class="chart-controls">
<label>Interwał <select id="chart-interval"><option value="1">1m</option><option value="5">5m</option></select></label>
<label>Pozycje <select id="chart-strategy"><option value="ema">EMA Pullback</option><option value="bb">Bollinger + RSI</option><option value="vol">Volume Breakout</option><option value="multi">Multi-Indicator Trend</option></select></label>
<label>Świece <input id="chart-count" type="range" min="20" max="100" value="60" step="5"><span id="chart-count-label">60</span></label>
<label>Przesunięcie <input id="chart-offset" type="range" min="0" max="40" value="0" step="1"><span id="chart-offset-label">0</span></label>
</div>
<div class="chart-wrap"><svg id="chart" viewBox="0 0 1000 390" role="img" aria-label="Wykres świecowy instrumentu i wolumen"></svg></div>
<div class="legend"><span class="pos">■ Wzrost / LONG</span><span class="neg">■ Spadek / SHORT / SL</span><span class="info">◆ Wyjście</span><span class="warn">— Cena wejścia</span><span class="pos">— TP</span><span>Wolumen • do 100 zamkniętych świec • znaczniki wybranej strategii</span></div>
</section>
<section class="panel"><div class="head"><div><h2>Backtesting historyczny</h2><p class="muted">Ostatnie 100 zamkniętych transakcji każdego portfela. Kliknij miniaturę pod jego statystykami.</p></div><button id="bt-run" type="button">Przelicz ponownie</button></div><small id="bt-run-status">Test startuje automatycznie. Wyniki nie zmieniają portfeli live.</small></section>
<div id="cards"></div>
<dialog id="bt-dialog"><div class="head"><h2 id="bt-title">Raport historyczny</h2><button id="bt-close" type="button">Zamknij ×</button></div><p id="bt-message" class="muted"></p><div id="bt-report" class="bt-report"></div><div class="controls"><button id="bt-download" type="button" disabled>Zapisz grafikę SVG</button></div><div id="bt-table" class="bt-table"></div></dialog>
<p class="foot">Dane SPOT z publicznego API Bybit. Shorty są wyłącznie syntetyczne, bez dźwigni, finansowania, pożyczek i likwidacji giełdowej. Wyniki symulacji uwzględniają modelowane koszty, ale nie gwarantują wyników rzeczywistego handlu. Zatrzymanie serwera zatrzymuje aktualizację i wykonywanie strategii.</p>
</main>
<script>
// Define the educational illustration and display color for each strategy.
const strategies={
 ema:{name:'EMA Pullback',color:'#60a5fa',desc:'Korekta w trendzie wzrostowym lub spadkowym',note:'Rycina LONG; SHORT odwraca warunki. SL: minimum/ maksimum 5 świec z buforem 0,1 ATR. TP: 1,5R przed kosztami.'},
 bb:{name:'Bollinger + RSI',color:'#c084fc',desc:'Powrót ceny do średniej',note:'Rycina LONG; SHORT: powrót znad górnej wstęgi i RSI w dół przez 70. TP: stała środkowa wstęga. SL: minimum/maksimum 5 świec z buforem 0,1 ATR.'},
 vol:{name:'Volume Breakout',color:'#4ade80',desc:'Wybicie z konsolidacji na wolumenie',note:'Rycina LONG; SHORT: wybicie poniżej minimum zakresu. SL: poziom wybicia z buforem 0,5 ATR w przeciwnym kierunku. TP: 2R przed kosztami.'},
 multi:{name:'Multi-Indicator Trend',color:'#fbbf24',desc:'EMA 200 / SSL Hybrid / QQE MOD / MACD',note:'Pierwsza świeca pełnej zgodności czterech filtrów. SL: HMA 60 z buforem 0,1 ATR; TP: 2R. Historyczne ustawienia użytych części wskaźników Mihkel00, bez pełnego portu Pine.'}
};
const $=id=>document.getElementById(id);
const num=(n,d=2)=>typeof n==='number'&&Number.isFinite(n)?n.toLocaleString('pl-PL',{minimumFractionDigits:d,maximumFractionDigits:d}):'—';
const signed=n=>typeof n==='number'&&Number.isFinite(n)?(n>0?'+':'')+num(n):'—';
const tone=n=>typeof n!=='number'||!Number.isFinite(n)||n===0?'neutral':n>0?'pos':'neg';
const safe=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const statusNames={active:'AKTYWNA',off:'WYŁĄCZONA',stopping:'ZATRZYMYWANIE'};
const statusColors={active:'pos',off:'neutral',stopping:'warn'};
let latest=null,loading=false,switching=false,viewGeneration=0;
const base=()=> (latest?.symbol||'BTCUSDT').slice(0,-4);
const priceDigits=()=>({BTC:2,ETH:2,LINK:4,SOL:3,XRP:5,DOGE:6,HYPE:4}[base()]||4);
const price=n=>num(n,priceDigits());
const epochQuery=()=>'?epoch='+encodeURIComponent(latest?.epoch??-1);
function clearInstrumentView(){
 if($('bt-dialog').open)$('bt-dialog').close();
 $('chart').innerHTML='';$('chart-offset').value=0;
 for(const id of ['bid','ask','spread'])$(id).textContent='—';
 $('quote-time').textContent='';
 $('market-status').textContent='Oczekiwanie na dane';
 $('market-status').className='pill neutral';
 $('bt-run').disabled=true;
 $('bt-run-status').textContent='Oczekiwanie na test';
 for(const id of Object.keys(strategies))for(const tf of [1,5])$(id+'-'+tf).textContent=tf+'m • oczekiwanie na dane';
}
$('instrument').addEventListener('change',async()=>{
 if(!latest||switching)return;
 const target=$('instrument').value;
 if(target===latest.symbol)return;
 switching=true;viewGeneration++;$('instrument').disabled=true;
 try{
  const response=await fetch('/instrument/'+target+epochQuery(),{method:'POST'});
  if(!response.ok){const e=await response.json();throw Error(e.detail||'HTTP '+response.status)}
  const selected=await response.json();
  clearInstrumentView();latest=null;
  $('header-symbol').textContent=selected.symbol;
  $('market-symbol').textContent=selected.symbol.slice(0,-4)+' / USDT';
  $('instrument-note').textContent='Zmieniono instrument. Strategie należy uruchomić przyciskiem START.';
 }catch(error){$('instrument-note').textContent=error.message;if(latest)$('instrument').value=latest.symbol}
 finally{switching=false;await refresh();$('instrument').disabled=!latest}
});
// An original compact schematic for the new strategy, separate from the three existing images.
const multiArt='<svg viewBox="0 0 300 230" role="img" aria-label="Schemat potwierdzenia czterech wskaźników"><rect width="300" height="230" fill="#0b1525"/><g stroke="#24344a"><path d="M12 30H288M12 70H288M12 110H288M12 150H288M12 190H288"/></g><path d="M12 125 Q145 120 288 80" fill="none" stroke="#fbbf24" stroke-width="2"/><path d="M12 108 Q70 114 105 93 T288 46" fill="none" stroke="#60a5fa" stroke-width="2"/><path d="M12 98L38 110 64 85 90 105 116 74 142 83 168 48 194 58 220 32 246 39 288 15" fill="none" stroke="#4ade80" stroke-width="2.5"/><path d="M10 151H290M10 194H290" stroke="#64748b"/><g fill="#60a5fa"><rect x="142" y="139" width="12" height="12"/><rect x="168" y="132" width="12" height="19"/><rect x="194" y="125" width="12" height="26"/><rect x="220" y="130" width="12" height="21"/><rect x="246" y="122" width="12" height="29"/></g><path d="M12 205 Q85 214 142 186 T288 170" fill="none" stroke="#60a5fa" stroke-width="2"/><path d="M12 205 Q100 208 142 195 T288 183" fill="none" stroke="#fbbf24" stroke-width="2"/><path d="M168 25V216" stroke="#4ade80" stroke-dasharray="4 4"/><g fill="#e7edf6" font-size="10"><text x="15" y="120">EMA 200</text><text x="15" y="75">SSL</text><text x="15" y="145">QQE</text><text x="15" y="190">MACD</text><text x="175" y="24">LONG</text></g></svg>';
// Build static card shells once so controls retain their selection during refresh.
for(const [id,s] of Object.entries(strategies)){
 $('cards').insertAdjacentHTML('beforeend','<section class="strategy" style="--accent:'+s.color+'"><div class="head"><div><div class="strategy-title"><span class="strategy-dot"></span><h2>'+s.name+'</h2></div><small>'+s.desc+'</small></div><div class="controls"><select id="'+id+'" aria-label="Interwał strategii"><option value="both">1m + 5m</option><option value="1">1m</option><option value="5">5m</option></select><button type="button" class="start" data-strategy="'+id+'" data-action="start">START</button><button type="button" class="stop" data-strategy="'+id+'" data-action="stop">STOP</button></div></div><div class="strategy-body"><figure><div class="strategy-art '+id+'" role="img" aria-label="Schemat strategii '+s.name+'">'+(id==='multi'?multiArt:'')+'</div><figcaption>Schemat poglądowy. '+s.note+'</figcaption></figure><div class="wallets"><article class="wallet" id="'+id+'-1">1m • oczekiwanie na dane</article><article class="wallet" id="'+id+'-5">5m • oczekiwanie na dane</article></div></div></section>');
}
// Send a control command only to the chosen strategy and timeframe.
for(const button of document.querySelectorAll('[data-action]')){
 button.addEventListener('click',async()=>{
  if(switching||!latest)return;
  button.disabled=true;
  try{
   const id=button.dataset.strategy;
   const response=await fetch('/control/'+id+'/'+button.dataset.action+'/'+$(id).value+epochQuery(),{method:'POST'});
   if(!response.ok)throw Error(await response.text());
   await refresh();
  }catch(error){alert(error.message)}finally{button.disabled=false}
 });
}
const metric=(label,value,cls='')=>'<div class="metric"><span>'+label+'</span><strong class="'+cls+'">'+value+'</strong></div>';
// Render per-wallet metrics and the five latest realized transactions.
function renderWallet(key,p){
 const pl=p.equity==null?null:p.equity-1000;
 const win=p.trades?100*p.wins/p.trades:null;
 const q=p.position;
 const position=q?'<div class="position"><strong class="'+(q.side==='SHORT'?'neg':'pos')+'">● '+(q.side==='SHORT'?'SHORT':'LONG')+'</strong><div class="levels"><div><small>Wejście</small><b>'+price(q.entry)+'</b></div><div class="neg"><small>Stop Loss</small><b>'+price(q.sl)+'</b></div><div class="pos"><small>Take Profit</small><b>'+price(q.tp)+'</b></div></div><small>Ilość: '+num(q.qty,8)+' '+base()+'</small></div>':'<div class="position muted">Brak otwartej pozycji</div>';
 const history=p.history.slice(-5).reverse().map(t=>'<div class="trade"><span>'+safe(new Date(t.closed*1000).toLocaleString('pl-PL'))+' · '+(t.side==='SHORT'?'SHORT':'LONG')+' · '+safe(t.reason)+'</span><strong class="'+tone(t.pnl)+'">'+signed(t.pnl)+' USDT</strong></div>').join('');
 $(key).innerHTML='<div class="wallet-head"><h3>'+key.split('-')[1]+' min</h3><span class="pill '+(statusColors[p.status]||'neutral')+'">'+safe(statusNames[p.status]||p.status)+'</span></div><div class="metrics">'+metric('Kapitał / USDT',num(p.equity))+metric('P/L / USDT',signed(pl),tone(pl))+metric('Zamknięte transakcje',num(p.trades,0))+metric('Skuteczność',win==null?'—':num(win)+'%')+metric('Maks. drawdown',num(p.dd)+'%',p.dd>0?'neg':'neutral')+metric('Profit Factor',num(p.pf),p.pf==null?'neutral':p.pf>1?'pos':p.pf<1?'neg':'neutral')+'</div>'+position+'<h3 class="history-title">Ostatnie transakcje</h3><div class="history">'+(history||'<span class="muted">Brak zamkniętych transakcji</span>')+'</div>'+btThumbnail(key);
}
// Historical report: each wallet has a clickable sparkline and a large SVG infographic.
let btKey=null,btLoading=false,btLastSignature='';
const btDate=t=>t==null?'—':new Date(t*1000).toLocaleString('pl-PL');
const btFmt=(v,d=2)=>num(v,d);
function btLine(values,x,y,w,h){
 if(!values||values.length<2)return '';
 const lo=Math.min(...values),hi=Math.max(...values),span=hi-lo||1;
 return values.map((v,i)=>(x+i*w/(values.length-1)).toFixed(2)+','+(y+h-(v-lo)/span*h).toFixed(2)).join(' ');
}
function btThumbnail(key){
 const item=latest?.backtests?.[key],s=item?.stats;
 const color=s&&s.net>=0?'#4ade80':'#fb7185';
 const graph=s?'<svg viewBox="0 0 200 38" aria-hidden="true"><polyline points="'+btLine(item.curve,2,3,196,32)+'" fill="none" stroke="'+color+'" stroke-width="2"/></svg>':'';
 return '<button class="bt-thumb" type="button" data-bt="'+safe(key)+'"><small>BACKTEST • '+safe(key.split('-')[1])+'m</small>'+graph+'<strong class="'+(s?tone(s.net):'neutral')+'">'+(s?s.count+'/100 · '+signed(s.net)+' USDT':'Raport 100 transakcji')+'</strong><small>'+safe(item?.message||'Oczekuje na test')+' · Otwórz raport ↗</small></button>';
}
function btGraphic(report,key){
 const s=report.stats, trades=report.trades, width=1000;
 const esc=safe, txt=(x,y,v,size=13,color='#e7edf6',weight=400)=>'<text x="'+x+'" y="'+y+'" font-size="'+size+'" fill="'+color+'" font-weight="'+weight+'">'+esc(v)+'</text>';
 const rect=(x,y,w,h)=>'<rect x="'+x+'" y="'+y+'" width="'+w+'" height="'+h+'" rx="8" fill="#152236"/>';
 const usd=v=>btFmt(v)+' USDT',pct=v=>btFmt(v)+'%',digits=v=>btFmt(v,0);
 const metrics=[
 ['Kapitał końcowy',usd(s.capital)],['Wynik netto',usd(s.net)],['Stopa zwrotu',pct(s.roi)],['Skuteczność',pct(s.win_rate)],
 ['Profit factor',s.pf_infinite?'∞':btFmt(s.pf)],['Maks. DD (zamkn.)',pct(s.dd)],['Wygrane / przegrane',s.wins+' / '+s.losses],['Bez wyniku',digits(s.flat)],
 ['Zysk z wygranych',usd(s.gain)],['Strata z przegranych',usd(s.loss)],['Śr. wynik',usd(s.avg)],['Mediana wyniku',usd(s.median)],
 ['Najlepsza',usd(s.best)],['Najgorsza',usd(s.worst)],['Śr. wygrana',usd(s.avg_win)],['Śr. strata',usd(s.avg_loss)],
 ['Payoff ratio',btFmt(s.payoff)],['Śr. R netto',btFmt(s.avg_r)],['Odch. zwrotu / trade',pct(s.std_return)],['Recovery factor',btFmt(s.recovery)],
 ['DD kwotowy',usd(s.dd_cash)],['Seria wygranych',digits(s.max_wins)],['Seria przegranych',digits(s.max_losses)],['Transakcje / godz.',btFmt(s.per_hour)],
 ['Prowizje',usd(s.fees)],['Spread + poślizg',usd(s.price_cost)],['Wynik przed kosztami',usd(s.gross)],['Ekspozycja',pct(s.exposure)],
 ['Śr. czas / min',btFmt(s.avg_min)],['Mediana / min',btFmt(s.median_min)],['Maks. czas / min',btFmt(s.max_min)],['TP / SL',s.tp+' / '+s.sl],
 ['LONG · liczba',digits(s.long_count)],['LONG · netto',usd(s.long_net)],['LONG · trafność',pct(s.long_win_rate)],['SHORT · liczba',digits(s.short_count)],
 ['SHORT · netto',usd(s.short_net)],['SHORT · trafność',pct(s.short_win_rate)],['SL i TP w świecy',digits(s.ambiguous)],['Buy & hold brutto',pct(s.buy_hold)]
 ];
 const rows=Math.ceil(metrics.length/4), chartsY=120+rows*58, height=chartsY+485;
 let svg='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 '+width+' '+height+'" font-family="system-ui, sans-serif" role="img" aria-label="Raport backtestu"><rect width="'+width+'" height="'+height+'" fill="#0b1525" rx="12"/>';
 svg+=txt(20,30,strategies[key.split('-')[0]].name+' / '+key.split('-')[1]+'m',23,'#e7edf6',700);
 svg+=txt(20,53,base()+'/USDT • '+s.count+'/100 zamkniętych transakcji • początek: 1000 USDT • '+s.candles+' świec',13,'#a0aec3');
 svg+=txt(20,74,'Okres transakcji: '+btDate(s.first)+' — '+btDate(s.last),13,'#a0aec3');
 svg+=txt(20,94,'Zakres danych: '+btDate(s.scan_start)+' — '+btDate(s.scan_end),12,'#a0aec3');
 metrics.forEach(([label,value],i)=>{const x=20+(i%4)*242,y=112+Math.floor(i/4)*58;svg+=rect(x,y,232,51)+txt(x+9,y+16,label,11,'#a0aec3')+txt(x+9,y+37,value,17,i===1||i===2?(s.net>=0?'#4ade80':'#fb7185'):'#e7edf6',650)});
 const chart=(vals,y,label,color,unit)=>{
  if(vals.length<2)return txt(20,y+20,label+' — brak danych',15);
  const x=85,w=890,h=105,lo=Math.min(...vals),hi=Math.max(...vals),span=hi-lo||1;
  let out=txt(20,y+15,label,15,'#e7edf6',650);
  for(let j=0;j<=2;j++){const yy=y+32+j*h/2;out+='<path d="M'+x+' '+yy+'H'+(x+w)+'" stroke="#2a3a51"/>'+txt(5,yy+4,btFmt(hi-j*(hi-lo)/2)+unit,10,'#a0aec3')}
  out+='<polyline points="'+btLine(vals,x,y+32,w,h)+'" fill="none" stroke="'+color+'" stroke-width="2"/>';
  return out+txt(x,y+151,'0',10,'#a0aec3')+txt(x+w-24,y+151,String(s.count),10,'#a0aec3');
 };
 svg+=chart(report.curve,chartsY,'Kapitał po zamknięciu transakcji / USDT','#60a5fa','');
 svg+=chart(report.drawdown,chartsY+157,'Obsunięcie kapitału od szczytu / %','#fb7185','%');
 const yy=chartsY+315;
 svg+=txt(20,yy+15,'Wyniki poszczególnych transakcji / USDT',15,'#e7edf6',650);
 const max=Math.max(.01,...trades.map(t=>Math.abs(t.pnl)));
 svg+='<path d="M85 '+(yy+72)+'H975" stroke="#64748b"/>';
 trades.forEach((t,i)=>{const step=890/Math.max(1,trades.length),h=Math.abs(t.pnl)/max*43;svg+='<rect x="'+(85+i*step)+'" y="'+(t.pnl>=0?yy+72-h:yy+72)+'" width="'+Math.max(1,step-1)+'" height="'+Math.max(.5,h)+'" fill="'+(t.pnl>=0?'#4ade80':'#fb7185')+'"/>'});
 svg+=txt(20,yy+36,'+'+btFmt(max),10,'#a0aec3')+txt(20,yy+115,'−'+btFmt(max),10,'#a0aec3');
 svg+=txt(20,height-38,'Model: 25% gotówki / pozycję; 0,1% prowizji i 0,02% poślizgu na stronę; spread 0,01% (założenie).',12,'#a0aec3');
 svg+=txt(20,height-20,'OHLCV: wejście na następnym otwarciu, SL przed TP przy konflikcie; otwarta pozycja '+(s.open_excluded?'pominięta':'brak')+'. DD po zamknięciach.',12,'#a0aec3');
 return svg+'</svg>';
}
async function loadBt(){
 if(!btKey||btLoading)return;
 const key=btKey,epoch=latest?.epoch;btLoading=true;
 try{
  const response=await fetch('/backtests/'+key+epochQuery(),{cache:'no-store'});
  if(!response.ok)throw Error('HTTP '+response.status);
  const data=await response.json();if(key!==btKey||epoch!==latest?.epoch||data.epoch!==epoch)return;
  $('bt-message').textContent=data.progress.message+(data.progress.status==='ready'?' · Gotowe':data.progress.status==='partial'?' · Niepełna próbka':data.progress.status==='error'?' · Błąd':' · Test trwa');
  const signature=JSON.stringify(data.report);
  if(signature===btLastSignature)return;
  btLastSignature=signature;
  $('bt-download').disabled=!data.report;
  $('bt-report').innerHTML=data.report?btGraphic(data.report,key):'';
  if(!data.report){$('bt-table').innerHTML='';return}
  const header=['#','Kierunek','Otwarcie','Zamknięcie','Wejście','Wyjście','SL','TP','Ilość '+base(),'Powód','Prowizja','Spread/poślizg','R netto','P/L USDT','Kapitał'];
  const body=data.report.trades.map((t,i)=>{
   const cells=[i+1,t.side,btDate(t.opened),btDate(t.closed),price(t.entry),price(t.exit),price(t.sl),price(t.tp),btFmt(t.qty,8),t.reason+(t.ambiguous?'*':''),btFmt(t.fees),btFmt(t.price_cost),btFmt(t.r),signed(t.pnl),btFmt(t.equity)];
   return '<tr>'+cells.map((v,j)=>'<td'+(j===13?' class="'+tone(t.pnl)+'"':'')+'>'+safe(v)+'</td>').join('')+'</tr>';
  }).join('');
  $('bt-table').innerHTML='<h3>Lista transakcji</h3><table><thead><tr>'+header.map(h=>'<th>'+safe(h)+'</th>').join('')+'</tr></thead><tbody>'+body+'</tbody></table><small>* SL oraz TP w tej samej świecy; przyjęto SL.</small>';
 }catch(error){if(key===btKey&&epoch===latest?.epoch)$('bt-message').textContent='Błąd raportu: '+error.message}
 finally{btLoading=false}
}
$('cards').addEventListener('click',event=>{
 const button=event.target.closest('[data-bt]');if(!button)return;
 btKey=button.dataset.bt;btLastSignature='';
 $('bt-title').textContent='Backtest · '+base()+'/USDT · '+strategies[btKey.split('-')[0]].name+' · '+btKey.split('-')[1]+'m';
 $('bt-report').innerHTML='';$('bt-table').innerHTML='';$('bt-message').textContent='Odczyt raportu';$('bt-download').disabled=true;
 if(!$('bt-dialog').open)$('bt-dialog').showModal();loadBt();
});
$('bt-close').addEventListener('click',()=>$('bt-dialog').close());
$('bt-dialog').addEventListener('close',()=>{btKey=null;btLastSignature=''});
$('bt-download').addEventListener('click',()=>{
 const svg=$('bt-report').querySelector('svg');if(!svg)return;
 const url=URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(svg)],{type:'image/svg+xml;charset=utf-8'}));
 const a=document.createElement('a');a.href=url;a.download='backtest-'+latest.symbol+'-'+btKey+'.svg';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
});
$('bt-run').addEventListener('click',async()=>{
 if(switching||!latest)return;
 $('bt-run').disabled=true;
 try{const response=await fetch('/backtests/run'+epochQuery(),{method:'POST'});if(!response.ok)throw Error('HTTP '+response.status);await response.json();await refresh()}
 catch(error){$('bt-run-status').textContent=error.message}
 finally{$('bt-run').disabled=false}
});
setInterval(loadBt,2000);

// Draw closed OHLCV candles, volume, selected wallet trade markers and fixed protective levels.
function drawChart(){
 const tf=$('chart-interval').value, sid=$('chart-strategy').value;
 const all=latest?.market?.charts?.[tf]||[];
 const count=Number($('chart-count').value);
 $('chart-count-label').textContent=count;
 const maxOffset=Math.max(0,all.length-count);
 $('chart-offset').max=maxOffset;
 const offset=Math.min(Number($('chart-offset').value),maxOffset);
 $('chart-offset').value=offset;$('chart-offset-label').textContent=offset;
 const end=all.length-offset;
 const rows=all.slice(Math.max(0,end-count),end).filter(c=>Array.isArray(c)&&c.length>=6&&c.slice(0,6).every(Number.isFinite));
 const svg=$('chart');
 if(!rows.length){svg.innerHTML='<text x="500" y="185" fill="#a0aec3" text-anchor="middle">Oczekiwanie na świece OHLCV</text>';return}
 const wallet=latest?.wallets?.[sid+'-'+tf];
 const q=wallet?.position;
 const left=64,right=864,top=24,bottom=272,volTop=290,volBottom=343;
 const start=rows[0][0]/1000,finish=rows.at(-1)[0]/1000+60*Number(tf);
 const marks=[];
 for(const t of wallet?.history||[]){
  if(t.opened>=start&&t.opened<finish)marks.push({time:t.opened,price:t.entry,color:t.side==='SHORT'?'#fb7185':'#4ade80',label:t.side==='SHORT'?'SHORT':'LONG'});
  if(t.closed>=start&&t.closed<finish)marks.push({time:t.closed,price:t.exit,color:'#60a5fa',label:'EXIT '+(t.side==='SHORT'?'SHORT':'LONG')+' '+t.reason});
 }
 if(q&&q.time>=start&&q.time<finish)marks.push({time:q.time,price:q.entry,color:q.side==='SHORT'?'#fb7185':'#4ade80',label:q.side==='SHORT'?'SHORT':'LONG'});
 const levels=q?[{v:q.sl,color:'#fb7185',label:'SL'},{v:q.entry,color:'#fbbf24',label:'ENTRY'},{v:q.tp,color:'#4ade80',label:'TP'}]:[];
 const extrema=rows.flatMap(c=>[c[2],c[3]]).concat(marks.map(m=>m.price),levels.map(l=>l.v)).filter(Number.isFinite);
 const hi=Math.max(...extrema),lo=Math.min(...extrema);
 const pad=Math.max((hi-lo)*.07,hi*.00002,.01);
 const high=hi+pad,low=lo-pad;
 const y=v=>bottom-(v-low)/(high-low)*(bottom-top);
 const step=(right-left)/rows.length,x=i=>left+step*(i+.5),w=Math.max(2,step*.62);
 const vmax=Math.max(1,...rows.map(c=>c[5]));
 let out='<rect x="0" y="0" width="1000" height="390" fill="#0b1525"/>';
 for(let i=0;i<=5;i++){const yy=top+(bottom-top)*i/5,v=high-(high-low)*i/5;out+='<line x1="'+left+'" y1="'+yy+'" x2="'+right+'" y2="'+yy+'" stroke="#24344a"/><text x="8" y="'+(yy+4)+'" fill="#a0aec3" font-size="11">'+price(v)+'</text>'}
 out+='<text x="8" y="13" fill="#a0aec3" font-size="11">USDT</text><text x="8" y="'+(volTop+14)+'" fill="#a0aec3" font-size="11">VOL '+base()+'</text>';
 rows.forEach((c,i)=>{
  const color=c[4]>=c[1]?'#4ade80':'#fb7185';
  const cx=x(i),by=Math.min(y(c[1]),y(c[4])),bh=Math.max(1.2,Math.abs(y(c[1])-y(c[4])));
  const vh=Math.max(1,c[5]/vmax*(volBottom-volTop));
  const tip=new Date(c[0]).toLocaleString('pl-PL')+' | O '+price(c[1])+' H '+price(c[2])+' L '+price(c[3])+' C '+price(c[4])+' V '+num(c[5],4)+' '+base();
  out+='<g><title>'+safe(tip)+'</title><line x1="'+cx+'" y1="'+y(c[2])+'" x2="'+cx+'" y2="'+y(c[3])+'" stroke="'+color+'" stroke-width="1.2"/><rect x="'+(cx-w/2)+'" y="'+by+'" width="'+w+'" height="'+bh+'" fill="'+color+'"/><rect x="'+(cx-w/2)+'" y="'+(volBottom-vh)+'" width="'+w+'" height="'+vh+'" fill="'+color+'" opacity=".55"/></g>';
  if(i===0||i===rows.length-1||i%Math.max(1,Math.ceil(rows.length/6))===0){const label=new Date(c[0]).toLocaleTimeString('pl-PL',{hour:'2-digit',minute:'2-digit'});out+='<text x="'+cx+'" y="366" text-anchor="middle" fill="#a0aec3" font-size="11">'+label+'</text>'}
 });
 for(const l of levels){
  const yy=y(l.v);out+='<line x1="'+left+'" x2="'+right+'" y1="'+yy+'" y2="'+yy+'" stroke="'+l.color+'" stroke-dasharray="5 5"/><text x="'+(right+7)+'" y="'+(yy+4)+'" fill="'+l.color+'" font-size="10">'+l.label+' '+price(l.v)+'</text>';
 }
 for(const m of marks){
  const i=rows.findIndex(c=>m.time>=c[0]/1000&&m.time<c[0]/1000+60*Number(tf));
  if(i>=0){const cx=x(i),cy=y(m.price);out+='<circle cx="'+cx+'" cy="'+cy+'" r="4.5" fill="'+m.color+'" stroke="#fff"><title>'+safe(m.label+' @ '+price(m.price))+'</title></circle>'}
 }
 svg.innerHTML=out;
}
// Keep chart-only controls independent from trading settings.
for(const id of ['chart-interval','chart-strategy','chart-count','chart-offset']){
 $(id).addEventListener('input',()=>{if(id==='chart-interval')$('chart-offset').value=0;drawChart()});
}
// Poll the local API without overlapping requests; report stale data explicitly.
async function refresh(){
 if(loading||switching)return;loading=true;
 const generation=viewGeneration;
 try{
  const r=await fetch('/state',{cache:'no-store'});if(!r.ok)throw Error('HTTP '+r.status);
  const data=await r.json();
  if(switching||generation!==viewGeneration)return;
  if(!latest||data.epoch!==latest.epoch)clearInstrumentView();
  latest=data;const m=latest.market;
  $('instrument').value=latest.symbol;$('instrument').disabled=false;
  $('header-symbol').textContent=latest.symbol;$('market-symbol').textContent=base()+' / USDT';
  $('bid').textContent=m.bid?price(m.bid):'—';$('ask').textContent=m.ask?price(m.ask):'—';
  $('spread').textContent=m.bid&&m.ask?num(m.ask-m.bid,priceDigits()+1)+' USDT':'—';
  $('quote-time').textContent=m.time?'Ostatnia cena: '+new Date(m.time*1000).toLocaleTimeString('pl-PL'):'Brak ceny';
  const stale=!m.time||Date.now()/1000-m.time>10;
  const status=$('market-status');
  status.textContent=m.error?'Błąd danych: '+m.error:stale?'Dane nieaktualne':'● Dane aktywne';
  status.className='pill '+(m.error?'neg':stale?'warn':'pos');
  const tests=Object.values(latest.backtests||{});
  const busy=tests.some(t=>t.status==='running'||t.status==='queued');
  $('bt-run').disabled=busy;
  $('bt-run-status').textContent=tests.length?tests.filter(t=>t.status==='ready').length+'/'+tests.length+' pełnych raportów · '+(busy?'testy trwają':tests.some(t=>t.status==='error')?'sprawdź błędy w raportach':'obliczenia zakończone'):'Oczekiwanie na test';
  for(const [key,p] of Object.entries(latest.wallets))renderWallet(key,p);
  drawChart();
 }catch(error){
  if(generation!==viewGeneration)return;
  $('market-status').textContent='Błąd panelu: '+error.message;
  $('market-status').className='pill neg';
 }finally{loading=false}
}
refresh();setInterval(refresh,2000);
</script>
</body>
</html>'''
HTML = HTML.replace('__STRATEGY_ART__', STRATEGY_ART)


# HTTP GET root endpoint: serve the dashboard as HTML in the browser.
@app.get('/',response_class=HTMLResponse)
# Return the embedded document.
def home(): return HTML


# Start the server only when this file is executed directly, not when imported as a module.
if __name__=='__main__':
    # Schedule the default browser to open the local dashboard after 1.5 seconds.
    threading.Timer(1.5,lambda:webbrowser.open('http://127.0.0.1:8000')).start()
    # Run Uvicorn on loopback port 8000; this does not expose the server to other devices on the network.
    uvicorn.run(app,host='127.0.0.1',port=8000)