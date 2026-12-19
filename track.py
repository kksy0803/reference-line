"""기준선 스캐너에 나왔던 종목들이 그 뒤 어떻게 움직였는지 한눈에 보여 줍니다.

- 스캐너가 저장한 history/picks.csv를 읽습니다.
- 최근 기록에 나온 종목만 최신 일봉을 받아 계산합니다 (몇십 초).
- 결과는 GitHub Actions 실행 화면의 Summary에 표로 나오고, 로그에도 찍힙니다.
"""
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests

HISTORY = "history/picks.csv"
RECENT_DAYS = 10              # 최근 몇 거래일 동안 나온 종목을 볼 것인가
TAKE, STOP = 7.0, 3.0         # 종가 매매와 같은 +7% / -3%
NAMES = {"buy": "첫 돌파 2% 이내", "over": "첫 돌파 2% 초과", "near": "돌파 직전", "long": "세력선", "secret": "시크릿"}
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
_local = threading.local()


def session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = "Mozilla/5.0"
    return _local.s


def load(code):
    """최근 일봉 60개 (날짜 → 시가, 고가, 저가, 종가)"""
    for attempt in range(3):
        try:
            res = session().get(CHART_URL, timeout=15, params={
                "symbol": code, "timeframe": "day", "count": 60, "requestType": 0})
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


def outcome(pick, df):
    """기록한 날 종가에 샀다고 봤을 때의 움직임 (%)"""
    day = pd.Timestamp(pick["날짜"])
    if df is None or day not in df.index:
        return None
    i = df.index.get_loc(day)
    c, o, h, l = (df[k].to_numpy() for k in ("Close", "Open", "High", "Low"))
    entry = c[i]
    pc = lambda v: (v / entry - 1) * 100
    after = len(c) - 1 - i
    res = {"보유일": after, "지금": pc(c[-1]), "현재가": c[-1]}
    if after < 1:
        return None                               # 아직 다음 거래일이 없음 → 결과를 알 수 없어 뺌
    res.update(다음날시가=pc(o[i + 1]), 다음날종가=pc(c[i + 1]),
               최고=pc(h[i + 1:].max()), 최저=pc(l[i + 1:].min()))
    res["규칙"] = "진행 중"
    for k in range(i + 1, len(c)):
        if pc(c[k]) >= TAKE:
            res["규칙"] = f"익절 ({k - i}일)"
            break
        if pc(c[k]) <= -STOP:
            res["규칙"] = f"손절 ({k - i}일)"
            break
    return res


def p(v):
    """수익률 표시: 오르면 🔴, 내리면 🔵 (한국 차트 색)"""
    if v is None or pd.isna(v):
        return "-"
    v = round(float(v), 1) + 0.0                   # -0.0% 표시 방지
    mark = "🔴" if v > 0 else "🔵" if v < 0 else "⚪"
    return f"{mark} {v:+.1f}%"


