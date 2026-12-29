"""스캐너가 저장한 날짜별 목록(history/날짜.csv)의 결과를 확인합니다.

- 결과 추적 사이트(track/ 폴더 → 사이트 주소 /track/)를 만듭니다.
  첫 화면: 분류별 성적 차트와 최근 한 달 날짜 목록 / 날짜 화면: 종목별 점 차트, 누르면 그 종목 일봉 차트
- 날짜 화면은 한 달(KEEP_DAYS)이 지나면 지웁니다. 목록 파일(history)은 스캐너가 1년 뒤 지웁니다.
- 5거래일이 새로 지난 목록은 Actions Summary에도 표로 남기고 history/done.txt에 적어 둡니다.
"""
import glob
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

DONE = "history/done.txt"     # 결과를 이미 보여 준 목록 날짜
WAIT_DAYS = 5                 # 기록한 날 뒤로 몇 거래일이 지나면 결과를 볼 것인가 (일주일)
TAKE, STOP = 7.0, 3.0         # 종가 매매와 같은 +7% / -3%
SITE = "track"                # 결과 추적 사이트 파일을 두는 폴더 (사이트 주소 /track/)
KEEP_DAYS = 31                # 날짜 화면을 며칠 동안 남길 것인가 (한 달)
BEFORE = 40                   # 종목 차트에 산 날 앞으로 몇 거래일을 보여 줄 것인가 (앞 20일·최근 20일 추세가 다 보이게)
# 추세: 스캐너(scan.py)와 같은 규칙. 목록에 나온 날까지의 일봉만으로 판단합니다.
TREND_DAYS = 20      # 추세: 최근 며칠 안의 몸통 고점·저점(꼬리 제외)으로 볼 것인가 (이전 추세는 그 앞 같은 길이)
PIVOT = 2            # 추세: 앞뒤 며칠보다 높으면 고점, 낮으면 저점으로 볼 것인가
FLAT = 0.5           # 추세: 두 고점(저점) 차이가 이 % 이내면 수평으로 보고 '변동'으로 판단

NAMES = {"buy": "첫 돌파 2% 이내", "over": "첫 돌파 2% 초과", "near": "돌파 직전", "long": "세력선", "secretUp": "초과시크릿", "secretWait": "잠재시크릿", "ma20": "20일선 돌파", "secret": "시크릿(구분 전)"}
CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
_local = threading.local()


def session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = "Mozilla/5.0"
    return _local.s


def load(code):
    """최근 일봉 120개 (한 달 전 목록도 산 날 앞 40거래일 추세를 볼 수 있게)"""
    for attempt in range(3):
        try:
            res = session().get(CHART_URL, timeout=15, params={
                "symbol": code, "timeframe": "day", "count": 120, "requestType": 0})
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
    t, _ = trend_on(df, i)
    res["추세흐름"] = t.get("flow", "")
    res["추세"] = t.get("trend", "")
    res["마지막고가"] = pc(h[i + WAIT_DAYS])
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



def num(v):
    return None if v is None or pd.isna(v) else round(float(v), 2)


# ===== 추세 판단 =====
# 캔들 몸통(꼬리 제외)의 고점끼리 이은 선과 저점끼리 이은 선이 둘 다 오르면 상승, 둘 다 내리면 하락, 서로 다르면 변동
def swing_points(h, l, start, end):
    """start~end 안의 고점·저점 위치. 앞뒤 PIVOT일 중 가장 높은(낮은) 날. 마지막 며칠은 앞쪽만 비교."""
    highs, lows = [], []
    for i in range(max(start, PIVOT), end + 1):
        left, right = slice(i - PIVOT, i), slice(i + 1, min(len(h), i + PIVOT + 1))
        if h[i] > h[left].max() and (right.start >= right.stop or h[i] >= h[right].max()):
            highs.append(i)
        if l[i] < l[left].min() and (right.start >= right.stop or l[i] <= l[right].min()):
            lows.append(i)
    return highs, lows

def two_points(found, values, start, end, pick):
    """마지막 두 고점(저점). 하나 이하로만 나오면 구간 앞쪽 절반과 뒤쪽 절반의 가장 높은(낮은) 날."""
    if len(found) >= 2:
        return found[-2], found[-1]
    mid = (start + end) // 2
    a, b = values[start:mid + 1], values[mid + 1:end + 1]
    return start + int(pick(a)), mid + 1 + int(pick(b))

def direction(values, i, j):
    change = (values[j] / values[i] - 1) * 100
    return 1 if change > FLAT else -1 if change < -FLAT else 0

def trend_at(h, l, end):
    start = end - TREND_DAYS + 1
    highs, lows = swing_points(h, l, start, end)
    hi = two_points(highs, h, start, end, lambda v: v.argmax())
    lo = two_points(lows, l, start, end, lambda v: v.argmin())
    dh, dl = direction(h, *hi), direction(l, *lo)
    label = "상승" if dh > 0 and dl > 0 else "하락" if dh < 0 and dl < 0 else "변동"
    return label, (hi, dh), (lo, dl)

# 앞 20일(21~40거래일 전) → 최근 20일 추세의 9가지 흐름
FLOW = {("하락", "상승"): "상승 전환", ("상승", "상승"): "상승 지속", ("변동", "상승"): "변동 후 상승",
        ("상승", "하락"): "하락 전환", ("하락", "하락"): "하락 지속", ("변동", "하락"): "변동 후 하락",
        ("상승", "변동"): "상승 후 변동", ("하락", "변동"): "하락 후 변동", ("변동", "변동"): "변동 지속"}

def trend_on(df, i):
    """i번째 날(목록에 나온 날)까지만 보고 앞 20일 → 최근 20일 추세. 선 위치는 일봉 번호 그대로."""
    o, c = df["Open"].to_numpy()[:i + 1], df["Close"].to_numpy()[:i + 1]
    h, l = np.maximum(o, c), np.minimum(o, c)        # 꼬리는 빼고 캔들 몸통의 위끝·아래끝
    if i < TREND_DAYS + PIVOT:
        return {}, {}
    now_label, hi, lo = trend_at(h, l, i)
    lines, before = {"hi": (hi, h), "lo": (lo, l)}, ""
    if i - TREND_DAYS >= TREND_DAYS + PIVOT:
        before, bhi, blo = trend_at(h, l, i - TREND_DAYS)
        lines.update({"bhi": (bhi, h), "blo": (blo, l)})
    lines = {k: [[int(a), round(float(v[a]), 2)] for a in pts] + [d] for k, ((pts, d), v) in lines.items()}
    return {"trend": now_label, "trendBefore": before, "flow": FLOW.get((before, now_label), now_label)}, lines


