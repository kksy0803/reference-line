"""기준선 스캐너: 주가를 받아 public/index.html 화면을 만듭니다. 계좌와 앱키는 쓰지 않습니다."""

# ===== 기준 정하기 =====
REF_RISE = 6.0        # 기준봉: 몇 % 이상 오른 양봉인가
STREAK = 2            # 며칠 연속 기준선 위에서 마감해야 하는가
MAX_ABOVE = 3.0       # 기준선보다 최대 몇 %까지 높은 것을 '조건 충족'으로 볼 것인가
NEAR = 3.0            # 기준선까지 몇 % 이내를 '접근 중'으로 볼 것인가
TAKE_PROFIT = 4.0     # 화면에 보여 줄 익절 가격 (%)
STOP_LOSS = 2.0       # 화면에 보여 줄 손절 가격 (%)

MIN_WAIT, MAX_WAIT, GIVE_UP = 5, 60, 5   # 백테스트와 같은 값
UNIVERSE = 200        # 시가총액 상위 몇 개를 볼 것인가 (500도 가능)
INCLUDE_TODAY = True  # 장중에 오늘의 미완성 봉도 포함할 것인가

# ===== 주가 받기 =====
import json
import os
import time
import FinanceDataReader as fdr
import pandas as pd

now = pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None)
listing = fdr.StockListing("KRX")
listing = listing[listing["Market"].astype(str).str.startswith(("KOSPI", "KOSDAQ"))]
listing = listing[listing["Code"].str.endswith("0") & ~listing["Name"].str.contains("스팩")]
listing = listing.sort_values("Marcap", ascending=False).head(UNIVERSE)

data, failed = {}, 0
for n, (stock_code, name) in enumerate(zip(listing["Code"], listing["Name"]), 1):
    try:
        df = fdr.DataReader(stock_code, (now - pd.Timedelta(days=500)).strftime("%Y-%m-%d"))
        df = df[(df["Open"] > 0) & (df["Volume"] > 0)]
        if not INCLUDE_TODAY and now.hour < 16:
            df = df[df.index < now.normalize()]
        if len(df) > 80:
            data[stock_code] = (name, df)
    except Exception:
        failed += 1
    time.sleep(0.1)
    if n % 50 == 0:
        print(f"{n}/{len(listing)}")
if len(data) < len(listing) * 0.7:   # 많이 빠졌으면 멈춤 → 이전 화면이 그대로 남음
    raise RuntimeError(f"주가를 충분히 받지 못했습니다 ({len(data)}/{len(listing)})")
print(f"사용할 종목 {len(data)}개, 받지 못한 종목 {failed}개")

# ===== 단계 판단 =====
def current_stage(df):
    o, c = df["Open"].to_numpy(), df["Close"].to_numpy()
    ref, first, streak = None, None, 0
    result = None

    for i in range(1, len(df)):
        result = None
        bullish = c[i] > o[i]
        rise = (c[i] / c[i - 1] - 1) * 100
        if ref is not None:
            line = c[ref]
            above = (c[i] / line - 1) * 100
            if c[i] > line:
                if streak == 0:
                    first = i
                streak += 1
                valid = MIN_WAIT <= first - ref <= MAX_WAIT and c[first] > o[first]
                if not valid or streak > max(GIVE_UP, STREAK):
                    ref, streak = None, 0
                elif streak >= STREAK and above <= MAX_ABOVE and rise < 29:
                    result = ("buy", ref, first, above)
                    ref, streak = None, 0            # 신호가 난 기준선은 사용 완료
                else:
                    result = ("first" if streak < STREAK else "high", ref, first, above)
            elif streak > 0 or i - ref >= MAX_WAIT:
                ref, streak = None, 0
            elif above >= -NEAR and i + 1 - ref >= MIN_WAIT:
                result = ("near", ref, None, above)
        if streak == 0 and bullish and rise >= REF_RISE:
            ref = i
            if result is None or result[0] == "near":
                result = None                        # 오늘이 새 기준봉이면 기다림부터 다시 시작
    return result

last_day = max(df.index[-1] for _, df in data.values())
items = []
for stock_code, (name, df) in data.items():
    if df.index[-1] != last_day:                     # 거래정지 등으로 최신 봉이 없는 종목 제외
        continue
    found = current_stage(df)
    if not found:
        continue
    stage, ref, first, above = found
    start = max(0, ref - 8)
    bars = df[["Open", "High", "Low", "Close"]].iloc[start:].astype(float).round(2).values.tolist()
    c = df["Close"]
    items.append({"code": stock_code, "name": str(name), "stage": stage, "price": float(c.iloc[-1]),
                  "change": float((c.iloc[-1] / c.iloc[-2] - 1) * 100), "line": float(c.iloc[ref]),
                  "above": float(above), "refDay": df.index[ref].strftime("%m/%d"),
                  "vol": float(df["Volume"].iloc[-1] / df["Volume"].iloc[-21:-1].mean()),
                  "bars": bars, "ref": ref - start, "first": None if first is None else first - start})
