"""스캐너가 저장한 날짜별 목록(history/날짜.csv)을 일주일 뒤에 확인합니다.

- 5거래일이 지난 목록만 종목별 결과를 계산해 Summary에 보여 줍니다.
- 결과를 보여 준 목록은 history/done.txt에 적어 두고 다시 보여 주지 않습니다. (목록 파일은 스캐너가 1년 뒤 지움)
- 아직 5거래일이 안 된 목록은 그대로 두고 다음에 다시 봅니다.
"""
import glob
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests

DONE = "history/done.txt"     # 결과를 이미 보여 준 목록 날짜
WAIT_DAYS = 5                 # 기록한 날 뒤로 몇 거래일이 지나면 결과를 볼 것인가 (일주일)
TAKE, STOP = 7.0, 3.0         # 종가 매매와 같은 +7% / -3%
NAMES = {"buy": "첫 돌파 2% 이내", "over": "첫 돌파 2% 초과", "near": "돌파 직전", "long": "세력선", "secret": "시크릿", "ma20": "20일선 돌파"}
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
_local = threading.local()


def session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = "Mozilla/5.0"
    return _local.s


def load(code):
    """최근 일봉 60개"""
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
            df = df[df["Open"] > 0]
            now = pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None)
            if now.hour < 16:                        # 장중이면 아직 정해지지 않은 오늘 봉은 뺌
                df = df[df.index < now.normalize()]
            return df
        except Exception:
            time.sleep(1 + attempt)
    return None


def week_result(day, row, df):
    """기록한 날 종가에 샀다고 봤을 때, 그 뒤 5거래일 동안의 움직임 (%)"""
    if df is None or day not in df.index:
        return None
    i = df.index.get_loc(day)
    if len(df) - 1 - i < WAIT_DAYS:
        return None
    c, o, h, l = (df[k].to_numpy() for k in ("Close", "Open", "High", "Low"))
    entry = c[i]
    pc = lambda v: (v / entry - 1) * 100
    res = {"다음날시가": pc(o[i + 1])}
    for k in range(1, WAIT_DAYS + 1):
        res[f"{k}일"] = pc(c[i + k])
    res["최고"] = pc(h[i + 1:i + WAIT_DAYS + 1].max())
    res["최저"] = pc(l[i + 1:i + WAIT_DAYS + 1].min())
    res["규칙"] = "둘 다 안 닿음"
    for k in range(1, WAIT_DAYS + 1):
        if pc(c[i + k]) >= TAKE:
            res["규칙"] = f"익절 ({k}일째)"
            break
        if pc(c[i + k]) <= -STOP:
            res["규칙"] = f"손절 ({k}일째)"
            break
    return res


def p(v):
    """수익률 표시: 오르면 🔴, 내리면 🔵 (한국 차트 색)"""
    if v is None or pd.isna(v):
        return "-"
    v = round(float(v), 1) + 0.0
    mark = "🔴" if v > 0 else "🔵" if v < 0 else "⚪"
    return f"{mark} {v:+.1f}%"


