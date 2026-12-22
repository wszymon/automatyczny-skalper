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
# Store wallet state in an SQLite database alongside this script.
DB = ROOT / 'skalper.sqlite3'
# Public Bybit Global API base URL; no credentials or order endpoints are used.
API = 'https://api.bybit.com'
# Simulation assumptions: 0.1% fee per side, 0.02% adverse slippage per side, 25% of available cash allocated per entry.
FEE, SLIP, FRACTION = .001, .0002, .25
# Internal strategy identifiers mapped to human-readable labels.
NAMES = {'ema': 'EMA Pullback', 'bb': 'Bollinger + RSI', 'vol': 'Volume Breakout'}
# A reentrant lock serializes shared-state access by the market worker and HTTP handlers.
LOCK = threading.RLock()
# This event signals the background worker to stop.
STOP = threading.Event()
# Latest bid/ask quote, local receipt time, error message and chart history; zero prices mean no quote has arrived yet.
market = {'bid': 0, 'ask': 0, 'time': 0, 'error': 'Oczekiwanie na dane', 'charts': {}}


# PERSISTENCE: save one wallet, keyed by strategy and timeframe. Its complete state is serialized as JSON.
def save(key, p):
    # Open a SQLite connection; the context manager commits the transaction on successful exit.
    with sqlite3.connect(DB) as con:
        # Insert a new wallet row or replace the existing row with the same primary key. SQL placeholders bind values safely.
        con.execute('INSERT OR REPLACE INTO wallets VALUES (?,?)', (key, json.dumps(p)))


# Load persisted wallets, creating missing ones on first launch.
def load():
    with sqlite3.connect(DB) as con:
        # Create the storage table if it does not already exist.
        con.execute('CREATE TABLE IF NOT EXISTS wallets (id TEXT PRIMARY KEY, data TEXT)')
        # Read all rows into a dictionary keyed by wallet ID.
        old = dict(con.execute('SELECT id,data FROM wallets'))
    # Prepare the in-memory wallet collection.
    result = {}
    # Each of the three strategies has a separate wallet for each of the two timeframes.
    for name in NAMES:
        for interval in (1, 5):
            # Combine the strategy identifier and timeframe into a unique key, such as ema-1.
            key = f'{name}-{interval}'
            # Restore saved data or initialize 1000 USDT cash, no position, empty history, equity peak, drawdown, last candle and inactive status.
            p = json.loads(old[key]) if key in old else dict(cash=1000., pos=None, history=[], peak=1000., dd=0., last=0, status='off')
            # After restart, do not resume entries automatically; any saved open position is scheduled for closing when market data returns.
            p['status'] = 'stopping' if p['pos'] else 'off'
            # Register the wallet in memory and persist its initialized state.
            result[key] = p
            save(key, p)
    # Return all six independent wallets.
    return result


# Initialize persistent wallet state when the Python module is loaded.
wallets = load()


# MARKET DATA: call a public Bybit V5 market endpoint. Extra keyword arguments become query parameters.
def api(path, **params):
    # Restrict requests to BTCUSDT spot; build the endpoint URL with URL-encoded parameters.
    url = API + '/v5/market/' + path + '?' + urlencode(dict(category='spot', symbol='BTCUSDT', **params))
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
def candles(interval):
    # Fetch up to 300 recent candles to provide indicator warm-up history.
    data = api('kline', interval=str(interval), limit=300)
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


