"""
Gemini API 사용량 / 비용 기록 + 집계.

저장 형식:
- /data/usage.jsonl (Railway Volume) — 한 줄 = 한 호출
- 로컬: ./data/usage.jsonl

요금 단가 (Gemini 3.5 Flash-Lite, 2026년 12월 기준):
- Input:  $0.30 / 1M tokens
- Output: $2.50 / 1M tokens
환율은 하루 1회 자동 조회(수출입은행 매매기준율 → 예비 ECB, 아래 get_usd_krw). 실패 시 마지막 값 → 1,500원 (대략값 — 정밀 회계 아님)
비용은 기록 시점 단가로 저장되므로, 단가 변경 전 기록은 이전 단가($0.075/$0.30) 기준 금액 그대로 남는다.
"""
import datetime
import json
import logging
import os
import threading
import urllib.parse
import urllib.request
from collections import defaultdict

log = logging.getLogger(__name__)


def _resolve_file() -> str:
    env_path = os.environ.get("USAGE_FILE")
    if env_path:
        return env_path
    if os.path.isdir("/data"):
        return "/data/usage.jsonl"
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "usage.jsonl")


USAGE_FILE = _resolve_file()

# Gemini 3.5 Flash-Lite 단가 (USD per 1M tokens) — 모델 지정이 없을 때 기본값
PRICE_INPUT_PER_M = 0.30
PRICE_OUTPUT_PER_M = 2.50
# 모델별 단가 (USD per 1M tokens: 입력, 출력)
# gemini-3.5-flash: $1.50 / $9.00 — 2026-05 출시 보도·제3자 가격표 기준 (Google 공식 표에서 직접 확인 못 함)
MODEL_PRICES = {
    "gemini-3.5-flash-lite": (PRICE_INPUT_PER_M, PRICE_OUTPUT_PER_M),
    "gemini-3.5-flash": (1.50, 9.00),
}
USD_TO_KRW = 1500   # 환율 조회가 한 번도 성공하지 못했을 때만 쓰는 기본값

# ── 환율 (하루 1회 자동 갱신) ─────────────────────────────────
# 1순위: 한국수출입은행 현재환율 Open API — 매매기준율(deal_bas_r), 인증키 필요
#        (Railway 변수 EXIM_API_KEY). 주말·공휴일·고시 전에는 빈 목록이 오므로 직전 영업일로 거슬러 조회.
# 2순위: Frankfurter API (유럽중앙은행 ECB 기준환율, 키 불필요) — 수출입은행 조회 실패 시 예비용
# 마지막으로 받은 환율을 파일에 저장해 두고, 날짜가 바뀌면 다시 조회한다.
# 둘 다 실패하면 마지막 저장값 → 그것도 없으면 USD_TO_KRW(1,500) 사용.
EXIM_URL = "https://oapi.koreaexim.go.kr/site/program/financial/exchangeJSON"
EXIM_LOOKBACK_DAYS = 5      # 오늘 포함 최대 5일 전까지 (연휴 대비)
FX_URL = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=KRW"
FX_TIMEOUT_SEC = 3
FX_FILE = os.path.join(os.path.dirname(USAGE_FILE), "fx_rate.json")
_fx_lock = threading.Lock()
_usage_lock = threading.Lock()   # usage.jsonl 동시 쓰기 방지
_fx_cache: dict = {}        # {"rate": float, "checked": "YYYY-MM-DD", "rate_date": "..."}


def _load_fx_file() -> dict:
    try:
        with open(FX_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("rate"), (int, float)) and d["rate"] > 0:
            return d
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("환율 파일 읽기 실패(%s) — 무시하고 새로 조회: %s", FX_FILE, e)
    return {}


def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "kwcgc-portal"})
    with urllib.request.urlopen(req, timeout=FX_TIMEOUT_SEC) as r:
        return json.loads(r.read().decode("utf-8"))


def _check_rate(rate: float) -> float:
    if not (500 < rate < 5000):
        raise ValueError(f"비정상 환율 값: {rate}")
    return rate


