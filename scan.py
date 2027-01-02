"""기준선 스캐너: 주가를 받아 public/index.html 화면을 만듭니다. 계좌와 앱키는 쓰지 않습니다."""

# ===== 기준 정하기 =====
REF_RISE = 5.5        # 기준봉: 전날 종가보다 몇 % 이상 오른 양봉인가
LOOKBACK = 30         # 최근 몇 거래일 안에서 기준봉을 찾을 것인가
MIN_GAP = 1           # 기준봉과 돌파 사이에 기준선 아래로 마감한 날이 최소 며칠 있어야 하는가
MAX_ABOVE = 2.0       # 기준선보다 몇 %까지를 '2% 이내'로 나눌 것인가
REF_MAX_TOP = 5.0     # 기준봉 분류(첫 돌파·시크릿): 오늘 몸통 위끝이 기준봉 종가보다 몇 %를 넘게 높으면 뺄 것인가
NEAR = 2.0            # 기준선까지 몇 % 이내로 남은 종목을 '돌파 직전'으로 볼 것인가
LONG_MA = 240         # 세력선: 며칠 이동평균선을 볼 것인가
QUIET_DAYS = 60       # 세력선: 어제까지 최근 며칠 동안 조용했어야 하는가
MAX_CROSS = 2.0       # 세력선: 그동안 고가가 선을 최대 몇 %까지 넘어도 되는가
SECRET_RISE = REF_RISE  # 시크릿: 기준봉이 전날보다 몇 % 이상 오른 양봉이어야 하는가 (기준선의 기준봉과 같게)
SECRET_LOOKBACK = LOOKBACK  # 시크릿: 최근 며칠 안에서 가장 가까운 기준봉을 찾을 것인가
SECRET_WICK = False   # 시크릿: True면 오늘 아래꼬리(저가)까지 1/3 지점 위에 있어야 함
MA20 = 20             # 20일선: 며칠 이동평균선인가
MA20_RECENT = 5       # 20일선: 최근 며칠 안에 종가가 처음 돌파했는가 (오늘 포함)
MA20_QUIET = 20       # 20일선: 돌파하기 전 며칠 동안 종가가 한 번도 선 위에 마감하지 않았어야 하는가
MA20_KEEP = False     # 20일선: True면 오늘 종가도 20일선 위에 있는 종목만

CHART_DAYS = 20      # 카드 차트: 모든 분류를 최근 며칠(거래일)로 보여 줄 것인가
TREND_DAYS = 20      # 추세: 최근 며칠 안의 몸통 고점·저점(꼬리 제외)으로 볼 것인가 (이전 추세는 그 앞 같은 길이)
PIVOT = 2            # 추세: 앞뒤 며칠보다 높으면 고점, 낮으면 저점으로 볼 것인가
FLAT = 0.5           # 추세: 두 고점(저점) 차이가 이 % 이내면 수평으로 보고 '변동'으로 판단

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
import numpy as np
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
# 이름에 들어간 글자로 추측하지 않고, 실제로 쓰는 분류를 받아 옵니다.
#  - 섹터: WICS(에프앤가이드 산업분류) 10개 섹터 — 국내 증권사 리포트·지수에서 쓰는 기준
#  - 업종: 네이버 증권 업종(79개) — 증권사 앱·네이버 증권에서 보는 세부 업종
# WICS에 없는 종목은 같은 네이버 업종 종목들이 가장 많이 속한 섹터를 따릅니다.
WICS_CODES = {"G10": "에너지", "G15": "소재", "G20": "산업재", "G25": "경기관련소비재", "G30": "필수소비재",
              "G35": "건강관리", "G40": "금융", "G45": "IT", "G50": "커뮤니케이션서비스", "G55": "유틸리티"}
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

def naver_industry():
    """네이버 증권 업종 목록 → 업종마다 속한 종목. {종목코드: 업종 이름}
    2026년 11월 네이버 증권 개편으로 예전 페이지(finance.naver.com/sise/sise_group)는 새 사이트로 넘어가므로
    새 사이트 화면이 쓰는 JSON(m.stock.naver.com/api/stocks/industry)을 읽습니다."""
    groups = {}
    for page in range(1, 6):                         # 업종 목록도 100개씩 나뉘어 있으므로 끝까지 넘김
        res = requests.get(API, params={"page": page, "pageSize": 100}, headers=JSON_HEAD)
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
                    r = session().get(f"{API}/{no}", params={"page": page, "pageSize": 100}, headers=JSON_HEAD)
                    r.raise_for_status()
                    break
                except Exception:
                    time.sleep(1 + attempt)
            else:
                return no, seen & set(INFO)
            got = (set(re.findall(r'"\w*[cC]ode"\s*:\s*"(\d{6})"', r.text))      # itemCode 같은 '코드' 필드
                   or set(re.findall(r'"(\d{6})"', r.text)))                      # 없으면 6자리 문자열 전부
            if not got - seen:                       # 새 종목코드가 더 안 나오면 끝
                break
            seen |= got
        return no, seen & set(INFO)
    found = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for no, codes in pool.map(members, groups):
            for code in codes:
                found.setdefault(code, groups[no])
    if not found:
        print("  업종별 종목을 찾지 못했습니다. 업종 수:", len(groups))
    return found, len(groups)