def main():
    files = sorted(glob.glob("history/*.csv"))
    files = [f for f in files if re.fullmatch(r"\d{4}-\d{2}-\d{2}", os.path.basename(f)[:-4])]
    done_before = set(open(DONE, encoding="utf-8").read().split()) if os.path.exists(DONE) else set()
    files = [f for f in files if os.path.basename(f)[:-4] not in done_before]
    out = []
    w = out.append
    if not files:
        w("# 결과 추적\n\n새로 확인할 목록이 없습니다. 스캐너 갱신이 장 마감 뒤에 돌면 그날 목록이 저장됩니다.")
        return finish(out, [])

    lists = {os.path.basename(f)[:-4]: pd.read_csv(f, dtype={"code": str}) for f in files}
    codes = sorted({c for t in lists.values() for c in t["code"]})
    print(f"목록 {len(lists)}개, {len(codes)}종목의 주가를 받습니다.", flush=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=12) as pool:
        bars = dict(zip(codes, pool.map(load, codes)))
    print(f"주가 받기 {time.time() - t0:.0f}초 (실패 {sum(v is None for v in bars.values())}종목)", flush=True)
    calendar = max((df.index for df in bars.values() if df is not None), key=len, default=pd.DatetimeIndex([]))

    done, waiting = {}, {}
    for day, t in lists.items():
        passed = int((calendar > pd.Timestamp(day)).sum())   # 기록한 날 뒤로 지난 거래일 수
        if passed < WAIT_DAYS:
            waiting[day] = passed
            continue
        rows = []
        for r in t.to_dict("records"):
            res = week_result(pd.Timestamp(day), r, bars.get(r["code"]))
            rows.append({**r, **(res or {"규칙": "주가 없음"})})
        done[day] = pd.DataFrame(rows)

    w("# 결과 추적 (기록 일주일 뒤)\n")
    w(f"스캐너에 나온 날 **종가에 샀다고 보고**, 그 뒤 {WAIT_DAYS}거래일 동안의 움직임입니다. 수수료와 세금은 빠져 있습니다.\n")
    if waiting:
        w("**기다리는 목록**: " + ", ".join(f"{d} ({n}/{WAIT_DAYS}일 지남)" for d, n in sorted(waiting.items())) + "\n")
    if not done:
        w(f"이번에는 {WAIT_DAYS}거래일이 지난 새 목록이 없습니다.")
        return finish(out, [])

    for day, t in sorted(done.items()):
        ok = t.dropna(subset=["5일"]) if "5일" in t else t.iloc[0:0]
        w(f"\n## {day} 목록 ({len(t)}건)\n")
        if len(ok):
            w("| 분류 | 건수 | 5일 뒤 평균 | 5일 뒤 오른 비율 | 주간 최고 평균 | +7% 먼저 | -3% 먼저 |")
            w("|---|--:|--:|--:|--:|--:|--:|")
            for st, name in NAMES.items():
                g = ok[ok["stage"] == st]
                if len(g):
                    w(f"| {name} | {len(g)} | {p(g['5일'].mean())} | {(g['5일'] > 0).mean() * 100:.0f}% | {p(g['최고'].mean())} "
                      f"| {g['규칙'].str.startswith('익절').sum()} | {g['규칙'].str.startswith('손절').sum()} |")
        w("\n| 종목 | 분류 | 산 가격 | 다음날 시가 | 1일 | 2일 | 3일 | 4일 | 5일 | 주간 최고 | 주간 최저 | +7 / -3 |")
        w("|---|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|---|")
        order = t.assign(_s=t.get("5일", pd.Series(dtype=float)).fillna(-999)).sort_values(["stage", "_s"], ascending=[True, False])
        for r in order.to_dict("records"):
            link = f"[{r['name']}](https://finance.naver.com/item/main.naver?code={r['code']})"
            cells = " | ".join(p(r.get(f"{k}일")) for k in range(1, WAIT_DAYS + 1))
            w(f"| {link} | {NAMES.get(r['stage'], r['stage'])} | {r['price']:,.0f} | {p(r.get('다음날시가'))} | {cells} "
              f"| {p(r.get('최고'))} | {p(r.get('최저'))} | {r['규칙']} |")

    removed = sorted(done)
    with open(DONE, "a", encoding="utf-8") as fh:            # 다시 보여 주지 않도록 표시
        fh.write("".join(f"{d}\n" for d in removed))
    w(f"\n결과를 확인한 목록: {', '.join(removed)} (목록 파일은 남겨 두고, 다음부터는 다시 보여 주지 않습니다)")
    w("\n지난 움직임을 보여 줄 뿐, 앞으로의 수익을 뜻하지 않습니다.")
    all_rows = pd.concat([t.assign(기록일=d) for d, t in done.items()], ignore_index=True)
    all_rows.to_csv("track_result.csv", index=False, encoding="utf-8-sig")
    return finish(out, removed)


def finish(out, removed):
    text = "\n".join(out)
    print(text)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return removed


if __name__ == "__main__":
    main()
