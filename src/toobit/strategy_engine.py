"""Multi-timeframe channel strategy: 15m structure, 5m regime/breakout, 1m entry.

This module is calculation-only and never submits orders.
"""
from __future__ import annotations
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable

D=Decimal
MIN_TURNOVER=D("1000000")
ADX_PERIOD=14
ATR_PERIOD=14
ADX_RANGE=D("20")
ADX_TREND=D("25")
CHANNEL_BARS=45
PIVOT_LEFT=3
PIVOT_RIGHT=3
CHANNEL_TOUCH_ATR=D("0.25")
BREAK_BODY_ATR=D("1.0")
BREAK_RANGE_ATR=D("1.5")
BREAK_CLOSE_ATR=D("0.2")
MIN_RR=D("1.5")

@dataclass(frozen=True)
class Bar:
    t:int
    o:Decimal
    h:Decimal
    l:Decimal
    c:Decimal
    qv:Decimal

def _d(v:Any,name:str)->Decimal:
    try:x=D(str(v))
    except Exception as exc:raise ValueError(f"invalid {name}") from exc
    if not x.is_finite():raise ValueError(f"non-finite {name}")
    return x

def bars(rows:Iterable[list],now_ms:int,interval_ms:int)->list[Bar]:
    out=[];seen=set()
    for r in rows:
        if not isinstance(r,(list,tuple)) or len(r)<8:raise ValueError("malformed kline")
        b=Bar(int(r[0]),_d(r[1],"open"),_d(r[2],"high"),_d(r[3],"low"),_d(r[4],"close"),_d(r[7],"quote volume"))
        if b.t in seen or b.t%interval_ms or b.t+interval_ms>now_ms:continue
        if min(b.o,b.h,b.l,b.c)<=0 or b.qv<0 or b.h<max(b.o,b.c,b.l) or b.l>min(b.o,b.c,b.h):raise ValueError("invalid OHLCV candle")
        seen.add(b.t);out.append(b)
    out.sort(key=lambda x:x.t)
    if len(out)<ATR_PERIOD+5:raise ValueError("insufficient closed candles")
    if any(y.t-x.t!=interval_ms for x,y in zip(out,out[1:])):raise ValueError("missing or irregular candles")
    if now_ms-(out[-1].t+interval_ms)>interval_ms:raise ValueError("stale candle series")
    return out

def atr(data:list[Bar],period:int=ATR_PERIOD)->Decimal:
    if len(data)<period+1:raise ValueError("insufficient candles for ATR")
    tr=[]
    for i in range(1,len(data)):
        cur,prev=data[i],data[i-1]
        tr.append(max(cur.h-cur.l,abs(cur.h-prev.c),abs(cur.l-prev.c)))
    return sum(tr[-period:],D(0))/D(period)

def adx(data:list[Bar],period:int=ADX_PERIOD)->Decimal:
    if len(data)<period*2+1:raise ValueError("insufficient candles for ADX")
    plus=[];minus=[];trs=[]
    for i in range(1,len(data)):
        cur,prev=data[i],data[i-1];up=cur.h-prev.h;down=prev.l-cur.l
        plus.append(up if up>down and up>0 else D(0))
        minus.append(down if down>up and down>0 else D(0))
        trs.append(max(cur.h-cur.l,abs(cur.h-prev.c),abs(cur.l-prev.c)))
    dx=[]
    for i in range(period-1,len(trs)):
        trn=sum(trs[i-period+1:i+1],D(0))
        if trn<=0:dx.append(D(0));continue
        pdi=sum(plus[i-period+1:i+1],D(0))/trn*100
        mdi=sum(minus[i-period+1:i+1],D(0))/trn*100
        den=pdi+mdi;dx.append(abs(pdi-mdi)/den*100 if den else D(0))
    if len(dx)<period:raise ValueError("insufficient DX values")
    return sum(dx[-period:],D(0))/D(period)

def pivots(data:list[Bar],field:str,left:int=PIVOT_LEFT,right:int=PIVOT_RIGHT):
    vals=[getattr(x,field) for x in data];out=[]
    for i in range(left,len(vals)-right):
        w=vals[i-left:i+right+1];v=vals[i]
        if field=="h" and v==max(w) and w.count(v)==1:out.append((i,v))
        elif field=="l" and v==min(w) and w.count(v)==1:out.append((i,v))
    return out

def _fit(points:list[tuple[int,Decimal]])->tuple[Decimal,Decimal]:
    n=D(len(points));xm=sum((D(x) for x,_ in points),D(0))/n;ym=sum((y for _,y in points),D(0))/n
    den=sum((D(x)-xm)**2 for x,_ in points)
    if den==0:raise ValueError("degenerate channel")
    slope=sum(((D(x)-xm)*(y-ym) for x,y in points),D(0))/den
    return slope,ym-slope*xm

