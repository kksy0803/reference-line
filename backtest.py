# -*- coding: utf-8 -*-
"""
급등주 포착 검증 (후보 ② 횡보 후 돌파 / 후보 ④ 모멘텀 추격)

지난 DAYS 거래일 동안 당일 고가가 전일 종가 대비 +RISE% 이상이었던 종목-날짜를 찾고,
야후 파이낸스 2분봉으로 장중을 다시 돌려 보면서
  - 두 조건식이 그날 신호를 냈는지 (포착률)
  - 신호 가격에 샀다면 60분 안에 +3%(또는 +5%)와 -1% 중 어디에 먼저 닿았는지
  - 신호 뒤 당일 고가까지 얼마나 남아 있었는지
를 셉니다. 결과는 GitHub Actions 요약(Summary)과 CSV로 남깁니다.

키움 조건식(1분봉 기준)을 2분봉으로 옮기면서 생기는 차이는 맨 아래 '주의' 칸에 적어 둡니다.
"""
import os, sys, time, math, random, datetime as dt
import pandas as pd
import numpy as np

DAYS    = int(os.environ.get("BT_DAYS", "22"))     # 지난 몇 거래일을 볼지 (약 한 달)
RISE    = float(os.environ.get("BT_RISE", "15"))   # 고가 기준 상승률 %
CONTROL = int(os.environ.get("BT_CONTROL", "400")) # 비교군(고가 +4~15%) 최대 종목-날짜 수
SLIP    = 0.2     # 진입 미끄러짐 % (알림 보고 주문하는 사이 더 비싸게 산다고 가정)
COST    = 0.25    # 수수료+세금 % (총 손익 계산에만 사용)
STOP    = 1.0     # 손절 %
TAKES   = (3.0, 5.0)
HOLD    = 30      # 2분봉 30개 = 60분
OUT     = os.environ.get("BT_OUT", "bt_out")