def main():
    if not os.path.exists(HISTORY):
        sys.exit("history/picks.csv가 없습니다. 먼저 '스캐너 갱신'을 장 마감 뒤에 한 번 실행하세요.")
    picks = pd.read_csv(HISTORY, dtype={"코드": str})
    days = sorted(picks["날짜"].unique())[-(RECENT_DAYS + 1):]   # 마지막 날은 아직 결과가 없을 수 있어 하루 더 받음
    picks = picks[picks["날짜"].isin(days)]
    codes = sorted(picks["코드"].unique())
    print(f"최근 {len(days)}거래일, {len(picks)}건, {len(codes)}종목의 주가를 받습니다.", flush=True)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=12) as pool:
        bars = dict(zip(codes, pool.map(load, codes)))
    print(f"주가 받기 {time.time() - t0:.0f}초 (실패 {sum(v is None for v in bars.values())}종목)", flush=True)

    rows, waiting = [], 0
    for r in picks.to_dict("records"):
        res = outcome(r, bars.get(r["코드"]))
        if res:
            rows.append({**r, **res})
        else:
            waiting += 1
    if not rows:
        sys.exit("아직 다음 거래일이 지난 기록이 없습니다. 하루 뒤에 다시 실행하세요.")
    t = pd.DataFrame(rows)
    days = sorted(t["날짜"].unique())[-RECENT_DAYS:]       # 결과가 있는 날만, 최근 RECENT_DAYS일
    t = t[t["날짜"].isin(days)]
    latest = max(df.index[-1] for df in bars.values() if df is not None)

    out = []
    w = out.append
    w(f"# 기준선 종목 결과 ({latest:%Y-%m-%d} 종가 기준)\n")
    w(f"최근 {len(days)}거래일({days[0]} ~ {days[-1]}) 동안 스캐너에 나온 종목을 **그날 종가에 샀다고 보고** 계산했습니다. "
      f"수수료와 세금은 빠져 있습니다.\n")
    if waiting:
        w(f"아직 다음 거래일이 오지 않은 {waiting}건(가장 최근 기록)은 결과를 알 수 없어 뺐습니다.\n")

    # 1) 분류별 한눈에
    w("## 분류별 요약\n")
    w(f"| 분류 | 건수 | 다음날 시가 | 다음날 종가 | 다음날 오른 비율 | 지금까지 | 지금 오른 비율 | +{TAKE:g}% 먼저 | -{STOP:g}% 먼저 | 진행 중 |")
    w("|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|")
    for st, name in NAMES.items():
        g = t[t["분류"] == st]
        if g.empty:
            continue
        g1 = g.dropna(subset=["다음날종가"]) if "다음날종가" in g else g.iloc[0:0]
        up1 = f"{(g1['다음날종가'] > 0).mean() * 100:.0f}%" if len(g1) else "-"
        w(f"| **{name}** | {len(g)} | {p(g1['다음날시가'].mean()) if len(g1) else '-'} | {p(g1['다음날종가'].mean()) if len(g1) else '-'} "
          f"| {up1} | {p(g['지금'].mean())} | {(g['지금'] > 0).mean() * 100:.0f}% "
          f"| {g['규칙'].str.startswith('익절').sum()} | {g['규칙'].str.startswith('손절').sum()} | {(g['규칙'] == '진행 중').sum()} |")

    # 2) 날짜별 한눈에
    w("\n## 날짜별 요약\n")
    w("| 기록한 날 | 종목 수 | 다음날 종가 평균 | 지금까지 평균 | 가장 좋은 종목 | 가장 나쁜 종목 |")
    w("|---|--:|--:|--:|---|---|")
    for day in reversed(days):
        g = t[t["날짜"] == day]
        if g.empty:
            continue
        best, worst = g.loc[g["지금"].idxmax()], g.loc[g["지금"].idxmin()]
        d1 = g["다음날종가"].mean() if "다음날종가" in g else None
        w(f"| {day} | {g['코드'].nunique()} | {p(d1)} | {p(g['지금'].mean())} "
          f"| {best['종목']} {p(best['지금'])} | {worst['종목']} {p(worst['지금'])} |")

    # 3) 종목별 현황
    w("\n## 종목별 현황 (최근 기록부터)\n")
    w("| 기록한 날 | 종목 | 분류 | 산 가격 | 지금 | 다음날 | 최고 | 최저 | +7 / -3 |")
    w("|---|---|---|--:|--:|--:|--:|--:|---|")
    for r in t.sort_values(["날짜", "지금"], ascending=[False, False]).to_dict("records"):
        link = f"[{r['종목']}](https://finance.naver.com/item/main.naver?code={r['코드']})"
        w(f"| {r['날짜'][5:]} | {link} | {NAMES.get(r['분류'], r['분류'])} | {r['종가']:,.0f} | {p(r['지금'])} "
          f"| {p(r.get('다음날종가'))} | {p(r.get('최고'))} | {p(r.get('최저'))} | {r['규칙']} |")
    w("\n지난 움직임을 보여 줄 뿐, 앞으로의 수익을 뜻하지 않습니다.")

    text = "\n".join(out)
    print(text)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    t.to_csv("track_result.csv", index=False, encoding="utf-8-sig")


if __name__ == "__main__":
    main()