# STRATEGIES: return (stop-loss price, fixed take-profit price, reward/risk multiple) or None if no entry qualifies.
def signal(name,c):
    # Require at least 220 closed candles, primarily for EMA 200 warm-up.
    if len(c)<220: return None
    # Extract closes, the previous candle a, the newest candle b, and the latest close.
    x = [r[4] for r in c]; a,b = c[-2:]; price = x[-1]
    # Find the lowest low over five candles and compute the smoothed 14-period true range (ATR).
    low = min(r[3] for r in c[-5:]); atr = wild(tr(c))
    # Reject signals when ATR is nonpositive.
    if atr <= 0: return None
    # Strategy 1: trend-following EMA Pullback (long only).
    if name=='ema':
        # Calculate the latest fast, intermediate and long-term exponential averages.
        e9,e21,e200 = (ema(x,n) for n in (9,21,200))
        # Require bullish EMA alignment, a previous-candle pullback to EMA 9 and a current rebound with RSI strictly between 50 and 70.
        if price>e9>e21>e200 and a[3]<=ema(x[:-1],9) and a[4]<=ema(x[:-1],9) and 50<rsi(x)<70:
            # Set the stop below the five-candle low by 0.1 ATR; target is calculated at entry using 1.5 times price risk, before trading costs.
            return low-.1*atr, None, 1.5
    # Strategy 2: Bollinger Bands + RSI mean reversion (long only).
    elif name=='bb':
        # Compute current bands and the previous candle's lower band, excluding the newest close for that previous value.
        lower,mid,_ = bands(x); prev=bands(x[:-1])[0]
        # Require a previous close below the lower band, RSI crossing upward through 30, recovery inside the lower half of the bands and ADX below 25.
        if a[4]<prev and rsi(x[:-1])<30<=rsi(x) and lower<price<mid and adx(c)<25:
            # Stop below the five-candle low by 0.1 ATR; use the current middle band as a fixed target.
            return low-.1*atr, mid, None
    # Strategy 3: Volume Breakout (long only). The caller supplies one of the known strategy IDs.
    else:
        # Use the preceding 20 closed candles, excluding the signal candle, to define the consolidation high and low.
        prev=c[-21:-1]; hi=max(r[2] for r in prev); lo=min(r[3] for r in prev)
        # Require a range no wider than four ATR, a close above the range high, and positive volume at least 150% of the preceding average.
        if hi-lo <= 4*atr and price>hi and b[5]>=1.5*st.mean(r[5] for r in prev) and b[5]>0:
            # Set the stop half an ATR below the breakout high; use a 2:1 price reward/risk target before costs.
            return hi-.5*atr, None, 2
    # No qualifying entry signal on this candle.
    return None


# PAPER TRADING: attempt to open one simulated long position. No actual order is submitted.
def enter(p,sig,bid,ask,now):
    # Unpack signal settings; model entry at the best ask plus adverse slippage.
    sl,tp,rr=sig; entry=ask*(1+SLIP)
    # For risk-multiple strategies, calculate the target from the simulated entry-to-stop distance; otherwise use the fixed target.
    tp=entry+rr*(entry-sl) if rr else tp
    # Reject invalid price ordering: stop below bid, bid below simulated entry, and entry below target.
    if not 0<sl<bid<entry<tp: return False
    # Allocate 25% of available cash, including the entry fee; calculate the resulting BTC quantity.
    cost=p['cash']*FRACTION; qty=cost/(entry*(1+FEE))
    # Reject zero or negative order quantities.
    if qty<=0: return False
    # Deduct the complete simulated purchase cost from the wallet's available USDT.
    p['cash']-=cost
    # Record entry, quantity, total cost, protective prices and opening timestamp.
    p['pos']=dict(entry=entry, qty=qty, cost=cost, sl=sl, tp=tp, time=now)
    # Report that a virtual position was opened.
    return True


# Close the wallet's currently open simulated position and record the realized result.
def close(p,bid,reason,now):
    # Sell at the best bid minus adverse slippage; subtract the exit fee from gross proceeds.
    q=p['pos']; exit_price=bid*(1-SLIP); proceeds=q['qty']*exit_price*(1-FEE)
    # Return the net sale proceeds to available cash.
    p['cash']+=proceeds
    # Append entry/exit prices, net profit or loss (including both fees), exit reason and timestamps to the history.
    p['history'].append(dict(entry=q['entry'], exit=exit_price, pnl=proceeds-q['cost'], reason=reason, opened=q['time'], closed=now))
    # Clear the position so a future eligible signal can open another one.
    p['pos']=None


# Estimate current liquidation equity, including available cash and the net value of any open position.
def equity(p,bid):
    q=p['pos']
    # Value the position using bid, adverse exit slippage and exit fee; use cash alone when no position exists.
    return p['cash']+(q['qty']*bid*(1-SLIP)*(1-FEE) if q else 0)