def channel(data:list[Bar])->dict|None:
    subset=data[-CHANNEL_BARS:];hi=pivots(subset,"h");lo=pivots(subset,"l")
    if len(hi)<2 or len(lo)<2:return None
    ah,bh=_fit(hi[-6:]);al,bl=_fit(lo[-6:]);vol=atr(subset)
    ht=sum(abs(y-(ah*D(x)+bh))<=vol*CHANNEL_TOUCH_ATR for x,y in hi)
    lt=sum(abs(y-(al*D(x)+bl))<=vol*CHANNEL_TOUCH_ATR for x,y in lo)
    if ht+lt<3 or ht<1 or lt<1:return None
    if abs(ah-al)*D(len(subset))>vol*D("0.75"):return None
    x=D(len(subset)-1);upper=ah*x+bh;lower=al*x+bl
    if upper<=lower:return None
    return {"upper":upper,"lower":lower,"slope":(ah+al)/D(2),"atr":vol,
            "upper_touches":ht,"lower_touches":lt,"touches":ht+lt,"width":upper-lower}

def _depth(levels:list,mid:Decimal,side:str)->Decimal:
    total=D(0)
    for row in levels:
        if len(row)<2:continue
        p,q=_d(row[0],"book price"),_d(row[1],"book quantity")
        if p<=0 or q<=0:continue
        if ((mid-p)/mid<=D("0.003")) if side=="bid" else ((p-mid)/mid<=D("0.003")):total+=p*q
    return total

def analyze_strategy(*,symbol:str,rows15:list,rows5:list,rows1:list,now_ms:int,
                     turnover:Decimal,bids:list,asks:list)->list[dict]:
    if turnover<=MIN_TURNOVER:return []
    b15=bars(rows15,now_ms,900000);b5=bars(rows5,now_ms,300000);b1=bars(rows1,now_ms,60000)
    bid,ask=_d(bids[0][0],"best bid"),_d(asks[0][0],"best ask")
    if bid<=0 or ask<=bid:raise ValueError("invalid order book")
    mid=(bid+ask)/D(2);spread=(ask-bid)/mid*100
    if spread>D("0.15"):return []
    db,da=_depth(bids,mid,"bid"),_depth(asks,mid,"ask")
    if min(db,da)<D("50"):return []
    a5,dx=atr(b5),adx(b5);ch=channel(b15)
    if ch is None:return []
    last5=b5[-1];body=abs(last5.c-last5.o);rng=last5.h-last5.l
    upper,lower=ch["upper"],ch["lower"]
    outside_up=last5.c>upper+D("0.2")*a5
    outside_down=last5.c<lower-D("0.2")*a5
    strong_up=outside_up and body>=a5*BREAK_BODY_ATR and rng>=a5*BREAK_RANGE_ATR
    strong_down=outside_down and body>=a5*BREAK_BODY_ATR and rng>=a5*BREAK_RANGE_ATR
    # Stay out while price remains outside the old channel; a new 3-touch channel
    # must form around the new auction before this symbol becomes eligible again.
    if strong_up or strong_down or outside_up or outside_down:return []
    regime="RANGE" if dx<ADX_RANGE else ("TREND" if dx>ADX_TREND else "TRANSITION")
    if regime=="TRANSITION":return []
    side=None;entry=ask;reason=""
    if regime=="RANGE":
        near_low=last5.c<=lower+ch["width"]*D("0.20")
        near_high=last5.c>=upper-ch["width"]*D("0.20")
        last1=b1[-1]
        if near_low and last1.c>last1.o and last1.c>b1[-2].c:side,entry,reason="LONG",ask,"BLSH: lower-channel rejection"
        elif near_high and last1.c<last1.o and last1.c<b1[-2].c:side,entry,reason="SHORT",bid,"BLSH: upper-channel rejection"
    else:
        lows,highs=pivots(b1[-24:],"l"),pivots(b1[-24:],"h")
        if ch["slope"]>0 and len(lows)>=2 and lows[-1][1]>lows[-2][1] and b1[-1].c>b1[-1].o:
            side,entry,reason="LONG",ask,"up-channel higher-low continuation"
        elif ch["slope"]<0 and len(highs)>=2 and highs[-1][1]<highs[-2][1] and b1[-1].c<b1[-1].o:
            side,entry,reason="SHORT",bid,"down-channel lower-high continuation"
    if side is None:return []
    a1=atr(b1)
    if side=="LONG":
        stop=min(x.l for x in b1[-8:])-a1*D("0.30");target=upper-a5*D("0.10")
        risk,reward=entry-stop,target-entry
    else:
        stop=max(x.h for x in b1[-8:])+a1*D("0.30");target=lower+a5*D("0.10")
        risk,reward=stop-entry,entry-target
    if risk<=0 or reward<=0 or reward/risk<MIN_RR:return []
    return [{"symbol":symbol,"side":side,"score":reward/risk,"priority_score":reward/risk,
        "regime":regime,"adx_5m":dx,"atr_5m":a5,"channel_upper":upper,"channel_lower":lower,
        "channel_slope":ch["slope"],"channel_touches":ch["touches"],"upper_touches":ch["upper_touches"],
        "lower_touches":ch["lower_touches"],"entry_reference_price":entry,"stop_loss_price":stop,
        "take_profit_price":target,"gross_reward_risk":reward/risk,"spread_pct":spread,
        "depth_bid_usdt_0_3pct":db,"depth_ask_usdt_0_3pct":da,"volume_24h_usdt":turnover,
        "signal_candle_open_time":b1[-1].t,"selection_reason":reason,
        "tp_probability_estimate":None,"strategy_version":"adaptive-channel-v1"}]
