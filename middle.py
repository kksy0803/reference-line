"""중간 점검: 스캐너 목록에 나온 뒤 1~2거래일째인 종목이 지금 어떤 상태인지 봅니다.

- 사이트 주소 /middle/ (middle/index.html 하나). 점검이 끝난 목록은 결과 추적(/track/)에서 봅니다.
- 장중에 실행하면 오늘 봉(지금 가격)까지 넣어 계산합니다. 결과 추적은 종가가 정해진 날만 씁니다.
- 과거 비교: 결과 추적이 끝난 과거 목록에서 같은 분류·같은 날짜·같은 수익률 구간이던 종목들이 5일 뒤 어떻게 끝났는지.
- 계산 규칙과 주가 받기는 track.py와 같습니다 (목록에 나온 날 종가에 샀다고 봄, 종가 기준 +7% / -3%).
"""
import glob
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

import track as T             # 같은 저장소의 track.py

SITE = "middle"               # 중간 점검 사이트 파일 폴더 (사이트 주소 /middle/)
CHECK_DAYS = 2                # 목록에 나온 뒤 몇 거래일째까지 점검할 것인가
REF_LISTS = 60                # 과거 비교에 쓸 최근 완료 목록 수
DRAWDOWN = 3.0                # 산 뒤 고점에서 이만큼(%) 내려오면 표시
EDGES = [-T.STOP, 0.0, 3.0, T.TAKE]   # 수익률 구간: -3% 이하 / -3~0 / 0~+3 / +3~+7 / +7 이상
LABELS = [f"-{T.STOP:g}% 이하", f"-{T.STOP:g}~0%", "0~+3%", f"+3~+{T.TAKE:g}%", f"+{T.TAKE:g}% 이상"]


def bucket(v):
    for k, e in enumerate(EDGES):
        if v <= e if k < 2 else v < e:
            return k
    return len(EDGES)


def load_live(code):
    """최근 일봉 90개. 장중이면 오늘 봉(지금 가격)도 그대로 둡니다."""
    for attempt in range(3):
        try:
            res = T.session().get(T.CHART_URL, timeout=15, params={
                "symbol": code, "timeframe": "day", "count": 90, "requestType": 0})
            res.raise_for_status()
            rows = [x.split("|") for x in re.findall(r'data="([^"]+)"', res.text)]
            rows = [r[:5] for r in rows if len(r) >= 6 and "null" not in r]
            df = pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close"])
            df.index = pd.to_datetime(df.pop("Date"), format="%Y%m%d")
            df = df.astype(float)
            return df[df["Open"] > 0]
        except Exception:
            time.sleep(1 + attempt)
    return None


def closed(df, now):
    """종가가 정해진 날만 (장중이면 오늘 봉 뺌)"""
    return df[df.index < now.normalize()] if now.hour < 16 else df


def first_rule(days):
    for k, r in enumerate(days, 1):
        if r >= T.TAKE:
            return 1, k
        if r <= -T.STOP:
            return -1, k
    return 0, 0