def wics_sector():
    """WICS 10개 섹터 구성종목. {종목코드: 섹터 이름}"""
    url = "http://www.wiseindex.com/Index/GetIndexComponets"
    for back in range(10):                       # 주말·휴일이면 하루씩 앞으로
        dt = (now - pd.Timedelta(days=back)).strftime("%Y%m%d")
        res = requests.get(url, params={"ceil_yn": 0, "dt": dt, "sec_cd": "G10"})
        if back == 0:
            print(f"  WICS: HTTP {res.status_code}, {len(res.content):,}바이트, 앞부분 {res.text[:120]!r}")
        if res.json().get("list"):
            break
    else:
        return {}
    found = {}
    for sec_cd, sec_name in WICS_CODES.items():
        for row in requests.get(url, params={"ceil_yn": 0, "dt": dt, "sec_cd": sec_cd}).json().get("list", []):
            found[str(row.get("CMP_CD", "")).zfill(6)] = sec_name
    return found

try:
    INDUSTRY, n_groups = naver_industry()
except Exception as e:
    INDUSTRY, n_groups = {}, 0
    print("네이버 업종을 받지 못했습니다:", repr(e)[:300])
try:
    WICS = wics_sector()
except Exception as e:
    WICS = {}
    print("WICS 섹터를 받지 못했습니다:", repr(e)[:300])

# WICS에 없는 종목: 같은 네이버 업종에서 가장 많은 섹터
by_industry = {}
for code, ind in INDUSTRY.items():
    if code in WICS:
        by_industry.setdefault(ind, []).append(WICS[code])
MAJOR = {ind: max(set(v), key=v.count) for ind, v in by_industry.items()}

# 위 두 곳을 모두 받지 못한 날에만 쓰는 예전 방식 (KRX 상장정보의 표준산업분류 이름으로 묶기)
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

def old_sector(industry, product):
    if "소프트웨어" in industry:                     # '전자부품, 컴퓨터...' 같은 이름과 섞이지 않게 먼저 확인
        sector = "소프트웨어·인터넷"
    else:
        sector = next((s for s, words in BY_INDUSTRY if any(w in industry for w in words)), "기타 서비스")
    if sector in KEEP:
        return sector
    found = [(product.find(w), s) for w, s in BY_PRODUCT.items() if w in product[:20]]   # 앞쪽에 적힌 대표 제품만
    return min(found)[1] if found else sector

PRODUCT, KSIC = {}, {}
try:
    desc = fdr.StockListing("KRX-DESC").fillna("")
    if "Products" in desc.columns:
        PRODUCT = dict(zip(desc["Code"], desc["Products"].astype(str)))
        KSIC = dict(zip(desc["Code"], desc["Industry"].astype(str)))
    else:
        PRODUCT = dict(zip(desc["Code"], desc["Industry"].astype(str)))
        KSIC = dict(zip(desc["Code"], desc["Sector"].astype(str)))
except Exception as e:
    print("주요 제품 정보를 받지 못했습니다:", type(e).__name__)

def sector_of(code):
    industry = INDUSTRY.get(code, "")
    sector = WICS.get(code) or MAJOR.get(industry) or (industry if not WICS else "")
    if not sector and not INDUSTRY and not WICS and code in KSIC:     # 둘 다 실패한 날만
        return old_sector(KSIC[code], PRODUCT.get(code, "")), KSIC[code], PRODUCT.get(code, "")
    return sector or "분류 없음", industry, PRODUCT.get(code, "")

SECTOR = {code: sector_of(code) for code in INFO}
if not INDUSTRY and not WICS:
    print("※ 네이버 업종·WICS를 모두 받지 못해 오늘은 예전 방식(표준산업분류 이름)으로 섹터를 나눴습니다.")