items.sort(key=lambda x: abs(x["above"]))            # 기준선에 가까운 순서

labels = {"buy": "조건 충족", "first": "첫 돌파", "high": "돌파 후 높음", "near": "접근 중"}
print(f"기준일 {last_day.date()}")
for key, label in labels.items():
    print(f"{label}: {sum(x['stage'] == key for x in items)}개")

# ===== 화면 만들기 =====
PAGE = r'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>기준선 스캐너</title>
<style>
:root{--bg:#f4f6f8;--card:#fff;--ink:#17202a;--sub:#5b6876;--rule:#d9dfe5;--up:#d0312d;--down:#1f62c4;--line:#17202a;--pick:#17202a;--pickink:#fff;--warn:#fff3cd;--warnink:#5c4400}
@media(prefers-color-scheme:dark){:root{--bg:#12171d;--card:#1b222a;--ink:#e8edf2;--sub:#9aa7b4;--rule:#313b46;--up:#ff6b64;--down:#6aa5ff;--line:#e8edf2;--pick:#e8edf2;--pickink:#12171d;--warn:#3d3210;--warnink:#ffe08a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif;font-variant-numeric:tabular-nums;word-break:keep-all}
main{max-width:1160px;margin:auto;padding:20px 16px 48px}h1{font-size:24px;margin:0}
.sub{color:var(--sub);margin:2px 0 14px}.warn{background:var(--warn);color:var(--warnink);padding:10px 12px;border-radius:8px;margin-bottom:14px}
.bar{position:sticky;top:0;z-index:1;background:var(--bg);padding:8px 0 10px}
.tabs{display:flex;flex-wrap:wrap;gap:8px}button{font:inherit;min-height:44px;padding:6px 14px;border-radius:8px;border:1px solid var(--rule);background:var(--card);color:var(--ink);cursor:pointer}
button[aria-pressed=true]{background:var(--pick);color:var(--pickink);border-color:var(--pick);font-weight:700}
button:focus-visible,input:focus-visible,a:focus-visible{outline:3px solid var(--down);outline-offset:2px}
input{font:inherit;font-size:16px;height:44px;padding:0 12px;border-radius:8px;border:1px solid var(--rule);background:var(--card);color:var(--ink);width:100%;max-width:280px;margin-top:8px}
#what{margin:6px 0 14px;color:var(--sub)}#list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,330px),1fr));gap:14px}
article{background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:14px}
.top{display:flex;justify-content:space-between;gap:10px;align-items:baseline}h2{font-size:18px;margin:0}h2 a{color:inherit;text-underline-offset:3px;text-decoration-color:var(--rule)}
.code{color:var(--sub);font-size:13px}.price{text-align:right;font-weight:700;white-space:nowrap}.u{color:var(--up)}.d{color:var(--down)}
svg{display:block;width:100%;height:auto;margin:8px 0}dl{display:grid;grid-template-columns:1fr 1fr;gap:4px 14px;margin:0}dl div{display:flex;justify-content:space-between;border-top:1px solid var(--rule);padding-top:4px}
dt{color:var(--sub);font-size:13px}dd{margin:0;font-weight:600;font-size:14px}.none{padding:30px 0;color:var(--sub)}footer{color:var(--sub);font-size:13px;margin-top:26px;border-top:1px solid var(--rule);padding-top:12px}
</style></head><body><main>
<h1>기준선 스캐너</h1><p class="sub" id="sub"></p><div id="warn"></div>
<div class="bar"><div class="tabs" id="tabs"></div><input id="q" type="search" placeholder="종목 이름이나 코드 찾기" aria-label="종목 찾기"></div>
<p id="what" aria-live="polite"></p><section id="list"></section>
<footer>조건에 맞는 모양을 찾아 줄 뿐, 매수 추천이 아닙니다. 주문 전에 증권사 앱에서 현재가와 공시를 확인하세요.</footer>
</main><script>
const D=__DATA__;
const S=[["buy","조건 충족",`기준선 위에서 ${D.rule.streak}일 이상 연속 마감했고, 기준선보다 ${D.rule.above}% 이내로 높은 종목입니다.`],
["first","첫 돌파","처음으로 양봉이 기준선 위에서 마감한 종목입니다. 다음 날도 위에서 마감하는지 보세요."],
["high","돌파 후 높음",`연속으로 넘었지만 기준선보다 ${D.rule.above}% 넘게 높은 종목입니다. 내려오는지 지켜보세요.`],
["near","접근 중",`아직 넘지 않았고, 기준선까지 ${D.rule.near}% 이내로 남은 종목입니다.`]];
const $=id=>document.getElementById(id),won=n=>Math.round(n).toLocaleString("ko-KR")+"원",pct=n=>(n>0?"+":"")+n.toFixed(1)+"%";
let cur=(S.find(s=>D.items.some(x=>x.stage===s[0]))||S[0])[0];
$("sub").textContent=`${D.day} 기준 · ${D.total}개 종목 검사 · 기준봉 +${D.rule.rise}% 이상 양봉`;
if(D.note){const w=document.createElement("p");w.className="warn";w.textContent=D.note;$("warn").append(w)}
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
function chart(x){const W=340,H=180,L=4,R=58,T=20,B=8,b=x.bars,hi=Math.max(...b.map(v=>v[1]),x.line),lo=Math.min(...b.map(v=>v[2]),x.line),y=v=>T+(hi-v)/(hi-lo||1)*(H-T-B),w=(W-L-R)/b.length,X=i=>L+w*(i+.5);
let s=`<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="일봉 차트와 기준선">`;
b.forEach((v,i)=>{const up=v[3]>=v[0],c=up?"var(--up)":"var(--down)",a=y(Math.max(v[0],v[3])),z=y(Math.min(v[0],v[3]));
s+=`<line x1="${X(i)}" x2="${X(i)}" y1="${y(v[1])}" y2="${y(v[2])}" stroke="${c}"/><rect x="${X(i)-w*.35}" y="${a}" width="${w*.7}" height="${Math.max(1,z-a)}" fill="${c}"/>`});
s+=`<line x1="${X(x.ref)}" x2="${W-R+2}" y1="${y(x.line)}" y2="${y(x.line)}" stroke="var(--line)" stroke-dasharray="5 3"/><text x="${W-R+5}" y="${y(x.line)+4}" font-size="11" fill="var(--line)">${Math.round(x.line).toLocaleString()}</text>`;
const m=(i,t)=>`<text x="${Math.max(18,Math.min(X(i),W-R-14))}" y="${Math.max(10,y(b[i][1])-5)}" font-size="11" font-weight="700" text-anchor="middle" fill="var(--ink)">${t}</text>`;
s+=m(x.ref,"기준봉");if(x.first!=null&&x.first-x.ref>6)s+=m(x.first,"돌파");return s+"</svg>"}
function draw(){const q=$("q").value.trim().toLowerCase();$("tabs").replaceChildren(...S.map(s=>{const n=D.items.filter(x=>x.stage===s[0]).length,e=el("button","",`${s[1]} ${n}`);e.setAttribute("aria-pressed",!q&&s[0]===cur);e.onclick=()=>{cur=s[0];$("q").value="";draw()};return e}));
const it=D.items.filter(x=>q?(x.name+x.code).toLowerCase().includes(q):x.stage===cur);
$("what").textContent=q?`검색 결과 ${it.length}개 (네 단계에 있는 종목만 나옵니다)`:S.find(s=>s[0]===cur)[2];
$("list").replaceChildren(...(it.length?it.map(x=>{const c=el("article"),t=el("div","top"),l=el("div"),h=el("h2"),a=el("a","",x.name);a.href="https://finance.naver.com/item/main.naver?code="+x.code;a.target="_blank";a.rel="noopener";h.append(a);l.append(h,el("span","code",x.code+(q?" · "+S.find(s=>s[0]===x.stage)[1]:"")));
const p=el("div","price",won(x.price));p.append(el("div",x.change>0?"u":x.change<0?"d":"",pct(x.change)));t.append(l,p);const g=el("div");g.innerHTML=chart(x);const dl=el("dl");
const f=[["기준선",won(x.line)],["기준선 대비",pct(x.above)],["기준봉",x.refDay],["거래량(20일 평균)",x.vol.toFixed(1)+"배"]];if(x.stage==="buy")f.push([`+${D.rule.take}% 가격`,won(x.price*(1+D.rule.take/100))],[`-${D.rule.stop}% 가격`,won(x.price*(1-D.rule.stop/100))]);
f.forEach(([k,v])=>{const d=el("div");d.append(el("dt","",k),el("dd","",v));dl.append(d)});c.append(t,g,dl);return c}):[el("p","none",q?"찾는 종목이 없습니다.":"오늘은 이 단계에 있는 종목이 없습니다. 다른 단계를 눌러 보세요.")]))}
$("q").oninput=draw;draw();
</script></body></html>
'''


in_session = last_day == now.normalize() and now.hour < 16
payload = {
    "day": f"{last_day:%Y-%m-%d} ({now:%m/%d %H:%M} 갱신)", "total": len(data), "items": items,
    "note": f"{now:%H:%M}에 본 장중 가격입니다. 종가가 정해지면 단계가 바뀔 수 있고, 거래량도 아직 하루치가 아닙니다." if in_session else "",
    "rule": {"rise": REF_RISE, "streak": STREAK, "above": MAX_ABOVE, "near": NEAR, "take": TAKE_PROFIT, "stop": STOP_LOSS},
}
page = PAGE.replace("__DATA__", json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c"))
os.makedirs("public", exist_ok=True)
with open("public/index.html", "w", encoding="utf-8") as f:
    f.write(page)
print("public/index.html 저장 완료")
