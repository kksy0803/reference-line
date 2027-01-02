"""급등 전 30분 분석 (surge/ → 사이트 주소 /surge/)

장 마감 뒤에 그날의 1분봉을 받아서
  1) 장중에 10분 안에 10% 넘게 오른 '급등'을 찾고,
  2) 급등이 시작되기 전 30분 동안 거래량·가격이 어떻게 움직였는지 기록하고,
  3) 같은 '낌새'(거래량 급증 + 짧은 상승)가 나왔던 모든 경우를 모아 실제로 얼마나 이어졌는지(적중률) 계산합니다.
계좌와 앱키는 쓰지 않습니다. 주가는 스캐너와 같은 네이버 차트 서버에서 받습니다.
"""
# ===== 기준 정하기 =====
SURGE = 10.0          # 급등: 몇 % 이상 올라야 하는가
SURGE_MIN = 10        # 급등: 몇 분 안에 (시작한 저점부터 고점까지)
CANDIDATE = 4.0       # 1분봉을 받을 종목: 그날 고가가 전일 종가보다 몇 % 이상 올랐던 종목
PRE = 30              # 급등 시작 전 몇 분을 볼 것인가
POST = 30             # 급등 시작 뒤 몇 분을 볼 것인가
BASE = 30             # 거래량 배수: 그 분의 거래량을 직전 몇 분 평균과 비교할 것인가
HINT = 3.0            # '낌새 시작': 거래량이 직전 평균의 몇 배가 된 첫 분
SIGNALS = [(3, 1.0), (5, 2.0), (5, 3.0), (10, 2.0), (10, 3.0)]   # 비교할 신호: (거래량 배수, 최근 3분 상승률 %)
AFTER = 10            # 신호 뒤 몇 분 안의 결과를 볼 것인가
TAKE, STOP = 5.0, 2.0  # 신호 가격에 샀다면: +5%와 -2% 중 어디에 먼저 닿았나
COOLDOWN = 30         # 같은 종목에서 같은 신호는 30분에 한 번만 셈
KEEP_DAYS = 31        # 며칠 지난 날짜 화면을 지울 것인가
SITE = "surge"

import glob
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

now = pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None)
TODAY = now.normalize()
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
BUCKETS = [f"{h:02d}:{m:02d}" for h in range(9, 16) for m in (0, 30)][:13]   # 09:00 ~ 15:00, 30분 단위


def num(v):
    try:
        v = float(str(v).replace(",", ""))
        return v if np.isfinite(v) else None
    except (TypeError, ValueError):
        return None


# ===== 1분봉 받기 =====
def load_minute(code, session):
    """그날 1분봉. 네이버 차트 서버의 분봉은 종가만 오는 경우가 있어(시가·고가·저가 null) 그때는 종가로 채웁니다.
    거래량이 하루 누적으로 오면 분마다의 거래량으로 바꿉니다."""
    for attempt in range(3):
        try:
            res = session.get(CHART_URL, timeout=15, params={"symbol": code, "timeframe": "minute", "count": 500, "requestType": 0})
            res.raise_for_status()
            rows = [x.split("|") for x in re.findall(r'data="([^"]+)"', res.text)]
            break
        except Exception:
            time.sleep(1 + attempt)
    else:
        return None, "받기 실패"
    out = []
    for r in rows:
        if len(r) < 6 or len(r[0]) < 12:
            continue
        t = pd.Timestamp(f"{r[0][:4]}-{r[0][4:6]}-{r[0][6:8]} {r[0][8:10]}:{r[0][10:12]}")
        c, v = num(r[4]), num(r[5])
        if c is None or c <= 0:
            continue
        o, h, l = (num(x) or c for x in r[1:4])
        out.append((t, o, max(h, c, o), min(l, c, o), c, v or 0.0))
    if not out:
        return None, "자료 없음"
    df = pd.DataFrame(out, columns=["t", "o", "h", "l", "c", "v"]).set_index("t").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    df = df[(df.index.normalize() == TODAY) & (df.index.time >= pd.Timestamp("09:00").time()) & (df.index.time <= pd.Timestamp("15:30").time())]
    if len(df) < 60:
        return None, "오늘 분봉 부족"
    v = df["v"].to_numpy()
    if len(v) > 10 and (np.diff(v) >= 0).mean() > 0.97 and v[-1] > v[:10].sum() * 5:   # 누적 거래량이면
        df["v"] = np.r_[v[0], np.diff(v)].clip(min=0)
    return df, ""


# ===== 급등 찾기 =====
def find_surges(df, prev_close):
    """10분 안에 10% 넘게 오른 구간. 시작 = 그 구간의 가장 낮은 분, 고점 = 시작 뒤 30분 안의 가장 높은 분."""
    h, l, c = df["h"].to_numpy(), df["l"].to_numpy(), df["c"].to_numpy()
    events, j = [], 0
    n = len(df)
    while j < n:
        lo = max(0, j - SURGE_MIN)
        k = lo + int(np.argmin(l[lo:j + 1]))
        if (h[j] / l[k] - 1) * 100 >= SURGE:
            end = min(n, k + POST + 1)
            p = k + int(np.argmax(h[k:end]))
            events.append({"start": k, "peak": p})
            j = p + POST                                # 한 번 급등한 뒤 30분은 새 급등으로 세지 않음
            continue
        j += 1
    return events