def _fetch_exim(key: str) -> tuple[float, str]:
    """수출입은행 매매기준율. 빈 목록(주말·공휴일·고시 전)이면 하루씩 거슬러 올라감."""
    kst_today = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=9)).date()
    for back in range(EXIM_LOOKBACK_DAYS):
        day = (kst_today - datetime.timedelta(days=back)).strftime("%Y%m%d")
        q = urllib.parse.urlencode({"authkey": key, "searchdate": day, "data": "AP01"})
        rows = _get_json(f"{EXIM_URL}?{q}")
        if not isinstance(rows, list):
            raise ValueError(f"예상과 다른 응답 형식: {type(rows).__name__}")
        if not rows:
            continue
        for row in rows:
            res = row.get("result")
            if res is not None and str(res) != "1":
                # 코드 의미(커뮤니티 자료 기준, 공식 문서 미확인): 2=데이터코드 오류, 3=인증키 오류, 4=일일 제한 초과
                raise ValueError(f"수출입은행 오류 코드 result={res}")
            if row.get("cur_unit") == "USD":
                rate = float(str(row.get("deal_bas_r", "")).replace(",", ""))
                return _check_rate(rate), day
        raise ValueError(f"{day} 응답에 USD 항목 없음")
    raise ValueError(f"최근 {EXIM_LOOKBACK_DAYS}일 모두 빈 응답")


def _fetch_ecb() -> tuple[float, str]:
    d = _get_json(FX_URL)
    return _check_rate(float(d["rates"]["KRW"])), str(d.get("date", ""))


def _fetch_fx() -> tuple[float, str, str]:
    """반환: (환율, 기준일, 출처). 수출입은행 → ECB 순서."""
    key = os.environ.get("EXIM_API_KEY", "").strip()
    if key:
        try:
            rate, day = _fetch_exim(key)
            return rate, day, "수출입은행 매매기준율"
        except Exception as e:
            log.warning("수출입은행 환율 조회 실패 — ECB 환율로 대체: %s", e)
    else:
        log.warning("EXIM_API_KEY 미설정 — ECB 환율 사용")
    rate, day = _fetch_ecb()
    return rate, day, "ECB 기준환율"


def get_usd_krw() -> float:
    """오늘 날짜 기준 1회만 조회 (같은 날은 저장값 재사용)."""
    today = datetime.date.today().isoformat()
    with _fx_lock:
        global _fx_cache
        if not _fx_cache:
            _fx_cache = _load_fx_file()
        if _fx_cache.get("checked") == today:
            return _fx_cache["rate"]
        try:
            rate, rate_date, source = _fetch_fx()
            _fx_cache = {"rate": rate, "rate_date": rate_date, "source": source, "checked": today}
            try:
                with open(FX_FILE, "w", encoding="utf-8") as f:
                    json.dump(_fx_cache, f, ensure_ascii=False)
            except Exception as e:
                log.warning("환율 파일 저장 실패(%s): %s", FX_FILE, e)
            log.info("환율 갱신: 1 USD = %.2f KRW (기준일 %s, %s)", rate, rate_date, source)
        except Exception as e:
            # 실패해도 오늘은 다시 조회하지 않음 (매 호출마다 3초씩 기다리지 않도록)
            fallback = _fx_cache.get("rate") or USD_TO_KRW
            log.warning("환율 조회 실패 — %.2f원 사용: %s", fallback, e)
            _fx_cache = {**_fx_cache, "rate": fallback, "checked": today}
        return _fx_cache["rate"]


def _calc_cost_krw(prompt_tokens: int, completion_tokens: int, model: str | None = None) -> float:
    p_in, p_out = MODEL_PRICES.get(model or "", (PRICE_INPUT_PER_M, PRICE_OUTPUT_PER_M))
    cost_usd = (prompt_tokens * p_in + completion_tokens * p_out) / 1_000_000
    return round(cost_usd * get_usd_krw(), 4)