# ===== 업종 (네이버 증권 업종, scan.py와 같은 방법) =====
def walk(obj):
    """JSON 안의 모든 사전(dict)을 차례로 꺼냄 (응답 모양이 바뀌어도 읽을 수 있게)."""
    if isinstance(obj, dict):
        yield obj
        obj = list(obj.values())
    if isinstance(obj, list):
        for x in obj:
            yield from walk(x)

ID_KEYS = ("no", "industryCode", "upjongCode", "groupNo", "code", "id")
NAME_KEYS = ("name", "industryName", "upjongName", "groupName", "korName")
API = "https://m.stock.naver.com/api/stocks/industry"
JSON_HEAD = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

def naver_industry(want):
    """네이버 증권 업종 목록 → 업종마다 속한 종목. {종목코드: 업종 이름} (want: 찾을 종목코드 모음)
    2026년 11월 네이버 증권 개편으로 예전 페이지(finance.naver.com/sise/sise_group)는 새 사이트로 넘어가므로
    새 사이트 화면이 쓰는 JSON(m.stock.naver.com/api/stocks/industry)을 읽습니다."""
    groups = {}
    for page in range(1, 6):                         # 업종 목록도 100개씩 나뉘어 있으므로 끝까지 넘김
        res = requests.get(API, params={"page": page, "pageSize": 100}, headers=JSON_HEAD, timeout=15)
        if page == 1:
            print(f"  네이버 업종 목록: HTTP {res.status_code}, {len(res.content):,}바이트, 앞부분 {res.text[:150]!r}")
        res.raise_for_status()
        before = len(groups)
        for d in walk(res.json()):
            no = next((str(d[k]) for k in ID_KEYS if str(d.get(k, "")).isdigit()), None)
            name = next((d[k].strip() for k in NAME_KEYS if isinstance(d.get(k), str) and d[k].strip()), None)
            if no and name and not re.fullmatch(r"\d{6}", no):      # 6자리면 종목코드이므로 제외
                groups.setdefault(no, name)
        if len(groups) == before:
            break
    def members(no):
        seen = set()
        for page in range(1, 31):                    # 100종목씩, 새 종목이 안 나올 때까지
            for attempt in range(3):
                try:
                    r = requests.get(f"{API}/{no}", params={"page": page, "pageSize": 100}, headers=JSON_HEAD, timeout=15)
                    r.raise_for_status()
                    break
                except Exception:
                    time.sleep(1 + attempt)
            else:
                return no, seen & want
            got = (set(re.findall(r'"\w*[cC]ode"\s*:\s*"(\d{6})"', r.text))      # itemCode 같은 '코드' 필드
                   or set(re.findall(r'"(\d{6})"', r.text)))                      # 없으면 6자리 문자열 전부
            if not got - seen:                       # 새 종목코드가 더 안 나오면 끝
                break
            seen |= got
        return no, seen & want
    found = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for no, codes in pool.map(members, groups):
            for code in codes:
                found.setdefault(code, groups[no])
    if not found:
        print("  업종별 종목을 찾지 못했습니다. 업종 수:", len(groups))
    return found, len(groups)


def track_one(day, df):
    """결과 추적 사이트용: 지금까지 지난 날만큼의 결과와 차트용 일봉"""
    if df is None or day not in df.index:
        return None
    i = df.index.get_loc(day)
    n = min(len(df) - 1 - i, WAIT_DAYS)
    c, o, h, l = (df[k].to_numpy() for k in ("Close", "Open", "High", "Low"))
    entry = c[i]
    pc = lambda v: num((v / entry - 1) * 100)
    days = [pc(c[i + k]) for k in range(1, n + 1)]
    rule, rule_day = 0, 0
    for k, r in enumerate(days, 1):
        if r >= TAKE:
            rule, rule_day = 1, k
            break
        if r <= -STOP:
            rule, rule_day = -1, k
            break
    s = max(0, i - BEFORE)
    trend, tl = trend_on(df, i)
    won = lambda v: int(round(float(v)))
    bars = [[d.strftime("%m/%d"), won(o[j]), won(h[j]), won(l[j]), won(c[j])] for j, d in enumerate(df.index[s:i + n + 1], s)]
    return {"price": float(entry), "open": pc(o[i + 1]) if n else None, "days": days,
            "highs": [pc(h[i + k]) for k in range(1, n + 1)],          # 날마다 고가 (산 가격 대비 %)
            "hi": pc(h[i + 1:i + n + 1].max()) if n else None, "lo": pc(l[i + 1:i + n + 1].min()) if n else None,
            "rule": rule, "ruleDay": rule_day, "bars": bars, "at": i - s, **trend,
            "tl": {k: [[a - s, v] for a, v in pts[:2]] + [pts[2]] for k, pts in tl.items()}}


def page(title, body, data):
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    return (f"<!--v:{VERSION}-->\n" + PAGE.replace("__TITLE__", title).replace("__BODY__", body)
            .replace("const R=__DATA__", "const R=" + text))