def vol_ratio(v, t):
    """t분의 거래량 ÷ 직전 BASE분 평균 (앞 분봉이 10개 미만이면 없음)"""
    a = max(0, t - BASE)
    if t - a < 10:
        return None
    base = v[a:t].mean()
    return float(v[t] / base) if base > 0 else None


def describe(df, ev, prev_close):
    h, l, c, v = (df[x].to_numpy() for x in "hlcv")
    k, p = ev["start"], ev["peak"]
    start = l[k]
    ratios = [vol_ratio(v, t) for t in range(len(df))]
    pre = range(max(0, k - PRE), k + 1)
    hint = next((t for t in pre if ratios[t] is not None and ratios[t] >= HINT), None)
    reach = next(t for t in range(k, len(df)) if (h[t] / start - 1) * 100 >= SURGE)   # +10%에 처음 닿은 분
    rel = lambda x: round((x / start - 1) * 100, 2)
    series = []
    for t in range(k - PRE, k + POST + 1):
        if 0 <= t < len(df):
            series.append([t - k, rel(c[t]), round(ratios[t], 1) if ratios[t] is not None else None, rel(h[t]), rel(l[t])])
    def back(m):                                 # 시작 m분 전부터 시작까지 몇 % 움직였나
        return round((c[k] / c[k - m] - 1) * 100, 2) if k - m >= 0 else None
    return {
        "time": df.index[k].strftime("%H:%M"), "peakTime": df.index[p].strftime("%H:%M"),
        "minutes": int(p - k), "reach": int(reach - k), "gain": rel(h[p]),
        "dayAtStart": round((start / prev_close - 1) * 100, 2), "dayAtPeak": round((h[p] / prev_close - 1) * 100, 2),
        "closeVsPeak": round((c[-1] / h[p] - 1) * 100, 2), "closeVsStart": rel(c[-1]),
        "after30": rel(c[min(len(df) - 1, p + 30)]),
        "lead": int(k - hint) if hint is not None else None,       # 거래량 낌새가 급등 몇 분 전에 처음 보였나
        "preMaxRatio": round(max((ratios[t] for t in pre if ratios[t] is not None), default=0), 1),
        "pre30": back(30), "pre10": back(10), "pre3": back(3),
        "series": series,
    }


# ===== 신호와 결과 =====
def signals_of(df, events):
    """모든 분에서 신호를 찾고, 신호 가격에 샀다면 다음 10분 동안 어땠는지 기록"""
    h, l, c, v = (df[x].to_numpy() for x in "hlcv")
    zones = [(e["start"] - 5, e["peak"]) for e in events]      # 급등 시작 5분 전 ~ 고점 사이에 나온 신호 = 급등을 잡은 신호
    out = {i: [] for i in range(len(SIGNALS))}
    last = {i: -10 ** 9 for i in range(len(SIGNALS))}
    for t in range(3, len(df) - 1):
        r = vol_ratio(v, t)
        if r is None:
            continue
        up3 = (c[t] / c[t - 3] - 1) * 100
        for i, (mult, rise) in enumerate(SIGNALS):
            if r < mult or up3 < rise or t - last[i] < COOLDOWN:
                continue
            last[i] = t
            entry, first = c[t], "none"
            for u in range(t + 1, min(len(df), t + AFTER + 1)):
                hit_t, hit_s = (h[u] / entry - 1) * 100 >= TAKE, (l[u] / entry - 1) * 100 <= -STOP
                if hit_t or hit_s:
                    first = "stop" if hit_s else "take"          # 한 분 안에 둘 다 닿으면 손절로 봄 (보수적으로)
                    break
            seg = slice(t + 1, min(len(df), t + AFTER + 1))
            out[i].append({"t": df.index[t].strftime("%H:%M"), "first": first,
                           "max": round((h[seg].max() / entry - 1) * 100, 2) if seg.start < seg.stop else 0.0,
                           "end": round((c[min(len(df) - 1, t + AFTER)] / entry - 1) * 100, 2),
                           "surge": any(a <= t < b for a, b in zones)})
    return out


def bucket_of(hhmm):
    h, m = int(hhmm[:2]), int(hhmm[3:])
    return min(len(BUCKETS) - 1, max(0, (h - 9) * 2 + (m >= 30)))