def record(company: str, doc_id: str,
           prompt_tokens: int, completion_tokens: int, model: str | None = None) -> None:
    """Gemini 호출 1회 기록 — append-only JSONL."""
    entry = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "company": company or "",
        "doc": doc_id or "",
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
        "model": model or "",
        "cost_krw": _calc_cost_krw(prompt_tokens or 0, completion_tokens or 0, model),
    }
    try:
        # 서버가 여러 요청을 동시에 처리(스레드 8개)하므로 한 번에 한 줄씩만 쓰게 잠금
        with _usage_lock, open(USAGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        # 사용량 기록 실패가 검토 자체를 막으면 안 됨 — 사유만 남김
        log.warning("사용량 기록 실패(%s/%s): %s", company, doc_id, e)


def _load_all() -> list[dict]:
    if not os.path.isfile(USAGE_FILE):
        return []
    rows = []
    try:
        with open(USAGE_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception:
        return []
    return rows


def _today_str() -> str:
    return datetime.date.today().isoformat()


def _month_str() -> str:
    return datetime.date.today().strftime("%Y-%m")


def summary() -> dict:
    """오늘/이번 달/전체 호출 수 + 비용 요약."""
    rows = _load_all()
    today = _today_str()
    month = _month_str()

    today_cnt = today_cost = 0
    month_cnt = month_cost = 0
    total_cnt = total_cost = 0

    for r in rows:
        ts = r.get("ts", "")
        cost = r.get("cost_krw", 0)
        total_cnt += 1
        total_cost += cost
        if ts.startswith(month):
            month_cnt += 1
            month_cost += cost
        if ts.startswith(today):
            today_cnt += 1
            today_cost += cost

    return {
        "today_count": today_cnt,
        "today_cost": round(today_cost, 2),
        "month_count": month_cnt,
        "month_cost": round(month_cost, 2),
        "total_count": total_cnt,
        "total_cost": round(total_cost, 2),
    }


def daily(days: int = 30) -> list[dict]:
    """최근 N일 일별 집계 (오늘 포함, 과거 → 현재 순)."""
    rows = _load_all()
    today = datetime.date.today()
    buckets: dict[str, dict] = {}
    for i in range(days):
        d = (today - datetime.timedelta(days=days - 1 - i)).isoformat()
        buckets[d] = {
            "date": d, "count": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "cost_krw": 0.0,
        }
    for r in rows:
        ts = r.get("ts", "")[:10]
        if ts in buckets:
            b = buckets[ts]
            b["count"] += 1
            b["prompt_tokens"] += r.get("prompt_tokens", 0)
            b["completion_tokens"] += r.get("completion_tokens", 0)
            b["cost_krw"] += r.get("cost_krw", 0)
    return [{**v, "cost_krw": round(v["cost_krw"], 2)} for v in buckets.values()]


def by_doc(period: str = "month") -> list[dict]:
    """서류별 집계. period: 'today' / 'month' / 'all'."""
    rows = _load_all()
    today = _today_str()
    month = _month_str()
    agg = defaultdict(lambda: {"count": 0, "cost_krw": 0.0})
    for r in rows:
        ts = r.get("ts", "")
        if period == "today" and not ts.startswith(today):
            continue
        if period == "month" and not ts.startswith(month):
            continue
        doc = r.get("doc", "") or "(미분류)"
        agg[doc]["count"] += 1
        agg[doc]["cost_krw"] += r.get("cost_krw", 0)
    return sorted(
        [{"doc": k, "count": v["count"], "cost_krw": round(v["cost_krw"], 2)}
         for k, v in agg.items()],
        key=lambda x: x["cost_krw"], reverse=True,
    )


def by_company(period: str = "month") -> list[dict]:
    """회사별 집계."""
    rows = _load_all()
    today = _today_str()
    month = _month_str()
    agg = defaultdict(lambda: {"count": 0, "cost_krw": 0.0})
    for r in rows:
        ts = r.get("ts", "")
        if period == "today" and not ts.startswith(today):
            continue
        if period == "month" and not ts.startswith(month):
            continue
        company = r.get("company", "") or "(미분류)"
        agg[company]["count"] += 1
        agg[company]["cost_krw"] += r.get("cost_krw", 0)
    return sorted(
        [{"company": k, "count": v["count"], "cost_krw": round(v["cost_krw"], 2)}
         for k, v in agg.items()],
        key=lambda x: x["cost_krw"], reverse=True,
    )


def compute_admin_metrics(daily_days: int = 30, period: str = "month") -> dict:
    """관리자 페이지 한 번 진입 = 1회 파일 read 로 모든 집계 계산.

    기존 summary/daily/by_doc/by_company 를 각각 호출하면 _load_all() 가 4번
    실행되어 jsonl 누적 시 비효율. 본 함수는 단일 패스로 4종 집계 동시 산출.

    반환: {summary, daily, by_doc, by_company} — 형태는 기존 함수들과 동일.
    """
    rows = _load_all()
    today = _today_str()
    month = _month_str()
    today_obj = datetime.date.today()

    # summary 누적
    s_today_cnt = s_today_cost = 0
    s_month_cnt = s_month_cost = 0
    s_total_cnt = s_total_cost = 0

    # daily 버킷 초기화
    daily_buckets: dict[str, dict] = {}
    for i in range(daily_days):
        d = (today_obj - datetime.timedelta(days=daily_days - 1 - i)).isoformat()
        daily_buckets[d] = {
            "date": d, "count": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "cost_krw": 0.0,
        }

    # by_doc / by_company 집계 (period 필터 동일 적용)
    by_doc_agg = defaultdict(lambda: {"count": 0, "cost_krw": 0.0})
    by_company_agg = defaultdict(lambda: {"count": 0, "cost_krw": 0.0})

    for r in rows:
        ts = r.get("ts", "")
        cost = r.get("cost_krw", 0)

        # summary
        s_total_cnt += 1
        s_total_cost += cost
        if ts.startswith(month):
            s_month_cnt += 1
            s_month_cost += cost
        if ts.startswith(today):
            s_today_cnt += 1
            s_today_cost += cost

        # daily
        ts_date = ts[:10]
        if ts_date in daily_buckets:
            b = daily_buckets[ts_date]
            b["count"] += 1
            b["prompt_tokens"] += r.get("prompt_tokens", 0)
            b["completion_tokens"] += r.get("completion_tokens", 0)
            b["cost_krw"] += cost

        # by_doc / by_company (period 필터)
        in_period = (
            period == "all"
            or (period == "today" and ts.startswith(today))
            or (period == "month" and ts.startswith(month))
        )
        if in_period:
            doc = r.get("doc", "") or "(미분류)"
            comp = r.get("company", "") or "(미분류)"
            by_doc_agg[doc]["count"] += 1
            by_doc_agg[doc]["cost_krw"] += cost
            by_company_agg[comp]["count"] += 1
            by_company_agg[comp]["cost_krw"] += cost

    return {
        "summary": {
            "today_count": s_today_cnt, "today_cost": round(s_today_cost, 2),
            "month_count": s_month_cnt, "month_cost": round(s_month_cost, 2),
            "total_count": s_total_cnt, "total_cost": round(s_total_cost, 2),
        },
        "daily": [{**v, "cost_krw": round(v["cost_krw"], 2)}
                  for v in daily_buckets.values()],
        "by_doc": sorted(
            [{"doc": k, "count": v["count"], "cost_krw": round(v["cost_krw"], 2)}
             for k, v in by_doc_agg.items()],
            key=lambda x: x["cost_krw"], reverse=True,
        ),
        "by_company": sorted(
            [{"company": k, "count": v["count"], "cost_krw": round(v["cost_krw"], 2)}
             for k, v in by_company_agg.items()],
            key=lambda x: x["cost_krw"], reverse=True,
        ),
    }