def build_site(lists, bars, calendar):
    """track/index.html 과 track/날짜.html 을 만들고, 한 달 지난 날짜 화면은 지웁니다."""
    os.makedirs(SITE, exist_ok=True)
    now = pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None)
    cutoff = (now.normalize() - pd.Timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    keep = {d: t for d, t in lists.items() if d >= cutoff}
    for path in glob.glob(f"{SITE}/*.html"):                 # 한 달 지난 날짜 화면 지우기
        name = os.path.basename(path)[:-5]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name) and name not in keep:
            os.remove(path)
            print(f"한 달 지난 결과 화면 삭제: {path}")
    updated = f"{now:%Y-%m-%d %H:%M} 갱신" + (" · 장중이라 오늘 봉은 빼고 계산" if now.hour < 16 else "")
    meta, done_rows = [], []
    for day, t in sorted(keep.items(), reverse=True):
        passed = min(int((calendar > pd.Timestamp(day)).sum()), WAIT_DAYS)
        rows = []
        for r in t.to_dict("records"):
            code = str(r["code"]).zfill(6)
            res = track_one(pd.Timestamp(day), bars.get(code))
            rows.append({"stage": r["stage"], "code": code, "name": r["name"], "market": r.get("market") or "",
                         "price": float(r["price"]), **(res or {"missing": True})})   # 결과가 있으면 산 가격은 그날 일봉 종가
        info = {"day": day, "passed": passed, "count": len(rows)}
        for mk in ("전체", "코스닥", "코스피"):
            g = [x for x in rows if not x.get("missing") and passed and len(x["days"]) >= passed and (mk == "전체" or x["market"] == mk)]
            v = [x["days"][passed - 1] for x in g]
            info[mk] = {"n": len(g), "mean": num(sum(v) / len(v)) if v else None,
                        "take": sum(x["rule"] == 1 for x in g), "stop": sum(x["rule"] == -1 for x in g)}
        meta.append(info)
        if passed >= WAIT_DAYS:
            done_rows += [{k: x.get(k) for k in ("stage", "market", "days", "rule", "hi", "lo", "missing", "trend", "flow", "highs")} for x in rows]
        path = f"{SITE}/{day}.html"
        if passed >= WAIT_DAYS and os.path.exists(path):          # 완료된 목록은 결과가 더 바뀌지 않으므로 다시 쓰지 않음
            with open(path, encoding="utf-8") as fh:
                if fh.readline().strip() == f"<!--v:{VERSION}-->":
                    continue
        stamp = updated if passed < WAIT_DAYS else f"{day} 목록 · {WAIT_DAYS}거래일 완료"
        data = {"mode": "day", "day": day, "passed": passed, "days": WAIT_DAYS, "take": TAKE, "stop": STOP, "trendDays": TREND_DAYS, "rows": rows, "updated": stamp}
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(page(f"{day} 결과 · 결과 추적", body_day.replace("__DAY__", day), data))
    data = {"mode": "index", "days": WAIT_DAYS, "take": TAKE, "stop": STOP, "lists": meta, "rows": done_rows, "updated": updated}
    with open(f"{SITE}/index.html", "w", encoding="utf-8") as fh:
        fh.write(page("결과 추적 · 기준선 스캐너", body_index.replace("__N__", str(WAIT_DAYS)), data))
    print(f"결과 추적 사이트: 날짜 화면 {len(keep)}개 ({SITE}/)")


def split_secret(lists, bars):
    """예전 목록의 '시크릿'을 목록에 나온 날 종가와 전일 종가로 나눔: 넘었으면 초과시크릿, 아니면 잠재시크릿"""
    for d, t in lists.items():
        day = pd.Timestamp(d)
        for idx in t.index[t["stage"] == "secret"]:
            df = bars.get(str(t.at[idx, "code"]).zfill(6))
            if df is None or day not in df.index or df.index.get_loc(day) < 1:
                continue                                      # 주가가 없으면 '시크릿(구분 전)'으로 남김
            i = df.index.get_loc(day)
            c = df["Close"].to_numpy()
            t.at[idx, "stage"] = "secretUp" if c[i] > c[i - 1] else "secretWait"


def main():
    files = sorted(glob.glob("history/*.csv"))
    files = [f for f in files if re.fullmatch(r"\d{4}-\d{2}-\d{2}", os.path.basename(f)[:-4])]
    done_before = set(open(DONE, encoding="utf-8").read().split()) if os.path.exists(DONE) else set()
    cutoff = (pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None).normalize() - pd.Timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    todo = [os.path.basename(f)[:-4] for f in files if os.path.basename(f)[:-4] not in done_before]
    need = sorted({os.path.basename(f)[:-4] for f in files if os.path.basename(f)[:-4] >= cutoff} | set(todo))
    lists = {d: pd.read_csv(f"history/{d}.csv", dtype={"code": str}) for d in need}
    codes = sorted({str(c).zfill(6) for t in lists.values() for c in t["code"]})
    print(f"목록 {len(lists)}개, {len(codes)}종목의 주가를 받습니다.", flush=True)
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=12) as pool:
        bars = dict(zip(codes, pool.map(load, codes)))
    print(f"주가 받기 {time.time() - t0:.0f}초 (실패 {sum(v is None for v in bars.values())}종목)", flush=True)
    calendar = max((df.index for df in bars.values() if df is not None), key=len, default=pd.DatetimeIndex([]))
    split_secret(lists, bars)
    build_site(lists, bars, calendar)
    return summary({d: lists[d] for d in todo}, bars, calendar)


