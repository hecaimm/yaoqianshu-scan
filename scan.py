# -*- coding: utf-8 -*-
import os, json, time, concurrent.futures as cf
from datetime import datetime
import requests, numpy as np, pandas as pd

ROOT=os.path.dirname(os.path.abspath(__file__))
os.makedirs(os.path.join(ROOT,"data"),exist_ok=True)

DEF={
 "atrPeriod":20,"atrLookback":100,"tBase":7,"tK":4,"nThreshold":0.5,
 "nHigh":3,"nLow":2,"baseA":1.4,"baseB":1.1,"bsK":0.9,"lookback":120,
 "lowZoneK":0.2,"highZoneK":0.2,"cvWeight":2,"ma20Period":20,
 "ema13":13,"ema55":55,"scoreMin":6,"scoreHot":9,"purpleMin":4.5
}

def load_p():
    d=dict(DEF)
    f=os.path.join(ROOT,"scan_params.json")
    if os.path.exists(f):
        try:
            j=json.load(open(f,encoding="utf-8"))
            d.update(j.get("scanParams",j))
        except Exception as e:
            print("params err",e)
    return d

def ema(s,n): return pd.Series(s).ewm(span=n,adjust=False).mean()
def sma(s,n,m): return pd.Series(s).ewm(alpha=float(m)/n,adjust=False).mean()
def ma(s,n): return pd.Series(s).rolling(n,min_periods=n).mean()
def ref(s,k): return pd.Series(s).shift(k)
def hhv(s,n): return pd.Series(s).rolling(n,min_periods=n).max()
def llv(s,n): return pd.Series(s).rolling(n,min_periods=n).min()
def stds(s,n): return pd.Series(s).rolling(n,min_periods=n).std(ddof=1)
def cross(a,b):
    a=pd.Series(a); b=pd.Series(b)
    return (a>b)&(a.shift(1)<=b.shift(1))

def every_dyn(cond,n):
    c=pd.Series(cond).fillna(False).astype(int).values
    ns=pd.Series(n).values
    out=[]
    for i in range(len(c)):
        k=int(ns[i]) if not pd.isna(ns[i]) else 2
        out.append(False if i+1<k else c[i-k+1:i+1].sum()==k)
    return pd.Series(out,index=pd.Series(cond).index)

def barslast(cond):
    c=pd.Series(cond).fillna(False).astype(bool).values
    out=[]; last=-1
    for i,v in enumerate(c):
        if v: last=i
        out.append(99999 if last<0 else i-last)
    return pd.Series(out,index=pd.Series(cond).index)

def get_list():
    hd={"User-Agent":"Mozilla/5.0","Referer":"https://finance.sina.com.cn/"}
    out=[]
    seen=set()
    for node in ("sh_a","sz_a"):
        for pn in range(1,60):
            url="https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
            par={"page":pn,"num":80,"sort":"symbol","asc":1,"node":node,"symbol":"","_s_r_a":"page"}
            j=None
            for _ in range(4):
                try:
                    r=requests.get(url,params=par,headers=hd,timeout=20)
                    j=r.json()
                    break
                except Exception:
                    time.sleep(2)
            if not j: break
            time.sleep(0.3)
            for x in j:
                code=str(x.get("symbol") or "")
                name=str(x.get("name") or "")
                if not code or "ST" in name or "退" in name: continue
                if code.startswith(("sh","sz")): code=code[2:]
                if not code.startswith(("600","601","603","605","000","001","002","003")): continue
                if code in seen: continue
                seen.add(code)
                tr=float(x.get("trade") or 0); fs=float(x.get("nmc") or 0)*10000.0/tr if tr>0 else 0
                if fs<=0: continue
                sec=("sh" if code.startswith(("6","9")) else "sz")+code
                out.append({"code":code,"name":name,"secid":sec,"float_shares":fs})
            if len(j)<80: break
    return out
def get_kline(sec,days=220):
    url=f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sec},day,,,{days},qfq"
    hd={"User-Agent":"Mozilla/5.0","Referer":"https://gu.qq.com/"}
    for _ in range(3):
        try:
            j=requests.get(url,headers=hd,timeout=10).json()
            d=(j.get("data") or {}).get(sec) or {}
            arr=d.get("qfqday") or d.get("day") or []
            if arr:
                rows=[]
                for it in arr:
                    if len(it)<6: continue
                    try:
                        rows.append({
                          "date":it[0],"open":float(it[1]),"close":float(it[2]),
                          "high":float(it[3]),"low":float(it[4]),"vol":float(it[5])
                        })
                    except: pass
                if len(rows)>=150:
                    return pd.DataFrame(rows)
            break
        except Exception:
            time.sleep(0.5)
    return None
