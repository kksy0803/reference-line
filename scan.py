"""기준선 스캐너: 주가를 받아 public/index.html 화면을 만듭니다. 계좌와 앱키는 쓰지 않습니다."""

# ===== 기준 정하기 =====
REF_RISE = 5.5        # 기준봉: 전날 종가보다 몇 % 이상 오른 양봉인가
LOOKBACK = 30         # 최근 몇 거래일 안에서 기준봉을 찾을 것인가
MIN_GAP = 1           # 기준봉과 돌파 사이에 기준선 아래로 마감한 날이 최소 며칠 있어야 하는가
MAX_ABOVE = 2.0       # 기준선보다 몇 %까지를 '2% 이내'로 나눌 것인가
NEAR = 2.0            # 기준선까지 몇 % 이내로 남은 종목을 '돌파 직전'으로 볼 것인가
LONG_MA = 240         # 세력선: 며칠 이동평균선을 볼 것인가
QUIET_DAYS = 60       # 세력선: 어제까지 최근 며칠 동안 조용했어야 하는가
MAX_CROSS = 2.0       # 세력선: 그동안 고가가 선을 최대 몇 %까지 넘어도 되는가
SECRET_RISE = 6.0     # 시크릿: 전일 양봉이 몇 % 이상 올랐어야 하는가
SECRET_WICK = False   # 시크릿: True면 오늘 아래꼬리(저가)까지 1/3 지점 위에 있어야 함
MA20 = 20             # 20일선: 며칠 이동평균선인가
MA20_RECENT = 5       # 20일선: 최근 며칠 안에 종가가 처음 돌파했는가 (오늘 포함)
MA20_QUIET = 20       # 20일선: 돌파하기 전 며칠 동안 종가가 한 번도 선 위에 마감하지 않았어야 하는가
MA20_KEEP = False     # 20일선: True면 오늘 종가도 20일선 위에 있는 종목만

TAKE_PROFIT = 4.0     # 화면에 보여 줄 익절 가격 (%)
STOP_LOSS = 2.0       # 화면에 보여 줄 손절 가격 (%)

KOSDAQ_TOP = None     # 코스닥: None이면 전체, 숫자를 쓰면 시가총액 상위 그만큼
KOSPI_TOP = None       # 코스피: 시가총액 상위 몇 개 (0이면 제외, None이면 전체)
INCLUDE_TODAY = True  # 장중에 오늘의 미완성 봉도 포함할 것인가

# ===== 주가 받기 =====
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
import requests
requests.get = partial(requests.get, timeout=15)     # 응답이 없으면 15초 뒤 포기
import FinanceDataReader as fdr
import pandas as pd

now = pd.Timestamp.now(tz="Asia/Seoul").tz_localize(None)
listing = fdr.StockListing("KRX")
listing = listing[listing["Code"].str.endswith("0") & ~listing["Name"].str.contains("스팩")]
listing = listing.sort_values("Marcap", ascending=False)
market = listing["Market"].astype(str)
kosdaq = listing[market.str.startswith("KOSDAQ")].iloc[:KOSDAQ_TOP]
kospi = listing[market.str.startswith("KOSPI")].iloc[:KOSPI_TOP]
INFO = {}
for label, table in [("코스닥", kosdaq), ("코스피", kospi)]:
    for row in table.to_dict("records"):
        dept = str(row.get("Dept", ""))
        warn = next((w for w in ["관리종목", "투자주의환기"] if w in dept), "")
        INFO[row["Code"]] = (str(row["Name"]), label, warn)
print(f"검사할 종목: 코스닥 {len(kosdaq)}개, 코스피 {len(kospi)}개")

CHART_URL = "https://fchart.stock.naver.com/sise.nhn"
BARS = int((LONG_MA + QUIET_DAYS) * 1.2)            # 받을 일봉 개수 (세력선 계산에 충분하게)
_local = threading.local()

def session():
    """작업 줄마다 연결을 하나 만들어 계속 재사용합니다 (종목마다 새로 연결하면 느림)."""
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = "Mozilla/5.0"
    return _local.s

def load(stock_code):
    for attempt in range(3):                         # 실패하면 다시 시도
        try:
            res = session().get(CHART_URL, timeout=15, params={
                "symbol": stock_code, "timeframe": "day", "count": BARS, "requestType": 0})
            res.raise_for_status()
            rows = [x.split("|") for x in re.findall(r'data="([^"]+)"', res.text)]
            rows = [r[:6] for r in rows if len(r) >= 6 and "null" not in r]
            if not rows:
                return None
            df = pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
            df.index = pd.to_datetime(df.pop("Date"), format="%Y%m%d")
            df = df.astype(float)
            df = df[(df["Open"] > 0) & (df["Volume"] > 0)]
            if not INCLUDE_TODAY and now.hour < 16:
                df = df[df.index < now.normalize()]
            return df
        except Exception:
            time.sleep(1 + attempt)
    return None

data, received = {}, 0
t0 = time.time()
with ThreadPoolExecutor(max_workers=12) as pool:     # 12개씩 동시에 받기
    jobs = {pool.submit(load, stock_code): stock_code for stock_code in INFO}
    for n, job in enumerate(as_completed(jobs), 1):
        df = job.result()
        if df is not None:
            received += 1
            if len(df) > LOOKBACK + 10:              # 상장한 지 얼마 안 된 종목은 제외
                data[jobs[job]] = df
        if n % 200 == 0:
            print(f"{n}/{len(INFO)} ({time.time() - t0:.0f}초)", flush=True)
if received < len(INFO) * 0.7:   # 많이 빠졌으면 멈춤 → 이전 화면이 그대로 남음
    raise RuntimeError(f"주가를 충분히 받지 못했습니다 ({received}/{len(INFO)})")
print(f"사용할 종목 {len(data)}개, 받지 못한 종목 {len(INFO) - received}개 (주가 받기 {time.time() - t0:.0f}초)")