def summary(lists, bars, calendar):
    """5거래일이 새로 지난 목록을 Actions Summary에 표로 남기고 done.txt에 적습니다."""
    out = []
    w = out.append
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        w(f"**차트로 보기**: https://{owner}.github.io/{name}/{SITE}/ (다음 스캐너 갱신 뒤 반영)\n")
    if not lists:
        w("# 결과 추적\n\n새로 확인할 목록이 없습니다. 스캐너 갱신이 장 마감 뒤에 돌면 그날 목록이 저장됩니다.")
        return finish(out, [])

    done, waiting = {}, {}
    for day, t in lists.items():
        passed = int((calendar > pd.Timestamp(day)).sum())   # 기록한 날 뒤로 지난 거래일 수
        if passed < WAIT_DAYS:
            waiting[day] = passed
            continue
        rows = []
        for r in t.to_dict("records"):
            res = week_result(pd.Timestamp(day), r, bars.get(str(r["code"]).zfill(6)))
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
            if "추세" in ok and ok["추세"].astype(bool).any():
                w(f"\n| 추세 (최근 20일) | 건수 | {WAIT_DAYS}일째 고가 평균 | 고가가 산 가격보다 높음 | {WAIT_DAYS}일째 종가 평균 | 주간 최고 평균 | +7% 먼저 | -3% 먼저 |")
                w("|---|--:|--:|--:|--:|--:|--:|--:|")
                for tn in ("상승", "변동", "하락"):
                    g = ok[ok["추세"] == tn]
                    if len(g):
                        w(f"| {tn} | {len(g)} | {p(g['마지막고가'].mean())} | {(g['마지막고가'] > 0).mean() * 100:.0f}% | {p(g['5일'].mean())} "
                          f"| {p(g['최고'].mean())} | {g['규칙'].str.startswith('익절').sum()} | {g['규칙'].str.startswith('손절').sum()} |")
            if "추세흐름" in ok and ok["추세흐름"].astype(bool).any():
                w("\n| 추세 흐름 | 건수 | 5일 뒤 평균 | 5일 뒤 오른 비율 | 주간 최고 평균 | +7% 먼저 | -3% 먼저 |")
                w("|---|--:|--:|--:|--:|--:|--:|")
                for fl in ["상승 전환", "변동 후 상승", "상승 지속", "하락 후 변동", "변동 지속", "상승 후 변동", "하락 지속", "변동 후 하락", "하락 전환"]:
                    g = ok[ok["추세흐름"] == fl]
                    if len(g):
                        w(f"| {fl} | {len(g)} | {p(g['5일'].mean())} | {(g['5일'] > 0).mean() * 100:.0f}% | {p(g['최고'].mean())} "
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


PAGE = r'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>__TITLE__</title>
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
.mf{min-height:20px;margin:2px 0}.tb{display:inline-block;padding:0 5px;border-radius:4px;border:1px solid currentColor;font-size:11px;font-weight:700;line-height:17px}.tb.u{color:var(--take)}.tb.d{color:var(--stop)}.tb.m{color:var(--sub)}.tb.turn.u{background:var(--take);border-color:var(--take);color:var(--card)}.tb.turn.d{background:var(--stop);border-color:var(--stop);color:var(--card)}
</style></head><body>
__BODY__
<script>

const R=__DATA__,N=R.days,TD=R.trendDays||20,$=id=>document.getElementById(id);
const NAMES={buy:"첫 돌파 2% 이내",over:"첫 돌파 2% 초과",near:"돌파 직전",long:"세력선",secretUp:"초과시크릿",secretWait:"잠재시크릿",ma20:"20일선 돌파",secret:"시크릿(구분 전)"};const ORDER=Object.keys(NAMES);
let mk="전체",st="전체",tf="";
const FLOWS=["상승 전환","변동 후 상승","상승 지속","하락 후 변동","변동 지속","상승 후 변동","하락 지속","변동 후 하락","하락 전환","상승","변동","하락"];
const TC=t=>t==="상승"?"u":t==="하락"?"d":"m",flowOf=x=>x.flow||x.trend||"";
const TRENDS=["상승","변동","하락"],TCOL={상승:"var(--take)",변동:"var(--zero)",하락:"var(--stop)"};
function trendBlock(box,tbl,rows,k){// 마지막 날(k일째) 고가와 산 가격 비교, 최근 20일 추세별
const f=rows.filter(x=>!x.missing&&x.trend&&k>0&&x.days.length>=k&&x.highs&&x.highs.length>=k);
const G=TRENDS.map(t=>{const g=f.filter(x=>x.trend===t),h=g.map(x=>x.highs[k-1]),c=g.map(x=>x.days[k-1]);
return{t,n:g.length,hi:avg(h),up:g.length?h.filter(v=>v>0).length/g.length*100:null,close:avg(c),week:avg(g.map(x=>x.hi)),take:g.filter(x=>x.rule===1).length,stop:g.filter(x=>x.rule===-1).length}}).filter(s=>s.n);
const b=head(tbl,["추세 (최근 20일)","건수",`${k}일째 고가 평균`,"고가가 산 가격보다 높음",`${k}일째 종가 평균`,"주간 최고 평균",`+${R.take}% 먼저`,`-${R.stop}% 먼저`]);
G.forEach(s=>{const tr=el("tr");tr.append(el("td","l "+TC(s.t),s.t),el("td","",String(s.n)),cell(s.hi),el("td","",s.up.toFixed(0)+"%"),cell(s.close),cell(s.week),el("td","",`${s.take} (${(s.take/s.n*100).toFixed(0)}%)`),el("td","",`${s.stop} (${(s.stop/s.n*100).toFixed(0)}%)`));b.append(tr)});
box.replaceChildren();if(!G.length){box.append(el("div","empty",k?"추세가 계산된 종목이 없습니다.":"아직 다음 거래일이 지나지 않았습니다."));return}
box.append(el("h3","",`추세별 ${k}일째 고가 (산 가격 대비)`),el("p","cap",`목록에 나온 날 종가에 샀다고 보고, ${k}일째 날의 고가가 산 가격보다 몇 % 높거나 낮았는지의 평균입니다. 막대 옆 괄호는 고가가 산 가격보다 높았던 종목 비율입니다. 추세는 산 날까지 최근 ${TD}거래일의 몸통 고점선·저점선으로 정했습니다.`));
const W=Math.max(300,box.clientWidth-24),lw=64,rw=150,bh=30,gap=14,H=G.length*(bh+gap)+28,iw=W-lw-rw;
const vals=G.map(s=>s.hi),lo=Math.min(0,...vals),hi=Math.max(0,...vals),span=(hi-lo)||1,X=v=>lw+iw*(v-lo)/span;
const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":`추세별 ${k}일째 고가 평균`});
svg.append(sv("line",{x1:X(0),x2:X(0),y1:0,y2:H-22,stroke:"var(--zero)","stroke-width":1.5}));svg.append(sv("text",{x:X(0),y:H-6,"text-anchor":"middle"},"산 가격 0%"));
G.forEach((s,i)=>{const y=i*(bh+gap)+4,x0=X(Math.min(0,s.hi)),x1=X(Math.max(0,s.hi));
svg.append(sv("text",{x:lw-8,y:y+bh/2+5,"text-anchor":"end",class:"lab"},s.t));
const r=sv("rect",{x:x0,y,width:Math.max(2,x1-x0),height:bh,rx:4,fill:TCOL[s.t]});r.append(sv("title",{},`${s.t} ${s.n}종목: ${k}일째 고가 평균 ${pct(s.hi)}, 산 가격보다 높음 ${s.up.toFixed(0)}%`));svg.append(r);
svg.append(sv("text",{x:Math.max(x1,X(0))+8,y:y+bh/2+5,class:"lab"},`${pct(s.hi)} (${s.up.toFixed(0)}%) · ${s.n}종목`))});box.append(svg)}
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
// ===== 날짜 화면: 분류별로 종목 하나하나의 변화 =====
function stageCharts(box,rows,k){box.replaceChildren();box.className="";
const f=rows.filter(x=>!x.missing&&k>0&&x.days.length>=Math.min(k,1));
if(!k||!f.length){const c=el("div","chart");c.append(el("div","empty",k?"그릴 종목이 없습니다.":"아직 다음 거래일이 지나지 않아 그릴 결과가 없습니다."));box.append(c);return}
const vals=f.flatMap(x=>x.days.slice(0,k)).sort((a,b)=>a-b),q=p=>vals[Math.min(vals.length-1,Math.max(0,Math.round(p*(vals.length-1))))];
let lo=Math.min(-R.stop-1,q(.01)),hi=Math.max(R.take+1,q(.99));const tk=niceTicks(lo,hi);lo=tk[0];hi=tk[tk.length-1];
const col=x=>x.rule===1?"var(--take)":x.rule===-1?"var(--stop)":"var(--zero)";
const res=x=>x.rule===1?`익절 ${x.ruleDay}일째`:x.rule===-1?`손절 ${x.ruleDay}일째`:x.days.length>=N?"안 닿음":"진행 중";
ORDER.forEach(s=>{const g=f.filter(x=>x.stage===s);if(!g.length)return;const last=x=>x.days[Math.min(k,x.days.length)-1];g.sort((a,b)=>last(b)-last(a));
const sec=el("section","chart");const mean=avg(g.map(last));
sec.append(el("h3","",`${NAMES[s]} · ${g.length}종목`),el("p","cap",`${k}일째 평균 ${pct(mean)} · 익절 먼저 ${g.filter(x=>x.rule===1).length} · 손절 먼저 ${g.filter(x=>x.rule===-1).length}. 가는 선이 종목 하나, 굵은 선이 평균입니다. 아래 카드를 누르면 그 종목의 일봉 차트가 열립니다.`));
const nt=el("table","nums"),hr=el("tr"),vr=el("tr");hr.append(el("th","l",""));vr.append(el("th","l","평균"));
const wr=el("tr");wr.append(el("th","l","오른 비율"));
for(let i=0;i<N;i++){hr.append(el("th","",`${i+1}일`));const gi=g.filter(x=>x.days.length>i),v=gi.map(x=>x.days[i]);vr.append(cell(i<k&&v.length?avg(v):null));
wr.append(el("td","",i<k&&v.length?(v.filter(z=>z>0).length/v.length*100).toFixed(0)+"%":"-"))}
hr.append(el("th","","주간 최고"),el("th","","주간 최저"));vr.append(cell(avg(g.map(x=>x.hi))),cell(avg(g.map(x=>x.lo))));wr.append(el("td","",""),el("td","",""));
const th=el("thead");th.append(hr);const tb=el("tbody");tb.append(vr,wr);nt.append(th,tb);const nb=el("div","box nbox");nb.append(nt);sec.append(nb);
// 겹쳐 그린 차트
const W=Math.max(320,box.clientWidth-24),H=W<560?200:230,m={l:44,r:62,t:8,b:24},iw=W-m.l-m.r,ih=H-m.t-m.b;
const X=i=>m.l+iw*i/N,Y=v=>m.t+ih*(1-(Math.max(lo,Math.min(hi,v))-lo)/(hi-lo));const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":`${NAMES[s]} 종목별 경로`});
tk.forEach(t=>{svg.append(sv("line",{x1:m.l,x2:m.l+iw,y1:Y(t),y2:Y(t),stroke:t===0?"var(--zero)":"var(--grid)","stroke-width":t===0?1.5:1,"stroke-dasharray":t===0?"4 3":""}));svg.append(sv("text",{x:m.l-6,y:Y(t)+4,"text-anchor":"end"},(t>0?"+":"")+t+"%"))});
[[R.take,"var(--take)"],[-R.stop,"var(--stop)"]].forEach(([v,c])=>svg.append(sv("line",{x1:m.l,x2:m.l+iw,y1:Y(v),y2:Y(v),stroke:c,"stroke-dasharray":"2 4"})));
for(let i=0;i<=N;i++)svg.append(sv("text",{x:X(i),y:H-6,"text-anchor":"middle"},i?i+"일":"산 날"));
g.forEach(x=>{const p=sv("polyline",{points:[0,...x.days.slice(0,k)].map((v,i)=>X(i)+","+Y(v)).join(" "),fill:"none",stroke:col(x),"stroke-width":1.2,opacity:.45,"stroke-linejoin":"round"});p.append(sv("title",{},`${x.name} ${pct(last(x))}`));svg.append(p)});
const ap=[0];for(let i=0;i<k;i++)ap.push(avg(g.filter(x=>x.days.length>i).map(x=>x.days[i])));
svg.append(sv("polyline",{points:ap.map((v,i)=>X(i)+","+Y(v)).join(" "),fill:"none",stroke:"var(--card)","stroke-width":6,"stroke-linejoin":"round"}));
svg.append(sv("polyline",{points:ap.map((v,i)=>X(i)+","+Y(v)).join(" "),fill:"none",stroke:"var(--ink)","stroke-width":3,"stroke-linejoin":"round"}));
ap.forEach((v,i)=>{if(!i)return;svg.append(sv("circle",{cx:X(i),cy:Y(v),r:3.5,fill:"var(--ink)",stroke:"var(--card)","stroke-width":2}));if(i<ap.length-1)svg.append(sv("text",{x:X(i),y:Y(v)-9,"text-anchor":"middle",class:"lab vlab"},pct(v)))});
svg.append(sv("text",{x:X(ap.length-1)+8,y:Y(ap[ap.length-1])+4,class:"lab"},"평균 "+pct(ap[ap.length-1])));sec.append(svg);
// 종목 카드
const grid=el("div","minis");g.forEach(x=>{const b=el("button","mini"),sel=pick&&pick.code===x.code&&pick.stage===x.stage;if(sel)b.classList.add("sel");
const top=el("div","mt");top.append(el("span","mn",x.name),el("span",cls(last(x)),pct(last(x))));
const w=160,h=56,xx=i=>4+(w-8)*i/N,yy=v=>4+(h-8)*(1-(Math.max(lo,Math.min(hi,v))-lo)/(hi-lo));const ms=sv("svg",{viewBox:`0 0 ${w} ${h}`,"aria-hidden":"true"});
ms.append(sv("line",{x1:0,x2:w,y1:yy(0),y2:yy(0),stroke:"var(--zero)","stroke-dasharray":"3 3"}));
[[R.take,"var(--take)"],[-R.stop,"var(--stop)"]].forEach(([v,c])=>ms.append(sv("line",{x1:0,x2:w,y1:yy(v),y2:yy(v),stroke:c,"stroke-dasharray":"1 3"})));
const pts=[0,...x.days.slice(0,k)];ms.append(sv("polyline",{points:pts.map((v,i)=>xx(i)+","+yy(v)).join(" "),fill:"none",stroke:col(x),"stroke-width":2,"stroke-linejoin":"round","stroke-linecap":"round"}));
pts.forEach((v,i)=>{if(i)ms.append(sv("circle",{cx:xx(i),cy:yy(v),r:2.2,fill:col(x)}))});
const dn=el("div","dn");dn.title="날짜별 종가 수익률 (%)";for(let i=0;i<N;i++){const c=el("div");c.append(el("span","dl",`${i+1}일`),el("span",i<x.days.length?cls(x.days[i]):"m",i<x.days.length?pct(x.days[i]).replace("%",""):"-"));dn.append(c)}
const hl=el("div","hl");hl.append(el("span","",`최고 `),el("span",cls(x.hi),pct(x.hi)),el("span","",` · 최저 `),el("span",cls(x.lo),pct(x.lo)));
const fw=el("div","mf");if(flowOf(x)){fw.append(el("span","tb "+TC(x.trend)+(flowOf(x).endsWith("전환")?" turn":""),flowOf(x)))}
b.append(top,fw,ms,dn,hl,el("div","mr "+(x.rule===1?"u":x.rule===-1?"d":"m"),res(x)));b.setAttribute("aria-label",`${x.name} ${pct(last(x))} ${res(x)}, 일봉 차트 열기`);
b.onclick=()=>{pick={code:x.code,stage:x.stage};draw();const pb=$("pick");if(pb.scrollIntoView)pb.scrollIntoView({behavior:"smooth",block:"start"})};grid.append(b)});
sec.append(grid);box.append(sec)});
const miss=rows.filter(x=>x.missing).length;if(miss)box.append(el("p","cap",`주가가 없는 종목 ${miss}개(거래정지·상장폐지 등)는 빠져 있습니다.`))}
// ===== 날짜 페이지: 종목 캔들 차트 =====
function candleChart(box,x){
const B=x.bars,at=x.at,n=B.length;box.hidden=false;
const res=x.rule===1?`익절 (${x.ruleDay}일째)`:x.rule===-1?`손절 (${x.ruleDay}일째)`:x.days.length>=N?"둘 다 안 닿음":"진행 중";
box.replaceChildren(el("h3","",`${x.name} · ${NAMES[x.stage]}`),el("p","cap",`목록에 나온 날(${B[at][0]}) 종가 ${Math.round(x.price).toLocaleString("ko-KR")}원에 샀다고 보고, 그 앞 ${at}거래일과 뒤 ${n-1-at}거래일의 일봉입니다. 색이 진한 쪽이 산 뒤입니다.${flowOf(x)?` 산 날까지의 추세: ${x.trendBefore?x.trendBefore+" → ":""}${x.trend} (${flowOf(x)}). 진한 선이 최근 ${TD}일, 흐린 점선이 앞 ${TD}일의 몸통 고점선·저점선입니다(꼬리 제외).`:""}`));
const lg=el("div","legend");[["var(--ink)","산 가격"],["var(--take)",`익절선 +${R.take}%`],["var(--stop)",`손절선 -${R.stop}%`]].forEach(([c,t])=>{const sp=el("span"),i=el("i");i.style.background=c;sp.append(i,document.createTextNode(t));lg.append(sp)});box.append(lg);
const W=Math.max(320,box.clientWidth-24),narrow=W<560,H=narrow?260:320,m={l:narrow?52:62,r:narrow?58:76,t:10,b:28},iw=W-m.l-m.r,ih=H-m.t-m.b;
const buy=x.price,take=buy*(1+R.take/100),stop=buy*(1-R.stop/100);
let lo=Math.min(stop,...B.map(b=>b[3])),hi=Math.max(take,...B.map(b=>b[2]));const pad=(hi-lo)*.06;lo-=pad;hi+=pad;
const bw=iw/n,X=i=>m.l+bw*(i+.5),Y=v=>m.t+ih*(1-(v-lo)/(hi-lo));
const svg=sv("svg",{viewBox:`0 0 ${W} ${H}`,role:"img","aria-label":`${x.name} 일봉`});
svg.append(sv("rect",{x:m.l+bw*(at+.5),y:m.t,width:Math.max(0,bw*(n-1-at)+bw/2),height:ih,fill:"var(--grid)",opacity:.55}));
if(x.tl&&x.tl.hi){const clip="tc"+x.code+x.stage,cp=sv("clipPath",{id:clip});cp.append(sv("rect",{x:m.l,y:m.t,width:iw,height:ih}));const df=sv("defs",{});df.append(cp);svg.append(df);const g=sv("g",{"clip-path":`url(#${clip})`});
const cut=at-TD+.5;if(x.tl.bhi&&cut>0){g.append(sv("line",{x1:X(cut),x2:X(cut),y1:m.t,y2:m.t+ih,stroke:"var(--sub)","stroke-dasharray":"1 3"}));g.append(sv("text",{x:X(cut)-4,y:m.t+12,"text-anchor":"end",class:"lab"},`앞 ${TD}일`));g.append(sv("text",{x:X(cut)+4,y:m.t+12,class:"lab"},`최근 ${TD}일`))}
[["bhi",1],["blo",1],["hi",0],["lo",0]].forEach(([k,old])=>{const t=x.tl[k];if(!t)return;const[a,b2,d]=t;if(a[0]===b2[0])return;const c=d>0?"var(--take)":d<0?"var(--stop)":"var(--sub)";
g.append(sv("line",{x1:X(a[0]),y1:Y(a[1]),x2:X(b2[0]),y2:Y(b2[1]),stroke:c,"stroke-width":old?1.4:2,"stroke-dasharray":old?"6 3":"",opacity:old?.6:.95}));if(!old){const e=a[1]+(b2[1]-a[1])/(b2[0]-a[0])*(at-a[0]);if(at>b2[0])g.append(sv("line",{x1:X(b2[0]),y1:Y(b2[1]),x2:X(at),y2:Y(e),stroke:c,"stroke-width":1.4,"stroke-dasharray":"3 3"}));[a,b2].forEach(q=>g.append(sv("circle",{cx:X(q[0]),cy:Y(q[1]),r:3,fill:c})))}});svg.append(g)}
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
function drawDay(){mkButtons();const k=Math.min(R.passed,N),rows=R.rows.filter(ok);
$("daywhat").replaceChildren(el("span",R.passed>=N?"tag":"tag ing",R.passed>=N?"완료":`${R.passed}/${N}일 진행 중`),document.createTextNode(R.passed>=N?` ${R.day} 종가에 산 뒤 ${N}거래일이 모두 지났습니다.`:R.passed?` 지금까지 ${R.passed}거래일 지났습니다. 지난 날까지만의 중간 결과입니다.`:" 아직 다음 거래일이 지나지 않았습니다."));
lineChart($("pathDay"),"분류별 평균 수익률 경로",R.passed>=N?"이 목록의 분류별 평균입니다. 산 날 종가를 0%로 둡니다.":`지금까지 지난 ${k}거래일까지만 그렸습니다.`,pathSeries(rows,k),N);
const here=ORDER.filter(s=>rows.some(x=>x.stage===s));if(st!=="전체"&&!here.includes(st))st="전체";
$("st").replaceChildren(...["전체",...here].map(s=>{const e=el("button","",s==="전체"?`전체 ${rows.length}`:`${NAMES[s]} ${rows.filter(x=>x.stage===s).length}`);e.setAttribute("aria-pressed",st===s);e.onclick=()=>{st=s;draw()};return e}));
const byStage=rows.filter(x=>st==="전체"||x.stage===st),fl=FLOWS.filter(t=>byStage.some(x=>flowOf(x)===t));if(tf&&!fl.includes(tf))tf="";
$("tr").replaceChildren(...[["","모든 추세 "+byStage.length],...fl.map(t=>[t,`${t} ${byStage.filter(x=>flowOf(x)===t).length}`])].map(([t,lab])=>{const e=el("button","",lab);e.setAttribute("aria-pressed",tf===t);e.onclick=()=>{tf=t;draw()};return e}));
const shown=byStage.filter(x=>!tf||flowOf(x)===tf);stageCharts($("dots"),shown,k);
const px=pick&&shown.find(r=>r.code===pick.code&&r.stage===pick.stage&&!r.missing);if(px)candleChart($("pick"),px);else{$("pick").hidden=true;$("pick").replaceChildren()}
let b=head($("daysum"),["분류","건수",`지금까지 평균 (${k}일째)`,"오른 비율","주간 최고 평균","주간 최저 평균",`+${R.take}% 먼저`,`-${R.stop}% 먼저`]);
const part=g=>{const f=g.filter(x=>!x.missing&&k>0&&x.days.length>=k),v=f.map(x=>x.days[k-1]);return{n:f.length,mean:avg(v),win:f.length?v.filter(x=>x>0).length/f.length*100:null,hi:avg(f.map(x=>x.hi)),lo:avg(f.map(x=>x.lo)),take:f.filter(x=>x.rule===1).length,stop:f.filter(x=>x.rule===-1).length}};
ORDER.forEach(s=>{const g=rows.filter(x=>x.stage===s);if(g.length)statRow(b,NAMES[s],part(g))});if(rows.length)statRow(b,"전체",part(rows));
trendBlock($("trendDay"),$("trendDayT"),rows,k);
b=head($("dayflow"),["추세 흐름","건수",`지금까지 평균 (${k}일째)`,"오른 비율","주간 최고 평균","주간 최저 평균",`+${R.take}% 먼저`,`-${R.stop}% 먼저`]);
FLOWS.forEach(t=>{const g=rows.filter(x=>flowOf(x)===t);if(g.length)statRow(b,t,part(g))});
b=head($("rows"),["종목","분류","추세 흐름","산 가격","다음날 시가",...Array.from({length:N},(_,i)=>`${i+1}일`),"주간 최고","주간 최저",`+${R.take} / -${R.stop}`]);
const last=x=>x.missing||!x.days.length?-999:x.days[x.days.length-1];
shown.slice().sort((a,c)=>ORDER.indexOf(a.stage)-ORDER.indexOf(c.stage)||last(c)-last(a)).forEach(x=>{const tr=el("tr"),td=el("td","l"),a=el("button","link",x.name);a.onclick=()=>{if(x.missing)return;pick={code:x.code,stage:x.stage};draw();$("pick").scrollIntoView({behavior:"smooth",block:"nearest"})};td.append(a,el("small","",x.code));
tr.append(td,el("td","l",NAMES[x.stage]||x.stage),el("td","l "+TC(x.trend),flowOf(x)||"-"),el("td","",Math.round(x.price).toLocaleString("ko-KR")));
if(x.missing){const mm=el("td","l m","주가 없음 (거래정지·상장폐지 등)");mm.colSpan=N+4;tr.append(cell(null),mm)}else{tr.append(cell(x.open));for(let i=0;i<N;i++)tr.append(cell(x.days[i]));
tr.append(cell(x.hi),cell(x.lo),el("td",x.rule===1?"u":x.rule===-1?"d":"m",x.rule===1?`익절 (${x.ruleDay}일째)`:x.rule===-1?`손절 (${x.ruleDay}일째)`:x.days.length>=N?"둘 다 안 닿음":"진행 중"))}b.append(tr)})}
// ===== 첫 페이지 =====
function drawIndex(){mkButtons();const rows=R.rows.filter(ok),done=R.lists.filter(l=>l.passed>=N);
$("sumwhat").textContent=done.length?`최근 한 달 안에서 ${N}거래일이 다 지난 목록 ${done.length}개(${done[done.length-1].day} ~ ${done[0].day})를 합친 성적입니다. 같은 종목이 여러 날 나오면 각각 셉니다.`:`아직 ${N}거래일이 다 지난 목록이 없습니다.`;
lineChart($("pathAll"),"분류별 평균 수익률 경로",`산 날 종가를 0%로 두고, 그 뒤 ${N}거래일 동안 종가 기준 평균 수익률입니다.`,pathSeries(rows,N),N);ruleChart($("ruleAll"),rows);
let b=head($("sum"),statCols);ORDER.forEach(s=>{const g=rows.filter(x=>x.stage===s);if(g.length)statRow(b,NAMES[s],stats(g))});if(rows.length)statRow(b,"전체",stats(rows));
trendBlock($("trendAll"),$("trendAllT"),rows,N);
b=head($("flow"),["추세 흐름",...statCols.slice(1)]);const fr=rows.filter(x=>flowOf(x));FLOWS.forEach(t=>{const g=fr.filter(x=>flowOf(x)===t);if(g.length)statRow(b,t,stats(g))});
$("flowwhat").textContent=fr.length?"목록에 나온 날까지의 일봉으로 본 추세입니다. 꼬리는 빼고 캔들 몸통의 위끝·아래끝으로, 앞 20거래일과 최근 20거래일을 각각 몸통 고점끼리·저점끼리 이은 선으로 판단합니다(둘 다 오르면 상승, 둘 다 내리면 하락, 다르면 변동).":"아직 추세가 계산된 완료 목록이 없습니다.";
b=head($("lists"),["날짜","상태","건수","지금까지 평균","+7% 먼저","-3% 먼저"]);
R.lists.forEach(l=>{const tr=el("tr"),td=el("td","l"),a=el("a","",l.day);a.href=l.day+".html";td.append(a);const s=l[mk]||{};
tr.append(td,el("td","l",l.passed>=N?"완료":`${l.passed}/${N}일 진행 중`),el("td","",String(mk==="전체"?l.count:s.n||0)),cell(s.mean),el("td","",s.take==null?"-":String(s.take)),el("td","",s.stop==null?"-":String(s.stop)));b.append(tr)})}
function draw(){R.mode==="day"?drawDay():drawIndex()}
$("sub").textContent=R.updated;draw();
let rw=0;addEventListener("resize",()=>{clearTimeout(rw);rw=setTimeout(draw,200)});
</script></body></html>
'''
body_index = r'''<main><h1>결과 추적</h1><nav class="top"><a href="../">← 스캐너 화면</a><span class="m" id="sub"></span></nav>
<p class="sub">스캐너 목록에 나온 날 종가에 샀다고 보고, 그 뒤 __N__거래일 동안 어떻게 움직였는지입니다. 날짜를 누르면 종목별 차트를 볼 수 있습니다.</p>
<div class="tabs" id="mk" aria-label="시장"></div>
<h2>분류별 성적</h2><p class="sub" id="sumwhat"></p><div class="chart" id="pathAll"></div><div class="chart" id="ruleAll"></div>
<details class="tv" open><summary>분류별 성적 표</summary><div class="box"><table id="sum"></table></div></details>
<h2>추세별 결과 (상승·변동·하락)</h2><div class="chart" id="trendAll"></div><details class="tv" open><summary>추세별 결과 표</summary><div class="box"><table id="trendAllT"></table></div></details>
<h2>추세 흐름별 성적</h2><p class="sub" id="flowwhat"></p><details class="tv"><summary>추세 흐름별 성적 표 (앞 20일 → 최근 20일, 9가지)</summary><div class="box"><table id="flow"></table></div></details>
<h2>날짜별 목록 (최근 한 달)</h2><p class="sub">날짜를 누르면 그 목록의 종목별 차트가 열립니다. 한 달이 지난 날짜 페이지는 지워집니다.</p><div class="box"><table id="lists"></table></div>
<footer>지난 움직임일 뿐 앞으로의 수익을 뜻하지 않습니다. 수수료와 세금(매도 0.2%)은 빠져 있습니다.</footer></main>'''
body_day = r'''<main><h1>__DAY__ 목록 결과</h1><nav class="top"><a href="./">← 결과 추적 첫 화면</a><a href="../">스캐너 화면</a><span class="m" id="sub"></span></nav>
<p class="sub" id="daywhat"></p><div class="tabs" id="mk" aria-label="시장"></div>
<div class="chart" id="pathDay"></div><details class="tv" open><summary>분류별 성적 표</summary><div class="box"><table id="daysum"></table></div></details>
<h2>추세별 결과 (상승·변동·하락)</h2><div class="chart" id="trendDay"></div><details class="tv" open><summary>추세별 결과 표</summary><div class="box"><table id="trendDayT"></table></div></details>
<details class="tv"><summary>추세 흐름별 성적 표 (앞 20일 → 최근 20일, 9가지)</summary><div class="box"><table id="dayflow"></table></div></details>
<h2>분류별 종목 변화</h2><div class="tabs" id="st" aria-label="분류"></div><div class="tabs" id="tr" aria-label="추세 흐름"></div><div class="chart" id="pick" hidden></div><div id="dots"></div>
<details class="tv"><summary>종목별 결과를 표로 보기 (이름을 누르면 차트)</summary><div class="box"><table id="rows"></table></div></details>
<footer>지난 움직임일 뿐 앞으로의 수익을 뜻하지 않습니다. 수수료와 세금(매도 0.2%)은 빠져 있습니다.</footer></main>'''
import hashlib
VERSION = hashlib.md5((PAGE + body_day + f"{WAIT_DAYS}{TAKE}{STOP}{BEFORE}{TREND_DAYS}{PIVOT}{FLAT}").encode()).hexdigest()[:8]   # 화면 코드가 바뀌면 완료된 페이지도 다시 만듦

if __name__ == "__main__":
    main()