# ───────────── 데이터 받기 (야후) ─────────────
def listing():
    import FinanceDataReader as fdr
    df = fdr.StockListing("KRX")
    df = df[df["Market"].isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"])]
    df = df[df["Code"].str.fullmatch(r"\d{6}")]
    bad = df["Name"].str.contains(r"스팩|ETN|우$|우B$|우C$|\(전환\)", regex=True)
    df = df[~bad]
    out = {}
    for _, r in df.iterrows():
        suf = ".KS" if r["Market"] == "KOSPI" else ".KQ"
        out[r["Code"] + suf] = (r["Code"], r["Name"])
    return out

def daily_all(tickers, start, end):
    import yfinance as yf
    frames = {}
    lst = list(tickers)
    for i in range(0, len(lst), 150):
        part = lst[i:i + 150]
        for tries in range(3):
            try:
                d = yf.download(part, start=start, end=end, interval="1d", group_by="ticker",
                                auto_adjust=False, threads=True, progress=False)
                break
            except Exception as e:
                print("  일봉 재시도", tries + 1, e); time.sleep(5)
        else:
            continue
        for t in part:
            try:
                x = d[t] if isinstance(d.columns, pd.MultiIndex) else d
                x = x.dropna(subset=["Open", "High", "Low", "Close"])
                if len(x):
                    x.index = pd.to_datetime(x.index).date
                    frames[t] = x
            except KeyError:
                pass
        print(f"  일봉 {min(i + 150, len(lst))}/{len(lst)}"); time.sleep(1)
    return frames

def intraday(t, start, end):
    import yfinance as yf
    for tries in range(3):
        try:
            x = yf.download(t, start=start, end=end, interval="2m", auto_adjust=False, progress=False)
            break
        except Exception as e:
            print("  분봉 재시도", t, e); time.sleep(3)
    else:
        return None
    if x is None or not len(x):
        return None
    if isinstance(x.columns, pd.MultiIndex):
        x.columns = x.columns.get_level_values(0)
    x = x.dropna(subset=["Open", "High", "Low", "Close"])
    idx = pd.to_datetime(x.index)
    idx = idx.tz_convert("Asia/Seoul") if idx.tz is not None else idx.tz_localize("Asia/Seoul")
    x.index = idx.tz_localize(None)
    return x[["Open", "High", "Low", "Close", "Volume"]].astype(float)

# ───────────── 신호 계산 (2분봉) ─────────────
def day_bars(bars, day):
    d = bars[bars.index.date == day]
    t = d.index.time
    return d[(t >= dt.time(9, 0)) & (t < dt.time(15, 20))]

def signals(d, prev_close, prev_day):
    """d: 그날 2분봉. 각 봉 끝에서 ②·④ 조건을 만족했는지 True/False 두 줄을 돌려줌."""
    o, h, l, c, v = (d[k].values for k in ("Open", "High", "Low", "Close", "Volume"))
    n = len(d)
    day_open = o[0] if n else np.nan
    end_t = [(ts + pd.Timedelta(minutes=2)).time() for ts in d.index]   # 봉이 끝나는 시각 = 알림 시각
    cumv = np.cumsum(v)
    # 전일 동시간대 누적 거래량
    pcum = None
    if prev_day is not None and len(prev_day):
        pt = [(ts + pd.Timedelta(minutes=2)).time() for ts in prev_day.index]
        pv = np.cumsum(prev_day["Volume"].values)
        pcum = pd.Series(pv, index=pt)
    s2 = np.zeros(n, bool); s4 = np.zeros(n, bool)
    sma30 = pd.Series(c).rolling(30, min_periods=10).mean().values   # 3분봉 20이평 ≈ 2분봉 30이평(60분)
    for i in range(n):
        tt = end_t[i]
        if not (dt.time(9, 15) <= tt <= dt.time(14, 20)):          # S7 검색시간
            continue
        if i < 8:
            continue
        chg = (c[i] / prev_close - 1) * 100
        if not (1000 <= c[i] <= 60000): continue                     # S1 가격대
        if not (2 <= chg <= 7): continue                             # S5 당일 +2~7%
        if not (c[i] > day_open): continue                           # S6 시가 위
        amt10 = float(np.sum(c[i - 4:i + 1] * v[i - 4:i + 1]))       # S3 최근 10분 거래대금
        if amt10 < 2e8: continue
        if pcum is not None:                                         # S4 전일 동시간대 200%
            prev = pcum[pcum.index <= tt]
            if len(prev) and prev.iloc[-1] > 0 and cumv[i] < 2 * prev.iloc[-1]:
                continue
        avg10 = np.mean(v[i - 5:i]) if i >= 5 else np.nan            # 직전 10분 평균 거래량
        # ④ 모멘텀 추격
        m1 = avg10 > 0 and v[i] >= 3 * avg10
        m2 = (c[i] / c[i - 2] - 1) * 100 >= 1.0                       # 최근 4분 +1%
        m3 = not np.isnan(sma30[i]) and c[i] >= sma30[i]
        s4[i] = bool(m1 and m2 and m3)
        # ② 횡보 후 돌파
        hh, ll = np.max(h[i - 8:i]), np.min(l[i - 8:i])              # 직전 16분 (현재 봉 제외)
        b1 = ll > 0 and (hh / ll - 1) * 100 <= 1.5
        w0 = max(0, i - 14)
        wh, wl = np.max(h[w0:i + 1]), np.min(l[w0:i + 1])            # 최근 30분
        b2 = wh > wl and (c[i] - wl) / (wh - wl) >= 0.95
        b3 = avg10 > 0 and v[i] >= 2 * avg10
        b4 = c[i] > o[i]
        s2[i] = bool(b1 and b2 and b3 and b4)
    return s2, s4, end_t

def score(d, i, prev_close):
    """i번째 봉 끝 가격(+미끄러짐)에 샀을 때 다음 60분 결과."""
    c = d["Close"].values; h = d["High"].values; l = d["Low"].values
    entry = c[i] * (1 + SLIP / 100)
    stop = entry * (1 - STOP / 100)
    res = {}
    for tk in TAKES:
        tgt = entry * (1 + tk / 100); out = "시간"; ret = None
        for j in range(i + 1, min(i + 1 + HOLD, len(d))):
            hit_t, hit_s = h[j] >= tgt, l[j] <= stop
            if hit_s:                      # 한 봉에서 둘 다 닿으면 손절로 봄 (보수적)
                out, ret = "손절", -STOP; break
            if hit_t:
                out, ret = "익절", tk; break
        if ret is None:
            last = min(i + HOLD, len(d) - 1)
            ret = (c[last] / entry - 1) * 100
        res[tk] = (out, ret)
    seg = slice(i + 1, min(i + 1 + HOLD, len(d)))
    mx = (np.max(h[seg]) / entry - 1) * 100 if i + 1 < len(d) else 0.0
    mn = (np.min(l[seg]) / entry - 1) * 100 if i + 1 < len(d) else 0.0
    rest = (np.max(h[i + 1:]) / entry - 1) * 100 if i + 1 < len(d) else 0.0
    return dict(entry=entry, chg=(c[i] / prev_close - 1) * 100, max60=mx, min60=mn, rest=rest,
                r3=res[3.0][0], p3=res[3.0][1], r5=res[5.0][0], p5=res[5.0][1])

def run_day(code, name, d, prev_close, prev_day, group):
    rows = []
    if len(d) < 20:
        return rows, None
    s2, s4, end_t = signals(d, prev_close, prev_day)
    hi = (d["High"].max() / prev_close - 1) * 100
    # S5 구간(+2~7%)을 검색시간 안에 지나갔는지 (놓친 이유 파악용)
    chg = (d["Close"].values / prev_close - 1) * 100
    in_win = np.array([dt.time(9, 15) <= t <= dt.time(14, 20) for t in end_t])
    zone = bool(np.any(in_win & (chg >= 2) & (chg <= 7)))
    gap = (d["Open"].values[0] / prev_close - 1) * 100
    meta = dict(group=group, code=code, name=name, day=str(d.index[0].date()), high=hi, gap=gap, zone=zone)
    for key, sig in (("②", s2), ("④", s4)):
        last_end = -1
        first = True
        for i in np.where(sig)[0]:
            if i <= last_end:              # 앞 매매가 끝나기 전 신호는 건너뜀
                continue
            r = score(d, i, prev_close)
            r.update(meta, method=key, time=end_t[i].strftime("%H:%M"), first=first)
            rows.append(r)
            first = False
            last_end = i + HOLD
    return rows, meta

# ───────────── 집계 ─────────────
def pct(a, b):
    return f"{a / b * 100:.0f}%" if b else "-"

def summarize(rows, metas):
    R = pd.DataFrame(rows); M = pd.DataFrame(metas)
    lines = []
    W = lines.append
    for group, title in (("급등", f"고가 +{RISE:.0f}% 이상인 날"), ("비교", "비교군: 고가 +4~15%인 날")):
        mg = M[M.group == group] if len(M) else M
        nday = len(mg)
        W(f"\n### {title} ({nday}개 종목-날짜)\n")
        if not nday:
            W("대상 없음\n"); continue
        if group == "급등":
            W(f"- 시가가 이미 +7%를 넘어서 시작한 날: {int((mg.gap > 7).sum())}개 ({pct((mg.gap > 7).sum(), nday)})")
            W(f"- 09:15~14:20 사이에 +2~7% 구간을 지나간 날: {int(mg.zone.sum())}개 ({pct(mg.zone.sum(), nday)}) "
              f"← 두 조건식이 잡을 수 있는 최대치\n")
        W("| 항목 | ② 횡보 후 돌파 | ④ 모멘텀 추격 |")
        W("|---|---|---|")
        cols = {}
        for key in ("②", "④"):
            r = R[(R.group == group) & (R.method == key)] if len(R) else R
            f = r[r["first"]] if len(r) else r
            caught = f[["code", "day"]].drop_duplicates().shape[0] if len(f) else 0
            n = len(f); na = len(r)
            cols[key] = [
                f"{caught}개 ({pct(caught, nday)})",
                f"{(f.r3 == '익절').sum()}/{n} ({pct((f.r3 == '익절').sum(), n)})" if n else "-",
                f"{(f.r3 == '손절').sum()}/{n} ({pct((f.r3 == '손절').sum(), n)})" if n else "-",
                f"{(f.r5 == '익절').sum()}/{n} ({pct((f.r5 == '익절').sum(), n)})" if n else "-",
                f"{(f.min60 > -STOP).sum()}/{n} ({pct((f.min60 > -STOP).sum(), n)})" if n else "-",
                f"{f.chg.median():+.1f}%" if n else "-",
                f"{f.time.min()}~{f.time.max()} (중앙 {sorted(f.time)[n // 2]})" if n else "-",
                f"{f.rest.median():+.1f}%" if n else "-",
                f"{na}건, 평균 {(r.p3 - COST).mean():+.2f}%, 합계 {(r.p3 - COST).sum():+.1f}%" if na else "-",
                f"{na}건, 평균 {(r.p5 - COST).mean():+.2f}%, 합계 {(r.p5 - COST).sum():+.1f}%" if na else "-",
            ]
        names = ["신호를 낸 날 (포착률)", "첫 신호: 60분 안 +3% 먼저", "첫 신호: −1% 먼저 (손절)",
                 "첫 신호: 60분 안 +5% 먼저", "첫 신호: 60분 동안 −1% 안 깨짐", "첫 신호 때 당일 등락률 (중앙)",
                 "첫 신호 시각", "첫 신호 뒤 당일 고가까지 남은 폭 (중앙)",
                 "모든 신호 +3%/−1% 매매 (비용 뺌)", "모든 신호 +5%/−1% 매매 (비용 뺌)"]
        for i, nm in enumerate(names):
            W(f"| {nm} | {cols['②'][i]} | {cols['④'][i]} |")
    # 예시
    if len(R):
        W("\n### 급등일 첫 신호 예시 (최대 25개)\n")
        W("| 방법 | 날짜 | 종목 | 당일 고가 | 신호 시각 | 신호 때 등락률 | 60분 최고 | 60분 최저 | +3%/−1% 결과 |")
        W("|---|---|---|---|---|---|---|---|---|")
        ex = R[(R.group == "급등") & (R["first"])].sort_values(["day", "time"]).tail(25)
        for _, r in ex.iterrows():
            W(f"| {r.method} | {r.day} | {r['name']} | {r.high:+.1f}% | {r.time} | {r.chg:+.1f}% | "
              f"{r.max60:+.1f}% | {r.min60:+.1f}% | {r.r3} ({r.p3:+.1f}%) |")
    W("\n### 주의\n")
    W("- 야후 파이낸스 **2분봉**으로 계산했습니다. 키움 1분봉 조건을 2분봉에 맞춰 옮겼습니다: "
      "10분 평균 = 직전 2분봉 5개, ④의 3분 +1% = 4분 +1%, 3분봉 20이평 = 2분봉 30개(60분) 평균, "
      "②의 직전 15분 = 직전 16분, 최근 30분 = 2분봉 15개.")
    W("- 거래대금 순위(S2)는 전체 종목 분봉이 있어야 계산할 수 있어 **빠져 있습니다**. 체결강도도 없습니다.")
    W(f"- 진입가 = 신호 봉 종가 + {SLIP}%(미끄러짐). 한 봉 안에서 익절선과 손절선에 모두 닿으면 **손절**로 셌습니다.")
    W(f"- '모든 신호' 총 손익은 60분 안에 안 끝나면 60분 뒤 가격으로 정리했고, 건마다 비용 {COST}%를 뺐습니다.")
    W("- 비교군은 급등 종목들의 **다른 날** 중 고가 +4~15%인 날입니다. 변동성이 큰 종목 위주라 실제 시장 전체보다 유리하게 나올 수 있습니다.")
    W("- 급등일만 골라 본 결과라, 장중에는 끝내 안 오른 종목에서도 신호가 뜹니다. **비교군 결과를 꼭 같이 보세요.**")
    return "\n".join(lines)

def main(fetch=None):
    os.makedirs(OUT, exist_ok=True)
    fetch = fetch or dict(listing=listing, daily_all=daily_all, intraday=intraday)
    today = dt.date.today()
    names = fetch["listing"]()
    print("종목 수", len(names))
    start = today - dt.timedelta(days=int(DAYS * 1.6) + 10)
    daily = fetch["daily_all"](names.keys(), start, today + dt.timedelta(days=1))
    alldays = sorted({d for x in daily.values() for d in x.index})
    days = alldays[-DAYS:]
    print("검증 기간", days[0] if days else None, "~", days[-1] if days else None, len(days), "일")
    hot, warm = [], []
    for t, x in daily.items():
        pc = x["Close"].shift(1)
        r = (x["High"] / pc - 1) * 100
        for d in days:
            if d in r.index and not math.isnan(r[d]) and x.loc[d, "Volume"] > 0:
                if r[d] >= RISE: hot.append((t, d, pc[d]))
                elif 4 <= r[d] < RISE: warm.append((t, d, pc[d]))
    hot_t = {t for t, _, _ in hot}
    warm = [w for w in warm if w[0] in hot_t]
    random.seed(1); random.shuffle(warm); warm = warm[:CONTROL]
    print(f"급등 종목-날짜 {len(hot)}개, 종목 {len(hot_t)}개, 비교군 {len(warm)}개")
    istart = max(days[0] - dt.timedelta(days=7), today - dt.timedelta(days=58))
    rows, metas, cache, fail = [], [], {}, 0
    for k, t in enumerate(sorted(hot_t)):
        cache[t] = fetch["intraday"](t, istart, today + dt.timedelta(days=1))
        if cache[t] is None: fail += 1
        if (k + 1) % 50 == 0: print(f"  분봉 {k + 1}/{len(hot_t)}")
        time.sleep(float(os.environ.get("BT_SLEEP", "0.3")))
    for group, items in (("급등", hot), ("비교", warm)):
        for t, d, pc in items:
            bars = cache.get(t)
            if bars is None: continue
            db = day_bars(bars, d)
            prevs = sorted({x for x in bars.index.date if x < d})
            pd_ = day_bars(bars, prevs[-1]) if prevs else None
            code, name = names.get(t, (t[:6], t))
            r, m = run_day(code, name, db, pc, pd_, group)
            rows += r
            if m: metas.append(m)
    print("분봉 못 받은 종목", fail)
    md = (f"## 급등주 포착 검증 ({days[0]} ~ {days[-1]}, 고가 +{RISE:.0f}% 이상)\n\n"
          f"급등 종목 {len(hot_t)}개 중 분봉을 못 받은 종목 {fail}개는 빠져 있습니다.\n" + summarize(rows, metas))
    pd.DataFrame(rows).to_csv(f"{OUT}/signals.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(metas).to_csv(f"{OUT}/days.csv", index=False, encoding="utf-8-sig")
    with open(f"{OUT}/report.md", "w", encoding="utf-8") as f: f.write(md)
    s = os.environ.get("GITHUB_STEP_SUMMARY")
    if s:
        with open(s, "a", encoding="utf-8") as f: f.write(md + "\n")
    print(md)

if __name__ == "__main__":
    main()