# Update one wallet on each successful quote cycle: check exits first, then eligible new entries, then performance statistics.
def update(key,p,c,bid,ask,now):
    # Read the open position and current strategy status.
    q=p['pos']; status=p['status']
    # Close an open position when manually stopping, or when the observed bid reaches the stop or target.
    if q and (status=='stopping' or bid<=q['sl'] or bid>=q['tp']):
        # Assign the exit reason: manual STOP, stop-loss (SL), or take-profit (TP).
        close(p,bid,'manual STOP' if status=='stopping' else ('SL' if bid<=q['sl'] else 'TP'),now)
        # When a requested stop has completed, mark the wallet inactive.
        if status=='stopping': p['status']='off'
        # Do not reopen on a candle already known at exit.
        # Mark the latest known candle as processed after closing, preventing immediate re-entry on it.
        if c: p['last']=c[-1][0]
    # Evaluate entries only when active and a newer closed candle is available.
    if p['status']=='active' and c and c[-1][0]>p['last']:
        # Skip the first candle after START and mark each newly seen candle as processed.
        first=p['last']==0; p['last']=c[-1][0]
        # Extract timeframe in minutes from the wallet key; compute seconds since the candle closed.
        interval=int(key.split('-')[1]); age=now-c[-1][0]/1000-60*interval
        # Only enter if there is no open position and the newly observed candle closed no more than 20 seconds ago.
        if not first and not p['pos'] and 0<=age<=20:
            # Dispatch the signal evaluation using the wallet's strategy ID.
            s=signal(key.split('-')[0],c)
            # Attempt a simulated entry if the signal function returned protective price settings.
            if s: enter(p,s,bid,ask,now)
    # Update peak equity and maximum percentage drawdown (stored as a fraction of the peak).
    e=equity(p,bid); p['peak']=max(p['peak'],e); p['dd']=max(p['dd'],1-e/p['peak'])
    # Persist the updated wallet state after each successful market cycle.
    save(key,p)


# BACKGROUND WORKER: periodically retrieve public market data and update all simulated wallets.
def worker():
    # Cache historical candles independently of the more frequent ticker requests; force the initial candle fetch.
    cached={}; fetched=0
    # Continue until the shutdown event is set.
    while not STOP.is_set():
        try:
            # Refresh both candle series when at least eight seconds have passed since the previous successful refresh.
            if time.time()-fetched>=8:
                # Download one- and five-minute candles, then record the refresh time.
                cached={i:candles(i) for i in (1,5)}; fetched=time.time()
            # Fetch the current public spot ticker for BTCUSDT.
            row=api('tickers')['result']['list'][0]
            # Read the best bid and ask and record the local quote receipt time in Unix seconds.
            bid,ask=float(row['bid1Price']),float(row['ask1Price']); now=time.time()
            # Reject missing, crossed or invalid prices before using them in the simulation.
            if not 0<bid<=ask or not math.isfinite(ask): raise ValueError('Invalid quote')
            # Hold the shared-state lock so HTTP requests cannot interleave wallet updates.
            with LOCK:
                # Publish the quote, clear the previous error, and retain up to 100 closed prices per timeframe for charts.
                market.update(bid=bid,ask=ask,time=now,error='',charts={i:[r[4] for r in c[-100:]] for i,c in cached.items()})
                # Update each wallet with its corresponding candle series and the same current quote.
                for key,p in wallets.items(): update(key,p,cached.get(int(key.split('-')[1]),[]),bid,ask,now)
        # Catch network, API, parsing or simulation exceptions so the worker can continue.
        except Exception as e:
            # Expose the error message to the dashboard while protecting shared state.
            with LOCK: market['error']=str(e)
        # Wait two seconds, or exit sooner if shutdown is requested. Network and processing time add to the actual polling interval.
        STOP.wait(2)


# SERVER LIFECYCLE: FastAPI runs this context manager when the application starts and shuts down.
@asynccontextmanager
async def lifespan(app):
    # Reset the stop event and launch a daemon worker thread.
    STOP.clear(); t=threading.Thread(target=worker,daemon=True); t.start()
    # Yield control so FastAPI can serve requests while the worker runs.
    yield
    # Signal the worker to stop and wait up to one second for it to finish.
    STOP.set(); t.join(timeout=1)


# Create the FastAPI application with the custom lifecycle handler.
app=FastAPI(lifespan=lifespan)


# HTTP POST endpoint for starting or stopping one strategy on either or both timeframes.
@app.post('/control/{name}/{action}/{interval}')
def control(name:str,action:str,interval:str):
    # Validate the strategy, action and timeframe; invalid input returns HTTP 400.
    if name not in NAMES or action not in ('start','stop') or interval not in ('1','5','both'): raise HTTPException(400,'Invalid control')
    # Protect all changes to the shared wallet state.
    with LOCK:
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
                    # Use the latest available bid for the manual virtual exit.
                    close(p,market['bid'],'manual STOP',time.time())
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
            value=equity(p,market['bid']) if market['bid'] or not p['pos'] else None
            # Expose status, equity, trade count, wins, drawdown percent, profit factor (gross profit / gross loss), position and last 20 trades. PF is None when there are no losses.
            out[k]=dict(status=p['status'], equity=value, trades=len(h), wins=wins, dd=p['dd']*100, pf=gain/loss if loss else None, position=p['pos'], history=h[-20:])
        # Return the market snapshot and wallet statistics as JSON.
        return dict(market=market.copy(),wallets=out)


