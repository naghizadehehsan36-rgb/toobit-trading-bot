import json, time
from urllib.request import Request, urlopen
from urllib.parse import urlencode
base="https://api.toobit.com"
def probe(path, params):
    url=base+path+"?"+urlencode(params)
    try:
        req=Request(url,headers={"User-Agent":"PB14S-diagnostic/1.0"})
        with urlopen(req,timeout=20) as r:
            raw=r.read().decode()
        data=json.loads(raw)
        if isinstance(data,dict) and isinstance(data.get("data"),list):
            summary={"code":data.get("code"),"count":len(data["data"]),"sample":data["data"][:2]}
        elif isinstance(data,list):
            summary={"count":len(data),"sample":data[:2]}
        else:
            summary=data
        print(path, json.dumps(summary,ensure_ascii=False)[:3000],flush=True)
    except Exception as e:
        print(path,"ERROR",repr(e),flush=True)
now=int(time.time()*1000)
probe("/api/v1/time",{})
probe("/api/v1/exchangeInfo",{})
probe("/quote/v1/klines",{"symbol":"BTCUSDT","interval":"5m","limit":3})
probe("/quote/v1/klines",{"symbol":"BTC-SWAP-USDT","interval":"5m","startTime":now-900000,"endTime":now,"limit":10})
probe("/quote/v1/markPrice/klines",{"symbol":"BTC-SWAP-USDT","interval":"5m","from":now-900000,"to":now,"limit":10})
probe("/quote/v1/markPrice/klines",{"symbol":"BTC-SWAP-USDT","interval":"1m","from":now-900000,"to":now,"limit":10})