# ===== 섹터 나누기 =====
# 업종 이름에 이 글자가 있으면 그 섹터로 분류 (위에서부터 먼저 맞는 것)
BY_INDUSTRY = [
    ("제약·바이오", ["의약", "자연과학"]), ("의료기기", ["의료용 기기"]),
    ("반도체", ["반도체"]), ("2차전지", ["이차전지"]),
    ("자동차", ["자동차"]), ("조선·항공·방산", ["선박", "항공기", "무기", "운송장비"]),
    ("통신·네트워크", ["통신 및 방송 장비", "전기 통신업"]),
    ("전력·전기장비", ["전동기", "전기장비", "케이블", "조명장치", "전기업"]),
    ("전자부품·디스플레이", ["전자부품", "컴퓨터 및 주변장치", "영상 및 음향기기", "사진장비", "가정용 기기", "마그네틱"]),
    ("게임·콘텐츠·광고", ["영화", "텔레비전", "오디오물", "창작", "광고", "출판업", "기록매체", "스포츠", "오락"]),
    ("건설·건자재", ["건설", "건축", "공사업", "시멘트", "유리", "비금속 광물", "요업", "목재", "나무", "부동산", "구조용 금속"]),
    ("철강·금속", ["철강", "비철금속", "금속 가공", "금속 주조"]),
    ("화학·소재", ["화학", "플라스틱", "고무", "석유", "섬유제품", "직물", "펄프", "종이", "비료"]),
    ("금융·지주", ["금융", "신탁", "은행", "보험", "회사 본부"]),
    ("기계·장비", ["기계", "측정"]),
    ("음식료", ["식품", "음료", "식료품", "사료", "육류", "수산물", "과실", "곡물", "유지", "작물", "담배", "농·축산물"]),
    ("의류·생활·유통", ["의복", "의류", "섬유", "가죽", "신발", "가구", "생활용품", "도매업", "소매업", "중개업", "귀금속", "그외 기타 제품", "운동"]),
    ("소프트웨어·인터넷", ["인터넷", "프로그래밍", "정보 서비스"]),
]
# 주요 제품에 이 글자가 있으면 더 정확한 섹터로 바꿈 (가장 먼저 적힌 제품을 따름)
BY_PRODUCT = {"반도체": "반도체", "웨이퍼": "반도체", "2차전지": "2차전지", "이차전지": "2차전지", "리튬": "2차전지",
              "로봇": "로봇", "디스플레이": "전자부품·디스플레이", "LCD": "전자부품·디스플레이", "OLED": "전자부품·디스플레이",
              "화장품": "화장품", "게임": "게임·콘텐츠·광고", "의료기기": "의료기기", "의약": "제약·바이오"}
KEEP = {"제약·바이오", "의료기기", "반도체", "2차전지", "자동차", "조선·항공·방산", "게임·콘텐츠·광고", "금융·지주", "음식료"}

def to_sector(industry, product):
    if "소프트웨어" in industry:                     # '전자부품, 컴퓨터...' 같은 이름과 섞이지 않게 먼저 확인
        sector = "소프트웨어·인터넷"
    else:
        sector = next((s for s, words in BY_INDUSTRY if any(w in industry for w in words)), "기타 서비스")
    if sector in KEEP:
        return sector
    found = [(product.find(w), s) for w, s in BY_PRODUCT.items() if w in product[:20]]   # 앞쪽에 적힌 대표 제품만
    return min(found)[1] if found else sector

SECTOR = {}
try:
    desc = fdr.StockListing("KRX-DESC").fillna("")
    columns = ("Industry", "Products") if "Products" in desc.columns else ("Sector", "Industry")
    for code, industry, product in zip(desc["Code"], desc[columns[0]].astype(str), desc[columns[1]].astype(str)):
        SECTOR[code] = (to_sector(industry, product), industry, product)
except Exception as e:
    print("업종 정보를 받지 못해 '분류 없음'으로 표시합니다:", type(e).__name__)

# ===== 단계 판단 =====
def current_stage(df):
    o, c = df["Open"].to_numpy(), df["Close"].to_numpy()
    last = len(df) - 1

    # 가장 최근 날부터 거꾸로 가며 기준봉 후보를 하나씩 확인 (오늘 봉은 제외)
    for ref in range(last - 1, max(1, last - LOOKBACK) - 1, -1):
        if not (c[ref] > o[ref] and (c[ref] / c[ref - 1] - 1) * 100 >= REF_RISE):
            continue                                 # 기준봉이 아님
        line = c[ref]
        if (c[ref + 1:last] > line).any():
            continue                                 # 어제까지 이미 넘은 기준봉 → 더 이전 것을 찾음

        now_above = (c[last] / line - 1) * 100       # 지금 기준선보다 몇 % 높은가
        if now_above > 0:
            if last - ref - 1 < MIN_GAP:
                continue                             # 바로 다음 날 넘은 기준봉 → 더 이전 것을 찾음
            if c[last] > o[last]:                    # 오늘 처음 넘은 양봉
                return ("buy" if now_above <= MAX_ABOVE else "over", ref, now_above)
            return None
        if now_above >= -NEAR:
            return ("near", ref, now_above)
        return None                                  # 가장 가까운 기준선도 아직 멀리 있음
    return None

def touch_long_line(df):
    # 오늘 처음 긴 이동평균선(240일선)에 닿았는지 확인
    line = df["Close"].rolling(LONG_MA).mean().to_numpy()      # 최근 240일 종가의 평균
    if len(df) < LONG_MA + QUIET_DAYS:
        return None                                  # 상장 기간이 짧아 계산할 수 없음
    high_gap = (df["High"].to_numpy() / line - 1) * 100        # 그날 고가가 선보다 몇 % 높은가
    past = high_gap[-QUIET_DAYS - 1:-1]              # 어제까지의 60일
    if high_gap[-1] < 0 or past[-1] >= 0:
        return None                                  # 오늘 못 닿았거나, 어제도 닿아 있었음
    if past.max() > MAX_CROSS:
        return None                                  # 60일 안에 2% 넘게 넘은 적이 있음
    return line, float(past.max())

def secret_candle(df):
    # 전일 큰 양봉의 위쪽 1/3 위에 오늘 캔들이 있는지 확인
    o, l, c = (df[x].to_numpy(dtype=float) for x in ["Open", "Low", "Close"])
    if not (c[-2] > o[-2] and (c[-2] / c[-3] - 1) * 100 >= SECRET_RISE):
        return None                                  # 전일이 6% 이상 오른 양봉이 아님
    level = c[-2] - (c[-2] - o[-2]) / 3              # 전일 몸통의 위쪽 1/3이 시작되는 가격
    bottom = l[-1] if SECRET_WICK else min(o[-1], c[-1])       # 오늘 캔들의 아래쪽 끝
    return level if bottom >= level else None