def main():
    try:
        import FinanceDataReader as fdr
        listing = fdr.StockListing("KRX")
    except Exception as e:
        sys.exit(f"종목 목록을 받지 못했습니다: {e!r}"[:300])
    listing = listing[listing["Code"].str.endswith("0") & ~listing["Name"].str.contains("스팩")].copy()
    for col in ("Close", "Changes", "High"):
        listing[col] = pd.to_numeric(listing[col], errors="coerce")
    listing["prev"] = listing["Close"] - listing["Changes"]
    listing["highPct"] = (listing["High"] / listing["prev"] - 1) * 100
    cand = listing[(listing["prev"] > 0) & (listing["highPct"] >= CANDIDATE)]
    print(f"전체 {len(listing)}종목 중 오늘 고가가 +{CANDIDATE}% 이상이었던 종목 {len(cand)}개의 1분봉을 받습니다.", flush=True)
    if cand.empty:
        print("대상 종목이 없습니다. 장이 열리지 않은 날로 보고 건너뜁니다.")
        return

    bars, why = {}, {}
    t0 = time.time()
    def job(code):
        with requests.Session() as s:
            s.headers["User-Agent"] = "Mozilla/5.0"
            return code, *load_minute(code, s)
    with ThreadPoolExecutor(max_workers=8) as pool:
        for code, df, reason in pool.map(job, cand["Code"]):
            if df is not None:
                bars[code] = df
            else:
                why[reason] = why.get(reason, 0) + 1
    print(f"1분봉 받음 {len(bars)}개, 못 받음 {sum(why.values())}개 {why} ({time.time() - t0:.0f}초)", flush=True)
    if not bars and set(why) == {"오늘 분봉 부족"}:
        print("오늘 날짜의 1분봉이 없습니다. 장이 열리지 않은 날(휴일)로 보고 건너뜁니다.")
        return
    if not bars:
        sample = requests.get(CHART_URL, timeout=15, params={"symbol": cand["Code"].iloc[0], "timeframe": "minute", "count": 5, "requestType": 0})
        print("  분봉 응답 앞부분:", sample.status_code, sample.text[:300].replace("\n", " "))
        sys.exit("오늘 1분봉을 하나도 받지 못했습니다. 장이 열리지 않은 날이거나 분봉 주소가 바뀌었을 수 있습니다.")

    try:
        import track as T
        industry, _ = T.naver_industry(set(bars))
    except Exception as e:
        industry = {}
        print("네이버 업종을 받지 못했습니다:", repr(e)[:200])

    info = cand.set_index("Code")
    events, sig = [], {i: [] for i in range(len(SIGNALS))}
    for code, df in bars.items():
        row = info.loc[code]
        prev = float(row["prev"])
        evs = find_surges(df, prev)
        for ev in evs:
            d = describe(df, ev, prev)
            d.update(code=code, name=str(row["Name"]), market="코스닥" if str(row["Market"]).startswith("KOSDAQ") else "코스피",
                     sector=industry.get(code, ""))
            events.append(d)
        for i, lst in signals_of(df, evs).items():
            for x in lst:
                x["code"] = code
            sig[i] += lst
    events.sort(key=lambda e: e["time"])
    for e in events:        # 같은 업종에서 30분 안에 먼저 급등한 종목이 있었나 (테마 따라 오르기)
        t = pd.Timestamp(f"2000-01-01 {e['time']}")
        e["follow"] = [x["name"] for x in events if x is not e and e["sector"] and x["sector"] == e["sector"]
                       and pd.Timedelta(0) < t - pd.Timestamp(f"2000-01-01 {x['time']}") <= pd.Timedelta(minutes=30)]
    day = TODAY.strftime("%Y-%m-%d")
    data = {"day": day, "candidates": int(len(cand)), "received": len(bars), "events": events,
            "signals": [{"mult": m, "rise": r, "list": sig[i]} for i, (m, r) in enumerate(SIGNALS)],
            "rule": {"surge": SURGE, "surgeMin": SURGE_MIN, "candidate": CANDIDATE, "pre": PRE, "post": POST, "base": BASE,
                     "hint": HINT, "after": AFTER, "take": TAKE, "stop": STOP, "cooldown": COOLDOWN},
            "updated": now.strftime("%Y-%m-%d %H:%M")}
    os.makedirs(f"{SITE}/data", exist_ok=True)
    with open(f"{SITE}/data/{day}.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"급등 {len(events)}건, 신호 " + ", ".join(f"{m}배·{r}% {len(sig[i])}건" for i, (m, r) in enumerate(SIGNALS)))
    build_site()
    summary(data)


# ===== 화면 만들기 =====
def build_site():
    files = sorted(glob.glob(f"{SITE}/data/*.json"))
    keep_from = (TODAY - pd.Timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    days = []
    for path in files:
        day = os.path.basename(path)[:-5]
        if day < keep_from:                              # 한 달 지난 날짜는 화면과 자료 모두 지움
            os.remove(path)
            if os.path.exists(f"{SITE}/{day}.html"):
                os.remove(f"{SITE}/{day}.html")
            continue
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        days.append(d)
        write(f"{SITE}/{day}.html", {"mode": "day", **d}, f"급등 전 30분 · {day}")
    index = {"mode": "index", "updated": now.strftime("%Y-%m-%d %H:%M"), "rule": days[-1]["rule"] if days else {},
             "days": [{"day": d["day"], "candidates": d["candidates"], "received": d["received"],
                       "events": [{k: v for k, v in e.items()} for e in d["events"]],
                       "signals": d["signals"]} for d in days]}
    write(f"{SITE}/index.html", index, "급등 전 30분 분석")


def write(path, data, title):
    html = PAGE.replace("__TITLE__", title).replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)


def summary(d):
    out = os.environ.get("GITHUB_STEP_SUMMARY")
    lines = [f"## 급등 전 30분 분석 {d['day']}", "",
             f"사이트: https://kksy0803.github.io/reference-line/{SITE}/", "",
             f"1분봉을 본 종목 {d['received']}개 (오늘 고가 +{CANDIDATE}% 이상), **급등(10분 안에 +{SURGE:g}%) {len(d['events'])}건**", ""]
    if d["events"]:
        lines += ["| 시작 | 종목 | 업종 | +10%까지 | 최고 상승 | 낌새(거래량 3배) | 시작 전 10분 | 마감 종가 (고점 대비) |", "|---|---|---|--:|--:|--:|--:|--:|"]
        for e in d["events"]:
            lead = f"{e['lead']}분 전" if e["lead"] is not None else "없음"
            lines.append(f"| {e['time']} | {e['name']} | {e['sector'] or '-'} | {e['reach']}분 | +{e['gain']:.1f}% | {lead} | {f"{e['pre10']:+.1f}%" if e['pre10'] is not None else '-'} | {e['closeVsPeak']:+.1f}% |")
    lines += ["", f"| 신호 (거래량 배수 · 3분 상승) | 건수 | 급등을 잡음 | +{TAKE:g}% 먼저 | -{STOP:g}% 먼저 | {AFTER}분 안 최고 평균 |", "|---|--:|--:|--:|--:|--:|"]
    for s in d["signals"]:
        L = s["list"]
        if L:
            n = len(L)
            lines.append(f"| {s['mult']}배 · +{s['rise']:g}% | {n} | {sum(x['surge'] for x in L)} ({sum(x['surge'] for x in L) / n * 100:.0f}%) "
                         f"| {sum(x['first'] == 'take' for x in L) / n * 100:.0f}% | {sum(x['first'] == 'stop' for x in L) / n * 100:.0f}% "
                         f"| {np.mean([x['max'] for x in L]):+.1f}% |")
    text = "\n".join(lines)
    print(text)
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(text + "\n")


PAGE = r'''<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#f4f6f8;--card:#fff;--ink:#17202a;--sub:#5b6876;--rule:#d9dfe5;--up:#d0312d;--down:#1f62c4;--grid:#e8ecf0;--zero:#8a96a3;--s1:#257de0;--s2:#f47230;--bar:#c3cad1}
@media(prefers-color-scheme:dark){:root{--bg:#12171d;--card:#1b222a;--ink:#e8edf2;--sub:#9aa7b4;--rule:#313b46;--up:#ff6b64;--down:#6aa5ff;--grid:#2a333d;--zero:#6c7884;--s1:#338ced;--s2:#e76624;--bar:#4a5561}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif;font-variant-numeric:tabular-nums;word-break:keep-all}
main{max-width:1160px;margin:auto;padding:20px 16px 48px}h1{font-size:24px;margin:0}h2{font-size:19px;margin:28px 0 4px}h3{font-size:15px;margin:0 0 2px}
a{color:inherit;text-underline-offset:3px}a:focus-visible,button:focus-visible{outline:3px solid var(--down);outline-offset:2px}
.sub{color:var(--sub);margin:2px 0 12px}.cap{color:var(--sub);font-size:13px;margin:0 0 8px}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px;margin:12px 0}
.tile{background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:12px 14px}.tile b{display:block;font-size:24px;line-height:1.2}.tile span{color:var(--sub);font-size:13px}
.chart{background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:12px 14px;margin:8px 0}
.chart svg{width:100%;height:auto;display:block}svg text{fill:var(--sub);font-size:11px}svg .lab{fill:var(--ink);font-size:12px;font-weight:600}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,460px),1fr));gap:10px}
.box{background:var(--card);border:1px solid var(--rule);border-radius:10px;overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:720px}th,td{padding:8px 10px;border-bottom:1px solid var(--rule);text-align:right;white-space:nowrap}
th{font-size:13px;color:var(--sub);font-weight:600;background:var(--card)}th:first-child,td:first-child,td.l,th.l{text-align:left}tbody tr:last-child td{border-bottom:0}
.u{color:var(--up)}.d{color:var(--down)}.m{color:var(--sub)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,340px),1fr));gap:10px}
.card{background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:12px}
.card .top{display:flex;justify-content:space-between;gap:8px;align-items:baseline}.card .top b{font-size:16px}
.card dl{display:grid;grid-template-columns:1fr 1fr;gap:2px 12px;margin:8px 0 0;font-size:13px}.card dt{color:var(--sub)}.card dd{margin:0;text-align:right}
.tag{display:inline-block;padding:0 6px;border-radius:4px;border:1px solid var(--rule);font-size:12px;color:var(--sub);margin-left:6px}
.empty{color:var(--sub);padding:16px;text-align:center}
footer{color:var(--sub);font-size:13px;margin-top:28px;border-top:1px solid var(--rule);padding-top:12px}
</style></head><body><main>
<h1 id="h1"></h1><p class="sub" id="sub"></p>
<p class="sub"><a href="../">스캐너</a> · <a href="../middle/">중간 점검</a> · <a href="../track/">결과 추적</a><span id="back"></span></p>
<div class="tiles" id="tiles"></div>
<div id="body"></div>
<footer id="foot"></footer>
</main>
<script>
const D=__DATA__,R=D.rule||{},$=id=>document.getElementById(id);
const el=(t,c,x)=>{const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e};
const NS="http://www.w3.org/2000/svg",sv=(t,a,x)=>{const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);if(x!=null)e.textContent=x;return e};
const pct=v=>v==null?"-":(v>0?"+":"")+v.toFixed(1)+"%",cls=v=>v==null?"m":v>0?"u":v<0?"d":"m";
const avg=a=>a.length?a.reduce((s,x)=>s+x,0)/a.length:null,med=a=>{if(!a.length)return null;const b=[...a].sort((x,y)=>x-y),m=b.length>>1;return b.length%2?b[m]:(b[m-1]+b[m])/2};
const mins=s=>+s.slice(0,2)*60+ +s.slice(3);
function nice(lo,hi,n=5){const sp=(hi-lo)||1,st=Math.pow(10,Math.floor(Math.log10(sp/n))),m=[1,2,5,10].find(k=>sp/(st*k)<=n)*st,out=[];for(let v=Math.ceil(lo/m)*m;v<=hi+1e-9;v+=m)out.push(+v.toFixed(6));return out}
function tile(big,small){const t=el("div","tile");t.append(el("b","",big),el("span","",small));return t}
function table(head,rows){const box=el("div","box"),t=el("table"),th=el("thead"),tr=el("tr");head.forEach((h,i)=>tr.append(el("th",i?"":"l",h)));th.append(tr);const tb=el("tbody");
rows.forEach(r=>{const tr=el("tr");r.forEach((c,i)=>{const td=el("td",(c&&c.cls)||(i?"":"l"));if(c&&c.node)td.append(c.node);else td.textContent=c&&c.text!=null?c.text:c;tr.append(td)});tb.append(tr)});t.append(th,tb);box.append(t);return box}
// 막대 차트 (한 묶음)
function bars(box,labels,vals,{title,unit="건",fmt=v=>String(v)}={}){const W=Math.max(320,box.clientWidth-28),H=200,m={l:34,r:8,t:18,b:28},iw=W-m.l-m.r,ih=H-m.t-m.b;
const hi=Math.max(1,...vals),Y=v=>m.t+ih-ih*v/hi,bw=iw/labels.length;const s=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":title});
nice(0,hi,4).forEach(t=>{s.append(sv("line",{x1:m.l,x2:W-m.r,y1:Y(t),y2:Y(t),stroke:"var(--grid)"}));s.append(sv("text",{x:m.l-6,y:Y(t)+4,"text-anchor":"end"},fmt(t)))});
labels.forEach((lab,i)=>{const x=m.l+i*bw+2,w=Math.max(2,bw-4),v=vals[i];const r=sv("rect",{x,y:Y(v),width:w,height:m.t+ih-Y(v),rx:3,fill:"var(--s1)"});r.append(sv("title",{},`${lab}: ${fmt(v)}${unit}`));s.append(r);
if(v)s.append(sv("text",{x:x+w/2,y:Y(v)-4,"text-anchor":"middle",class:"lab"},fmt(v)));if(labels.length<=8||i%2===0)s.append(sv("text",{x:x+w/2,y:H-10,"text-anchor":"middle"},lab))});box.append(s)}
// 선 차트 (x: 분, 한 줄)
function line(box,pts,{title,yfmt=v=>v+"%",zero=true,mark0=true,col="var(--s1)",band}={}){const W=Math.max(320,box.clientWidth-28),H=210,m={l:44,r:10,t:14,b:28},iw=W-m.l-m.r,ih=H-m.t-m.b;
const ok=pts.filter(p=>p[1]!=null);if(!ok.length){box.append(el("div","empty","자료가 없습니다."));return}
const xs=pts.map(p=>p[0]),x0=Math.min(...xs),x1=Math.max(...xs);let lo=Math.min(...ok.map(p=>p[1]),zero?0:Infinity),hi=Math.max(...ok.map(p=>p[1]),zero?0:-Infinity);if(band){lo=Math.min(lo,...band.map(b=>b[1]));hi=Math.max(hi,...band.map(b=>b[2]))}
const pad=(hi-lo)*0.08||1;lo-=pad;hi+=pad;const X=v=>m.l+iw*(v-x0)/((x1-x0)||1),Y=v=>m.t+ih-ih*(v-lo)/(hi-lo);const s=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":title});
nice(lo,hi,4).forEach(t=>{s.append(sv("line",{x1:m.l,x2:W-m.r,y1:Y(t),y2:Y(t),stroke:t===0&&zero?"var(--zero)":"var(--grid)"}));s.append(sv("text",{x:m.l-6,y:Y(t)+4,"text-anchor":"end"},yfmt(t)))});
nice(x0,x1,6).forEach(t=>s.append(sv("text",{x:X(t),y:H-10,"text-anchor":t===x1?"end":t===x0?"start":"middle"},t===0?"시작":(t>0?"+":"")+t+"분")));
if(mark0&&x0<0&&x1>0){s.append(sv("line",{x1:X(0),x2:X(0),y1:m.t,y2:m.t+ih,stroke:"var(--zero)","stroke-dasharray":"4 3"}))}
if(band){let d="";band.forEach((b,i)=>d+=(i?"L":"M")+X(b[0])+" "+Y(b[2]));[...band].reverse().forEach(b=>d+="L"+X(b[0])+" "+Y(b[1]));s.append(sv("path",{d:d+"Z",fill:col,opacity:.12}))}
let d="";ok.forEach((p,i)=>d+=(i?"L":"M")+X(p[0]).toFixed(1)+" "+Y(p[1]).toFixed(1));s.append(sv("path",{d,fill:"none",stroke:col,"stroke-width":2,"stroke-linejoin":"round"}));
const last=ok[ok.length-1];s.append(sv("text",{x:Math.min(W-m.r-2,X(last[0])),y:Y(last[1])-6,"text-anchor":"end",class:"lab"},yfmt(+last[1].toFixed(1))));
const tip=sv("g",{});s.append(tip);const step=iw/Math.max(1,pts.length-1);
pts.forEach(p=>{if(p[1]==null)return;const r=sv("rect",{x:X(p[0])-step/2,y:m.t,width:step,height:ih,fill:"transparent"});r.append(sv("title",{},`${p[0]===0?"시작":(p[0]>0?"+":"")+p[0]+"분"}: ${yfmt(+p[1].toFixed(2))}`));
r.addEventListener("mouseenter",()=>{tip.replaceChildren(sv("line",{x1:X(p[0]),x2:X(p[0]),y1:m.t,y2:m.t+ih,stroke:"var(--sub)"}),sv("circle",{cx:X(p[0]),cy:Y(p[1]),r:4,fill:col,stroke:"var(--card)","stroke-width":2}))});s.append(r)});box.append(s)}
// 종목 1분봉: 가격 선 + 거래량 배수 막대
function minuteChart(box,e){const W=Math.max(300,box.clientWidth-4),H=230,m={l:40,r:8,t:10,b:24},ph=130,vh=50,gap=12,iw=W-m.l-m.r;
const S=e.series,x0=S[0][0],x1=S[S.length-1][0],X=v=>m.l+iw*(v-x0)/((x1-x0)||1);const lo0=Math.min(...S.map(p=>p[4])),hi0=Math.max(...S.map(p=>p[3])),pad=(hi0-lo0)*.06||1,lo=lo0-pad,hi=hi0+pad;
const Y=v=>m.t+ph-ph*(v-lo)/(hi-lo),vt=m.t+ph+gap,vmax=Math.max(R.hint*2,...S.map(p=>p[2]||0)),V=v=>vt+vh-vh*Math.min(v,vmax)/vmax;
const s=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":`${e.name} 급등 전후 1분봉`});
nice(lo,hi,4).forEach(t=>{s.append(sv("line",{x1:m.l,x2:W-m.r,y1:Y(t),y2:Y(t),stroke:t===0?"var(--zero)":"var(--grid)"}));s.append(sv("text",{x:m.l-5,y:Y(t)+4,"text-anchor":"end"},(t>0?"+":"")+t+"%"))});
s.append(sv("line",{x1:X(0),x2:X(0),y1:m.t,y2:vt+vh,stroke:"var(--zero)","stroke-dasharray":"4 3"}));s.append(sv("text",{x:X(0)+4,y:m.t+10},"급등 시작"));
if(e.lead!=null&&e.lead>0){const xl=X(-e.lead);s.append(sv("line",{x1:xl,x2:xl,y1:m.t,y2:vt+vh,stroke:"var(--s2)","stroke-dasharray":"2 3"}));s.append(sv("text",{x:xl-4,y:m.t+22,"text-anchor":"end"},`낌새 ${e.lead}분 전`))}
const bw=Math.max(1.5,iw/S.length-1);S.forEach(p=>{s.append(sv("line",{x1:X(p[0]),x2:X(p[0]),y1:Y(p[3]),y2:Y(p[4]),stroke:"var(--bar)","stroke-width":1}));if(p[2]!=null){const r=sv("rect",{x:X(p[0])-bw/2,y:V(p[2]),width:bw,height:vt+vh-V(p[2]),fill:p[2]>=R.hint?"var(--s2)":"var(--bar)"});r.append(sv("title",{},`${p[0]}분: 거래량 ${p[2]}배`));s.append(r)}});
let d="";S.forEach((p,i)=>d+=(i?"L":"M")+X(p[0]).toFixed(1)+" "+Y(p[1]).toFixed(1));s.append(sv("path",{d,fill:"none",stroke:"var(--s1)","stroke-width":2}));
s.append(sv("line",{x1:m.l,x2:W-m.r,y1:V(R.hint),y2:V(R.hint),stroke:"var(--s2)","stroke-dasharray":"3 3",opacity:.7}));s.append(sv("text",{x:m.l-5,y:V(R.hint)+4,"text-anchor":"end"},R.hint+"배"));
s.append(sv("text",{x:m.l-5,y:vt+vh+4,"text-anchor":"end"},"0"));(W<440?[-30,-15,0,15,30]:[-30,-20,-10,0,10,20,30]).filter(t=>t>=x0&&t<=x1).forEach(t=>s.append(sv("text",{x:X(t),y:H-6,"text-anchor":t===x1?"end":t===x0?"start":"middle"},t===0?"0":(t>0?"+":"")+t+"분")));box.append(s)}
function card(e,day){const c=el("div","card"),top=el("div","top"),nm=el("b","",e.name);const t=el("div");t.append(nm,el("span","tag",e.market));if(e.sector)t.append(el("span","tag",e.sector));
top.append(t,el("b","u","+"+e.gain.toFixed(1)+"%"));c.append(top,el("div","cap",`${day?day+" ":""}${e.time} 시작 → ${e.reach}분 만에 +${R.surge}% → ${e.peakTime} 최고 (${e.minutes}분)`));const ch=el("div");c.append(ch);requestAnimationFrame(()=>minuteChart(ch,e));
const dl=el("dl");[["거래량 낌새",e.lead==null?"없음":e.lead===0?"시작한 분":e.lead+"분 전"],["시작 전 최고 거래량",e.preMaxRatio+"배"],["시작 전 10분",pct(e.pre10)],["시작 전 30분",pct(e.pre30)],
["시작할 때 등락률",pct(e.dayAtStart)],["고점 등락률",pct(e.dayAtPeak)],["고점 30분 뒤 (시작 대비)",pct(e.after30)],["마감 종가 (고점 대비)",pct(e.closeVsPeak)],
["같은 업종 먼저 급등",e.follow&&e.follow.length?e.follow.join(", "):"없음"]].forEach(([k,v])=>{dl.append(el("dt","",k));const dd=el("dd",/%$/.test(v)?cls(parseFloat(v)):"",v);dl.append(dd)});c.append(dl);return c}
function sigTable(days){const rows=(R.take!=null?[0,1,2,3,4]:[]).map(i=>{const L=days.flatMap(d=>(d.signals[i]||{list:[]}).list),s=days.find(d=>d.signals[i])?.signals[i];if(!s)return null;const n=L.length;
const evs=days.flatMap(d=>d.events.map(e=>({...e,dd:d.day}))),caught=evs.filter(e=>days.find(d=>d.day===e.dd).signals[i].list.some(x=>x.code===e.code&&mins(x.t)>=mins(e.time)-5&&mins(x.t)<mins(e.peakTime))).length;
return[`거래량 ${s.mult}배 + 3분 +${s.rise}%`,String(n),n?`${L.filter(x=>x.surge).length} (${(L.filter(x=>x.surge).length/n*100).toFixed(0)}%)`:"-",evs.length?`${caught}/${evs.length} (${(caught/evs.length*100).toFixed(0)}%)`:"-",
n?(L.filter(x=>x.first==="take").length/n*100).toFixed(0)+"%":"-",n?(L.filter(x=>x.first==="stop").length/n*100).toFixed(0)+"%":"-",{text:n?pct(avg(L.map(x=>x.max))):"-",cls:"u"},{text:n?pct(avg(L.map(x=>x.end))):"-",cls:n?cls(avg(L.map(x=>x.end))):"m"}]}).filter(Boolean);
return table(["신호","신호 수","급등으로 이어짐","급등을 미리 잡음",`+${R.take}% 먼저`,`-${R.stop}% 먼저`,`${R.after}분 안 최고 평균`,`${R.after}분 뒤 평균`],rows)}
function summaryBlocks(body,days,evs){
 // 시간대별
 const B=["09:00","09:30","10:00","10:30","11:00","11:30","12:00","12:30","13:00","13:30","14:00","14:30","15:00"],cnt=B.map(()=>0);evs.forEach(e=>{const t=mins(e.time)-540;cnt[Math.min(12,Math.max(0,Math.floor(t/30)))]++});
 body.append(el("h2","","언제 급등이 시작됐나"),el("p","cap","급등이 시작된 시각을 30분 단위로 센 것입니다. 막대에 마우스를 올리면 건수가 나옵니다."));let c=el("div","chart");body.append(c);bars(c,B,cnt,{title:"시간대별 급등 건수"});
 // 평균 모습
 body.append(el("h2","","급등 전후 평균 모습"),el("p","cap",`급등 시작 분을 0으로 맞추고, 그 분의 가격을 0%로 놓은 평균입니다. 아래 그림은 그 분의 거래량이 직전 ${R.base}분 평균의 몇 배였는지(중앙값)입니다. 급등이 ${evs.length}건 모였습니다.`));
 const two=el("div","two");body.append(two);const xs=[];for(let t=-R.pre;t<=R.post;t++)xs.push(t);
 const at=(e,t,k)=>{const p=e.series.find(q=>q[0]===t);return p?p[k]:null},series=k=>xs.map(t=>{const v=evs.map(e=>at(e,t,k)).filter(v=>v!=null);return[t,v.length?(k===2?med(v):avg(v)):null]});
 let a=el("div","chart");a.append(el("h3","","가격 (시작 대비 평균)"));two.append(a);let b=el("div","chart");b.append(el("h3","",`거래량 배수 (직전 ${R.base}분 평균 대비, 중앙값)`));two.append(b);
 requestAnimationFrame(()=>{line(a,series(1),{title:"급등 전후 평균 가격"});line(b,series(2),{title:"급등 전후 거래량 배수",yfmt:v=>v+"배",zero:false,col:"var(--s2)"})});
 // 낌새 리드타임
 const L=["없음","시작한 분","1~2분 전","3~5분 전","6~10분 전","11~30분 전"],lc=L.map(()=>0);evs.forEach(e=>{const v=e.lead;lc[v==null?0:v===0?1:v<=2?2:v<=5?3:v<=10?4:5]++});
 body.append(el("h2","",`거래량 낌새(${R.hint}배)가 급등 몇 분 전에 처음 보였나`),el("p","cap",`급등 시작 전 ${R.pre}분 안에서, 1분 거래량이 직전 ${R.base}분 평균의 ${R.hint}배를 처음 넘은 분이 시작보다 몇 분 앞이었는지입니다. 앞쪽일수록 미리 알아챌 시간이 있었다는 뜻입니다.`));
 c=el("div","chart");body.append(c);bars(c,L,lc,{title:"낌새가 먼저 보인 시간"});
 const fol=evs.filter(e=>e.follow&&e.follow.length).length;body.append(el("p","cap",`같은 업종에서 30분 안에 먼저 급등한 종목이 있었던 급등: ${fol}건 / ${evs.length}건${evs.length?` (${(fol/evs.length*100).toFixed(0)}%)`:""}. 이 비율이 높으면 '대장주가 뛰면 같은 업종을 본다'는 방법이 통한다는 뜻입니다.`));
 // 신호 적중률
 body.append(el("h2","","낌새 신호는 얼마나 맞았나"),el("p","cap",`오늘 고가가 +${R.candidate}% 이상이었던 종목의 모든 분에서, 1분 거래량이 직전 ${R.base}분 평균의 몇 배 이상이고 최근 3분 동안 몇 % 이상 오른 순간을 '신호'로 셌습니다(같은 종목은 ${R.cooldown}분에 한 번). `+
 `'급등으로 이어짐'은 그 신호가 실제 급등 구간(시작 5분 전~고점) 안에서 나온 비율이고, '급등을 미리 잡음'은 급등 중 그 신호가 한 번이라도 나온 비율입니다. 신호 가격에 샀다면 ${R.after}분 안에 +${R.take}%와 -${R.stop}% 중 어디에 먼저 닿았는지도 셉니다(한 분 안에 둘 다 닿으면 손절로 봄). 수수료·세금은 빼기 전입니다.`));
 body.append(sigTable(days));}
function drawIndex(){const days=D.days,evs=days.flatMap(d=>d.events.map(e=>({...e,day:d.day})));
 $("h1").textContent="급등 전 30분 분석";$("sub").textContent=`장중 ${R.surgeMin}분 안에 +${R.surge}% 넘게 오른 급등을 모아, 시작 전 ${R.pre}분에 무엇이 먼저 보였는지 봅니다. 마지막 갱신 ${D.updated}`;
 $("tiles").append(tile(days.length+"일","모은 날"),tile(evs.length+"건","급등"),tile(days.length?(evs.length/days.length).toFixed(1)+"건":"-","하루 평균"),
  tile(evs.length?(evs.filter(e=>e.lead!=null&&e.lead>0).length/evs.length*100).toFixed(0)+"%":"-","낌새가 먼저 보인 급등"),tile(evs.length?pct(med(evs.map(e=>e.closeVsPeak))):"-","마감 종가 (고점 대비, 중앙값)"));
 const body=$("body");if(!days.length){body.append(el("div","empty","아직 모은 날이 없습니다."));return}
 summaryBlocks(body,days,evs);
 body.append(el("h2","","모든 급등"),el("p","cap","최근 것부터입니다. 날짜를 누르면 그날 종목마다 1분봉 차트가 나옵니다."));
 body.append(table(["날짜","시작","종목","업종",`+${R.surge}%까지`,"최고 상승","낌새","시작 전 10분","마감 (고점 대비)"],[...evs].reverse().map(e=>{const a=el("a","",e.day.slice(5));a.href=e.day+".html";
  return[{node:a},e.time,{text:e.name,cls:"l"},{text:e.sector||"-",cls:"l"},(e.reach??e.minutes)+"분",{text:pct(e.gain),cls:"u"},e.lead==null?"없음":e.lead+"분 전",{text:pct(e.pre10),cls:cls(e.pre10)},{text:pct(e.closeVsPeak),cls:cls(e.closeVsPeak)}]})));
 body.append(el("h2","","날짜별"));body.append(table(["날짜","1분봉 본 종목","급등"],[...days].reverse().map(d=>{const a=el("a","",d.day);a.href=d.day+".html";return[{node:a},String(d.received),d.events.length+"건"]})));}
function drawDay(){const evs=D.events;$("h1").textContent=`급등 전 30분 · ${D.day}`;$("sub").textContent=`오늘 고가가 +${R.candidate}% 이상이었던 ${D.candidates}종목 중 ${D.received}종목의 1분봉을 봤습니다. 갱신 ${D.updated}`;
 const bk=el("span");bk.append(" · ");const a=el("a","","급등 분석 첫 화면");a.href="./";bk.append(a);$("back").append(bk);
 $("tiles").append(tile(evs.length+"건","급등"),tile(evs.length?(evs.filter(e=>e.lead!=null&&e.lead>0).length/evs.length*100).toFixed(0)+"%":"-","낌새가 먼저 보인 급등"),tile(evs.length?pct(med(evs.map(e=>e.gain))):"-","상승 (중앙값)"),tile(evs.length?med(evs.map(e=>e.reach??e.minutes))+"분":"-",`+${R.surge}%까지 (중앙값)`));
 const body=$("body");body.append(el("h2","","급등 종목"),el("p","cap",`파란 선은 급등 시작 가격 대비 종가(%), 회색 세로줄은 그 분의 고가~저가입니다. 아래 막대는 그 분의 거래량이 직전 ${R.base}분 평균의 몇 배였는지이고, ${R.hint}배 이상이면 주황색입니다. 주황 점선은 처음 ${R.hint}배를 넘은 '낌새'입니다.`));
 const cs=el("div","cards");body.append(cs);if(!evs.length)cs.append(el("div","empty","오늘은 급등이 없었습니다."));evs.forEach(e=>cs.append(card(e)));
 if(evs.length)summaryBlocks(body,[D],evs);else{body.append(el("h2","","낌새 신호는 얼마나 맞았나"));body.append(sigTable([D]))}}
$("foot").textContent=`기준: 급등 = 시작한 분의 저가부터 ${R.surgeMin}분 안에 고가가 +${R.surge}% 이상 (고점은 시작 뒤 ${R.post}분 안의 최고가). 한 번 급등하면 고점 뒤 ${R.post}분 동안은 새 급등으로 세지 않습니다. 주가는 네이버 차트 서버의 1분봉이며, 장 마감 뒤 한 번 계산합니다. 과거 통계일 뿐, 앞으로도 그렇다는 보장은 없습니다.`;
D.mode==="index"?drawIndex():drawDay();
</script></body></html>
'''

if __name__ == "__main__":
    main()