def process_one(s,p):
    df=get_kline(s["secid"])
    if df is None: return None
    C,O,H,L,V=df.close,df.open,df.high,df.low,df.vol
    if float(V.iloc[-1] or 0)<=0: return None
    cap=s["float_shares"]/100.0
    if cap<=0: return None
    prevC=C.shift(1)
    tr=pd.concat([H-L,(H-prevC).abs(),(L-prevC).abs()],axis=1).max(axis=1)
    atr20=ma(tr,p["atrPeriod"]); atr14=ma(tr,14)
    amx=ref(hhv(atr20,p["atrLookback"]),1)
    amn=ref(llv(atr20,p["atrLookback"]),1)
    ap=(atr20-amn)/(amx-amn+0.001)
    T=p["tBase"]-p["tK"]*ap
    N=pd.Series(np.where(ap<p["nThreshold"],p["nHigh"],p["nLow"]),index=C.index)
    BS=(p["baseA"]+p["baseB"]*ap)*p["bsK"]
    H1=np.maximum(C,O); L1=np.minimum(C,O)
    HH=ref(hhv(H1,p["lookback"]),1)
    LL=ref(llv(L1,p["lookback"]),1)
    ev1=every_dyn(C<HH*(1-T/100),N)
    bl1=barslast(ev1)
    PH=pd.Series([
        HH.iloc[i-int(b)] if (b<i and b<90000) else HH.iloc[i]
        for i,b in enumerate(bl1)
    ],index=C.index)
    PRES=pd.Series(
        np.where(every_dyn(C>=PH*(1-T/100),N),PH,HH),index=C.index
    )
    ev2=every_dyn(C>LL*(1+T/100),N)
    bl2=barslast(ev2)
    PL=pd.Series([
        LL.iloc[i-int(b)] if (b<i and b<90000) else LL.iloc[i]
        for i,b in enumerate(bl2)
    ],index=C.index)
    SUPP=pd.Series(
        np.where(every_dyn(C<=PL*(1+T/100),N),PL,LL),index=C.index
    )
    ma13=ema(C,p["ema13"]); ma55=ema(C,p["ema55"])
    JC=cross(ma13,ma55)
    tur=V/cap*100.0; avgtur=ma(tur,20)
    mkt=cap*C/1000000.0
    bm=np.where(mkt<=50,2.5,np.where(mkt<=200,2.0,np.where(mkt<=800,1.5,1.2)))
    cv=stds(tur,20)/(avgtur+1e-9)
    dm=bm+p["cvWeight"]*cv
    ht=tur>avgtur*dm
    by=(C>O)&((C-O)>BS*atr20)
    mt=by|ht
    vma20=ma(V,20)
    vm=np.where(mkt<=50,1.5,np.where(mkt<=200,1.3,np.where(mkt<=800,1.2,1.1)))
    vf=V>vma20*vm
    Q=PRES-SUPP
    LZ=C<=SUPP+Q*p["lowZoneK"]
    HZ=C>=PRES-Q*p["highZoneK"]
    ms=LZ&(~HZ)&mt&vf
    ma20=ma(C,p["ma20Period"])
    maUp=ma20>=ma20.shift(1)
    ljc=JC&LZ&vf
    base=(ms|ljc)&(C>ma20)&maUp
    if not bool(base.iloc[-1]): return None
    rsi_dn=sma((C-prevC).clip(lower=0),14,1)
    rsi_up=sma((C-prevC).abs(),14,1)
    rsi14=rsi_dn/(rsi_up+1e-9)*100
    dif=ema(C,12)-ema(C,26)
    dea=ema(dif,9)
    mbar=(dif-dea)*2
    mnorm=mbar/(atr20+1e-9)
    rsv=(C-llv(L,9))/(hhv(H,9)-llv(L,9)+1e-9)*100
    K=sma(rsv,3,1); D=sma(K,3,1)
    bias=(C-ma(C,12))/(ma(C,12)+1e-9)*100
    bm20=ma(C,20); bu=bm20+2*stds(C,20)
    trl=pd.concat([L,prevC],axis=1).min(axis=1)
    trh=pd.concat([H,prevC],axis=1).max(axis=1)
    ad=pd.Series(np.where(C>prevC,C-trl,np.where(C<prevC,C-trh,0)),index=C.index)
    wad=ad.cumsum()
    wadn=((wad-llv(wad,20))/(hhv(wad,20)-llv(wad,20)+1e-6)).clip(0,1)
    wadma=ma(wadn,10)
    tr1=pd.concat([H-L,(prevC-H).abs(),(prevC-L).abs()],axis=1).max(axis=1)
    hd=H-H.shift(1); ld=L.shift(1)-L
    dmp=pd.Series(np.where((hd>0)&(hd>ld),hd,0),index=C.index).rolling(14,min_periods=14).sum()
    dmm=pd.Series(np.where((ld>0)&(ld>hd),ld,0),index=C.index).rolling(14,min_periods=14).sum()
    trsum=tr1.rolling(14,min_periods=14).sum()
    pdi=dmp*100/(trsum+1e-9)
    mdi=dmm*100/(trsum+1e-9)
    adx=ma(((pdi-mdi).abs()/(pdi+mdi+1e-9)*100),6)
    adx_add=((adx>25)&(pdi>mdi)).astype(int)
    bull=(ma(C,20)>ma(C,60))&(C>ma(C,20))
    rsim=pd.Series(np.where(bull,(rsi14>50)&(rsi14>rsi14.shift(1)),(rsi14>45)&(rsi14<80)&(rsi14>rsi14.shift(1))),index=C.index)
    macdm=pd.Series(np.where(bull,(mbar>mbar.shift(1))&(dif>dif.shift(1)),(mbar>mbar.shift(1))&(dif>dif.shift(1))&(mnorm<0.3)),index=C.index)
    kdjm=pd.Series(np.where(bull,(K>50)&(K>K.shift(1)),(K>40)&(K<80)&(K>K.shift(1))),index=C.index)
    biasm=(bias>-3)&(bias<8)&(C>ma(C,12))
    bollm=pd.Series(np.where(bull,(C>bm20)&((C<bu)|(bu>bu.shift(1)))&(C>C.shift(1)),(C>bm20)&(C<bu)&(C>C.shift(1))),index=C.index)
    wadm=pd.Series(np.where(bull,(wadn>wadma)&(wadn>wadn.shift(1))&((C<bu)|(bu>bu.shift(1))),(wadn>wadma)&(wadn>wadn.shift(1))&(C<bu)),index=C.index)
    bot=(L<=llv(L,20))&(rsi14>llv(rsi14,20))&cross(K,D)
    top=(H>=hhv(H,20))&(rsi14<hhv(rsi14,20))&cross(D,K)
    volt=atr14/(ma(C,20)+1e-9)*100
    vok=volt>1.2
    score=(rsim.astype(int)+macdm.astype(int)+wadm.astype(int))*2+(kdjm.astype(int)+bollm.astype(int)+biasm.astype(int))
    score=score+bot.astype(int)*2-top.astype(int)*2+adx_add
    pur=pd.Series(np.where(vok,np.where(score>=9,6,np.where(score>=6,4.5,np.where(score>=3,3,np.where(score>=1,1.5,1)))),1),index=C.index)
    sixok=(score>=p["scoreMin"])&(pur>=p["purpleMin"])&(~top)
    tv1=(2*C+H+L)/4; tv2=llv(L,34); tv3=hhv(H,34)
    tv4=ema((tv1-tv2)/(tv3-tv2+1e-9)*100,13)
    tv5=ema(0.667*tv4.shift(1).fillna(tv4)+0.333*tv4,2)
    mid=ema(tv5,8); short=tv5
    tbuy=cross(short,mid)&(short<30)
    tsync=(short>=30)&(short<=60)&(mid>=30)&(mid<=60)
    tok=tbuy|tsync
    def f2(x): return round(float(x),4) if pd.notna(x) else None
    last_date=str(df.date.iloc[-1])
    jc_today=bool(JC.iloc[-1])
    jidx=np.where(JC.values)[0]
    if len(jidx):
        jl=jidx[-1]; jdate=str(df.date.iloc[jl]); jage=len(df)-1-jl
    else: jdate=""; jage=None
    sh=float(short.iloc[-1]); md=float(mid.iloc[-1])
    if sh<30: tp="短线<30"
    elif sh>70: tp="短线>70"
    elif 30<=sh<=60 and 30<=md<=60: tp="短中线30—60"
    else: tp="其他"
    mv20=ma(V,20)
    r5s=mv20/mv20.shift(5)
    r5=float(r5s.iloc[-1]) if pd.notna(r5s.iloc[-1]) else 1.0
    vstate="红" if r5>1.04 else ("绿" if r5<0.96 else "灰≤3日")
    mv60=ma(V,60); sdv=stds(V,20)
    tian=(V>mv20+1.8*sdv)&(V>mv60*1.5)
    dil=(V<mv20*0.5)&(V<mv60)
    if bool(tian.iloc[-1]): vp="天量"
    elif bool(vf.iloc[-1]): vp="放量"
    elif bool(dil.iloc[-1]): vp="缩量"
    else: vp="常态"
    w3=bool(wadn.iloc[-1]<wadn.iloc[-2]<wadn.iloc[-3]<wadn.iloc[-4]) if len(wadn)>=4 else False
    a1=float(llv(C,20).iloc[-1]); a2=float(llv(C,10).iloc[-1])
    a3=float(PRES.iloc[-1]); e13=float(ma13.iloc[-1]); e55=float(ma55.iloc[-1])
    a6=float(C.iloc[-1]-1.6*atr14.iloc[-1])
    a7=float(C.iloc[-1]-2.6*atr14.iloc[-1])
    proxy=bool((-6<float(bias.iloc[-1])<10) and (float(C.iloc[-1])<float(hhv(H,120).iloc[-1])*0.95))
    return {
      "code":s["code"],"name":s["name"],"price":f2(C.iloc[-1]),"date":last_date,
      "atr14":f2(atr14.iloc[-1]),"a1":f2(a1),"a2":f2(a2),"a3":f2(a3),
      "ema13":f2(e13),"ema55":f2(e55),"support":f2(SUPP.iloc[-1]),"ma20line":f2(ma20.iloc[-1]),
      "a6":f2(a6),"a7":f2(a7),
      "purple":float(pur.iloc[-1]),"totalScore":int(score.iloc[-1]),
      "topDiv":"是" if bool(top.iloc[-1]) else "否",
      "bottomDiv":"是" if bool(bot.iloc[-1]) else "否",
      "lowZone":bool(LZ.iloc[-1]),"highZone":bool(HZ.iloc[-1]),
      "lowDuoAuto":"是" if bool(ms.iloc[-1]) else "否",
      "highDuoAuto":"是" if bool(HZ.iloc[-1]) else "否",
      "volState":vstate,"volPattern":vp,"wadnDown3":"是" if w3 else "否",
      "trendPos":tp,"shortCross":"是" if bool(tbuy.iloc[-1]) else "否",
      "jc":"是" if jc_today else "否","jcDate":jdate,"jcAge":jage,
      "ma20Dir":"向上" if bool(maUp.iloc[-1]) else "向下",
      "purple1":bool(float(pur.iloc[-1])<=1),
      "junGreen":bool(r5<0.96),"maDownAuto":not bool(maUp.iloc[-1]),
      "sixOk":bool(sixok.iloc[-1]),"sixRecent":bool(sixok.iloc[-3:].any()),
      "trendRecent":bool(tok.iloc[-3:].any()),"proxyChipOk":proxy,
      "basePass":True,"lowJcSig":bool(ljc.iloc[-1]),
      "autoNotes":["原版基底","紫线"+str(float(pur.iloc[-1])),"总分"+str(int(score.iloc[-1]))]
    }

def main():
    p=load_p(); print("params",p)
    stocks=get_list(); print("stocks",len(stocks))
    res=[]
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        futs=[ex.submit(process_one,s,p) for s in stocks]
        for i,f in enumerate(cf.as_completed(futs),1):
            try:
                r=f.result()
                if r: res.append(r)
            except Exception:
                pass
            if i%200==0: print("scan",i,"hit",len(res))
    res.sort(key=lambda x:((x.get("totalScore") or 0),(x.get("purple") or 0)),reverse=True)
    out={
      "date":max([x["date"] for x in res],default=datetime.now().strftime("%Y-%m-%d")),
      "generatedAt":datetime.now().isoformat(),
      "count":len(res),"candidates":res
    }
    fn=os.path.join(ROOT,"data","candidates.json")
    json.dump(out,open(fn,"w",encoding="utf-8"),ensure_ascii=False,indent=1,default=str)
    print("saved",fn,len(res))

if __name__=="__main__":
    main()