def main():
    now = pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None)
    files = sorted(f for f in glob.glob("history/*.csv") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", os.path.basename(f)[:-4]))
    days_all = [os.path.basename(f)[:-4] for f in files]
    probe = load_live("005930")                                # 거래일 달력 (삼성전자 일봉)
    if probe is None:
        raise SystemExit("주가를 받지 못했습니다. 잠시 뒤 다시 실행해 주세요.")
    cal_live, cal_done = probe.index, closed(probe, now).index
    live = cal_live[-1] == now.normalize() and now.hour < 16    # 오늘 봉이 아직 장중인가
    current = [d for d in days_all if 1 <= int((cal_live > pd.Timestamp(d)).sum()) <= CHECK_DAYS]
    ref_days = [d for d in days_all if int((cal_done > pd.Timestamp(d)).sum()) >= T.WAIT_DAYS][-REF_LISTS:]
    lists = {d: pd.read_csv(f"history/{d}.csv", dtype={"code": str}) for d in sorted(set(current) | set(ref_days))}
    codes = sorted({str(c).zfill(6) for t in lists.values() for c in t["code"]})
    print(f"점검 목록 {current}, 과거 비교 목록 {len(ref_days)}개, {len(codes)}종목의 주가를 받습니다.", flush=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=12) as pool:
        bars = dict(zip(codes, pool.map(load_live, codes)))
    print(f"주가 받기 {time.time() - t0:.0f}초 (실패 {sum(v is None for v in bars.values())}종목)", flush=True)
    T.split_secret(lists, bars)                                # 예전 '시크릿'을 초과시크릿/잠재시크릿으로

    # 1) 과거 비교: (분류, t일째, 구간) → 5일 뒤 평균, 오른 비율
    acc = {}
    for d in ref_days:
        day = pd.Timestamp(d)
        for r in lists[d].to_dict("records"):
            df = bars.get(str(r["code"]).zfill(6))
            if df is None:
                continue
            df = closed(df, now)
            if day not in df.index:
                continue
            i = df.index.get_loc(day)
            if len(df) - 1 - i < T.WAIT_DAYS:
                continue
            c = df["Close"].to_numpy()
            rets = [(c[i + k] / c[i] - 1) * 100 for k in range(1, T.WAIT_DAYS + 1)]
            for t in range(1, CHECK_DAYS + 1):
                for s in (r["stage"], "all"):
                    acc.setdefault((s, t, bucket(rets[t - 1])), []).append(rets[-1])
    ref = {}
    for (s, t, b), v in acc.items():
        ref.setdefault(f"{s}|{t}", [None] * (len(EDGES) + 1))[b] = {
            "n": len(v), "mean": T.num(sum(v) / len(v)), "up": sum(x > 0 for x in v) / len(v) * 100}

    # 2) 지금 점검할 종목
    want = {str(c).zfill(6) for d in current for c in lists[d]["code"]}
    try:                                                       # 업종은 지금 네이버 증권 업종으로 다시 받음 (예전 목록에 비어 있어도 채워짐)
        industry, n_groups = T.naver_industry(want)
        print(f"업종: 네이버 업종 {n_groups}개, 점검 종목 {len(want)}개 중 {sum(c in industry for c in want)}개 찾음")
    except Exception as e:
        industry = {}
        print("네이버 업종을 받지 못했습니다:", repr(e)[:300])
    rows, metas = [], []
    for d in sorted(current, reverse=True):
        day = pd.Timestamp(d)
        t_now = int((cal_live > day).sum())
        metas.append({"day": d, "t": t_now, "live": bool(live)})
        for r in lists[d].to_dict("records"):
            code = str(r["code"]).zfill(6)
            df = bars.get(code)
            if df is None or day not in df.index:
                continue
            i = df.index.get_loc(day)
            n = min(len(df) - 1 - i, CHECK_DAYS)
            if n < 1:
                continue
            c, o, h, l = (df[k].to_numpy() for k in ("Close", "Open", "High", "Low"))
            entry = c[i]
            pc = lambda v: T.num((v / entry - 1) * 100)
            days = [pc(c[i + k]) for k in range(1, n + 1)]
            hi_px = h[i + 1:i + n + 1].max()
            rule, rule_day = first_rule(days)
            flags = []
            if days[-1] >= T.TAKE:
                flags.append(["take", f"익절선 +{T.TAKE:g}% 위"])
            elif days[-1] <= -T.STOP:
                flags.append(["stop", f"손절선 -{T.STOP:g}% 아래"])
            dd = (c[i + n] / hi_px - 1) * 100
            if dd <= -DRAWDOWN:
                flags.append(["warn", f"고점에서 {dd:.1f}%"])
            if n >= 2 and days[0] < 0 and days[1] < days[0]:
                flags.append(["warn", "이틀 연속 하락"])
            if n >= 2 and days[0] > 0 and days[1] > days[0]:
                flags.append(["", "이틀 연속 상승"])
            s0 = max(0, i - T.BEFORE)
            won = lambda v: int(round(float(v)))
            b = bucket(days[-1])
            text = lambda k: r.get(k) if isinstance(r.get(k), str) and r.get(k) != "분류 없음" else ""
            # 네이버 업종 → 목록에 저장된 네이버 업종 → (네이버를 아예 못 받은 날만) 저장된 섹터
            sector = industry.get(code) or text("industry") or ("" if industry else text("sector")) or "분류 없음"
            trend, _ = T.trend_on(df, i)
            rows.append({"list": d, "stage": r["stage"], "code": code, "name": r["name"], "market": r.get("market") or "",
                         "sector": sector, "flow": trend.get("flow", ""), "trend": trend.get("trend", ""),
                         "price": float(entry), "cur": float(c[i + n]), "now": days[-1], "days": days, "t": n,
                         "live": bool(live and df.index[i + n] == now.normalize()),
                         "open": pc(o[i + 1]), "hi": pc(hi_px), "lo": pc(l[i + 1:i + n + 1].min()), "rule": rule, "ruleDay": rule_day,
                         "flags": flags, "bucket": b, "ref": (ref.get(f"{r['stage']}|{n}") or [None] * 5)[b],
                         "bars": [[x.strftime("%m/%d"), won(o[j]), won(h[j]), won(l[j]), won(c[j])] for j, x in enumerate(df.index[s0:i + n + 1], s0)],
                         "at": i - s0})
    updated = f"{now:%Y-%m-%d %H:%M} 점검" + (" · 장중 가격 기준 (장 마감까지 바뀔 수 있음)" if live else " · 종가 기준")
    data = {"days": T.WAIT_DAYS, "check": CHECK_DAYS, "take": T.TAKE, "stop": T.STOP, "buckets": LABELS,
            "lists": metas, "rows": rows, "ref": ref, "updated": updated}
    os.makedirs(SITE, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    html = (PAGE.replace("__CHECK__", str(CHECK_DAYS)).replace("__TAKE__", f"{T.TAKE:g}").replace("__STOP__", f"{T.STOP:g}")
            .replace("const R=__DATA__", "const R=" + text))
    with open(f"{SITE}/index.html", "w", encoding="utf-8") as fh:
        fh.write(html)
    print(f"중간 점검: 목록 {len(metas)}개, 종목 {len(rows)}개 → {SITE}/index.html")
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if summary and "/" in repo:
        owner, name = repo.split("/", 1)
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"# 중간 점검\n\n{updated}. 점검 목록: {', '.join(current) or '없음'}\n\n"
                     f"**차트로 보기**: https://{owner}.github.io/{name}/{SITE}/ (다음 스캐너 갱신 뒤 반영)\n")


PAGE = r'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>중간 점검 · 기준선 스캐너</title>
<style>
:root{--bg:#f4f6f8;--card:#fff;--ink:#17202a;--sub:#5b6876;--rule:#d9dfe5;--up:#d0312d;--down:#1f62c4;--pick:#17202a;--pickink:#fff;--warn:#fff3cd;--warnink:#5c4400}
@media(prefers-color-scheme:dark){:root{--bg:#12171d;--card:#1b222a;--ink:#e8edf2;--sub:#9aa7b4;--rule:#313b46;--up:#ff6b64;--down:#6aa5ff;--pick:#e8edf2;--pickink:#12171d;--warn:#3d3210;--warnink:#ffe08a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif;font-variant-numeric:tabular-nums;word-break:keep-all}
main{max-width:1160px;margin:auto;padding:20px 16px 48px}h1{font-size:24px;margin:0}h2{font-size:19px;margin:26px 0 6px}a{color:inherit;text-underline-offset:3px}
.sub{color:var(--sub);margin:2px 0 12px}.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}
button,select{font:inherit;min-height:44px;padding:6px 14px;border-radius:8px;border:1px solid var(--rule);background:var(--card);color:var(--ink);cursor:pointer}
button[aria-pressed=true]{background:var(--pick);color:var(--pickink);border-color:var(--pick);font-weight:700}
button:focus-visible,select:focus-visible,a:focus-visible{outline:3px solid var(--down);outline-offset:2px}
.box{background:var(--card);border:1px solid var(--rule);border-radius:10px;overflow-x:auto}
table{border-collapse:collapse;width:100%;min-width:640px}th,td{padding:8px 10px;border-bottom:1px solid var(--rule);text-align:right;white-space:nowrap}
th{font-size:13px;color:var(--sub);font-weight:600;position:sticky;top:0;background:var(--card)}th:first-child,td:first-child,td.l,th.l{text-align:left}
tbody tr:last-child td{border-bottom:0}.u{color:var(--up)}.d{color:var(--down)}.m{color:var(--sub)}
.tag{display:inline-block;padding:1px 8px;border-radius:999px;font-size:13px;font-weight:700;border:1px solid var(--rule)}.tag.ing{background:var(--warn);color:var(--warnink);border-color:transparent}
.note{color:var(--sub);font-size:13px;margin:8px 0 0}footer{color:var(--sub);font-size:13px;margin-top:26px;border-top:1px solid var(--rule);padding-top:12px}
td small{color:var(--sub);font-size:12px;margin-left:4px}
:root{--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17;--s7:#6a4ce2;--take:#ec4647;--stop:#257de0;--none:#c3cad1;--grid:#e8ecf0;--zero:#8a96a3}
@media(prefers-color-scheme:dark){:root{--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--s7:#9887ef;--take:#eb6263;--stop:#338ced;--none:#4a5561;--grid:#2a333d;--zero:#6c7884}}
.chart{background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:12px 12px 6px;margin:0 0 12px;position:relative}
.chart h3{font-size:15px;margin:0 0 2px}.chart .cap{color:var(--sub);font-size:13px;margin:0 0 6px}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:13px;color:var(--sub);margin:4px 0 6px}.legend span{display:inline-flex;align-items:center;gap:6px}
.legend i{display:inline-block;width:14px;height:3px;border-radius:2px}.legend i.sq{height:10px;width:10px;border-radius:2px}
.chart svg{display:block;width:100%;height:auto;overflow:visible}.chart svg text{font-size:12px;fill:var(--sub)}.chart svg text.lab{fill:var(--ink);font-weight:600}
.tip{position:absolute;pointer-events:none;background:var(--card);border:1px solid var(--rule);border-radius:8px;padding:8px 10px;font-size:13px;box-shadow:0 4px 14px rgba(0,0,0,.15);display:none;z-index:2;min-width:150px}
.tip b{display:block;margin-bottom:4px}.tip div{display:flex;justify-content:space-between;gap:12px;align-items:center}.tip i{display:inline-block;width:10px;height:3px;border-radius:2px;margin-right:6px;vertical-align:middle}
.empty{color:var(--sub);font-size:14px;padding:18px 4px}
details.tv{margin:0 0 12px}details.tv summary{cursor:pointer;color:var(--sub);font-size:14px;min-height:44px;display:flex;align-items:center;gap:6px;list-style:none}
details.tv summary::before{content:"▸";font-size:12px}details.tv[open] summary::before{content:"▾"}details.tv summary:focus-visible{outline:3px solid var(--down);outline-offset:2px;border-radius:6px}
.pickhead{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;font-size:14px;margin:4px 0 0}.pickhead button{min-height:36px;padding:4px 12px;margin-left:auto}

button.link{background:none;border:0;padding:0;min-height:0;color:inherit;text-decoration:underline;text-underline-offset:3px;font-weight:600;cursor:pointer}
nav.top{display:flex;flex-wrap:wrap;gap:6px 14px;margin:2px 0 10px;font-size:14px}
.minis{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(176px,calc(50% - 4px)),1fr));gap:8px;margin:10px 0 6px}
button.mini{display:block;text-align:left;padding:8px 8px 6px;min-height:0;border-radius:8px;border:1px solid var(--rule);background:var(--card);color:var(--ink);font-size:13px}
button.mini:hover{border-color:var(--zero)}button.mini.sel{outline:2px solid var(--ink);outline-offset:1px}
button.mini svg{display:block;width:100%;height:auto;margin:4px 0 2px}.mt{display:flex;justify-content:space-between;gap:6px;font-weight:700}
.mn{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.mr{font-size:12px;margin-top:2px}
.dn{display:grid;grid-template-columns:repeat(5,1fr);gap:2px;font-size:11.5px;margin:2px 0}.dn div{display:flex;flex-direction:column;align-items:center;line-height:1.25;min-width:0;overflow:hidden}.dl{color:var(--sub);font-size:10.5px}
.hl{font-size:11.5px;color:var(--sub);margin-top:2px}.nbox{margin:6px 0 8px}.nbox table{min-width:520px}.nbox th,.nbox td{padding:5px 8px}.chart svg text.vlab{font-size:11px}

h4{font-size:14px;margin:16px 0 0;color:var(--ink)}
.sg{margin:6px 0 0 0;padding-left:10px;border-left:2px solid var(--rule)}h5{font-size:13px;margin:10px 0 4px;color:var(--sub);font-weight:700}.sgn{color:var(--sub);font-weight:400}
.tags{display:flex;flex-wrap:wrap;gap:4px;margin:2px 0 2px}.tags .sec{font-size:11px;color:var(--sub);border:1px solid var(--rule);border-radius:4px;padding:0 5px;line-height:17px;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tb{display:inline-block;padding:0 5px;border-radius:4px;border:1px solid currentColor;font-size:11px;font-weight:700;line-height:17px}.tb.u{color:var(--take)}.tb.d{color:var(--stop)}.tb.m{color:var(--sub)}.tb.turn.u{background:var(--take);border-color:var(--take);color:var(--card)}.tb.turn.d{background:var(--stop);border-color:var(--stop);color:var(--card)}
.dn.mid{grid-template-columns:repeat(2,1fr)}.flags{display:flex;flex-wrap:wrap;gap:4px;margin:4px 0 2px}
.flag{font-size:11.5px;padding:1px 6px;border-radius:999px;border:1px solid var(--rule)}.flag.take{background:var(--take);color:#fff;border-color:transparent}.flag.stop{background:var(--stop);color:#fff;border-color:transparent}.flag.warn{background:var(--warn);color:var(--warnink);border-color:transparent}
.ref{font-size:11.5px;margin-top:4px;line-height:1.35}.ref span.m{color:var(--sub)}
td.hc{text-align:center;vertical-align:middle;min-width:96px}td.hc b{display:block;font-size:15px}td.hc small{display:block;color:var(--sub);font-size:11.5px;margin:0}
</style></head><body>
<main><h1>중간 점검</h1><nav class="top"><a href="../">← 스캐너 화면</a><a href="../track/">결과 추적</a><span class="m" id="sub"></span></nav>
<p class="sub">스캐너 목록에 나온 뒤 1~__CHECK__거래일째인 종목이 <b>지금</b> 어떤 상태인지 봅니다. 장중에 실행하면 지금 가격(장중)으로 계산하므로 장이 끝날 때까지 바뀔 수 있습니다.</p>
<h2>과거에 같은 모양이었던 종목은 5일 뒤 어떻게 끝났나</h2>
<p class="sub">결과 추적이 끝난 과거 목록에서, 같은 분류이고 1일째(또는 2일째) 종가 수익률이 같은 구간에 있던 종목들의 5일 뒤 평균과 오른 비율입니다. 칸 색이 진할수록 평균이 크게 오르거나(빨강) 내렸습니다(파랑). 건수가 적은 칸은 우연일 수 있습니다.</p>
<div class="tabs" id="ht" data-t="1"></div><div class="box"><table id="heat"></table></div>
<h2>지금 점검할 종목</h2><div class="tabs" id="mk" aria-label="시장"></div><div class="tabs" id="st" aria-label="분류"></div><div class="tabs" id="sc" aria-label="업종"></div>
<div class="chart" id="pick" hidden></div><div id="lists"></div>
<footer>정해진 규칙(+__TAKE__% / -__STOP__%, 종가 기준)과 과거 통계를 보여 줄 뿐 매수·매도 권유가 아닙니다. 수수료와 세금(매도 0.2%)은 빠져 있습니다.</footer></main>

<script>


const R=__DATA__,N=R.days,$=id=>document.getElementById(id);
const NAMES={buy:"첫 돌파 2% 이내",over:"첫 돌파 2% 초과",near:"돌파 직전",long:"세력선",secretUp:"초과시크릿",secretWait:"잠재시크릿",ma20:"20일선 돌파",secret:"시크릿(구분 전)"};const ORDER=Object.keys(NAMES);
let mk="전체",st="전체";
const ok=x=>mk==="전체"||x.market===mk,pct=v=>{if(v==null)return"-";const r=Math.round(v*10)/10;return(r>0?"+":"")+(r===0?"0.0":r.toFixed(1))+"%"},cls=v=>v==null?"m":v>0?"u":v<0?"d":"";
const avg=a=>a.length?a.reduce((s,v)=>s+v,0)/a.length:null;
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
function cell(v,c){const td=el("td",c===undefined?cls(v):c,typeof v==="number"||v==null?pct(v):v);return td}
function stats(rows){const f=rows.filter(x=>!x.missing&&x.days.length>=N),last=f.map(x=>x.days[N-1]);
return{n:f.length,mean:avg(last),win:f.length?f.filter(x=>x.days[N-1]>0).length/f.length*100:null,hi:avg(f.map(x=>x.hi)),lo:avg(f.map(x=>x.lo)),take:f.filter(x=>x.rule===1).length,stop:f.filter(x=>x.rule===-1).length}}
function head(t,cols){const tr=el("tr");cols.forEach((c,i)=>tr.append(el("th",i===0?"l":"",c)));const th=el("thead");th.append(tr);t.replaceChildren(th);const b=el("tbody");t.append(b);return b}
function statRow(b,label,s){const tr=el("tr");tr.append(el("td","l",label),el("td","",String(s.n)),cell(s.mean),el("td","",s.win==null?"-":s.win.toFixed(0)+"%"),cell(s.hi),cell(s.lo),
el("td","",s.n?`${s.take} (${(s.take/s.n*100).toFixed(0)}%)`:"-"),el("td","",s.n?`${s.stop} (${(s.stop/s.n*100).toFixed(0)}%)`:"-"));b.append(tr)}
const statCols=["분류","건수",`${N}일 뒤 평균`,`${N}일 뒤 오른 비율`,"주간 최고 평균","주간 최저 평균",`+${R.take}% 먼저`,`-${R.stop}% 먼저`];
const SHORT={buy:"돌파↓2%",over:"돌파↑2%",near:"직전",long:"세력선",secretUp:"초과시크릿",secretWait:"잠재시크릿",ma20:"20일선",secret:"시크릿"};
const COLOR={buy:"var(--s1)",over:"var(--s2)",near:"var(--s3)",long:"var(--s4)",secretUp:"var(--s5)",secretWait:"var(--s7)",ma20:"var(--s6)",secret:"var(--none)"};
const SVG="http://www.w3.org/2000/svg";function sv(t,a,txt){const e=document.createElementNS(SVG,t);for(const k in a)e.setAttribute(k,a[k]);if(txt!=null)e.textContent=txt;return e}
function niceTicks(lo,hi){const span=hi-lo||1,raw=span/4,mag=Math.pow(10,Math.floor(Math.log10(raw))),step=[1,2,2.5,5,10].map(x=>x*mag).find(x=>span/x<=5);const a=Math.floor(lo/step)*step,b=Math.ceil(hi/step)*step,t=[];for(let v=a;v<=b+step/2;v+=step)t.push(Math.round(v*100)/100);return t}
function pathSeries(rows,k){return ORDER.map(s=>{const g=rows.filter(x=>x.stage===s&&!x.missing&&x.days.length>=k);if(!g.length||!k)return null;
const pts=[0];for(let i=0;i<k;i++)pts.push(avg(g.map(x=>x.days[i])));return{key:s,name:NAMES[s],color:COLOR[s],pts,n:g.length}}).filter(Boolean)}
function lineChart(box,title,cap,series,N,opt={}){box.replaceChildren(el("h3","",title),el("p","cap",cap));
if(!series.length){box.append(el("div","empty","아직 그릴 결과가 없습니다."));return}
if(opt.legend!==false){const lg=el("div","legend");series.forEach(s=>{const sp=el("span"),i=el("i");i.style.background=s.color;sp.append(i,document.createTextNode(`${s.name} (${s.n}건)`));lg.append(sp)});box.append(lg)}
const W=Math.max(320,box.clientWidth-24),narrow=W<560,H=narrow?240:280,m={l:44,r:narrow?100:150,t:10,b:28},iw=W-m.l-m.r,ih=H-m.t-m.b;
const refs=opt.refs||[],all=series.flatMap(s=>s.pts).concat(refs),ticks=niceTicks(Math.min(0,...all),Math.max(0,...all)),y0=ticks[0],y1=ticks[ticks.length-1];
const X=i=>m.l+iw*i/N,Y=v=>m.t+ih*(1-(v-y0)/(y1-y0||1));
const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":title});
ticks.forEach(t=>{svg.append(sv("line",{x1:m.l,x2:m.l+iw,y1:Y(t),y2:Y(t),stroke:t===0?"var(--zero)":"var(--grid)","stroke-width":t===0?1.5:1,"stroke-dasharray":t===0?"4 3":""}));svg.append(sv("text",{x:m.l-6,y:Y(t)+4,"text-anchor":"end"},(t>0?"+":"")+t+"%"))});
for(let i=0;i<=N;i++)svg.append(sv("text",{x:X(i),y:H-8,"text-anchor":"middle"},i?i+"일":"산 날"));
refs.forEach(v=>{svg.append(sv("line",{x1:m.l,x2:m.l+iw,y1:Y(v),y2:Y(v),stroke:v>0?"var(--take)":"var(--stop)","stroke-width":1,"stroke-dasharray":"2 4"}));svg.append(sv("text",{x:m.l+4,y:Y(v)-4},(v>0?"익절선 +":"손절선 ")+v+"%"))});
series.forEach(s=>{svg.append(sv("polyline",{points:s.pts.map((v,i)=>X(i)+","+Y(v)).join(" "),fill:"none",stroke:s.color,"stroke-width":2,"stroke-linejoin":"round","stroke-linecap":"round"}));
s.pts.forEach((v,i)=>{if(i)svg.append(sv("circle",{cx:X(i),cy:Y(v),r:3.5,fill:s.color,stroke:"var(--card)","stroke-width":2}))})});
const ends=series.map(s=>({s,y:Y(s.pts[s.pts.length-1]),x:X(s.pts.length-1)})).sort((a,b)=>a.y-b.y);for(let i=1;i<ends.length;i++)if(ends[i].y-ends[i-1].y<15)ends[i].y=ends[i-1].y+15;
const over=ends.length?ends[ends.length-1].y-(m.t+ih+4):0;if(over>0)ends.forEach(e=>e.y-=over);
ends.forEach(e=>{const v=e.s.pts[e.s.pts.length-1];svg.append(sv("text",{x:e.x+8,y:e.y+4,class:"lab"},(opt.legend===false?"":(narrow?SHORT[e.s.key]:e.s.name)+" ")+pct(v)))});
const cross=sv("line",{y1:m.t,y2:m.t+ih,stroke:"var(--zero)","stroke-width":1,visibility:"hidden"});svg.append(cross);
const hit=sv("rect",{x:m.l,y:m.t,width:iw,height:ih,fill:"transparent"});svg.append(hit);box.append(svg);const tip=el("div","tip");box.append(tip);
const show=ev=>{const r=svg.getBoundingClientRect(),px=(ev.clientX-r.left)*W/r.width,i=Math.max(0,Math.min(N,Math.round((px-m.l)/iw*N)));
const rows=series.filter(s=>s.pts.length>i).map(s=>({s,v:s.pts[i]})).sort((a,b)=>b.v-a.v);if(!rows.length)return;cross.setAttribute("x1",X(i));cross.setAttribute("x2",X(i));cross.setAttribute("visibility","visible");
tip.replaceChildren(el("b","",i?`${i}일째 종가 기준 평균`:"산 날 (0%)"),...rows.map(o=>{const d=el("div"),l=el("span"),c=el("i");c.style.background=o.s.color;l.append(c,document.createTextNode(o.s.name));d.append(l,el("span",cls(o.v),pct(o.v)));return d}));
tip.style.display="block";const bx=box.getBoundingClientRect(),tx=ev.clientX-bx.left;tip.style.left=Math.max(4,Math.min(tx+14,bx.width-tip.offsetWidth-8))+"px";tip.style.top=(ev.clientY-bx.top+14)+"px"};
const hide=()=>{tip.style.display="none";cross.setAttribute("visibility","hidden")};hit.addEventListener("pointermove",show);hit.addEventListener("pointerdown",show);hit.addEventListener("pointerleave",hide)}
function ruleChart(box,rows){box.replaceChildren(el("h3","",`+${R.take}%와 -${R.stop}% 중 먼저 닿은 쪽`),el("p","cap",`종가 기준, ${N}거래일 안에 먼저 닿은 쪽의 비율입니다. 막대에 마우스를 올리거나 누르면 건수가 나옵니다.`));
const groups=ORDER.map(s=>{const g=rows.filter(x=>x.stage===s&&!x.missing&&x.days.length>=N);return g.length?{s,n:g.length,take:g.filter(x=>x.rule===1).length,stop:g.filter(x=>x.rule===-1).length}:null}).filter(Boolean);
if(!groups.length){box.append(el("div","empty","아직 그릴 결과가 없습니다."));return}
const lg=el("div","legend");[["var(--take)",`+${R.take}% 먼저 (익절)`],["var(--none)","둘 다 안 닿음"],["var(--stop)",`-${R.stop}% 먼저 (손절)`]].forEach(([c,t])=>{const sp=el("span"),i=el("i","sq");i.style.background=c;sp.append(i,document.createTextNode(t));lg.append(sp)});box.append(lg);
const W=Math.max(320,box.clientWidth-24),narrow=W<560,lw=narrow?84:120,bh=22,gap=12,H=groups.length*(bh+gap)+4,iw=W-lw-8;
const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":"분류별 익절·손절 먼저 비율"});const tip=el("div","tip");
groups.forEach((g,k)=>{const y=k*(bh+gap)+2,none=g.n-g.take-g.stop,parts=[["take",g.take,"var(--take)",`+${R.take}% 먼저`],["none",none,"var(--none)","둘 다 안 닿음"],["stop",g.stop,"var(--stop)",`-${R.stop}% 먼저`]];
svg.append(sv("text",{x:0,y:y+bh/2+4,class:"lab"},narrow?SHORT[g.s]:NAMES[g.s]));let x=lw;
parts.forEach(([key,c,col,label])=>{if(!c)return;const w=iw*c/g.n;const r=sv("rect",{x:x,y:y,width:Math.max(0,w-2),height:bh,rx:3,fill:col});
const on=ev=>{tip.replaceChildren(el("b","",NAMES[g.s]),el("div","",`${label}: ${c}건 / ${g.n}건 (${(c/g.n*100).toFixed(0)}%)`));tip.style.display="block";const bx=box.getBoundingClientRect();tip.style.left=Math.max(4,Math.min(ev.clientX-bx.left+12,bx.width-tip.offsetWidth-8))+"px";tip.style.top=(ev.clientY-bx.top+12)+"px"};
r.addEventListener("pointermove",on);r.addEventListener("pointerdown",on);r.addEventListener("pointerleave",()=>tip.style.display="none");svg.append(r);
if(w>34)svg.append(sv("text",{x:x+w/2-1,y:y+bh/2+4,"text-anchor":"middle",style:`fill:${key==="none"?"var(--ink)":"#fff"};font-weight:600;pointer-events:none`},(c/g.n*100).toFixed(0)+"%"));x+=w});
});box.append(svg,tip)}
let pick=null;
function hashY(code){let h=0;for(const ch of code)h=(h*31+ch.charCodeAt(0))%997;return h/997}
function dotChart(box,rows,k){const title=k>=N?`종목별 ${N}일 뒤 수익률`:k?`종목별 ${k}일째까지 수익률 (진행 중)`:"종목별 수익률";
box.replaceChildren(el("h3","",title),el("p","cap","점 하나가 종목 하나입니다. 오른쪽일수록 많이 올랐습니다. 점을 누르면 그 종목의 일봉 차트가 아래에 나옵니다."));
const f=rows.filter(x=>!x.missing&&k>0&&x.days.length>=k);if(!f.length){box.append(el("div","empty",k?"그릴 종목이 없습니다.":"아직 다음 거래일이 지나지 않아 그릴 결과가 없습니다."));return}
const lg=el("div","legend");[["var(--take)",`+${R.take}% 먼저 닿음`],["var(--none)",k>=N?"둘 다 안 닿음":"아직 안 닿음"],["var(--stop)",`-${R.stop}% 먼저 닿음`]].forEach(([c,t])=>{const sp=el("span"),i=el("i","sq");i.style.background=c;i.style.borderRadius="50%";sp.append(i,document.createTextNode(t));lg.append(sp)});box.append(lg);
const groups=ORDER.map(s=>({s,g:f.filter(x=>x.stage===s)})).filter(o=>o.g.length);
const W=Math.max(320,box.clientWidth-24),narrow=W<560,lw=narrow?76:130,rh=44,H=groups.length*rh+30,iw=W-lw-12;
const vals=f.map(x=>x.days[k-1]).sort((a,b)=>a-b),q=p=>vals[Math.min(vals.length-1,Math.max(0,Math.round(p*(vals.length-1))))];
let lo=Math.min(-R.stop-1,q(.02)),hi=Math.max(R.take+1,q(.98));const ticks=niceTicks(lo,hi);lo=ticks[0];hi=ticks[ticks.length-1];
const X=v=>lw+iw*(Math.max(lo,Math.min(hi,v))-lo)/(hi-lo);const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":title});const tip=el("div","tip");
ticks.forEach(t=>{svg.append(sv("line",{x1:X(t),x2:X(t),y1:0,y2:H-24,stroke:t===0?"var(--zero)":"var(--grid)","stroke-width":t===0?1.5:1,"stroke-dasharray":t===0?"4 3":""}));svg.append(sv("text",{x:X(t),y:H-8,"text-anchor":"middle"},(t>0?"+":"")+t+"%"))});
[[R.take,"var(--take)"],[-R.stop,"var(--stop)"]].forEach(([v,c])=>svg.append(sv("line",{x1:X(v),x2:X(v),y1:0,y2:H-24,stroke:c,"stroke-width":1,"stroke-dasharray":"2 4"})));
groups.forEach(({s,g},r)=>{const y0=r*rh;if(r)svg.append(sv("line",{x1:0,x2:W,y1:y0,y2:y0,stroke:"var(--grid)"}));
svg.append(sv("text",{x:0,y:y0+rh/2+4,class:"lab"},(narrow?SHORT[s]:NAMES[s])+" "+g.length));
g.forEach(x=>{const v=x.days[k-1],clip=v<lo||v>hi,col=x.rule===1?"var(--take)":x.rule===-1?"var(--stop)":"var(--none)",sel=pick&&pick.code===x.code&&pick.stage===x.stage;
const c=sv("circle",{cx:X(v),cy:y0+9+hashY(x.code)*(rh-18),r:sel?7:5,fill:clip?"var(--card)":col,stroke:sel?"var(--ink)":clip?col:"var(--card)","stroke-width":sel?2.5:clip?2:1.5,style:"cursor:pointer"});
const on=ev=>{tip.replaceChildren(el("b","",x.name),el("div","",NAMES[x.stage]),el("div","",`${k}일째 ${pct(v)} · 최고 ${pct(x.hi)} · 최저 ${pct(x.lo)}`));tip.style.display="block";const bx=box.getBoundingClientRect();tip.style.left=Math.max(4,Math.min(ev.clientX-bx.left+12,bx.width-tip.offsetWidth-8))+"px";tip.style.top=(ev.clientY-bx.top+12)+"px"};
c.addEventListener("pointermove",on);c.addEventListener("pointerleave",()=>tip.style.display="none");
c.addEventListener("click",()=>{pick={code:x.code,stage:x.stage};draw();const pb=$("pick");if(pb.scrollIntoView)pb.scrollIntoView({behavior:"smooth",block:"nearest"})});svg.append(c)})});
box.append(svg,tip);const out=f.filter(x=>x.days[k-1]<lo||x.days[k-1]>hi).length;if(out)box.append(el("p","cap",`속이 빈 점 ${out}개는 범위 밖이라 양 끝에 모아 그렸습니다. 눌러서 실제 값을 보세요.`))}
// ===== 날짜 페이지: 종목 캔들 차트 =====
function candleChart(box,x){
const B=x.bars,at=x.at,n=B.length;box.hidden=false;
const res=x.rule===1?`익절 (${x.ruleDay}일째)`:x.rule===-1?`손절 (${x.ruleDay}일째)`:x.days.length>=N?"둘 다 안 닿음":"진행 중";
box.replaceChildren(el("h3","",`${x.name} · ${NAMES[x.stage]}`),el("p","cap",`목록에 나온 날(${B[at][0]}) 종가 ${Math.round(x.price).toLocaleString("ko-KR")}원에 샀다고 보고, 그 앞 ${at}거래일과 뒤 ${n-1-at}거래일의 일봉입니다. 색이 진한 쪽이 산 뒤입니다.`));
const lg=el("div","legend");[["var(--ink)","산 가격"],["var(--take)",`익절선 +${R.take}%`],["var(--stop)",`손절선 -${R.stop}%`]].forEach(([c,t])=>{const sp=el("span"),i=el("i");i.style.background=c;sp.append(i,document.createTextNode(t));lg.append(sp)});box.append(lg);
const W=Math.max(320,box.clientWidth-24),narrow=W<560,H=narrow?260:320,m={l:narrow?52:62,r:narrow?58:76,t:10,b:28},iw=W-m.l-m.r,ih=H-m.t-m.b;
const buy=x.price,take=buy*(1+R.take/100),stop=buy*(1-R.stop/100);
let lo=Math.min(stop,...B.map(b=>b[3])),hi=Math.max(take,...B.map(b=>b[2]));const pad=(hi-lo)*.06;lo-=pad;hi+=pad;
const bw=iw/n,X=i=>m.l+bw*(i+.5),Y=v=>m.t+ih*(1-(v-lo)/(hi-lo));
const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":`${x.name} 일봉`});
svg.append(sv("rect",{x:m.l+bw*(at+.5),y:m.t,width:Math.max(0,bw*(n-1-at)+bw/2),height:ih,fill:"var(--grid)",opacity:.55}));
const yt=niceTicks(lo,hi).filter(t=>t>=lo&&t<=hi);yt.forEach(t=>{svg.append(sv("line",{x1:m.l,x2:m.l+iw,y1:Y(t),y2:Y(t),stroke:"var(--grid)"}));svg.append(sv("text",{x:m.l-6,y:Y(t)+4,"text-anchor":"end"},Math.round(t).toLocaleString("ko-KR")))});
const step=Math.max(1,Math.ceil(n/(narrow?5:9)));B.forEach((b,i)=>{if(i===at||((i-at)%step===0&&Math.abs(i-at)>=step/2))svg.append(sv("text",{x:X(i),y:H-8,"text-anchor":"middle",style:i===at?"fill:var(--ink);font-weight:700":""},i===at?"산 날":b[0]))});
const refl=[[buy,"var(--ink)","산 가격","6 4"],[take,"var(--take)",`+${R.take}%`,"2 4"],[stop,"var(--stop)",`-${R.stop}%`,"2 4"]].map(([v,c,t,d])=>{svg.append(sv("line",{x1:m.l,x2:m.l+iw,y1:Y(v),y2:Y(v),stroke:c,"stroke-width":1.5,"stroke-dasharray":d}));return{y:Y(v),t}}).sort((a,b)=>a.y-b.y);
for(let i=1;i<refl.length;i++)if(refl[i].y-refl[i-1].y<14)refl[i].y=refl[i-1].y+14;refl.forEach(o=>svg.append(sv("text",{x:m.l+iw+6,y:o.y+4,class:"lab"},o.t)));
B.forEach((b,i)=>{const [d,o,h,l,c]=b,up=c>=o,col=up?"var(--up)":"var(--down)",after=i>at,a=i<at?.4:1;
svg.append(sv("line",{x1:X(i),x2:X(i),y1:Y(h),y2:Y(l),stroke:col,"stroke-width":1.2,opacity:a}));
const y1=Y(Math.max(o,c)),y2=Y(Math.min(o,c));svg.append(sv("rect",{x:X(i)-Math.max(1.5,bw*.32),y:y1,width:Math.max(3,bw*.64),height:Math.max(1.5,y2-y1),rx:1.5,fill:col,opacity:a,stroke:i===at?"var(--ink)":"none","stroke-width":i===at?1.5:0}))});
const cross=sv("line",{y1:m.t,y2:m.t+ih,stroke:"var(--zero)",visibility:"hidden"});svg.append(cross);const hit=sv("rect",{x:m.l,y:m.t,width:iw,height:ih,fill:"transparent"});svg.append(hit);
box.append(svg);const tip=el("div","tip");box.append(tip);
const show=ev=>{const r=svg.getBoundingClientRect(),px=(ev.clientX-r.left)*W/r.width,i=Math.max(0,Math.min(n-1,Math.floor((px-m.l)/bw)));const [d,o,h,l,c]=B[i];cross.setAttribute("x1",X(i));cross.setAttribute("x2",X(i));cross.setAttribute("visibility","visible");
const rel=v=>pct((v/buy-1)*100),row=(a,b,cl)=>{const e=el("div");e.append(el("span","",a),el("span",cl||"",b));return e};
tip.replaceChildren(el("b","",`${d} ${i===at?"(산 날)":i>at?`(${i-at}일째)`:`(${at-i}일 전)`}`),row("시가",Math.round(o).toLocaleString("ko-KR")),row("고가",Math.round(h).toLocaleString("ko-KR")),row("저가",Math.round(l).toLocaleString("ko-KR")),row("종가",Math.round(c).toLocaleString("ko-KR")),...(i>at?[row("산 가격 대비 종가",rel(c),cls((c/buy-1)*100))]:[]));
tip.style.display="block";const bx=box.getBoundingClientRect();tip.style.left=Math.max(4,Math.min(ev.clientX-bx.left+14,bx.width-tip.offsetWidth-8))+"px";tip.style.top=(ev.clientY-bx.top+14)+"px"};
hit.addEventListener("pointermove",show);hit.addEventListener("pointerdown",show);hit.addEventListener("pointerleave",()=>{tip.style.display="none";cross.setAttribute("visibility","hidden")});
const h=el("div","pickhead"),a=el("a","",`네이버 증권에서 ${x.name} 보기 ↗`);a.href="https://finance.naver.com/item/main.naver?code="+x.code;a.target="_blank";a.rel="noopener";
h.append(el("span",x.rule===1?"u":x.rule===-1?"d":"m",res),el("span","",`다음날 시가 ${pct(x.open)} · 주간 최고 ${pct(x.hi)} · 최저 ${pct(x.lo)}`),a);const b=el("button","","닫기");b.onclick=()=>{pick=null;draw()};h.append(b);box.append(h)}
function mkButtons(){$("mk").replaceChildren(...["전체","코스닥","코스피"].map(m=>{const e=el("button","",m);e.setAttribute("aria-pressed",mk===m);e.onclick=()=>{mk=m;draw()};return e}))}
// ===== 중간 점검 화면 =====
const BL=R.buckets;
let sc="";const TC=t=>t==="상승"?"u":t==="하락"?"d":"m";
function refText(x){const r=x.ref;if(!r||!r.n)return"과거 비슷한 종목 없음";return `과거 비슷한 ${r.n}개 → 5일 뒤 ${pct(r.mean)} (오른 ${r.up.toFixed(0)}%)`}
function miniCard(x){const b=el("button","mini"),sel=pick&&pick.code===x.code&&pick.list===x.list;if(sel)b.classList.add("sel");
const top=el("div","mt");top.append(el("span","mn",x.name),el("span",cls(x.now),pct(x.now)));
const tg=el("div","tags");tg.append(el("span","sec",x.sector||"분류 없음"));if(x.flow)tg.append(el("span","tb "+TC(x.trend)+(x.flow.endsWith("전환")?" turn":""),x.flow));
const w=160,h=50,pts=[0,...x.days],lo=Math.min(-R.stop-1,...pts),hi=Math.max(R.take+1,...pts),xx=i=>6+(w-12)*i/R.check,yy=v=>4+(h-8)*(1-(v-lo)/(hi-lo));
const ms=sv("svg",{viewBox:`0 0 ${w} ${h}`,"aria-hidden":"true"});ms.append(sv("line",{x1:0,x2:w,y1:yy(0),y2:yy(0),stroke:"var(--zero)","stroke-dasharray":"3 3"}));
[[R.take,"var(--take)"],[-R.stop,"var(--stop)"]].forEach(([v,c])=>ms.append(sv("line",{x1:0,x2:w,y1:yy(v),y2:yy(v),stroke:c,"stroke-dasharray":"1 3"})));
const c=x.now>=R.take?"var(--take)":x.now<=-R.stop?"var(--stop)":x.now>0?"var(--up)":"var(--down)";
ms.append(sv("polyline",{points:pts.map((v,i)=>xx(i)+","+yy(v)).join(" "),fill:"none",stroke:c,"stroke-width":2,"stroke-linejoin":"round"}));
pts.forEach((v,i)=>{if(i)ms.append(sv("circle",{cx:xx(i),cy:yy(v),r:i===pts.length-1&&x.live?3.5:2.5,fill:i===pts.length-1&&x.live?"var(--card)":c,stroke:c,"stroke-width":1.5}))});
const dn=el("div","dn mid");for(let i=0;i<R.check;i++){const d=el("div");d.append(el("span","dl",`${i+1}일${i===x.days.length-1&&x.live?"(장중)":""}`),el("span",i<x.days.length?cls(x.days[i]):"m",i<x.days.length?pct(x.days[i]).replace("%",""):"-"));dn.append(d)}
const pr=el("div","hl");pr.textContent=`${Math.round(x.price).toLocaleString("ko-KR")} → ${Math.round(x.cur).toLocaleString("ko-KR")}원`;
const fl=el("div","flags");(x.flags||[]).forEach(f=>fl.append(el("span","flag "+f[0],f[1])));
const rf=el("div","ref");rf.append(el("span","",refText(x)));if(x.ref&&x.ref.n)rf.firstChild.className=cls(x.ref.mean);
rf.title=`같은 분류, ${x.t}일째 ${BL[x.bucket]} 구간이던 과거 종목`;b.append(top,tg,ms,dn,pr,fl,rf);b.setAttribute("aria-label",`${x.name} 지금 ${pct(x.now)}, 일봉 차트 열기`);
b.onclick=()=>{pick={code:x.code,list:x.list};draw();const pb=$("pick");if(pb.scrollIntoView)pb.scrollIntoView({behavior:"smooth",block:"start"})};return b}
function heat(){const t=+$("ht").dataset.t||1;$("ht").replaceChildren(...[1,2].map(d=>{const e=el("button","",`${d}일째 기준`);e.setAttribute("aria-pressed",t===d);e.onclick=()=>{$("ht").dataset.t=d;draw()};return e}));
const b=head($("heat"),["분류",...BL.map(x=>`${t}일째 ${x}`)]);const keys=[...ORDER,"all"];
keys.forEach(s=>{const row=R.ref[`${s}|${t}`];if(!row)return;const tr=el("tr");tr.append(el("td","l",s==="all"?"전체":NAMES[s]));
BL.forEach((_,k)=>{const c=row[k],td=el("td","hc");if(!c||!c.n){td.textContent="-";td.className="hc m"}else{const a=Math.min(1,Math.abs(c.mean)/6)*.55;td.style.background=c.mean>0?`rgba(220,60,61,${a})`:`rgba(37,125,224,${a})`;
td.append(el("b","",pct(c.mean)),el("small","",`${c.n}개 · 오른 ${c.up.toFixed(0)}%`))}tr.append(td)});b.append(tr)})}
function draw(){mkButtons();heat();
const rows=R.rows.filter(ok),here=ORDER.filter(s=>rows.some(x=>x.stage===s));if(st!=="전체"&&!here.includes(st))st="전체";
$("st").replaceChildren(...["전체",...here].map(s=>{const e=el("button","",s==="전체"?`전체 ${rows.length}`:`${NAMES[s]} ${rows.filter(x=>x.stage===s).length}`);e.setAttribute("aria-pressed",st===s);e.onclick=()=>{st=s;draw()};return e}));
const byStage=rows.filter(x=>st==="전체"||x.stage===st),secCount={};byStage.forEach(x=>secCount[x.sector]=(secCount[x.sector]||0)+1);
const secs=Object.keys(secCount).sort((a,c)=>(a==="분류 없음")-(c==="분류 없음")||secCount[c]-secCount[a]||a.localeCompare(c,"ko"));if(sc&&!secCount[sc])sc="";
$("sc").replaceChildren(...[["",`모든 업종 ${byStage.length}`],...secs.map(t=>[t,`${t} ${secCount[t]}`])].map(([t,lab])=>{const e=el("button","",lab);e.setAttribute("aria-pressed",sc===t);e.onclick=()=>{sc=t;draw()};return e}));
const shown=byStage.filter(x=>!sc||x.sector===sc);const px=pick&&shown.find(r=>r.code===pick.code&&r.list===pick.list);
if(px){candleChart($("pick"),px)}else{$("pick").hidden=true;$("pick").replaceChildren()}
const box=$("lists");box.replaceChildren();if(!R.lists.length){box.append(el("div","chart empty","지금 1~2거래일째인 목록이 없습니다. 스캐너가 장 마감 뒤 목록을 저장하면 다음 거래일부터 여기에 나옵니다."));return}
R.lists.forEach(L=>{const g=shown.filter(x=>x.list===L.day);const sec=el("section","chart");
sec.append(el("h3","",`${L.day} 목록 · ${L.t}일째${L.live?" (장중)":""} · ${g.length}종목`));
const cnt=(f)=>g.filter(f).length;sec.append(el("p","cap",`지금 익절선 위 ${cnt(x=>x.now>=R.take)} · 오름 ${cnt(x=>x.now>0&&x.now<R.take)} · 내림 ${cnt(x=>x.now<=0&&x.now>-R.stop)} · 손절선 아래 ${cnt(x=>x.now<=-R.stop)} · 지금까지 평균 ${pct(avg(g.map(x=>x.now)))}`));
ORDER.forEach(s=>{const gs=g.filter(x=>x.stage===s);if(!gs.length)return;sec.append(el("h4","",`${NAMES[s]} ${gs.length} · 평균 ${pct(avg(gs.map(x=>x.now)))}`));
// 분류 안에서 업종별로 묶기: 2종목 이상인 업종은 따로, 1종목뿐인 업종은 '그 밖의 업종'으로
const by={};gs.forEach(x=>(by[x.sector]=by[x.sector]||[]).push(x));
const multi=Object.entries(by).filter(([k,v])=>v.length>=2&&k!=="분류 없음").sort((a,c)=>c[1].length-a[1].length||avg(c[1].map(x=>x.now))-avg(a[1].map(x=>x.now)));
const rest=Object.entries(by).filter(([k,v])=>v.length<2||k==="분류 없음").flatMap(([k,v])=>v);
const grp=(title,list)=>{const sub=el("div","sg");const hd=el("h5","",title+" ");hd.append(el("span",cls(avg(list.map(x=>x.now))),`평균 ${pct(avg(list.map(x=>x.now)))}`),el("span","sgn",` · 오름 ${list.filter(x=>x.now>0).length}/${list.length}`));
const grid=el("div","minis");list.sort((a,c)=>c.now-a.now).forEach(x=>grid.append(miniCard(x)));sub.append(hd,grid);sec.append(sub)};
multi.forEach(([k,v])=>grp(`${k} ${v.length}`,v));if(rest.length)grp(multi.length?`그 밖의 업종 ${rest.length}`:`업종별 ${rest.length}`,rest)});box.append(sec)})}
$("sub").textContent=R.updated;draw();
let rw=0;addEventListener("resize",()=>{clearTimeout(rw);rw=setTimeout(draw,200)});
</script></body></html>
'''

if __name__ == "__main__":
    main()