def cross_ma20(df):
    # 최근 5일 안에 종가가 20일선을 돌파했고, 그 전 20일 동안 종가가 한 번도 20일선 위에 마감하지 않았는지 확인
    c = df["Close"].to_numpy(dtype=float)
    line = df["Close"].rolling(MA20).mean().to_numpy()
    last = len(df) - 1
    for b in range(last, last - MA20_RECENT, -1):    # 오늘부터 거꾸로 5일
        start = b - MA20_QUIET
        if start < MA20 - 1:
            return None                              # 상장 기간이 짧아 계산할 수 없음
        if c[b] <= line[b]:
            continue                                 # 이날은 20일선 위로 마감하지 않음
        if (c[start:b] > line[start:b]).any():
            continue                                 # 그 전 20일 안에 이미 선 위로 마감한 날이 있음
        if MA20_KEEP and c[last] <= line[last]:
            return None                              # 돌파한 뒤 다시 20일선 아래로 내려옴
        return b, line
    return None

last_day = max(df.index[-1] for df in data.values())
items = []
for stock_code, df in data.items():
    name, market_name, warn = INFO[stock_code]
    if df.index[-1] != last_day:                     # 거래정지 등으로 최신 봉이 없는 종목 제외
        continue
    c, v = df["Close"], df["Volume"]
    ohlcv = df[["Open", "High", "Low", "Close", "Volume"]].astype(float).round(2)
    sector, industry, product = SECTOR.get(stock_code, ("분류 없음", "", ""))
    base = {"code": stock_code, "name": name, "market": market_name, "warn": warn,
            "sector": sector, "industry": industry, "product": product[:60],
            "price": float(c.iloc[-1]), "change": float((c.iloc[-1] / c.iloc[-2] - 1) * 100),
            "vol": float(v.iloc[-1] / v.iloc[-21:-1].mean()),
            "money": float(c.iloc[-1] * v.iloc[-1])}      # 거래대금(대략)

    found = current_stage(df)
    if found:
        stage, ref, above = found
        start = max(0, ref - 8)
        items.append({**base, "stage": stage, "line": float(c.iloc[ref]), "above": float(above),
                      "wait": len(df) - 1 - ref, "refDay": df.index[ref].strftime("%m/%d"),
                      "bars": ohlcv.iloc[start:].values.tolist(), "ref": ref - start})

    touched = touch_long_line(df)
    if touched:
        line, past_high = touched
        show = QUIET_DAYS + 1
        items.append({**base, "stage": "long", "line": float(line[-1]), "above": float((c.iloc[-1] / line[-1] - 1) * 100),
                      "pastHigh": past_high, "bars": ohlcv.iloc[-show:].values.tolist(),
                      "ma": [round(float(x), 2) for x in line[-show:]]})
    crossed = cross_ma20(df)
    if crossed:
        b, line = crossed
        show = MA20_QUIET + MA20_RECENT + 5
        items.append({**base, "stage": "ma20", "line": float(line[-1]), "above": float((c.iloc[-1] / line[-1] - 1) * 100),
                      "crossDay": df.index[b].strftime("%m/%d"), "since": len(df) - 1 - b,
                      "crossAbove": float((c.iloc[b] / line[b] - 1) * 100),
                      "bars": ohlcv.iloc[-show:].values.tolist(),
                      "ma": [round(float(x), 2) for x in line[-show:]]})
    level = secret_candle(df)
    if level is not None:
        bars = ohlcv.iloc[-20:].values.tolist()
        items.append({**base, "stage": "secret", "line": float(level), "above": float((c.iloc[-1] / level - 1) * 100),
                      "top": float(c.iloc[-2]), "prevRise": float((c.iloc[-2] / c.iloc[-3] - 1) * 100),
                      "lowOk": bool(df["Low"].iloc[-1] >= level), "bars": bars, "ref": len(bars) - 2})
items.sort(key=lambda x: abs(x["above"]))            # 기준선에 가까운 순서

labels = {"buy": "첫 돌파 (2% 이내)", "over": "첫 돌파 (2% 초과)", "near": "돌파 직전", "long": "세력선", "secret": "시크릿", "ma20": "20일선 돌파"}
print(f"기준일 {last_day.date()}")
for key, label in labels.items():
    found = pd.Series([x["sector"] for x in items if x["stage"] == key], dtype=object).value_counts()
    print(f"{label}: {found.sum()}개  " + ", ".join(f"{k} {v}" for k, v in found.items()))


# ===== 오늘 목록 저장: 결과 추적이 일주일 뒤에 이 목록으로 결과를 계산합니다 (1년 뒤 자동 삭제) =====
in_session = last_day == now.normalize() and now.hour < 16
if not in_session:                                # 장이 끝난 뒤에만 저장 (장중 가격은 바뀔 수 있음)
    os.makedirs("history", exist_ok=True)
    keep = ["stage", "code", "name", "market", "sector", "price", "line"]
    saved = pd.DataFrame([{k: x[k] for k in keep} for x in items], columns=keep)
    saved.to_csv(f"history/{last_day:%Y-%m-%d}.csv", index=False, encoding="utf-8-sig")
    print(f"오늘 목록 저장: history/{last_day:%Y-%m-%d}.csv ({len(saved)}건)")

# ===== 결과 추적 화면: 저장한 날짜별 목록이 그 뒤 5거래일 동안 어떻게 움직였는지 =====
# 계산 규칙은 track.py와 같습니다: 목록에 나온 날 종가에 샀다고 보고, 그 뒤 거래일의 종가로 수익률을 잽니다.
TRACK_DAYS = 5                # 며칠 뒤까지 볼 것인가
TRACK_TAKE = 7.0              # +7%: 종가가 이만큼 오르면 '익절 먼저'
TRACK_STOP = 3.0              # -3%: 종가가 이만큼 내리면 '손절 먼저'
TRACK_LISTS = 60              # 결과 화면에 보여 줄 최근 목록 개수 (거래일 약 3개월)
import glob

def done_bars(df):
    """장중이면 아직 정해지지 않은 오늘 봉은 빼고, 종가가 확정된 날까지만 씁니다."""
    return df[df.index < now.normalize()] if in_session else df

closed_days = sorted({d for df in data.values() for d in done_bars(df).index[-400:]})

def week_track(day, df):
    if df is None:
        return None
    df = done_bars(df)
    if day not in df.index:
        return None
    i = df.index.get_loc(day)
    n = min(len(df) - 1 - i, TRACK_DAYS)              # 지금까지 지난 거래일 수
    c, o, h, l = (df[k].to_numpy(dtype=float) for k in ("Close", "Open", "High", "Low"))
    entry = c[i]
    pc = lambda v: round((v / entry - 1) * 100, 2)
    days = [pc(c[i + k]) for k in range(1, n + 1)]
    rule, rule_day = 0, 0
    for k, r in enumerate(days, 1):
        if r >= TRACK_TAKE:
            rule, rule_day = 1, k
            break
        if r <= -TRACK_STOP:
            rule, rule_day = -1, k
            break
    return {"open": pc(o[i + 1]) if n >= 1 else None, "days": days,
            "hi": pc(h[i + 1:i + n + 1].max()) if n >= 1 else None,
            "lo": pc(l[i + 1:i + n + 1].min()) if n >= 1 else None,
            "rule": rule, "ruleDay": rule_day}