print(f"분류: 네이버 업종 {n_groups}개 ({sum(c in INDUSTRY for c in INFO)}종목), "
      f"WICS 섹터 {sum(c in WICS for c in INFO)}종목 + 업종으로 채움 {sum(c not in WICS and SECTOR[c][0] != '분류 없음' for c in INFO)}종목, "
      f"분류 없음 {sum(SECTOR[c][0] == '분류 없음' for c in INFO)}종목")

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
        if (max(o[last], c[last]) / line - 1) * 100 > REF_MAX_TOP:
            return None                              # 오늘 몸통 위끝이 기준봉보다 5% 넘게 높음 → 제외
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
    # 기준봉(최근 30거래일 안에서 가장 가까운, 5.5% 이상 오른 양봉)의 몸통 위쪽 1/3 위에 오늘 캔들이 있는지 확인
    o, l, c = (df[x].to_numpy(dtype=float) for x in ["Open", "Low", "Close"])
    last = len(df) - 1
    for ref in range(last - 1, max(1, last - SECRET_LOOKBACK) - 1, -1):   # 어제부터 거꾸로 (오늘 봉은 제외)
        if c[ref] > o[ref] and (c[ref] / c[ref - 1] - 1) * 100 >= SECRET_RISE:
            break                                    # 가장 가까운 기준봉
    else:
        return None                                  # 기간 안에 기준봉이 없음
    if (max(o[last], c[last]) / c[ref] - 1) * 100 > REF_MAX_TOP:
        return None                                  # 오늘 몸통 위끝이 기준봉보다 5% 넘게 높음 → 제외
    level = c[ref] - (c[ref] - o[ref]) / 3           # 기준봉 몸통의 위쪽 1/3이 시작되는 가격
    bottom = l[last] if SECRET_WICK else min(o[last], c[last])  # 오늘 캔들의 아래쪽 끝
    return (level, ref) if bottom >= level else None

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

def trend_of(df):
    o, c = df["Open"].to_numpy(), df["Close"].to_numpy()
    h, l = np.maximum(o, c), np.minimum(o, c)        # 꼬리는 빼고 캔들 몸통의 위끝·아래끝
    last = len(df) - 1
    now_label, hi, lo = trend_at(h, l, last)
    lines = {}
    before = ""
    if last - TREND_DAYS >= TREND_DAYS + PIVOT:      # 앞 20일을 볼 만큼 봉이 있을 때
        before, bhi, blo = trend_at(h, l, last - TREND_DAYS)
        lines.update({"bhi": (bhi, h), "blo": (blo, l)})
    lines.update({"hi": (hi, h), "lo": (lo, l)})
    lines = {k: [[int(i), round(float(v[i]), 2)] for i in pts] + [d] for k, ((pts, d), v) in lines.items()}
    flow = FLOW.get((before, now_label), now_label)
    turn = flow if flow.endswith("전환") else ""
    return {"trend": now_label, "trendBefore": before, "flow": flow, "turn": turn}, lines

last_day = max(df.index[-1] for df in data.values())
items = []
for stock_code, df in data.items():
    name, market_name, warn = INFO[stock_code]
    if df.index[-1] != last_day:                     # 거래정지 등으로 최신 봉이 없는 종목 제외
        continue
    c, v = df["Close"], df["Volume"]
    ohlcv = df[["Open", "High", "Low", "Close", "Volume"]].astype(float).round(2)
    sector, industry, product = SECTOR.get(stock_code, ("분류 없음", "", ""))
    trend, trend_lines = trend_of(df)
    first = len(items)
    base = {"code": stock_code, "name": name, "market": market_name, "warn": warn,
            "sector": sector, "industry": industry, "product": product[:60],
            "price": float(c.iloc[-1]), "change": float((c.iloc[-1] / c.iloc[-2] - 1) * 100),
            "vol": float(v.iloc[-1] / v.iloc[-21:-1].mean()),
            "money": float(c.iloc[-1] * v.iloc[-1]),      # 거래대금(대략)
            **trend}

    found = current_stage(df)
    if found:
        stage, ref, above = found
        start = max(0, len(df) - CHART_DAYS)          # 차트는 최근 20거래일 (기준봉이 그보다 앞이면 차트 밖)
        items.append({**base, "stage": stage, "line": float(c.iloc[ref]), "above": float(above),
                      "wait": len(df) - 1 - ref, "refDay": df.index[ref].strftime("%m/%d"),
                      "bars": ohlcv.iloc[start:].values.tolist(), "ref": ref - start})

    touched = touch_long_line(df)
    if touched:
        line, past_high = touched
        show = CHART_DAYS
        items.append({**base, "stage": "long", "line": float(line[-1]), "above": float((c.iloc[-1] / line[-1] - 1) * 100),
                      "pastHigh": past_high, "bars": ohlcv.iloc[-show:].values.tolist(),
                      "ma": [round(float(x), 2) for x in line[-show:]]})
    crossed = cross_ma20(df)
    if crossed:
        b, line = crossed
        show = CHART_DAYS
        items.append({**base, "stage": "ma20", "line": float(line[-1]), "above": float((c.iloc[-1] / line[-1] - 1) * 100),
                      "crossDay": df.index[b].strftime("%m/%d"), "since": len(df) - 1 - b,
                      "crossAbove": float((c.iloc[b] / line[b] - 1) * 100),
                      "bars": ohlcv.iloc[-show:].values.tolist(),
                      "ma": [round(float(x), 2) for x in line[-show:]]})
    found = secret_candle(df)
    if found is not None:
        level, sref = found
        bars = ohlcv.iloc[-CHART_DAYS:].values.tolist()
        # 오늘 종가가 기준봉 종가를 넘었나: 넘으면 초과시크릿, 못 넘으면 잠재시크릿
        # (장중 실행이면 지금 가격으로 임시 분류 → 장 마감 뒤 실행에서 확정 종가로 다시 나뉘고, 목록 저장도 그때만 함)
        stage = "secretUp" if c.iloc[-1] > c.iloc[sref] else "secretWait"
        items.append({**base, "stage": stage, "line": float(level), "above": float((c.iloc[-1] / level - 1) * 100),
                      "top": float(c.iloc[sref]), "prevRise": float((c.iloc[sref] / c.iloc[sref - 1] - 1) * 100),
                      "wait": len(df) - 1 - sref, "refDay": df.index[sref].strftime("%m/%d"),
                      "lowOk": bool(df["Low"].iloc[-1] >= level), "bars": bars, "ref": sref - (len(df) - len(bars))})
    for item in items[first:]:                       # 추세선을 이 종목 차트의 봉 위치에 맞춤
        shift = len(df) - len(item["bars"])
        item["tl"] = {k: [[i - shift, v] for i, v in pts[:2]] + [pts[2]] for k, pts in trend_lines.items()}