# DASHBOARD: embedded HTML defines the page structure, CSS styling, responsive viewport, price chart and strategy container. The following JavaScript drives the controls and live updates.
HTML='''<!doctype html><html lang="pl"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Skalper</title><style>body{font:16px system-ui;background:#111827;color:#eee;max-width:1050px;margin:20px auto;padding:12px}section{background:#202938;padding:15px;margin:12px 0;border-radius:10px}button,select{padding:10px;margin:4px}pre{white-space:pre-wrap;overflow-wrap:anywhere}svg{width:100%;height:120px;background:#182131}small{color:#aab7cb}</style><h1>Automatyczny Skalper v0.1.0</h1><p>BTC/USDT SPOT – tylko symulacja</p><p id="market"></p><svg viewBox="0 0 600 120"><polyline id="line" fill="none" stroke="#77d9a0" stroke-width="2"/></svg><small>100 ostatnich zamkniętych świec 1m</small><div id="cards"></div><script>
// Map internal strategy IDs to the names displayed on the dashboard.
const names={ema:'EMA Pullback',bb:'Bollinger + RSI',vol:'Volume Breakout'};
// Build one card per strategy with timeframe selection, independent START/STOP controls and separate output fields for 1m and 5m.
for(const [k,n] of Object.entries(names)){document.querySelector('#cards').insertAdjacentHTML('beforeend',`<section><h2>${n}</h2><select id="${k}"><option value="both">1m + 5m</option><option value="1">1m</option><option value="5">5m</option></select><button onclick="cmd('${k}','start')">START</button><button onclick="cmd('${k}','stop')">STOP</button><pre id="${k}-1"></pre><pre id="${k}-5"></pre></section>`)}
// Send the selected action and timeframe to the POST control endpoint, refresh after success, and display any request error.
async function cmd(k,a){try{const r=await fetch('/control/'+k+'/'+a+'/'+document.getElementById(k).value,{method:'POST'});if(!r.ok)throw Error(await r.text());await refresh()}catch(e){alert(e.message)}}
// Format numbers to two decimals, showing a dash when a value is unavailable.
const num=x=>x==null?'—':x.toFixed(2);
// Request the latest state JSON and display either the market error or bid/ask quote.
// Normalize the last 100 one-minute closes into SVG coordinates to draw the price line; protect against division by zero on flat prices.
// Update each wallet's status, equity, profit/loss relative to 1000 USDT, trade count, win rate, drawdown, profit factor and open position.
// Show the latest five closed trades in reverse order, using local browser timestamps, exit reasons and net P/L; display a dashboard error if fetching or rendering fails.
async function refresh(){try{const r=await fetch('/state');if(!r.ok)throw Error('HTTP '+r.status);const d=await r.json();let m=d.market;document.querySelector('#market').textContent=m.error?'Błąd danych: '+m.error:'Bid '+num(m.bid)+' | Ask '+num(m.ask)+' USDT';let x=m.charts['1']||[];if(x.length>1){let l=Math.min(...x),h=Math.max(...x);document.querySelector('#line').setAttribute('points',x.map((v,i)=>`${i*600/(x.length-1)},${110-100*(v-l)/(h-l||1)}`).join(' '))}for(const [k,p] of Object.entries(d.wallets)){document.getElementById(k).textContent=k.split('-')[1]+'m | '+p.status+' | Kapitał: '+num(p.equity)+' USDT | P/L: '+num(p.equity==null?null:p.equity-1000)+'\\nTransakcje: '+p.trades+' | Trafność: '+(p.trades?num(100*p.wins/p.trades)+'%':'—')+' | DD: '+num(p.dd)+'% | PF: '+num(p.pf)+'\\nPozycja: '+(p.position?'LONG @ '+num(p.position.entry):'brak')+'\\n'+p.history.slice(-5).reverse().map(t=>new Date(t.closed*1000).toLocaleString()+' '+t.reason+' '+num(t.pnl)+' USDT').join('\\n')}}catch(e){document.querySelector('#market').textContent='Błąd panelu: '+e.message}}
// Refresh immediately and repeat every two seconds while the page is open.
refresh();setInterval(refresh,2000);
</script></html>'''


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