track_lists = []
for path in sorted(glob.glob("history/*.csv"))[-TRACK_LISTS:]:
    name = os.path.basename(path)[:-4]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", name):
        continue
    day = pd.Timestamp(name)
    try:
        t = pd.read_csv(path, dtype={"code": str}).fillna({"market": "", "sector": "", "name": ""})
    except Exception as e:
        print(f"목록을 읽지 못했습니다: {path} ({type(e).__name__})")
        continue
    passed = min(sum(d > day for d in closed_days), TRACK_DAYS)
    rows = []
    for r in t.to_dict("records"):
        res = week_track(day, data.get(str(r["code"]).zfill(6)))
        rows.append({"stage": r["stage"], "code": str(r["code"]).zfill(6), "name": r["name"], "market": r.get("market", ""),
                     "sector": r.get("sector", ""), "price": float(r["price"]), **(res or {"missing": True})})
    track_lists.append({"day": name, "passed": passed, "rows": rows})
print(f"결과 추적 화면: 목록 {len(track_lists)}개 (완료 {sum(x['passed'] >= TRACK_DAYS for x in track_lists)}개)")

RESULTS_PAGE = r'''<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>결과 추적 · 기준선 스캐너</title>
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
:root{--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17;--take:#ec4647;--stop:#257de0;--none:#c3cad1;--grid:#e8ecf0;--zero:#8a96a3}
@media(prefers-color-scheme:dark){:root{--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23;--take:#eb6263;--stop:#338ced;--none:#4a5561;--grid:#2a333d;--zero:#6c7884}}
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
</style></head><body><main>
<h1>결과 추적</h1><p class="sub"><a href="./">← 스캐너 화면으로</a> · <span id="sub"></span></p>
<div class="tabs" id="mk" aria-label="시장"></div>
<h2>분류별 성적</h2><p class="sub" id="sumwhat"></p><div class="chart" id="pathAll"></div><div class="chart" id="ruleAll"></div><details class="tv"><summary>분류별 성적을 표로 보기</summary><div class="box"><table id="sum"></table></div></details>
<h2>날짜별 목록</h2><div class="tabs"><select id="day" aria-label="목록 날짜 고르기"></select></div><p class="sub" id="daywhat"></p>
<div class="chart" id="pathDay"></div><details class="tv"><summary>이 목록의 분류별 성적을 표로 보기</summary><div class="box"><table id="daysum"></table></div></details><div class="tabs" id="st" aria-label="분류"></div><div class="chart" id="dots"></div><div class="chart" id="pick" hidden></div><details class="tv"><summary>종목별 결과를 표로 보기</summary><div class="box"><table id="rows"></table></div></details>
<footer>목록에 나온 날 종가에 샀다고 보고 계산한 지난 움직임입니다. 수수료와 세금(매도 0.2%)은 빠져 있고, 앞으로의 수익을 뜻하지 않습니다.</footer>
</main><script>
const R=__DATA__,N=R.days,$=id=>document.getElementById(id);
const NAMES={buy:"첫 돌파 2% 이내",over:"첫 돌파 2% 초과",near:"돌파 직전",long:"세력선",secret:"시크릿",ma20:"20일선 돌파"};const ORDER=Object.keys(NAMES);
let mk="전체",day=(R.lists.slice().reverse().find(l=>l.passed>0)||R.lists[R.lists.length-1]||{}).day,st="전체";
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
const SHORT={buy:"돌파↓2%",over:"돌파↑2%",near:"직전",long:"세력선",secret:"시크릿",ma20:"20일선"};
const COLOR={buy:"var(--s1)",over:"var(--s2)",near:"var(--s3)",long:"var(--s4)",secret:"var(--s5)",ma20:"var(--s6)"};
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
box.replaceChildren(el("h3","",title),el("p","cap","점 하나가 종목 하나입니다. 오른쪽일수록 많이 올랐습니다. 점을 누르면 그 종목의 날짜별 경로가 아래에 나옵니다."));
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
function pickChart(rows,k){const box=$("pick"),x=pick&&rows.find(r=>r.code===pick.code&&r.stage===pick.stage&&!r.missing);if(!x){box.hidden=true;box.replaceChildren();return}box.hidden=false;
const kk=Math.min(k,x.days.length);lineChart(box,`${x.name} · ${NAMES[x.stage]}`,`${Math.round(x.price).toLocaleString("ko-KR")}원(산 날 종가)을 0%로 둔 날짜별 종가 수익률입니다. 다음날 시가 ${pct(x.open)}, 주간 최고 ${pct(x.hi)}, 최저 ${pct(x.lo)}.`,
[{key:x.stage,name:x.name,color:COLOR[x.stage],pts:[0,...x.days.slice(0,kk)],n:1}],N,{legend:false,refs:[R.take,-R.stop]});
const h=el("div","pickhead"),a=el("a","",`네이버 증권에서 ${x.name} 보기 ↗`);a.href="https://finance.naver.com/item/main.naver?code="+x.code;a.target="_blank";a.rel="noopener";
h.append(el("span",x.rule===1?"u":x.rule===-1?"d":"m",x.rule===1?`익절 (${x.ruleDay}일째)`:x.rule===-1?`손절 (${x.ruleDay}일째)`:x.days.length>=N?"둘 다 안 닿음":"진행 중"),a);const b=el("button","","닫기");b.onclick=()=>{pick=null;draw()};h.append(b);box.append(h)}
function draw(){
$("mk").replaceChildren(...["전체","코스닥","코스피"].map(m=>{const e=el("button","",m);e.setAttribute("aria-pressed",mk===m);e.onclick=()=>{mk=m;draw()};return e}));
const done=R.lists.filter(l=>l.passed>=N),all=done.flatMap(l=>l.rows).filter(ok);
$("sumwhat").textContent=done.length?`${N}거래일이 다 지난 목록 ${done.length}개(${done[0].day} ~ ${done[done.length-1].day})를 합친 성적입니다. 같은 종목이 여러 날 나오면 각각 셉니다.`:`아직 ${N}거래일이 다 지난 목록이 없습니다.`;
let b=head($("sum"),statCols);ORDER.forEach(s=>{const g=all.filter(x=>x.stage===s);if(g.length)statRow(b,NAMES[s],stats(g))});if(all.length)statRow(b,"전체",stats(all));
if(!b.children.length){const tr=el("tr"),td=el("td","l m","완료된 목록이 생기면 여기에 분류별 성적이 나옵니다.");td.colSpan=8;tr.append(td);b.append(tr)}
lineChart($("pathAll"),"분류별 평균 수익률 경로",`산 날 종가를 0%로 두고, 그 뒤 ${N}거래일 동안 종가 기준 평균 수익률이 어떻게 움직였는지입니다. 완료된 목록만 합쳤습니다.`,pathSeries(all,N),N);
ruleChart($("ruleAll"),all);
$("day").replaceChildren(...R.lists.slice().reverse().map(l=>{const o=el("option","",`${l.day} · ${l.passed>=N?"완료":l.passed+"/"+N+"일 진행 중"} · ${l.rows.length}건`);o.value=l.day;o.selected=l.day===day;return o}));
const L=R.lists.find(l=>l.day===day);if(!L){$("daywhat").textContent="저장된 목록이 없습니다.";$("daysum").replaceChildren();$("rows").replaceChildren();$("st").replaceChildren();$("pathDay").replaceChildren();$("dots").replaceChildren();$("pick").hidden=true;return}
const rows=L.rows.filter(ok);$("daywhat").replaceChildren();const tag=el("span",L.passed>=N?"tag":"tag ing",L.passed>=N?"완료":`${L.passed}/${N}일 진행 중`);
$("daywhat").append(tag,document.createTextNode(L.passed>=N?` ${L.day} 종가에 산 뒤 ${N}거래일이 모두 지났습니다.`:L.passed?` 지금까지 ${L.passed}거래일 지났습니다. 아래 성적은 지난 날까지만의 중간 결과입니다.`:" 아직 다음 거래일이 지나지 않았습니다."));
b=head($("daysum"),["분류","건수",`지금까지 평균 (${Math.min(L.passed,N)||0}일째)`,"오른 비율","주간 최고 평균","주간 최저 평균",`+${R.take}% 먼저`,`-${R.stop}% 먼저`]);
const k=Math.min(L.passed,N);const part=g=>{const f=g.filter(x=>!x.missing&&x.days.length>=k&&k>0),v=f.map(x=>x.days[k-1]);return{n:f.length,mean:avg(v),win:f.length?v.filter(x=>x>0).length/f.length*100:null,hi:avg(f.map(x=>x.hi)),lo:avg(f.map(x=>x.lo)),take:f.filter(x=>x.rule===1).length,stop:f.filter(x=>x.rule===-1).length}};
ORDER.forEach(s=>{const g=rows.filter(x=>x.stage===s);if(g.length)statRow(b,NAMES[s],part(g))});
lineChart($("pathDay"),`${L.day} 목록의 수익률 경로`,L.passed>=N?"이 목록 하나만의 분류별 평균입니다.":`지금까지 지난 ${k}거래일까지만 그렸습니다. 나머지는 날이 지나면 채워집니다.`,pathSeries(rows,k),N);if(rows.length)statRow(b,"전체",part(rows));
const here=ORDER.filter(s=>rows.some(x=>x.stage===s));if(st!=="전체"&&!here.includes(st))st="전체";
$("st").replaceChildren(...["전체",...here].map(s=>{const e=el("button","",s==="전체"?`전체 ${rows.length}`:`${NAMES[s]} ${rows.filter(x=>x.stage===s).length}`);e.setAttribute("aria-pressed",st===s);e.onclick=()=>{st=s;draw()};return e}));
b=head($("rows"),["종목","분류","산 가격","다음날 시가",...Array.from({length:N},(_,i)=>`${i+1}일`),"주간 최고","주간 최저",`+${R.take} / -${R.stop}`]);
const last=x=>x.missing||!x.days.length?-999:x.days[x.days.length-1];
const shown=rows.filter(x=>st==="전체"||x.stage===st);dotChart($("dots"),shown,k);pickChart(shown,k);
shown.slice().sort((a,c)=>ORDER.indexOf(a.stage)-ORDER.indexOf(c.stage)||last(c)-last(a)).forEach(x=>{const tr=el("tr"),td=el("td","l"),a=el("a","",x.name);a.href="https://finance.naver.com/item/main.naver?code="+x.code;a.target="_blank";a.rel="noopener";td.append(a,el("small","",x.code));
tr.append(td,el("td","l",NAMES[x.stage]||x.stage),el("td","",Math.round(x.price).toLocaleString("ko-KR")));
if(x.missing){const m=el("td","l m","주가 없음 (거래정지·상장폐지 등)");m.colSpan=N+4;tr.append(cell(null),m)}else{tr.append(cell(x.open));for(let i=0;i<N;i++)tr.append(cell(x.days[i]));
tr.append(cell(x.hi),cell(x.lo),el("td",x.rule===1?"u":x.rule===-1?"d":"m",x.rule===1?`익절 (${x.ruleDay}일째)`:x.rule===-1?`손절 (${x.ruleDay}일째)`:x.days.length>=N?"둘 다 안 닿음":"진행 중"))}b.append(tr)})}
$("sub").textContent=R.updated;$("day").onchange=e=>{day=e.target.value;st="전체";pick=null;draw()};draw();
let rw=0;addEventListener("resize",()=>{clearTimeout(rw);rw=setTimeout(draw,200)});
</script></body></html>
'''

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
.bar{background:var(--bg);padding:8px 0 10px}
.tabs{display:flex;flex-wrap:wrap;gap:8px}button{font:inherit;min-height:44px;padding:6px 14px;border-radius:8px;border:1px solid var(--rule);background:var(--card);color:var(--ink);cursor:pointer}
button[aria-pressed=true]{background:var(--pick);color:var(--pickink);border-color:var(--pick);font-weight:700}
button:focus-visible,input:focus-visible,a:focus-visible{outline:3px solid var(--down);outline-offset:2px}
input{font:inherit;font-size:16px;height:44px;padding:0 12px;border-radius:8px;border:1px solid var(--rule);background:var(--card);color:var(--ink);width:100%;max-width:280px;margin-top:8px}
#what{margin:6px 0 14px;color:var(--sub)}#list{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,330px),1fr));gap:14px}
article{background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:14px}
.top{display:flex;justify-content:space-between;gap:10px;align-items:baseline}h2{font-size:18px;margin:0}h2 a{color:inherit;text-underline-offset:3px;text-decoration-color:var(--rule)}
.code{color:var(--sub);font-size:13px}.price{text-align:right;font-weight:700;white-space:nowrap}.u{color:var(--up)}.d{color:var(--down)}
svg{display:block;width:100%;height:auto;margin:8px 0}dl{display:grid;grid-template-columns:1fr 1fr;gap:4px 14px;margin:0}dl div{display:flex;justify-content:space-between;border-top:1px solid var(--rule);padding-top:4px}
dt{color:var(--sub);font-size:13px}dd{margin:0;font-weight:600;font-size:14px}.f{margin-top:8px}.f button{min-height:40px;padding:4px 12px;font-size:14px}.bad{display:inline-block;margin-left:6px;padding:0 6px;border-radius:4px;background:var(--warn);color:var(--warnink);font-size:12px;font-weight:700}@media(max-width:600px){#sectors{flex-wrap:nowrap;overflow-x:auto;padding-bottom:4px}#sectors button{flex:none}}#more[hidden]{display:none}#more:not([hidden]){display:block;margin:18px auto 0}.sec{grid-column:1/-1;font-size:17px;margin:12px 0 -4px;padding-bottom:6px;border-bottom:2px solid var(--ink)}.sec small{color:var(--sub);font-weight:400;font-size:14px;margin-left:6px}.biz{color:var(--sub);font-size:13px;margin:6px 0 0}.names{grid-column:1/-1;background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:14px}.names h3{font-size:17px;margin:0 0 8px}.names h3 small{color:var(--sub);font-weight:400;font-size:14px;margin-left:6px}.names ul{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:0 12px}.names li button{width:100%;text-align:left;border:0;border-bottom:1px solid var(--rule);border-radius:0;background:none;padding:6px 2px;overflow-wrap:anywhere}.names.both{border:2px solid var(--ink)}.names.both ul{grid-template-columns:repeat(auto-fill,minmax(min(100%,280px),1fr))}.names .in{display:block;color:var(--sub);font-size:13px}.none{padding:30px 0;color:var(--sub)}footer{color:var(--sub);font-size:13px;margin-top:26px;border-top:1px solid var(--rule);padding-top:12px}
</style></head><body><main>
<h1>기준선 스캐너</h1><p class="sub" id="sub"></p><!--NAV--><div id="warn"></div>
<div class="bar"><div class="tabs" id="tabs"></div><div class="tabs f" id="filters"></div><div class="tabs f" id="sectors" aria-label="섹터"></div><input id="q" type="search" placeholder="종목 이름이나 코드 찾기" aria-label="종목 찾기"></div>
<p id="what" aria-live="polite"></p><section id="list"></section><button id="more" hidden></button>
<footer>조건에 맞는 모양을 찾아 줄 뿐, 매수 추천이 아닙니다. 주문 전에 증권사 앱에서 현재가와 공시를 확인하세요.</footer>
</main><script>
const D=__DATA__;
const S=[["buy",`첫 돌파 ${D.rule.above}% 이내`,`기준봉 이후 처음으로 양봉이 기준선을 넘었고, 아직 기준선 가까이에 있는 종목입니다.`],
["over",`첫 돌파 ${D.rule.above}% 초과`,`처음으로 기준선을 넘었지만, 이미 ${D.rule.above}%보다 높이 올라간 종목입니다.`],
["near","돌파 직전",`아직 종가가 한 번도 기준선을 넘지 못했고, 기준선까지 ${D.rule.near}% 이내로 남은 종목입니다.`],
["long","세력선",`최근 ${D.rule.quiet}거래일 동안 ${D.rule.ma}일선을 넘지 않았거나 ${D.rule.cross}% 이내로만 걸쳤다가, 오늘 새로 ${D.rule.ma}일선에 닿은 종목입니다.`],
["secret","시크릿",`전일 ${D.rule.secret}% 이상 오른 양봉의 몸통 위쪽 1/3 지점보다 위에 오늘 캔들의 몸통이 있는 종목입니다.`],
["ma20",`${D.rule.ma20}일선 돌파`,`최근 ${D.rule.ma20recent}거래일 안에 종가가 ${D.rule.ma20}일선을 돌파했고, 그 전 ${D.rule.ma20quiet}거래일 동안은 한 번도 ${D.rule.ma20}일선 위에서 마감하지 않은 종목입니다.${D.rule.ma20keep?" 오늘 종가도 선 위에 있는 종목만 보여 줍니다.":""}`]];
const $=id=>document.getElementById(id),won=n=>Math.round(n).toLocaleString("ko-KR")+"원",pct=n=>(n>0?"+":"")+n.toFixed(1)+"%";
let mk="전체",big=false,lim=40,sc="";const ok=x=>(mk==="전체"||x.market===mk)&&(!big||x.money>=1e9);const eok=n=>n>=1e8?Math.round(n/1e8).toLocaleString("ko-KR")+"억 원":"1억 원 미만";
let cur=(S.find(s=>D.items.some(x=>x.stage===s[0]))||S[0])[0];
$("sub").textContent=`${D.day} 기준 · ${D.total}개 종목 검사 · 기준봉: 최근 ${D.rule.lookback}거래일 안에 +${D.rule.rise}% 이상 오른 양봉 중 아직 넘지 않은 가장 가까운 것`;
if(D.note){const w=document.createElement("p");w.className="warn";w.textContent=D.note;$("warn").append(w)}
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
const shares=n=>n>=1e8?(n/1e8).toFixed(1)+"억주":n>=1e4?Math.round(n/1e4).toLocaleString("ko-KR")+"만주":Math.round(n).toLocaleString("ko-KR")+"주";
function chart(x){const W=340,H=180,L=4,R=58,T=20,B=8,VT=192,VH=44,b=x.bars,hi=Math.max(...b.map(v=>v[1]),...(x.ma||[x.top||x.line*(1+D.rule.above/100)])),lo=Math.min(...b.map(v=>v[2]),...(x.ma||[x.line])),vm=Math.max(...b.map(v=>v[4]))||1,y=v=>T+(hi-v)/(hi-lo||1)*(H-T-B),w=(W-L-R)/b.length,X=i=>L+w*(i+.5);
let s=`<svg viewBox="0 0 ${W} ${VT+VH+2}" role="img" aria-label="일봉 차트와 거래량">`;
b.forEach((v,i)=>{const up=v[3]>=v[0],c=up?"var(--up)":"var(--down)",a=y(Math.max(v[0],v[3])),z=y(Math.min(v[0],v[3]));
s+=`<line x1="${X(i)}" x2="${X(i)}" y1="${y(v[1])}" y2="${y(v[2])}" stroke="${c}"/><rect x="${X(i)-w*.35}" y="${a}" width="${w*.7}" height="${Math.max(1,z-a)}" fill="${c}"/><rect x="${X(i)-w*.35}" y="${VT+VH*(1-v[4]/vm)}" width="${w*.7}" height="${VH*v[4]/vm}" fill="${c}"/>`});
s+=`<line x1="${L}" x2="${W-R+2}" y1="${VT+VH}" y2="${VT+VH}" stroke="var(--rule)"/><text x="${W-R+5}" y="${VT+12}" font-size="11" fill="var(--sub)">거래량</text><text x="${W-R+5}" y="${VT+27}" font-size="11" fill="var(--ink)">${shares(b[b.length-1][4])}</text>`;
if(x.ma)return s+`<polyline points="${x.ma.map((v,i)=>X(i)+","+y(v)).join(" ")}" fill="none" stroke="var(--line)" stroke-width="1.6"/><text x="${W-R+5}" y="${y(x.line)+4}" font-size="11" fill="var(--line)">${Math.round(x.line).toLocaleString()}</text></svg>`;
s+=`<line x1="${X(x.ref)}" x2="${W-R+2}" y1="${y(x.line)}" y2="${y(x.line)}" stroke="var(--line)" stroke-dasharray="5 3"/><text x="${W-R+5}" y="${y(x.line)+4}" font-size="11" fill="var(--line)">${Math.round(x.line).toLocaleString()}</text>`;
const m=(i,t)=>`<text x="${Math.max(18,Math.min(X(i),W-R-14))}" y="${Math.max(10,y(b[i][1])-5)}" font-size="11" font-weight="700" text-anchor="middle" fill="var(--ink)">${t}</text>`;
s+=m(x.ref,x.top?"전일":"기준봉");const z=x.top||x.line*(1+D.rule.above/100);s+=`<line x1="${X(x.ref)}" x2="${W-R+2}" y1="${y(z)}" y2="${y(z)}" stroke="var(--up)" stroke-dasharray="2 3"/>`;return s+"</svg>"}
function draw(){const q=$("q").value.trim().toLowerCase();$("tabs").replaceChildren(...S.map(s=>{const n=D.items.filter(x=>ok(x)&&x.stage===s[0]).length,e=el("button","",`${s[1]} ${n}`);e.setAttribute("aria-pressed",!q&&s[0]===cur);e.onclick=()=>{cur=s[0];lim=40;sc="";$("q").value="";draw()};return e}));
const nb=el("button","","이름 목록");nb.setAttribute("aria-pressed",!q&&cur==="names");nb.onclick=()=>{cur="names";sc="";$("q").value="";draw()};$("tabs").prepend(nb);
const fb=(t,on,f)=>{const e=el("button","",t);e.setAttribute("aria-pressed",on);e.onclick=()=>{f();lim=40;draw()};return e};$("filters").replaceChildren(...["전체","코스닥","코스피"].filter(m=>m==="전체"||D.items.some(x=>x.market===m)).map(m=>fb(m,mk===m,()=>mk=m)),fb("거래대금 10억 이상만",big,()=>big=!big));
if(cur==="names"&&!q){$("sectors").replaceChildren();$("more").hidden=true;$("what").textContent="두 가지 이상에 겹친 종목과, 분류별 종목 이름입니다. 이름을 누르면 차트를 볼 수 있습니다.";
const open1=x=>{$("q").value=x.code;draw();scrollTo(0,0)},by={};D.items.filter(ok).forEach(x=>(by[x.code]=by[x.code]||[]).push(x));
const dup=Object.values(by).filter(v=>v.length>1).sort((a,b)=>b.length-a.length||a[0].name.localeCompare(b[0].name,"ko")),B=el("section","names both"),bh=el("h3","","겹치는 종목");bh.append(el("small","",dup.length+"개"));B.append(bh);
if(dup.length){const u=el("ul");dup.forEach(v=>{const i=el("li"),b=el("button","",v[0].name);b.append(el("span","in",S.filter(s=>v.some(x=>x.stage===s[0])).map(s=>s[1]).join(" + ")));b.onclick=()=>open1(v[0]);i.append(b);u.append(i)});B.append(u)}else B.append(el("p","biz","두 가지 이상에 함께 나온 종목이 없습니다."));
$("list").replaceChildren(B,...S.map(s=>{const a=D.items.filter(x=>ok(x)&&x.stage===s[0]).sort((a,b)=>a.name.localeCompare(b.name,"ko")),d=el("section","names"),h=el("h3","",s[1]);h.append(el("small","",a.length+"개"));d.append(h);
if(a.length){const u=el("ul");a.forEach(x=>{const i=el("li"),b=el("button","",x.name);b.onclick=()=>open1(x);i.append(b);u.append(i)});d.append(u)}else d.append(el("p","biz","해당 종목이 없습니다."));return d}));return}
let it=D.items.filter(x=>ok(x)&&(q?(x.name+x.code).toLowerCase().includes(q):x.stage===cur));
const cnt={};it.forEach(x=>cnt[x.sector]=(cnt[x.sector]||0)+1);const ord=Object.keys(cnt).sort((a,b)=>cnt[b]-cnt[a]||a.localeCompare(b,"ko"));if(sc&&!cnt[sc])sc="";
$("sectors").replaceChildren(...(it.length?[fb("모든 섹터",!sc,()=>sc=""),...ord.map(n=>fb(`${n} ${cnt[n]}`,sc===n,()=>sc=n))]:[]));
if(sc)it=it.filter(x=>x.sector===sc);it=it.slice().sort((a,b)=>ord.indexOf(a.sector)-ord.indexOf(b.sector));let before="";$("more").hidden=it.length<=lim;$("more").textContent=`더 보기 (${it.length-lim}개 남음)`;
$("what").textContent=q?`검색 결과 ${it.length}개 (분류 탭에 있고 위 필터에 맞는 종목만 나옵니다)`:S.find(s=>s[0]===cur)[2];
$("list").replaceChildren(...(it.length?it.slice(0,lim).flatMap(x=>{const top=[];if(x.sector!==before){before=x.sector;const e=el("h3","sec",x.sector);e.append(el("small","",cnt[x.sector]+"개"));top.push(e)}const c=el("article"),t=el("div","top"),l=el("div"),h=el("h2"),a=el("a","",x.name);a.href="https://finance.naver.com/item/main.naver?code="+x.code;a.target="_blank";a.rel="noopener";h.append(a);l.append(h,el("span","code",x.code+" · "+x.market+(q?" · "+S.find(s=>s[0]===x.stage)[1]:"")));if(x.warn)l.append(el("span","bad",x.warn));
const p=el("div","price",won(x.price));p.append(el("div",x.change>0?"u":x.change<0?"d":"",pct(x.change)));t.append(l,p);const g=el("div");g.innerHTML=chart(x);const dl=el("dl");
const f=x.stage==="ma20"?[[`${D.rule.ma20}일선`,won(x.line)],["현재가 위치",pct(x.above)],["돌파일",`${x.crossDay} (${x.since?x.since+"일 전":"오늘"})`],["돌파일 종가",`선보다 ${pct(x.crossAbove)}`],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]]:x.ma?[[`${D.rule.ma}일선`,won(x.line)],["현재가 위치",pct(x.above)],[`지난 ${D.rule.quiet}일`,x.pastHigh<0?"닿은 적 없음":`최고 ${pct(x.pastHigh)}`],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]]:x.top?[["위쪽 1/3 지점",won(x.line)],["전일 종가",won(x.top)],["전일 상승률",pct(x.prevRise)],["현재가 위치",x.price>=x.top?"전일 종가 위":"1/3 구간 안"],["아래꼬리",x.lowOk?"1/3 위 유지":"1/3 아래 다녀옴"],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]]:[["기준선",won(x.line)],[`+${D.rule.above}% 선`,won(x.line*(1+D.rule.above/100))],["기준선 대비",pct(x.above)],["기준봉",`${x.refDay} (${x.wait}일 전)`],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]];if(x.stage!=="near"&&!x.ma&&!x.top)f.push([`+${D.rule.take}% 가격`,won(x.price*(1+D.rule.take/100))],[`-${D.rule.stop}% 가격`,won(x.price*(1-D.rule.stop/100))]);
f.forEach(([k,v])=>{const d=el("div");d.append(el("dt","",k),el("dd","",v));dl.append(d)});c.append(t);if(x.product||x.industry)c.append(el("p","biz",x.product||x.industry));c.append(g,dl);return[...top,c]}):[el("p","none",q?"찾는 종목이 없습니다.":"이 조건에 맞는 종목이 없습니다. 다른 단계나 필터를 눌러 보세요.")]))}
$("q").oninput=()=>{lim=40;draw()};$("more").onclick=()=>{lim+=40;draw()};draw();
</script></body></html>
'''


in_session = last_day == now.normalize() and now.hour < 16
payload = {
    "day": f"{last_day:%Y-%m-%d} ({now:%m/%d %H:%M} 갱신)", "total": len(data), "items": items,
    "note": f"{now:%H:%M}에 본 장중 가격입니다. 종가가 정해지면 단계가 바뀔 수 있고, 거래량도 아직 하루치가 아닙니다." if in_session else "",
    "rule": {"rise": REF_RISE, "lookback": LOOKBACK, "above": MAX_ABOVE, "near": NEAR, "ma": LONG_MA, "quiet": QUIET_DAYS, "cross": MAX_CROSS, "secret": SECRET_RISE, "ma20": MA20, "ma20recent": MA20_RECENT, "ma20quiet": MA20_QUIET, "ma20keep": MA20_KEEP, "take": TAKE_PROFIT, "stop": STOP_LOSS},
}
page = PAGE.replace("__DATA__", json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c"))
os.makedirs("public", exist_ok=True)

# ===== 지난 화면 보관: 거래일 20일 지난 화면과 1년 지난 목록은 지웁니다 =====
ARCHIVE_DAYS = 20             # 화면을 남겨 둘 거래일 수
LIST_DAYS = 365               # 목록(history)을 남겨 둘 날 수
import glob, shutil
calendar = sorted({d for df in data.values() for d in df.index[-60:]})
if not in_session:                                # 장 마감 뒤 확정된 화면만 보관
    os.makedirs("archive", exist_ok=True)
    back = (f'<p class="sub"><a href="../">← 오늘 화면으로</a> · <a href="../results.html">결과 추적</a> · '
            f'{last_day:%Y-%m-%d} 종가 기준으로 보관한 화면입니다.</p>')
    with open(f"archive/{last_day:%Y-%m-%d}.html", "w", encoding="utf-8") as fh:
        fh.write(page.replace("<!--NAV-->", back))
    print(f"오늘 화면 보관: archive/{last_day:%Y-%m-%d}.html")

def file_day(path):
    try:
        return pd.Timestamp(os.path.basename(path).split(".")[0])
    except ValueError:
        return None

if len(calendar) >= ARCHIVE_DAYS:
    oldest = calendar[-ARCHIVE_DAYS]               # 최근 20거래일의 첫날
    for path in glob.glob("archive/*.html"):
        d = file_day(path)
        if d is not None and d < oldest:
            os.remove(path)
            print(f"거래일 {ARCHIVE_DAYS}일 지난 화면 삭제: {path}")
for path in glob.glob("history/*.csv"):
    d = file_day(path)
    if d is not None and d < now.normalize() - pd.Timedelta(days=LIST_DAYS):
        os.remove(path)
        print(f"1년 지난 목록 삭제: {path}")

days = sorted((os.path.basename(p)[:-5] for p in glob.glob("archive/*.html")), reverse=True)
if days:
    options = "".join(f'<option value="archive/{d}.html">{d}</option>' for d in days)
    nav = ('<p class="sub">지난 화면 <select aria-label="지난 화면 고르기" '
           'onchange="if(this.value)location.href=this.value" style="font:inherit;padding:2px 6px">'
           f'<option value="">날짜 고르기</option>{options}</select></p>')
else:
    nav = ""
os.makedirs("public/archive", exist_ok=True)
for path in glob.glob("archive/*.html"):
    shutil.copy(path, "public/archive/")
nav = '<p class="sub"><a href="results.html">결과 추적 보기 →</a></p>' + nav
with open("public/index.html", "w", encoding="utf-8") as f:
    f.write(page.replace("<!--NAV-->", nav))
results = {"days": TRACK_DAYS, "take": TRACK_TAKE, "stop": TRACK_STOP, "lists": track_lists,
           "updated": f"{now:%Y-%m-%d %H:%M} 갱신" + (" · 장중이라 오늘 봉은 빼고 어제 종가까지로 계산" if in_session else "")}
with open("public/results.html", "w", encoding="utf-8") as f:
    f.write(RESULTS_PAGE.replace("__DATA__", json.dumps(results, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")))
print(f"public/results.html 저장 완료 (목록 {len(track_lists)}개)")
print(f"public/index.html 저장 완료 (지난 화면 {len(days)}개)")