items.sort(key=lambda x: abs(x["above"]))            # 기준선에 가까운 순서

labels = {"buy": "첫 돌파 (2% 이내)", "over": "첫 돌파 (2% 초과)", "near": "돌파 직전", "long": "세력선", "secretUp": "초과시크릿", "secretWait": "잠재시크릿", "ma20": "20일선 돌파"}
print(f"기준일 {last_day.date()}")
for key, label in labels.items():
    found = pd.Series([x["sector"] for x in items if x["stage"] == key], dtype=object).value_counts()
    print(f"{label}: {found.sum()}개  " + ", ".join(f"{k} {v}" for k, v in found.items()))


# ===== 오늘 목록 저장: 결과 추적이 일주일 뒤에 이 목록으로 결과를 계산합니다 (1년 뒤 자동 삭제) =====
in_session = last_day == now.normalize() and now.hour < 16
if not in_session:                                # 장이 끝난 뒤에만 저장 (장중 가격은 바뀔 수 있음)
    os.makedirs("history", exist_ok=True)
    keep = ["stage", "code", "name", "market", "sector", "industry", "trend_before", "trend", "flow", "price", "line"]
    saved = pd.DataFrame([{k: x.get("trendBefore") if k == "trend_before" else x.get(k) for k in keep} for x in items], columns=keep)
    saved.to_csv(f"history/{last_day:%Y-%m-%d}.csv", index=False, encoding="utf-8-sig")
    print(f"오늘 목록 저장: history/{last_day:%Y-%m-%d}.csv ({len(saved)}건)")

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
.code{color:var(--sub);font-size:13px}.tb{display:inline-block;margin-left:6px;padding:0 6px;border-radius:4px;border:1px solid currentColor;font-size:12px;font-weight:700}.tb.up{color:var(--up)}.tb.down{color:var(--down)}.tb.flat{color:var(--sub)}.tb.turn.up{background:var(--up);border-color:var(--up);color:var(--card)}.tb.turn.down{background:var(--down);border-color:var(--down);color:var(--card)}.price{text-align:right;font-weight:700;white-space:nowrap}.u{color:var(--up)}.d{color:var(--down)}
svg{display:block;width:100%;height:auto;margin:8px 0}dl{display:grid;grid-template-columns:1fr 1fr;gap:4px 14px;margin:0}dl div{display:flex;justify-content:space-between;border-top:1px solid var(--rule);padding-top:4px}
dt{color:var(--sub);font-size:13px}dd{margin:0;font-weight:600;font-size:14px}.f{margin-top:8px}.f button{min-height:40px;padding:4px 12px;font-size:14px}.bad{display:inline-block;margin-left:6px;padding:0 6px;border-radius:4px;background:var(--warn);color:var(--warnink);font-size:12px;font-weight:700}@media(max-width:600px){#sectors{flex-wrap:nowrap;overflow-x:auto;padding-bottom:4px}#sectors button{flex:none}}#more[hidden]{display:none}#more:not([hidden]){display:block;margin:18px auto 0}.sec{grid-column:1/-1;font-size:17px;margin:12px 0 -4px;padding-bottom:6px;border-bottom:2px solid var(--ink)}.sec small{color:var(--sub);font-weight:400;font-size:14px;margin-left:6px}.biz{color:var(--sub);font-size:13px;margin:6px 0 0}.names{grid-column:1/-1;background:var(--card);border:1px solid var(--rule);border-radius:10px;padding:14px}.names h3{font-size:17px;margin:0 0 8px}.names h3 small{color:var(--sub);font-weight:400;font-size:14px;margin-left:6px}.names ul{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:0 12px}.names li button{width:100%;text-align:left;border:0;border-bottom:1px solid var(--rule);border-radius:0;background:none;padding:6px 2px;overflow-wrap:anywhere}.names.both{border:2px solid var(--ink)}.names.both ul{grid-template-columns:repeat(auto-fill,minmax(min(100%,280px),1fr))}.names .in{display:block;color:var(--sub);font-size:13px}.none{padding:30px 0;color:var(--sub)}footer{color:var(--sub);font-size:13px;margin-top:26px;border-top:1px solid var(--rule);padding-top:12px}
</style></head><body><main>
<h1>기준선 스캐너</h1><p class="sub" id="sub"></p><!--NAV--><div id="warn"></div>
<div class="bar"><div class="tabs" id="tabs"></div><div class="tabs f" id="filters"></div><div class="tabs f" id="trends" aria-label="추세"></div><div class="tabs f" id="sectors" aria-label="섹터"></div><input id="q" type="search" placeholder="종목 이름이나 코드 찾기" aria-label="종목 찾기"></div>
<p id="what" aria-live="polite"></p><section id="list"></section><button id="more" hidden></button>
<footer>추세: 꼬리는 빼고 캔들 몸통의 위끝(시가·종가 중 높은 값)과 아래끝(낮은 값)으로 봅니다. 최근 20거래일의 몸통 고점끼리 이은 선과 몸통 저점끼리 이은 선이 둘 다 오르면 상승, 둘 다 내리면 하락, 서로 다르거나 거의 수평이면 변동입니다. 그 앞 20거래일(21~40거래일 전)도 같은 방법으로 보고 "앞 → 최근"으로 이름을 붙입니다: 하락→상승은 상승 전환, 상승→하락은 하락 전환, 상승→상승은 상승 지속, 하락→하락은 하락 지속, 변동→상승은 변동 후 상승, 변동→하락은 변동 후 하락, 상승→변동·하락→변동은 상승 후 변동·하락 후 변동, 변동→변동은 변동 지속입니다. 차트의 빨간 선은 오르는 선, 파란 선은 내리는 선이고, 흐린 점선은 앞 20일의 선입니다(차트에 그 기간이 보이는 분류만).<br>조건에 맞는 모양을 찾아 줄 뿐, 매수 추천이 아닙니다. 주문 전에 증권사 앱에서 현재가와 공시를 확인하세요.</footer>
</main><script>
const D=__DATA__;
const S=[["buy",`첫 돌파 ${D.rule.above}% 이내`,`기준봉 이후 처음으로 양봉이 기준선을 넘었고, 아직 기준선 가까이에 있는 종목입니다.`],
["over",`첫 돌파 ${D.rule.above}% 초과`,`처음으로 기준선을 넘었지만, 이미 ${D.rule.above}%보다 높이 올라간 종목입니다. 오늘 몸통 위끝이 기준봉 종가보다 ${D.rule.maxTop}% 넘게 높은 종목은 뺍니다.`],
["near","돌파 직전",`아직 종가가 한 번도 기준선을 넘지 못했고, 기준선까지 ${D.rule.near}% 이내로 남은 종목입니다.`],
["long","세력선",`최근 ${D.rule.quiet}거래일 동안 ${D.rule.ma}일선을 넘지 않았거나 ${D.rule.cross}% 이내로만 걸쳤다가, 오늘 새로 ${D.rule.ma}일선에 닿은 종목입니다.`],
["secretUp","초과시크릿",`기준봉(최근 ${D.rule.lookback}거래일 안에서 가장 가까운, ${D.rule.secret}% 이상 오른 양봉)의 몸통 위쪽 1/3 지점보다 위에 오늘 캔들의 몸통이 있고, 종가가 기준봉 종가를 넘은 종목입니다. 오늘 몸통 위끝이 기준봉 종가보다 ${D.rule.maxTop}% 넘게 높은 종목은 뺍니다. ${D.note?"지금은 장중이라 지금 가격으로 임시로 나눈 것이고, 장 마감 뒤 갱신에서 확정된 종가로 다시 나뉩니다.":""}`],
["secretWait","잠재시크릿",`기준봉(최근 ${D.rule.lookback}거래일 안에서 가장 가까운, ${D.rule.secret}% 이상 오른 양봉)의 몸통 위쪽 1/3 지점보다 위에 오늘 캔들의 몸통이 있지만, 종가가 아직 기준봉 종가를 넘지 못한 종목입니다. ${D.note?"지금은 장중이라 지금 가격으로 임시로 나눈 것이고, 장 마감 뒤 갱신에서 확정된 종가로 다시 나뉩니다.":""}`],
["ma20",`${D.rule.ma20}일선 돌파`,`최근 ${D.rule.ma20recent}거래일 안에 종가가 ${D.rule.ma20}일선을 돌파했고, 그 전 ${D.rule.ma20quiet}거래일 동안은 한 번도 ${D.rule.ma20}일선 위에서 마감하지 않은 종목입니다.${D.rule.ma20keep?" 오늘 종가도 선 위에 있는 종목만 보여 줍니다.":""}`]];
const $=id=>document.getElementById(id),won=n=>Math.round(n).toLocaleString("ko-KR")+"원",pct=n=>(n>0?"+":"")+n.toFixed(1)+"%";
let mk="전체",big=false,lim=40,sc="",tr="";const ok0=x=>(mk==="전체"||x.market===mk)&&(!big||x.money>=1e9),isTr=(x,t)=>(x.flow||x.trend)===t,ok=x=>ok0(x)&&(!tr||isTr(x,tr));
const FLOWS=["상승 전환","변동 후 상승","상승 지속","하락 후 변동","변동 지속","상승 후 변동","하락 지속","변동 후 하락","하락 전환","상승","변동","하락"];
const TC=t=>t==="상승"?"up":t==="하락"?"down":"flat";
function tlines(x,X,y,clip){if(!x.tl)return"";const n=x.bars.length-1;let s=`<defs><clipPath id="${clip.id}"><rect x="${clip.x}" y="0" width="${clip.w}" height="${clip.h}"/></clipPath></defs><g clip-path="url(#${clip.id})">`;
const cut=n-D.rule.trendDays+.5;if(x.tl.bhi&&cut>0)s+=`<line x1="${X(cut)}" x2="${X(cut)}" y1="${clip.t}" y2="${clip.h}" stroke="var(--sub)" stroke-dasharray="1 3"/><text x="${X(cut)-3}" y="${clip.t+9}" font-size="10" text-anchor="end" fill="var(--sub)">앞 ${D.rule.trendDays}일</text><text x="${X(cut)+3}" y="${clip.t+9}" font-size="10" fill="var(--sub)">최근 ${D.rule.trendDays}일</text>`;
["bhi","blo"].forEach(k=>{if(!x.tl[k])return;const[a,b,d]=x.tl[k];if(a[0]===b[0])return;const c=d>0?"var(--up)":d<0?"var(--down)":"var(--sub)";s+=`<line x1="${X(a[0])}" y1="${y(a[1])}" x2="${X(b[0])}" y2="${y(b[1])}" stroke="${c}" stroke-width="1.4" stroke-dasharray="6 3" opacity=".55"/>`});
["hi","lo"].forEach(k=>{const[a,b,d]=x.tl[k];if(!a||!b||a[0]===b[0])return;const c=d>0?"var(--up)":d<0?"var(--down)":"var(--sub)",k2=(b[1]-a[1])/(b[0]-a[0]),e=a[1]+k2*(n-a[0]);
s+=`<line x1="${X(a[0])}" y1="${y(a[1])}" x2="${X(b[0])}" y2="${y(b[1])}" stroke="${c}" stroke-width="1.6"/>`;if(n>b[0])s+=`<line x1="${X(b[0])}" y1="${y(b[1])}" x2="${X(n)}" y2="${y(e)}" stroke="${c}" stroke-width="1.2" stroke-dasharray="3 3"/>`;
[a,b].forEach(p=>s+=`<circle cx="${X(p[0])}" cy="${y(p[1])}" r="2.6" fill="${c}"/>`)});return s+"</g>"}const eok=n=>n>=1e8?Math.round(n/1e8).toLocaleString("ko-KR")+"억 원":"1억 원 미만";
let cur=(S.find(s=>D.items.some(x=>x.stage===s[0]))||S[0])[0];
$("sub").textContent=`${D.day} 기준 · ${D.total}개 종목 검사 · 기준봉: 최근 ${D.rule.lookback}거래일 안에 +${D.rule.rise}% 이상 오른 양봉 중 아직 넘지 않은 가장 가까운 것`;
if(D.note){const w=document.createElement("p");w.className="warn";w.textContent=D.note;$("warn").append(w)}
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
const shares=n=>n>=1e8?(n/1e8).toFixed(1)+"억주":n>=1e4?Math.round(n/1e4).toLocaleString("ko-KR")+"만주":Math.round(n).toLocaleString("ko-KR")+"주";
function chart(x){const W=340,H=180,L=4,R=58,T=20,B=8,VT=192,VH=44,b=x.bars,hi=Math.max(...b.map(v=>v[1]),...(x.ma||[x.top||x.line*(1+D.rule.above/100)])),lo=Math.min(...b.map(v=>v[2]),...(x.ma||[x.line])),vm=Math.max(...b.map(v=>v[4]))||1,y=v=>T+(hi-v)/(hi-lo||1)*(H-T-B),w=(W-L-R)/b.length,X=i=>L+w*(i+.5);
let s=`<svg viewBox="0 0 ${W} ${VT+VH+2}" role="img" aria-label="일봉 차트와 거래량">`;
b.forEach((v,i)=>{const up=v[3]>=v[0],c=up?"var(--up)":"var(--down)",a=y(Math.max(v[0],v[3])),z=y(Math.min(v[0],v[3]));
s+=`<line x1="${X(i)}" x2="${X(i)}" y1="${y(v[1])}" y2="${y(v[2])}" stroke="${c}"/><rect x="${X(i)-w*.35}" y="${a}" width="${w*.7}" height="${Math.max(1,z-a)}" fill="${c}"/><rect x="${X(i)-w*.35}" y="${VT+VH*(1-v[4]/vm)}" width="${w*.7}" height="${VH*v[4]/vm}" fill="${c}"/>`});
s+=tlines(x,X,y,{id:"c"+x.code+x.stage,x:L,w:W-R-L+2,h:H+2,t:2});
s+=`<line x1="${L}" x2="${W-R+2}" y1="${VT+VH}" y2="${VT+VH}" stroke="var(--rule)"/><text x="${W-R+5}" y="${VT+12}" font-size="11" fill="var(--sub)">거래량</text><text x="${W-R+5}" y="${VT+27}" font-size="11" fill="var(--ink)">${shares(b[b.length-1][4])}</text>`;
if(x.ma)return s+`<polyline points="${x.ma.map((v,i)=>X(i)+","+y(v)).join(" ")}" fill="none" stroke="var(--line)" stroke-width="1.6"/><text x="${W-R+5}" y="${y(x.line)+4}" font-size="11" fill="var(--line)">${Math.round(x.line).toLocaleString()}</text></svg>`;
const r0=Math.max(0,x.ref);
s+=`<line x1="${x.ref<0?L:X(r0)}" x2="${W-R+2}" y1="${y(x.line)}" y2="${y(x.line)}" stroke="var(--line)" stroke-dasharray="5 3"/><text x="${W-R+5}" y="${y(x.line)+4}" font-size="11" fill="var(--line)">${Math.round(x.line).toLocaleString()}</text>`;
const m=(i,t)=>`<text x="${Math.max(18,Math.min(X(i),W-R-14))}" y="${Math.max(10,y(b[i][1])-5)}" font-size="11" font-weight="700" text-anchor="middle" fill="var(--ink)">${t}</text>`;
s+=x.ref<0?`<text x="${L+2}" y="12" font-size="11" font-weight="700" fill="var(--ink)">◀ 기준봉 ${x.refDay||""} (차트 밖)</text>`:m(x.ref,"기준봉");const z=x.top||x.line*(1+D.rule.above/100);s+=`<line x1="${x.ref<0?L:X(r0)}" x2="${W-R+2}" y1="${y(z)}" y2="${y(z)}" stroke="var(--up)" stroke-dasharray="2 3"/>`;return s+"</svg>"}
function draw(){const q=$("q").value.trim().toLowerCase();$("tabs").replaceChildren(...S.map(s=>{const n=D.items.filter(x=>ok(x)&&x.stage===s[0]).length,e=el("button","",`${s[1]} ${n}`);e.setAttribute("aria-pressed",!q&&s[0]===cur);e.onclick=()=>{cur=s[0];lim=40;sc="";$("q").value="";draw()};return e}));
const nb=el("button","","이름 목록");nb.setAttribute("aria-pressed",!q&&cur==="names");nb.onclick=()=>{cur="names";sc="";$("q").value="";draw()};$("tabs").prepend(nb);
const fb=(t,on,f)=>{const e=el("button","",t);e.setAttribute("aria-pressed",on);e.onclick=()=>{f();lim=40;draw()};return e};$("filters").replaceChildren(...["전체","코스닥","코스피"].filter(m=>m==="전체"||D.items.some(x=>x.market===m)).map(m=>fb(m,mk===m,()=>mk=m)),fb("거래대금 10억 이상만",big,()=>big=!big));
{const base=D.items.filter(x=>ok0(x)&&(q?(x.name+x.code).toLowerCase().includes(q):cur==="names"||x.stage===cur));
const cntF=t=>base.filter(x=>isTr(x,t)).length;$("trends").replaceChildren(fb("모든 추세",!tr,()=>tr=""),...FLOWS.filter(t=>cntF(t)||tr===t).map(t=>fb(`${t} ${cntF(t)}`,tr===t,()=>tr=t)))}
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
$("list").replaceChildren(...(it.length?it.slice(0,lim).flatMap(x=>{const top=[];if(x.sector!==before){before=x.sector;const e=el("h3","sec",x.sector);e.append(el("small","",cnt[x.sector]+"개"));top.push(e)}const c=el("article"),t=el("div","top"),l=el("div"),h=el("h2"),a=el("a","",x.name);a.href="https://finance.naver.com/item/main.naver?code="+x.code;a.target="_blank";a.rel="noopener";h.append(a);l.append(h,el("span","code",x.code+" · "+x.market+(q?" · "+S.find(s=>s[0]===x.stage)[1]:"")));if(x.trend)l.append(el("span","tb "+TC(x.trend)+(x.turn?" turn":""),x.flow||x.trend));if(x.warn)l.append(el("span","bad",x.warn));
const p=el("div","price",won(x.price));p.append(el("div",x.change>0?"u":x.change<0?"d":"",pct(x.change)));t.append(l,p);const g=el("div");g.innerHTML=chart(x);const dl=el("dl");
const f=x.stage==="ma20"?[[`${D.rule.ma20}일선`,won(x.line)],["현재가 위치",pct(x.above)],["돌파일",`${x.crossDay} (${x.since?x.since+"일 전":"오늘"})`],["돌파일 종가",`선보다 ${pct(x.crossAbove)}`],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]]:x.ma?[[`${D.rule.ma}일선`,won(x.line)],["현재가 위치",pct(x.above)],[`지난 ${D.rule.quiet}일`,x.pastHigh<0?"닿은 적 없음":`최고 ${pct(x.pastHigh)}`],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]]:x.top?[["기준봉",`${x.refDay} (${pct(x.prevRise)})`],["위쪽 1/3 지점",won(x.line)],["기준봉 종가",won(x.top)],[D.note?"기준봉 종가 대비 (장중)":"기준봉 종가 대비",`${pct((x.price/x.top-1)*100)} ${x.price>x.top?"넘음":"못 넘음"}`],["아래꼬리",x.lowOk?"1/3 위 유지":"1/3 아래 다녀옴"],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]]:[["기준선",won(x.line)],[`+${D.rule.above}% 선`,won(x.line*(1+D.rule.above/100))],["기준선 대비",pct(x.above)],["기준봉",`${x.refDay} (${x.wait}일 전)`],["거래량(20일 평균)",x.vol.toFixed(1)+"배"],["거래대금",eok(x.money)]];if(x.stage!=="near"&&!x.ma&&!x.top)f.push([`+${D.rule.take}% 가격`,won(x.price*(1+D.rule.take/100))],[`-${D.rule.stop}% 가격`,won(x.price*(1-D.rule.stop/100))]);
if(x.trend)f.push(["추세 흐름",(x.trendBefore?`${x.trendBefore} → `:"")+x.trend]);f.forEach(([k,v])=>{const d=el("div");d.append(el("dt","",k),el("dd","",v));dl.append(d)});c.append(t);const bz=[x.industry,x.product].filter(Boolean).join(" · ");if(bz)c.append(el("p","biz",bz));c.append(g,dl);return[...top,c]}):[el("p","none",q?"찾는 종목이 없습니다.":"이 조건에 맞는 종목이 없습니다. 다른 단계나 필터를 눌러 보세요.")]))}
$("q").oninput=()=>{lim=40;draw()};$("more").onclick=()=>{lim+=40;draw()};draw();
</script></body></html>
'''


in_session = last_day == now.normalize() and now.hour < 16
payload = {
    "day": f"{last_day:%Y-%m-%d} ({now:%m/%d %H:%M} 갱신)", "total": len(data), "items": items,
    "note": f"{now:%H:%M}에 본 장중 가격입니다. 종가가 정해지면 단계가 바뀔 수 있고, 거래량도 아직 하루치가 아닙니다." if in_session else "",
    "rule": {"rise": REF_RISE, "lookback": LOOKBACK, "above": MAX_ABOVE, "near": NEAR, "ma": LONG_MA, "quiet": QUIET_DAYS, "cross": MAX_CROSS, "secret": SECRET_RISE, "maxTop": REF_MAX_TOP, "ma20": MA20, "ma20recent": MA20_RECENT, "ma20quiet": MA20_QUIET, "ma20keep": MA20_KEEP, "take": TAKE_PROFIT, "stop": STOP_LOSS, "trendDays": TREND_DAYS},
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
    back = (f'<p class="sub"><a href="../">← 오늘 화면으로</a> · <a href="../middle/">중간 점검</a> · <a href="../track/">결과 추적</a> · <a href="../surge/">급등 분석</a> · '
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
nav = '<p class="sub"><a href="middle/">중간 점검 →</a> · <a href="track/">결과 추적 →</a> · <a href="surge/">급등 분석 →</a></p>' + nav
for folder in ("track", "middle", "surge"):                           # 결과 추적(track.py)·중간 점검(middle.py)·급등 분석(surge.py)이 만든 사이트를 함께 올림
    if os.path.isdir(folder):
        shutil.copytree(folder, f"public/{folder}", dirs_exist_ok=True)
with open("public/index.html", "w", encoding="utf-8") as f:
    f.write(page.replace("<!--NAV-->", nav))
print(f"public/index.html 저장 완료 (지난 화면 {len(days)}개)")


