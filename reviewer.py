"""
준공서류 검토 로직 — Gemini AI 기반 (PDF/이미지 파일 직접 검토)
"""
import io
import json
import logging
import datetime
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import config
import ppe_status
import prompts_store
import safety_rules
import usage_store
from documents import DOCUMENTS

log = logging.getLogger(__name__)


def make_result(item: str, status: str, extracted: str, note: str) -> dict:
    return {"항목": item, "결과": status, "추출값": extracted, "비고": note}


def _is_attachment_only(doc_id: str) -> bool:
    """첨부 여부만 확인하고 AI 호출 생략하는 서류인지."""
    for d in DOCUMENTS:
        if d["id"] == doc_id:
            return d.get("attachment_only", False)
    return False


# ── Gemini 호출 (429 안전망 — 1회 재시도) ────────────────────────
def _call_gemini(prompt: str, file_bytes: bytes, mime_type: str,
                 max_retries: int = 1,
                 company: str | None = None, doc_id: str | None = None) -> str:
    """Gemini 호출. 429(쿼터 초과) 발생 시 retry_delay 만큼 대기 후 1회 재시도.

    company/doc_id 가 주어지면 usage_store 에 토큰 사용량 기록.
    """
    import google.generativeai as genai
    genai.configure(api_key=config.GEMINI_API_KEY)
    model_name = config.model_for(doc_id)
    model = genai.GenerativeModel(model_name)
    file_part = {"mime_type": mime_type, "data": file_bytes}

    for attempt in range(max_retries + 1):
        try:
            response = model.generate_content([prompt, file_part])
            _record_usage(response, company, doc_id, model_name)
            return response.text
        except Exception as e:
            error_msg = str(e)
            if "429" in error_msg and attempt < max_retries:
                # 에러 메시지에서 retry_delay seconds 파싱 (없으면 60초)
                m = re.search(r"retry_delay\s*\{?\s*seconds:\s*(\d+)", error_msg)
                wait_sec = (int(m.group(1)) + 2) if m else 60
                time.sleep(min(wait_sec, 90))  # 최대 90초 cap
                continue
            raise


def _record_usage(response, company: str | None, doc_id: str | None,
                  model_name: str | None = None) -> None:
    """Gemini response 의 usage_metadata 를 usage_store 에 기록.
    출력 토큰 = 답변 토큰 + 생각(thinking) 토큰 (Flash 는 생각 토큰도 출력 요금으로 과금)."""
    if not company or not doc_id:
        return
    try:
        meta = getattr(response, "usage_metadata", None)
        if not meta:
            return
        pt = getattr(meta, "prompt_token_count", 0) or 0
        ct = (getattr(meta, "candidates_token_count", 0) or 0) \
            + (getattr(meta, "thoughts_token_count", 0) or 0)
        usage_store.record(company, doc_id, pt, ct, model=model_name)
    except Exception as e:
        # usage 기록 실패가 검토를 막으면 안 됨 — 사유만 로그
        log.warning("사용량 기록 실패(%s): %s", doc_id, e)


def _parse_json(raw: str) -> list[dict]:
    start, end = raw.find("["), raw.rfind("]") + 1
    if start == -1 or end == 0:
        raise ValueError("JSON 배열 없음")
    return json.loads(raw[start:end])


def _parse_json_object(raw: str) -> dict:
    """JSON 객체 파싱 — 마크다운 ```json...``` 안에 있어도 추출."""
    m = re.search(r"```(?:json)?\s*(.*?)\s*```", raw, re.DOTALL)
    if m:
        raw = m.group(1)
    start, end = raw.find("{"), raw.rfind("}") + 1
    if start == -1 or end == 0:
        raise ValueError("JSON 객체 없음")
    return json.loads(raw[start:end])


def _get_mime(filename: str) -> str:
    ext = filename.lower().split(".")[-1]
    return {
        "pdf":  "application/pdf",
        "jpg":  "image/jpeg",
        "jpeg": "image/jpeg",
        "png":  "image/png",
    }.get(ext, "application/octet-stream")


# ── 프롬프트 — 관리자가 입력한 것 우선, 없으면 prompts_store 의 기본값 ──

def _build_prompt(doc_id: str, doc_name: str, project_info: dict | None) -> str:
    """관리자 프롬프트(또는 기본 프롬프트) 에 입력 정보를 끼워넣어 최종 프롬프트 생성."""
    info = project_info or {}
    name   = info.get("name", "").strip()
    date   = info.get("date", "").strip()
    amount = info.get("amount", "").strip()

    info_lines = []
    if name:   info_lines.append(f"- 공사명: {name}")
    if date:   info_lines.append(f"- 준공일자: {date}")
    if amount: info_lines.append(f"- 준공금액: {amount}")
    info_block = "\n".join(info_lines) if info_lines else "(입력 정보 없음)"

    template = prompts_store.get_effective_prompt(doc_id, doc_name)
    if "{project_info}" in template:
        template = template.replace("{project_info}", info_block)
    # placeholder 없는 옛 프롬프트는 그대로 사용
    return _multi_page_note(doc_name) + template


def _multi_page_note(doc_name: str) -> str:
    """모든 서류 공통 안내 — 한 파일에 여러 장·여러 서류가 섞여 있을 수 있음 (관리자 프롬프트에도 붙음)."""
    return (
        "[첨부 파일 공통 안내]\n"
        "- 첨부는 PDF·JPG·PNG 등 여러 파일일 수 있고, 한 파일에 여러 쪽이 들어 있거나 "
        "사진·스캔 한 장에 여러 서류가 함께 담겨 있을 수 있습니다.\n"
        "- 모든 파일·모든 쪽을 빠짐없이 확인하세요.\n"
        f"- 「{doc_name}」에 해당하는 쪽·부분만 골라 읽고, 다른 서류의 내용은 섞지 말고 무시하세요.\n"
        f"- 「{doc_name}」이(가) 여러 장이면 모두 반영하세요.\n\n"
    )


MOCK_RESULT = [
    make_result("공사명 확인",    "WARN", "-", "AI 키 없음 — 수동 확인 필요"),
    make_result("준공일자 확인",  "WARN", "-", "AI 키 없음 — 수동 확인 필요"),
    make_result("준공금액 확인",  "WARN", "-", "AI 키 없음 — 수동 확인 필요"),
    make_result("업체명 확인",    "WARN", "-", "AI 키 없음 — 수동 확인 필요"),
    make_result("대표이사 직인",  "WARN", "-", "AI 키 없음 — 수동 확인 필요"),
]


# ── doc01 하이브리드 — 공사명·일자·금액·서명 검증 헬퍼 ───────────
def _project_name_match(input_name: str, doc_name: str) -> tuple[str, str]:
    """공사명 매칭 룰.

    OK 케이스:
      · 완전 일치
      · 띄어쓰기 차이만 있음 (공백 제거 후 동일)

    NG: 그 외 모든 차이 (한 글자 오타, 시·군 누락 포함) — 준공계 공사명은 정확해야 함
    SKIP: 입력 또는 서류 공사명 없음
    """
    raw_a = (input_name or "").strip()
    raw_b = (doc_name or "").strip()

    if not raw_a or not raw_b:
        return ("SKIP", "입력 또는 서류 공사명 없음")

    # 1. 공백 제거 후 일치
    no_space_a = "".join(raw_a.split())
    no_space_b = "".join(raw_b.split())
    if no_space_a == no_space_b:
        if raw_a == raw_b:
            return ("OK", "입력값과 동일")
        return ("OK", f"띄어쓰기 차이만 있음 (입력 '{raw_a}' / 서류 '{raw_b}')")

    # 2. 그 외 모두 NG (시·군 누락도 NG)
    return ("NG", f"불일치: 입력 '{raw_a}' / 서류 '{raw_b}'")


def _date_match(input_date: str, doc_date: str) -> tuple[str, str]:
    """일자 매칭 룰 — YYYYMMDD 정규화 후 정확 비교."""
    raw_a = (input_date or "").strip()
    raw_b = (doc_date or "").strip()

    if not raw_b:
        return ("SKIP", "서류에서 일자 추출 실패")
    if not raw_a:
        return ("SKIP", f"입력 준공일자 없음 (서류값: {raw_b})")

    def _to_yyyymmdd(s: str) -> str:
        nums = re.findall(r"\d+", s)
        if len(nums) >= 3:
            y = nums[0]
            if len(y) == 2:        # "26-04-17" → "2026-04-17"
                y = "20" + y
            return f"{y}{nums[1].zfill(2)}{nums[2].zfill(2)}"
        return s

    norm_a = _to_yyyymmdd(raw_a)
    norm_b = _to_yyyymmdd(raw_b)
    if norm_a == norm_b:
        return ("OK", f"입력값 {raw_a} 과 서류값 {raw_b} 일치")
    return ("NG", f"불일치: 입력 {raw_a} / 서류 {raw_b}")


def _amount_match(final_cost: int | None,
                  doc_amounts,
                  final_cost_meta: str | None) -> tuple[str, str, str]:
    """준공금액 매칭 — 2단계 검증.
    1차: 서류 내 모든 준공금액 표기가 동일한지 (라벨에 '계약'이 든 계약금액은 제외)
    2차: 그 값이 계산값(단가표+일시점용료+영구신청수수료)과 일치하는지

    doc_amounts: [{"라벨": str, "원본": str, "값": int|null}, ...]  또는 None
    반환: (status, extracted, note)
    """
    if not doc_amounts or not isinstance(doc_amounts, list):
        return ("SKIP", "-", "서류에서 준공금액 추출 실패")

    items: list[tuple[str, str, int]] = []  # (라벨, 원본, 값)
    excluded_contract = 0   # 계약금액(=발주금액)은 준공금액과 다를 수 있어 비교에서 제외
    for it in doc_amounts:
        if not isinstance(it, dict):
            continue
        if "계약" in str(it.get("라벨") or ""):
            excluded_contract += 1
            continue
        v = it.get("값")
        if v is None:
            continue
        try:
            v_int = int(v)
        except (ValueError, TypeError):
            continue
        items.append((
            str(it.get("라벨") or "?"),
            str(it.get("원본") or ""),
            v_int,
        ))

    if not items:
        if excluded_contract:
            return ("SKIP", "-", "서류에서 준공금액 표기를 찾지 못함 (계약금액만 있음 — 계약금액은 비교 제외)")
        return ("SKIP", "-", "서류에서 유효한 금액 추출 실패")

    values = [v for (_, _, v) in items]

    # 1차: 서류 내부 일치 확인
    if len(set(values)) > 1:
        breakdown = " / ".join(f"{lab} {v:,}원" for (lab, _, v) in items)
        return ("NG", f"{values[0]:,}",
                f"서류 내 금액 불일치 — {breakdown} (계산값 비교 생략)")

    # 내부 일치 → 그 값이 곧 서류값
    doc_value = values[0]
    extracted = f"{doc_value:,}"
    count = len(items)

    if final_cost is None:
        return ("SKIP", extracted,
                f"서류 내 금액 {count}건 모두 {_won(doc_value)} 일치 — "
                f"단가표 또는 입력 정보 부족으로 계산값 산출 불가, 비교 생략")

    if int(final_cost) == doc_value:
        return ("OK", extracted,
                f"서류 내 금액 {count}건 모두 {_won(doc_value)} 일치 + "
                f"계산값과 일치 ({final_cost_meta or '계산'})")

    return ("NG", extracted,
            f"서류 내 금액 {count}건 모두 {_won(doc_value)} 일치, "
            f"그러나 계산값 {_won(final_cost)}({final_cost_meta or '계산'})과 불일치")


def _signature_check(data: dict) -> tuple[str, str, str]:
    """대표이사 직인 체크 (대표이사 이름 옆 회사 직인)."""
    sig = data.get("대표이사_직인")
    basis = (data.get("대표이사_직인_근거") or "").strip()
    tail = f" (AI 판독: {basis})" if basis else ""
    if sig is True:
        return ("OK", "있음", "대표이사 직인 확인됨" + tail)
    if sig is False:
        return ("NG", "없음", "대표이사 직인 누락 (서명만 있거나 도장 없음)" + tail)
    return ("SKIP", "-", "대표이사 란을 찾지 못함 — 직접 확인 필요" + tail)


_CORP_WORDS = re.compile(r"주식회사|유한회사|\(주\)|㈜|\(유\)")


def _company_core(name: str) -> str:
    """업체명 핵심 두 글자 — 공백·법인 표기 제거 후 앞 두 글자 (예: '(주)태광건설' → '태광')."""
    s = _CORP_WORDS.sub("", "".join((name or "").split()))
    return s[:2]


def _company_check(ref_name: str, doc_name: str) -> tuple[str, str, str]:
    """업체명 — 발주서 업체명의 핵심 두 글자가 준공계 업체명에 들어 있으면 OK."""
    extracted = (doc_name or "").strip() or "-"
    core = _company_core(ref_name)
    if not core:
        return ("SKIP", extracted, "발주서 업체명 없음 — 비교 생략 (발주서를 첨부하세요)")
    if not (doc_name or "").strip():
        return ("SKIP", "-", "서류에서 업체명 추출 실패")
    doc_norm = "".join(doc_name.split())
    if core in doc_norm:
        return ("OK", extracted, f"발주서 업체 '{ref_name}'와 일치 ('{core}')")
    return ("NG", extracted, f"업체 불일치: 발주서 '{ref_name}' / 준공계 '{doc_name.strip()}'")


def _doc01_amount(doc_amounts) -> int | None:
    """준공계 준공금액 — 서류에 여러 번 적힌 준공금액(계약금액 제외) 중 가장 많이 나온 값 (산안비 공사금액 대조용)."""
    vals = []
    for it in doc_amounts or []:
        if not isinstance(it, dict) or "계약" in str(it.get("라벨") or ""):
            continue
        try:
            if it.get("값") is not None:
                vals.append(int(it.get("값")))
        except (ValueError, TypeError) as e:
            log.info("준공금액 숫자 변환 실패(%r): %s", it.get("값"), e)
    return Counter(vals).most_common(1)[0][0] if vals else None


def _doc01_apply_rules(data: dict, project_info: dict | None,
                       final_cost: int | None,
                       final_cost_meta: str | None) -> list[dict]:
    """doc01 추출 데이터에 Python 룰 적용 → 5개 카드 반환
    (공사명·준공일자·준공금액·업체명·대표이사 직인)."""
    pi = project_info or {}
    results: list[dict] = []

    # 공사명 확인
    status, note = _project_name_match(
        pi.get("name") or "",
        data.get("공사명") or "",
    )
    extracted = (data.get("공사명") or "").strip() or "-"
    results.append(make_result("공사명 확인", status, extracted, note))

    # 준공일자 확인
    status, note = _date_match(
        pi.get("date") or "",
        data.get("준공일자") or "",
    )
    extracted = (data.get("준공일자") or "").strip() or "-"
    results.append(make_result("준공일자 확인", status, extracted, note))

    # 준공금액 확인 — 1차: 서류 내부 일치, 2차: 계산값과 일치
    status, extracted, note = _amount_match(
        final_cost, data.get("준공금액_목록"), final_cost_meta
    )
    results.append(make_result("준공금액 확인", status, extracted, note))

    # 업체명 — 발주서 업체명 기준 (핵심 두 글자, 예: '국도')
    ref_company = ((pi.get("order") or {}).get("company") or "")
    status, extracted, note = _company_check(ref_company, data.get("업체명") or "")
    results.append(make_result("업체명 확인", status, extracted, note))

    # 대표이사 직인
    status, extracted, note = _signature_check(data)
    results.append(make_result("대표이사 직인", status, extracted, note))

    return results


def _review_doc01_combined(files: list,
                            project_info: dict | None,
                            final_cost: int | None,
                            final_cost_meta: str | None,
                            company: str | None = None) -> list[dict]:
    """준공계 — 하이브리드 방식 (AI 추출 + Python 룰)."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]

    # Step 1: AI 추출 (멀티파일 호출 — 1파일이어도 호환)
    prompt = _build_prompt("doc01", "준공계", project_info)
    file_parts = []
    for filename, file_bytes in files:
        mime = _get_mime(filename)
        file_parts.append({"mime_type": mime, "data": file_bytes})

    try:
        raw = _call_gemini_multifile(prompt, file_parts,
                                     company=company, doc_id="doc01")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result(
            "AI 데이터 추출 오류", "WARN", "-", str(e)[:300]
        )]

    # Step 2: Python 룰 적용 (+ 서류 간 대조용 추출값 첨부 — apply_cross_checks 가 꺼내 씀)
    results = _doc01_apply_rules(data, project_info, final_cost, final_cost_meta)
    if results:
        results[0][_EXTRACT_KEY] = {"착공일자": data.get("착공일자"), "준공일자": data.get("준공일자"),
                                    "준공금액": _doc01_amount(data.get("준공금액_목록"))}
    return results


# ── 단일 파일 검토 ────────────────────────────────────────────────
def review_file(doc_id: str, doc_name: str, file_bytes: bytes, filename: str,
                project_info: dict | None = None,
                company: str | None = None) -> list[dict]:
    if config.USE_MOCK:
        return MOCK_RESULT

    mime = _get_mime(filename)
    prompt = _build_prompt(doc_id, doc_name, project_info)
    try:
        raw = _call_gemini(prompt, file_bytes, mime,
                           company=company, doc_id=doc_id)
        return _parse_json(raw)
    except Exception as e:
        return [make_result("AI 검토 오류", "WARN", "-", str(e))]


# ── doc05/doc06 — 파일별 서류 유형 식별 + 누락 유형만 집계 ───────
_DOC05_REQUIRED_TYPES = [
    "작업일보",
    "안전보건환경 교육 및 TBM일지",
    "교육 및 TBM 사진",
    "스케치도면",
]

_DOC06_REQUIRED_TYPES = [
    "산업안전보건관리비 사용내역서",
    "항목 별 사용내역",
    "사진대지",
    "세금계산서",
    "거래명세서",
    "지급대장",
]


def _normalize_text(s: str) -> str:
    """매칭 비교용 정규화 — 공백/탭/줄바꿈을 전부 제거.
    "산업안전보건관리비 사용내역서" / "산업안전보건관리비사용내역서" /
    "산업 안전 보건관리비 사용내역서" 모두 동일하게 처리.
    """
    if not s:
        return ""
    return "".join(s.split())

# 서류 유형 식별 방식 적용 대상 (각 파일이 어떤 유형인지 AI가 식별 + 누락 집계)
# doc06은 멀티파일 통합 호출 (_review_doc06_combined)로 별도 처리.
_TYPE_ID_DOCS: set[str] = set()   # doc05 는 _review_doc05_combined 로 이동 (파일별 유형 식별 방식은 현재 미사용)


def _required_types_for(doc_id: str) -> list[str]:
    if doc_id == "doc05":
        return _DOC05_REQUIRED_TYPES
    if doc_id == "doc06":
        return _DOC06_REQUIRED_TYPES
    return []


def _aggregate_missing_types(per_file_results: list[list[dict]],
                             required: list[str]) -> list[dict]:
    """필수 유형 중 빠진 것만 NG 행으로 반환 (OK는 파일별 표시로 갈음).
    공백 무관 매칭 — 띄어쓰기 달라도 같은 유형으로 인식.
    """
    # 정규화된 키 → canonical name 매핑
    norm_to_canonical = {_normalize_text(req): req for req in required}
    found = set()  # canonical names
    for file_results in per_file_results:
        for r in file_results:
            extracted = (r.get("추출값") or "").strip()
            norm = _normalize_text(extracted)
            if norm in norm_to_canonical:
                found.add(norm_to_canonical[norm])

    missing = []
    for req in required:
        if req not in found:
            missing.append(make_result(
                f"(미첨부) {req}", "NG", "",
                f"'{req}' 유형 파일이 식별되지 않음"
            ))
    return missing


def _review_doc06_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """산업안전보건관리비 — 하이브리드 방식.

    Step 1: AI가 멀티파일 호출로 구조화된 데이터 추출 (비교/판정 X)
    Step 2: Python(_doc06_apply_rules)이 추출된 데이터로 룰 적용 (정확)
    """
    if config.USE_MOCK:
        return MOCK_RESULT

    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]

    # 보호구 지급현황(엑셀)은 AI 에 보내지 않고 프로그램이 직접 읽는다
    excel_files = [(fn, fb) for fn, fb in files if ppe_status.is_excel(fn)]
    files = [(fn, fb) for fn, fb in files if not ppe_status.is_excel(fn)]
    ppe = None
    if excel_files:
        fn, fb = excel_files[-1]
        try:
            ppe = ppe_status.read(fb)
            ppe["파일"] = fn
        except Exception as e:
            log.warning("보호구 지급현황 엑셀 읽기 실패(%s): %s", fn, e)
            ppe = {"오류": str(e)[:200], "파일": fn}

    # Step 1: 멀티파일 호출 — 프롬프트 + 모든 파일 (엑셀 제외)
    data: dict = {}
    if files:
        prompt = _build_prompt("doc06", "산업안전보건관리비 내역서", project_info)
        file_parts = []
        for filename, file_bytes in files:
            mime = _get_mime(filename)
            file_parts.append({"mime_type": mime, "data": file_bytes})

        try:
            raw = _call_gemini_multifile(prompt, file_parts,
                                         company=company, doc_id="doc06")
            data = _parse_json_object(raw)
        except Exception as e:
            return [make_result(
                "AI 데이터 추출 오류", "WARN", "-", str(e)[:300]
            )]

    # Step 2: Python에서 룰 적용 (발주서 계상액·준공일·산안비 입력칸 대조 포함)
    return _doc06_apply_rules(data, project_info, ppe=ppe)


# ── 첨부 시 준공정보 자동 입력용 짧은 추출 (준공계 → 준공일자, 산안비 → 사용내역서 합계) ──
# 검토 때의 전체 추출과 별도로, 첨부 직후 칸 하나만 채우려고 부르는 가벼운 호출(생각 최소).
# 비용: 첨부 1회당 AI 호출 1회 — 칸에 직접 입력한 값이 있으면 app.py 가 부르지 않는다.
_QUICK_PROMPTS = {
    "doc01": ("준공일자", """\
도시가스 공사 「준공계」에서 "준공일자"만 읽으세요. 판정 금지.
{"준공일자": <YYYY-MM-DD 또는 null>}   ← "26.05.18"처럼 적혀 있어도 "2026-05-18" 로. 안 보이면 null
JSON 객체만."""),
    "doc06": ("합계금액", """\
여러 파일 중 「산업안전보건관리비 사용내역서」(항목별 사용금액 표가 있는 서류)를 찾아,
그 표 맨 아래 "합계금액"(또는 "합계"/"계"/"TOTAL"/"총계") 행의 금액만 읽으세요. 판정 금지.
합계 행이 안 보이면 일반사항의 "공사진척에 따른 사용금액"을 읽으세요.
거래명세서·세금계산서·영수증·항목별 사용내역의 금액은 쓰지 마세요.
{"합계금액": <숫자 또는 null>}   ← "110,000원" → 110000. 사용내역서가 없거나 안 보이면 null
JSON 객체만."""),
}


def quick_extract(doc_id: str, files: list, company: str | None = None) -> tuple[str | None, str]:
    """첨부 파일에서 준공정보 칸 값 하나를 읽는다. (값 문자열 | None, 설명).
    준공일자 → "YYYY-MM-DD", 산안비 합계 → "110,000" (화면 칸과 같은 형식)."""
    if doc_id not in _QUICK_PROMPTS or not files:
        return None, "대상 아님"
    if config.USE_MOCK:
        return None, "모의 모드"
    key, prompt = _QUICK_PROMPTS[doc_id]
    parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    t0 = time.perf_counter()
    try:
        raw = _call_gemini_oai(prompt, parts, "minimal", config.model_for(doc_id),
                               company=company, doc_id=doc_id)
        data = _parse_json_object(raw)
    except Exception as e:
        log.warning("자동 입력 추출 실패(%s): %s", doc_id, str(e)[:200])
        return None, "서류에서 값을 읽지 못함"
    sec = time.perf_counter() - t0
    v = data.get(key) if isinstance(data, dict) else None
    log.info("자동 입력 추출(%s): %s=%r (%.1f초)", doc_id, key, v, sec)
    if doc_id == "doc01":
        d = _parse_date(v)
        return (d.isoformat(), "준공계 준공일자") if d else (None, "준공계에서 준공일자를 읽지 못함")
    amount = _to_int(v) if v is not None else None
    if amount and amount > 0:
        return "{:,}".format(amount), "산안비 사용내역서 합계금액"
    return None, "산안비 사용내역서 합계금액을 읽지 못함"


def _review_doc05_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """교육일지/작업일보/스케치도면 — 하이브리드 (AI: 유형 식별 + 작업일보 추출 / Python: 판정).
    작업일보 값(융착·용접 개소, 자재, 인원 명단)은 서류 간 대조용으로 _추출 에 붙여 둔다."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    from prompt_defaults import DOC05_TBM_PROMPT
    prompt = _build_prompt("doc05", "교육일지/작업일보/스케치도면", project_info)
    tbm_prompt = _multi_page_note("안전·보건·환경 교육 및 TBM일지") + DOC05_TBM_PROMPT
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    model = config.model_for("doc05")
    # 두 호출을 동시에 보냄 (2026-12 시험: 평균 10~12초 → 4~6초, TBM 체크 6/6 정답)
    #  · 본문(유형·작업일보 등): 최소 생각 — 빠름
    #  · 교육일지 체크칸: 기본 생각 — 최소 생각은 대상/비대상 체크를 잘못 읽음
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_main = ex.submit(_call_gemini_oai, prompt, file_parts, "minimal", model,
                           company=company, doc_id="doc05")
        f_tbm = ex.submit(_call_gemini_oai, tbm_prompt, file_parts, None, model,
                          company=company, doc_id="doc05")
        try:
            data = _parse_json_object(f_main.result())
        except Exception as e:
            log.warning("doc05 본문 추출 실패: %s", e)
            return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
        tbm_err = None
        try:
            tbm = _parse_json_object(f_tbm.result())
            data["교육일지"] = [t for t in (tbm.get("교육일지") or []) if isinstance(t, dict)]
        except Exception as e:
            # 체크칸 호출만 실패 — 본문 호출이 읽은 교육일지 값으로 대신하고 확인 필요 표시
            log.warning("doc05 교육일지(TBM) 추출 실패 — 본문 값으로 대신: %s", e)
            tbm_err = str(e)[:200]
    results = _doc05_apply_rules(data, project_info)
    if tbm_err:
        results.append(make_result("교육일지 판독 오류", "WARN", "-",
                                   "교육일지 위험성평가 체크칸 전용 판독에 실패해 일반 판독 값으로 대신함 — "
                                   "교육일지 체크 직접 확인 필요 (" + tbm_err + ")"))
    return results


_NAME_ABBR_RE = re.compile(r"외\s*\d+|외\s*[0-9]*\s*(명|인)|등\s*\d+\s*(명|인)")


def _split_names(text: str) -> list[str]:
    """명단 칸 글자 → 이름 목록 (쉼표·가운뎃점·슬래시·공백 구분)."""
    return [n for n in re.split(r"[,，·/\s]+", text or "") if n]


def _count_pair(raw, diameter: str, plp: bool | None = None) -> tuple[int, int] | None:
    """용접/융착 '금일' 칸 → (용접, 융착). 'a/b' 는 용접 a·융착 b,
    숫자 하나면 관경 단위로 구분 (A = 강관 용접, 그 외(mm) = PE 융착)."""
    t = "".join(str(raw if raw is not None else "").split())
    if not t:
        return None
    m = re.fullmatch(r"(\d+)/(\d+)", t)
    if m:
        return int(m.group(1)), int(m.group(2))
    if re.fullmatch(r"\d+", t):
        n = int(t)
        return (n, 0) if _is_steel(diameter, plp) else (0, n)
    return None


def _is_pe63(diameter) -> bool:
    """관경 63 — 단위(A·mm) 표기와 상관없이 PE관(무조건 융착)."""
    return bool(re.search(r"(?<!\d)63(?!\d)", str(diameter or "")))


def _is_steel(diameter, plp: bool | None = None) -> bool:
    """강관(용접 대상) 여부.
    · 63 → 단위와 상관없이 PE관 (무조건 융착)
    · 63 외 관경(50·75·200 등)은 과거 PE 규격에도 있는 숫자라 단위만으로는 판단 불가
      → 기존관 재질(준공정보 '기존관 PLP' / 발주서)로 판정: PLP 면 강관(용접), PE 면 PE관(융착)
    · 기존관 재질 정보가 없을 때만 단위로 추정 ('A' 표기 = 강관)"""
    if _is_pe63(diameter):
        return False
    if plp is not None:
        return bool(plp)
    return bool(re.search(r"\d\s*A\b", str(diameter or ""), re.I))


# 장비 검교정 유효기간 (작업일이 교정일 + N년 되는 날부터 NG)
_CALIB_YEARS = {"전기식압력계": 1, "전자융착기": 1, "버트융착기": 2}
_CALIB_REQUIRED = ("전기식압력계", "전자융착기")   # 인입관 공사에 반드시 쓰는 장비 (버트융착기는 미사용이 정상)


def _add_years(d: datetime.date, n: int) -> datetime.date:
    try:
        return d.replace(year=d.year + n)
    except ValueError:            # 2월 29일 → 2월 28일
        return d.replace(year=d.year + n, day=28)


# 최신 양식(서식 1 작업일보 / 서식 4 교육일지)에만 있는 칸 — 하나라도 없으면 과거 양식으로 NG
_WORK_FORM_PARTS = {"명단_열": "인원현황 '명단' 열", "부대시설물_표": "'부대시설물' 표",
                    "장비현황_표": "'장비현황' 표"}
_TBM_FORM_PARTS = {"교육내용_분류표": "교육내용 분류표(안전보호구·현장관리 등)",
                   "위험성평가_대상여부": "'위험성평가 대상 여부' 체크 칸",
                   "위험요인_개선대책": "'위험요인·개선대책' 칸",
                   "교육및확인자": "'교육 및 확인자(관리감독자)' 서명란"}


def _form_card(item: str, docs: list, parts: dict, extra=None) -> dict:
    """양식 점검 카드 — 최신 양식의 칸 중 빠진 것이 있으면 NG. extra(doc) → 추가로 빠진 칸 목록."""
    missing = []
    for d in docs:
        flags = d.get("양식") if isinstance(d.get("양식"), dict) else d
        lack = [label for key, label in parts.items() if not flags.get(key)]
        lack += (extra(d) if extra else [])
        for x in lack:
            if x not in missing:
                missing.append(x)
    if missing:
        return make_result(item, "NG", "과거 양식",
                           "최신 양식에 있는 칸이 없음: " + ", ".join(missing) + " — 최신 양식 사용 필요"
                           + _AI_READ_NOTE_DOC)
    return make_result(item, "OK", "최신 양식", "최신 양식의 칸 모두 있음")


def _risk_eval_card(tbms: list) -> dict | None:
    """교육일지 위험성평가 — '비대상'에 체크했으면 위험요인·개선대책 칸은 비어 있어야 함.
    (위험성평가 대상일 경우만 위험요인과 개선대책을 작성) 체크 칸이 없는 과거 양식은 양식 카드에서 NG."""
    tbms = [t for t in tbms if t.get("위험성평가_대상여부")]
    if not tbms:
        return None
    bad, unread, marks = [], [], []
    multi = len(tbms) > 1
    for t in tbms:
        day = (t.get("작성일자") or "") + " " if multi else ""
        yes, no = t.get("대상_상자") is True, t.get("비대상_상자") is True
        mark = "대상" if (yes and not no) else "비대상" if (no and not yes) else ""
        if not mark:   # 둘 다 비었거나 둘 다 체크
            unread.append(f"{day}체크 판독 불가".strip())
            continue
        marks.append(f"{day}{mark}".strip())
        if mark == "비대상" and t.get("위험요인_작성") is True:
            bad.append(f"{day}비대상 체크인데 위험요인·개선대책 작성됨".strip())
    ext = ", ".join(marks) or "-"
    if bad:
        return make_result("위험성평가 작성", "NG", ext,
                           " / ".join(bad) + " — 위험성평가 대상일 경우만 위험요인과 개선대책을 작성"
                           + _AI_READ_NOTE_DOC)
    if unread:
        return make_result("위험성평가 작성", "NG", ext,
                           "위험성평가 대상 여부 체크를 확인할 수 없음(" + ", ".join(unread)
                           + ") — 대상/비대상 중 하나에 체크 필요" + _AI_READ_NOTE_DOC)
    return make_result("위험성평가 작성", "OK", ext,
                       "비대상은 위험요인·개선대책 공란 (대상인 경우 작성 내용은 검토하지 않음)")


def _steel_fusion_card(reports: list, plp: bool | None) -> dict | None:
    """작업일보 용접/융착 개소 — 관경별로 용접·융착이 맞게 적혔는지.
    · 63(63mm·63A 등 단위 무관) = PE관 → 무조건 융착. 용접이 적혀 있으면 NG
    · 63 외 관경은 기존관 재질로 판정
      - 기존관 PLP: 강관 → 용접 (PLP S/T 와 기존관 용접, T/F(50A×63mm) 강관 쪽 용접). 융착이 있으면 NG
      - 기존관 PE : PE관 → 융착 (75 등 과거 PE 규격). 용접이 있으면 NG
      - 재질 정보 없음: 63 외 관경은 판정하지 않음 (준공정보 '기존관 PLP' 입력 필요 안내)"""
    bad, any_row, unjudged = [], False, []
    for rep in reports:
        day = (rep.get("일자") or "") + " " if len(reports) > 1 else ""
        for r in rep.get("용접융착") or []:
            if not isinstance(r, dict):
                continue
            dia = str(r.get("관경") or "")
            pair = _count_pair(r.get("금일"), dia, plp)
            if not pair:
                continue
            any_row = True
            where = f"{day}{' '.join(dia.split())} '{r.get('금일')}'"
            if _is_pe63(dia):
                if pair[0] > 0:
                    bad.append(f"{where} — 63(PE관)인데 용접 {pair[0]}개소")
            elif plp is None:
                unjudged.append(where)
            elif plp and pair[1] > 0:
                bad.append(f"{where} — 기존관 PLP(강관)인데 융착 {pair[1]}개소")
            elif not plp and pair[0] > 0:
                bad.append(f"{where} — 기존관 PE인데 용접 {pair[0]}개소")
    if not any_row:
        return None
    rule = ("63은 융착, 기존관 PLP 이면 63 외 관경(강관)은 용접" if plp
            else "63은 융착, 기존관 PE 이면 63 외 관경도 융착" if plp is False
            else "63은 융착")
    if bad:
        return make_result("작업일보 용접/융착 구분", "NG", " / ".join(bad),
                           rule + "으로 적어야 함 — '용접/융착' 칸은 슬래시 앞이 용접, 뒤가 융착"
                           + _AI_READ_NOTE_DOC)
    note = rule + " — 기재 맞음"
    if unjudged:
        note += (" (기존관 재질 미입력으로 63 외 관경은 판정 안 함: " + ", ".join(unjudged)
                 + " — 준공정보 '기존관 PLP' 입력 필요)")
    return make_result("작업일보 용접/융착 구분", "OK", "-", note)


def _calib_card(reports: list) -> tuple[dict, dict]:
    """작업일보 양식(최신 서식 1 칸 구성) + 장비 검교정 유효기간 카드."""
    form = _form_card("작업일보 양식", reports, _WORK_FORM_PARTS,
                      extra=lambda r: [] if r.get("검교정_칸") else ["'장비별 검·교정 일자' 칸"])
    if any(not r.get("검교정_칸") for r in reports):
        return form, make_result("장비 검교정 일자", "NG", "-", "검교정 일자 칸 없음(과거 양식)")
    probs, oks = [], []
    for rep in reports:
        day = _date_2or4(rep.get("일자"))
        rows = [r for r in (rep.get("검교정") or []) if isinstance(r, dict)]
        for need in _CALIB_REQUIRED:
            if not any(str(r.get("장비") or "").strip() == need and _date_2or4(r.get("교정일_원문")) for r in rows):
                probs.append(f"{need} 교정일 기재 없음")
        for r in rows:
            kind = str(r.get("장비") or "").strip()
            cal = _date_2or4(r.get("교정일_원문"))
            years = _CALIB_YEARS.get(kind)
            if not years or not cal:
                continue
            label = f"{kind} {r.get('기기번호') or ''}".strip()
            if not day:
                probs.append(f"{label}: 작업일을 읽지 못해 판단 불가")
                continue
            limit = _add_years(cal, years)
            if day >= limit:
                probs.append(f"{label}: 교정일 {_fmt_date(cal)} → {years}년 되는 날 {_fmt_date(limit)} 도달·경과 (작업일 {_fmt_date(day)})")
            else:
                oks.append(f"{label} {_fmt_date(cal)}")
    if probs:
        return form, make_result("장비 검교정 일자", "NG", ", ".join(oks)[:200] or "-",
                                 " / ".join(probs) + " (기준: 압력계·전자융착기 1년, 버트융착기 2년)" + _AI_READ_NOTE_DOC)
    return form, make_result("장비 검교정 일자", "OK", ", ".join(oks)[:200],
                             "작업일 기준 유효 (압력계·전자융착기 1년, 버트융착기 2년)")


def _daily_headcount(reports: list) -> dict:
    """작업일보 날짜별 투입인원('인원현황' 금일 합계) {YYYY-MM-DD: 명}. 금일 칸을 하나도 못 읽은 날은 넣지 않음.
    한 사람이 여러 칸(예: 융착사·용접사)에 적혔으면 1명으로 센다 — 같은 날 이미 나온 이름 수만큼 그 칸 금일에서 뺌.
    '외3'처럼 줄여 쓴 부분은 이름을 몰라 숫자대로 센다."""
    out: dict[str, int] = {}
    for rep in reports:
        d = _date_2or4(rep.get("일자"))
        if not d:
            continue
        total, read = 0, False
        seen: set[str] = set()
        for row in rep.get("인원") or []:
            if not isinstance(row, dict) or row.get("금일") is None:
                continue
            try:
                cnt = int(float(row.get("금일")))
            except (TypeError, ValueError):
                log.warning("작업일보 %s 금일 인원 숫자 변환 실패: %r", d, row.get("금일"))
                continue
            text = str(row.get("명단") or "").strip()
            abbr = _NAME_ABBR_RE.search(text)
            names = _split_names(text[:abbr.start()] if abbr else text)
            dup = sum(1 for n in names if n in seen)
            if dup:
                log.info("작업일보 %s 중복 이름 %d명 제외: %s", d, dup, text)
            seen.update(names)
            total += max(cnt - dup, 0); read = True
        if read:
            out[d.isoformat()] = out.get(d.isoformat(), 0) + total
    return out


def _sum_pipe_length(reports: list) -> float | None:
    """작업일보 '배관공사' 표 소계(금일) 연장을 날짜별로 더함. 하나도 못 읽으면 None."""
    vals = []
    for r in reports:
        v = r.get("배관연장_소계")
        try:
            if v is not None and str(v).strip() != "":
                vals.append(float(str(v).replace(",", "").replace("m", "").replace("M", "").strip()))
        except ValueError:
            log.warning("작업일보 %s 배관연장 소계 숫자 변환 실패: %r", r.get("일자"), v)
    return round(sum(vals), 2) if vals else None


def _work_name_card(reports: list, ref_name: str) -> dict:
    """작업일보 공사명 확인 — 읽은 작업일보 모두 발주서 공사명과 같아야 OK."""
    names = [(str(r.get("일자") or "").strip(), str(r.get("공사명") or "").strip()) for r in reports]
    read = [(d, n) for d, n in names if n]
    if not read:
        return make_result("공사명 확인", "SKIP", "-", "작업일보에서 공사명을 읽지 못함 — 직접 확인 필요")
    if not ref_name.strip():
        return make_result("공사명 확인", "SKIP", read[0][1], "입력 공사명 없음 — 비교 생략")
    bad = []
    for d, n in read:
        st, note = _project_name_match(ref_name, n)
        if st != "OK":
            bad.append(f"{d or '날짜 미상'} 작업일보 '{n}' — {note}")
    uniq = ", ".join(dict.fromkeys(n for _, n in read))
    if bad:
        return make_result("공사명 확인", "NG", uniq, " / ".join(bad) + _AI_READ_NOTE_DOC)
    return make_result("공사명 확인", "OK", uniq, f"작업일보 {len(read)}장 공사명이 입력 공사명과 일치")


def _work_no_card(reports: list, order_no) -> dict:
    """작업일보 공사번호 확인 — 발주서 공사번호와 같아야 OK."""
    norm = lambda v: re.sub(r"\s+", "", str(v or "")).upper()
    o_no = norm(order_no)
    w_nos = sorted({norm(r.get("공사번호")) for r in reports if norm(r.get("공사번호"))})
    if not w_nos:
        return make_result("공사번호 확인", "NG", "-", "작업일보 상단 공사번호 칸이 비어 있음 — 공사번호 기재 필요"
                           + _AI_READ_NOTE_DOC)
    if not o_no:
        return make_result("공사번호 확인", "SKIP", ", ".join(w_nos), "발주서 공사번호 없음 — 비교 생략")
    bad = [n for n in w_nos if n != o_no]
    if bad:
        return make_result("공사번호 확인", "NG", ", ".join(w_nos),
                           f"작업일보 공사번호 {', '.join(bad)} ≠ 발주서 {o_no}" + _AI_READ_NOTE_DOC)
    return make_result("공사번호 확인", "OK", o_no, "발주서 공사번호와 같음")


def _doc05_apply_rules(data: dict, project_info: dict | None = None) -> list[dict]:
    """6번 서류 판정 — 유형 카드(기존과 같은 모양) + 작업일보 카드 3개.
    · 작업일보 인원 명단: '외N' 같은 이름 생략, 명단 비어 있음, 이름 수 < 금일 인원 → NG
    · 작업일보 융착 개소 / 자재내역(인원현황 아래 자재 표만): 읽은 값 표시 (다음 단계 서류 간 대조의 기준값)
    """
    results: list[dict] = []
    norm_to_canonical = {_normalize_text(t): t for t in _DOC05_REQUIRED_TYPES}
    found: list[str] = []
    for t in data.get("유형") or []:
        c = norm_to_canonical.get(_normalize_text(str(t)))
        if c and c not in found:
            found.append(c)
    for t in _DOC05_REQUIRED_TYPES:          # 기존과 같은 순서·모양
        if t in found:
            results.append(make_result(t, "OK", "", ""))
    # "기타"(4가지 외 쪽, 예: 폭염 점검표)는 판정에 쓰지 않음 — 추가 서류가 섞여도 문제 아님
    for t in _DOC05_REQUIRED_TYPES:
        if t not in found:
            results.append(make_result(f"(미첨부) {t}", "NG", "", f"'{t}' 유형 파일이 식별되지 않음"))

    reports = [r for r in (data.get("작업일보") or []) if isinstance(r, dict)]
    # 기존관 재질 (준공정보 '기존관 PLP' 체크 / 발주서) — 63 외 관경의 용접·융착 판정에 사용. 미입력이면 None
    pi = project_info or {}
    plp = bool(pi.get("plp")) if "plp" in pi else None
    if not reports:
        tbms = [t for t in (data.get("교육일지") or []) if isinstance(t, dict)]
        if tbms:
            results.append(_form_card("교육일지 양식", tbms, _TBM_FORM_PARTS))
            risk = _risk_eval_card(tbms)
            if risk:
                results.append(risk)
        return results     # 작업일보 자체가 없으면 위 (미첨부) NG 로 갈음

    # 1. 인원 명단
    problems, names_all = [], []
    for rep in reports:
        day = rep.get("일자") or ""
        for row in rep.get("인원") or []:
            if not isinstance(row, dict):
                continue
            role = str(row.get("분야") or "?").strip()
            text = str(row.get("명단") or "").strip()
            try:
                cnt = int(float(row.get("금일"))) if row.get("금일") is not None else 0
            except (TypeError, ValueError):
                cnt = 0
            abbr = _NAME_ABBR_RE.search(text)
            names = _split_names(text[:abbr.start()] if abbr else text)   # 생략 표기 앞의 이름만
            where = f"{day + ' ' if day and len(reports) > 1 else ''}{role}"
            if abbr:
                problems.append(f"{where} '{text}' — 이름 생략 표기")
            elif cnt > 0 and not names:
                problems.append(f"{where} {cnt}명 — 명단 비어 있음")
            elif cnt > len(names):
                problems.append(f"{where} {cnt}명인데 이름 {len(names)}명")
            for n in names:
                if n not in names_all:
                    names_all.append(n)
    ext = ", ".join(names_all) or "-"
    if problems:
        results.append(make_result("작업일보 인원 명단", "NG", ext,
                                   "명단에 투입인원 이름을 모두 적어야 함: " + " / ".join(problems)
                                   + _AI_READ_NOTE_DOC))
    else:
        results.append(make_result("작업일보 인원 명단", "OK", ext, f"투입인원 {len(names_all)}명 이름 확인"))

    # 2. 융착·용접 개소 (금일 합계)
    weld = fuse = 0
    read_ok = False
    for rep in reports:
        rows = [r for r in (rep.get("용접융착") or []) if isinstance(r, dict)]
        day_w = day_f = 0
        day_ok = False
        for r in rows:
            pair = _count_pair(r.get("금일"), r.get("관경"), plp)
            if pair:
                day_w += pair[0]; day_f += pair[1]; day_ok = True
        if not day_ok:   # 행을 못 읽으면 소계로 대신
            pair = _count_pair(rep.get("용접융착_소계"), "")
            if pair:
                day_w, day_f, day_ok = pair[0], pair[1], True
        weld += day_w; fuse += day_f; read_ok = read_ok or day_ok
    if read_ok:
        results.append(make_result("작업일보 융착 개소", "OK", f"융착 {fuse}개소 / 용접 {weld}개소",
                                   "작업일보 '용접/융착 개소' 금일 합계 (융착 데이터 대조 기준)"))
    else:
        results.append(make_result("작업일보 융착 개소", "SKIP", "-", "용접/융착 개소 칸을 읽지 못함 — 직접 확인 필요"))
    steel = _steel_fusion_card(reports, plp)
    if steel:
        results.append(steel)

    # 3. 자재내역 — 인원현황 아래 '자재내역(구분)' 표만 대상 (배관공사 표는 보지 않음)
    mats: list[dict] = []
    for rep in reports:
        for r in rep.get("자재") or []:
            if isinstance(r, dict) and str(r.get("구분") or "").strip():
                mats.append({"구분": str(r.get("구분")).strip(), "금일": r.get("금일"),
                             "단위": str(r.get("단위") or "").strip()})
    if mats:
        desc = ", ".join(f"{m['구분']} {('%g' % m['금일']) if isinstance(m['금일'], (int, float)) else (m['금일'] or '')}{m['단위']}".strip()
                         for m in mats)
        results.append(make_result("작업일보 자재내역", "OK", desc[:300], "자재성적서 대조 기준"))
    else:
        results.append(make_result("작업일보 자재내역", "SKIP", "-", "자재내역 칸을 읽지 못함 — 직접 확인 필요"))

    # 4·5. 작업일보 양식 + 장비 검교정 일자
    results.extend(_calib_card(reports))
    # 6. 교육일지 양식 (교육일지가 식별된 경우만 — 미첨부는 위 (미첨부) NG 로 갈음)
    tbms = [t for t in (data.get("교육일지") or []) if isinstance(t, dict)]
    if tbms:
        results.append(_form_card("교육일지 양식", tbms, _TBM_FORM_PARTS))
        risk = _risk_eval_card(tbms)
        if risk:
            results.append(risk)

    # 7. 공사명 — 작업일보마다 발주서(입력) 공사명과 비교 (띄어쓰기 차이만 허용)
    results.append(_work_name_card(reports, pi.get("name") or ""))
    # 8. 공사번호 — 작업일보 공사번호 = 발주서 공사번호 (준공도면을 못 읽어도 직접 대조되게)
    results.append(_work_no_card(reports, (pi.get("order") or {}).get("project_no")))
    # 9. 배관 연장 — '배관공사' 표 소계(금일)가 비어 있으면 NG (준공도면 연장 대조의 기준값)
    pipe_len = _sum_pipe_length(reports)
    if pipe_len is None:
        results.append(make_result("배관 연장 확인", "NG", "-",
                                   "작업일보 '배관공사' 표 소계(금일) 칸이 비어 있음 — 연장 기재 필요" + _AI_READ_NOTE_DOC))
    else:
        results.append(make_result("배관 연장 확인", "OK", f"{pipe_len:g}m",
                                   "작업일보 '배관공사' 소계 합계 (준공도면 연장 대조 기준)"))

    results[0][_EXTRACT_KEY] = {
        "작업일보_융착": fuse if read_ok else None,
        "작업일보_용접": weld if read_ok else None,
        "작업일보_자재": mats,
        "작업일보_인원": names_all,
        "작업일보_일자": sorted(d.isoformat() for d in (_date_2or4(r.get("일자")) for r in reports) if d),
        "작업일보_일별인원": _daily_headcount(reports),
        # 준공도면 대조용 — 작업일보 공사번호(서로 다른 값 목록), 배관공사 연장 소계(날짜별 금일 합)
        "작업일보_공사번호": sorted({re.sub(r"\s+", "", str(r.get("공사번호"))).upper()
                                 for r in reports if str(r.get("공사번호") or "").strip()}),
        "작업일보_배관연장": pipe_len,
    }
    return results


# ── doc09. 화재위험작업허가서 ─────────────────────────────────
_FIRE_DOC = "화재위험작업허가서"
_FIRE_EDU_SLOTS = 6                                        # 허가서 '현장 안전교육' 서명란 칸 수
_MARK_OK = ("O", "0", "○", "◯", "〇", "V", "✓", "✔")      # 해당·실시 표시 (AI가 O를 숫자 0으로 읽기도 함)
# 첨부2 필수 사진 — (카드 표시명, 설명에 들어 있어야 할 낱말 중 하나). '신호수 배치'는 선택이라 제외
_FIRE_PHOTOS = (("화재위험작업 게시 안내", ("안내", "게시", "개시")),
                ("화재감시자 배치", ("감시자",)),
                ("소화기 비치", ("소화기",)),
                ("불티방지포", ("불티",)))


def _review_doc09_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """화재위험작업허가서 — 하이브리드 (AI: 허가서·첨부1·첨부2 추출 / Python: 판정)."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    prompt = _build_prompt("doc09", _FIRE_DOC, project_info)
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    try:
        raw = _call_gemini_multifile(prompt, file_parts, company=company, doc_id="doc09")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
    return _doc09_apply_rules(data, project_info, len(files))


def _hazard_key(row: dict) -> tuple[str, str]:
    """위험물 행 비교용 — 공백·대소문자 차이 무시 (예: '10 L' = '10l')."""
    norm = lambda v: re.sub(r"\s+", "", str(v or "")).upper()
    return (norm(row.get("물질명")), norm(row.get("용량")))


def _doc09_apply_rules(data: dict, project_info: dict | None, n_files: int = 1) -> list[dict]:
    """화재위험작업허가서 판정.
    · 허가서·첨부1·첨부2 모두 필수
    · 작업장소 ↔ 공사명, 허가일자 ≤ 작업일자, 안전조치 ①~⑧ 해당·실시 표시, 서명 2곳
    · 위험물 현황: 허가서·첨부1 각 1개 이상 + 서로 같음
    · 첨부2 사진: 게시 안내·화재감시자·소화기·불티방지포 필수 (신호수 배치는 선택)
    · 작업일보 대조(작업일자·교육 인원수)는 apply_cross_checks 에서 처리 → 작업일자·인원수를 _추출 에 붙임
    """
    data = data if isinstance(data, dict) else {}
    permit = data.get("허가서") if isinstance(data.get("허가서"), dict) else None
    att1 = data.get("첨부1") if isinstance(data.get("첨부1"), dict) else None
    att2 = data.get("첨부2") if isinstance(data.get("첨부2"), dict) else None
    has = lambda d: bool(d) and d.get("있음") is not False

    results = [make_result("서류 첨부 여부", "OK", f"{n_files}개 파일 첨부", "첨부 확인")]
    missing = [nm for nm, d in (("허가서", permit), ("첨부1(재해예방조치 및 화재위험작업)", att1),
                                 ("첨부2(현장사진)", att2)) if not has(d)]
    if missing:
        results.append(make_result("허가서·첨부1·첨부2 구성", "NG", "누락: " + ", ".join(missing),
                                   "허가서·첨부1·첨부2는 모두 필수입니다 — 누락 서류를 첨부하세요"))
    else:
        results.append(make_result("허가서·첨부1·첨부2 구성", "OK", "허가서 · 첨부1 · 첨부2", "3가지 모두 첨부"))

    p = permit if has(permit) else {}
    work_day = _date_2or4(p.get("작업일자"))
    if has(permit):
        # 1. 작업장소 ↔ 공사명
        place = str(p.get("작업장소") or "").strip()
        pname = str((project_info or {}).get("name") or "").strip()
        if not place:
            results.append(make_result("공사명 확인", "NG", "-", "허가서 '작업장소'를 읽지 못함 — 기재 확인 필요"))
        elif not pname:
            results.append(make_result("공사명 확인", "SKIP", place, "입력된 공사명이 없어 비교 생략"))
        else:
            ok, why = _site_match(pname, place)
            results.append(make_result("공사명 확인", "OK" if ok else "NG", place,
                                       f"공사명과 일치 ({why})" if ok else f"공사명 '{pname}'과 작업장소가 다름 ({why})"))

        # 2. 허가일자 ≤ 작업일자
        permits = [d for d in (_date_2or4(x) for x in (p.get("허가일자") or [])) if d]
        if not work_day or not permits:
            miss = "작업일시" if not work_day else "허가일자"
            results.append(make_result("허가일자 확인", "NG", _fmt_date(work_day), f"허가서 '{miss}'을(를) 읽지 못함 — 기재 확인 필요"))
        else:
            late = [d for d in permits if d > work_day]
            desc = f"허가 {', '.join(sorted({_fmt_date(d) for d in permits}))} / 작업 {_fmt_date(work_day)}"
            if late:
                results.append(make_result("허가일자 확인", "NG", desc, "작업일보다 늦게 허가됨 — 허가는 작업 전(당일 포함)이어야 함"))
            else:
                results.append(make_result("허가일자 확인", "OK", desc, "작업일 이전(당일 포함) 허가"))

        # 3. 안전조치 ①~⑧ 해당·실시 표시
        rows = {}
        for r in p.get("안전조치") or []:
            if isinstance(r, dict):
                try:
                    rows[int(r.get("번호"))] = r
                except (TypeError, ValueError):
                    continue
        bad = []
        for n in range(1, 9):
            r = rows.get(n) or {}
            marks = [str(r.get(k) or "").strip().upper() for k in ("해당여부", "실시여부")]
            if not all(m in _MARK_OK for m in marks):
                bad.append(f"{n}번({'/'.join(m or '빈칸' for m in marks)})")
        if bad:
            results.append(make_result("안전조치 확인", "NG", f"{8 - len(bad)}/8 표시",
                                       "해당·실시 칸이 O가 아닌 항목: " + ", ".join(bad)))
        else:
            results.append(make_result("안전조치 확인", "OK", "8/8 표시", "①~⑧ 해당·실시 모두 O"))

        # 4. 서명 2곳
        sign_miss = [nm for nm, k in (("안전조치 확인", "안전조치확인_서명"), ("사업주 확인", "사업주확인_서명"))
                     if not p.get(k)]
        if sign_miss:
            results.append(make_result("서명/날인 확인", "NG", "누락: " + ", ".join(sign_miss),
                                       "안전조치 확인·사업주 확인 칸에 서명 또는 날인 필요"))
        else:
            results.append(make_result("서명/날인 확인", "OK", "안전조치 확인 · 사업주 확인", "서명/날인 확인"))

    # 5. 위험물 현황 — 허가서·첨부1 각 1개 이상 + 같아야 함
    if has(permit) and has(att1):
        h1 = [r for r in (p.get("위험물") or []) if isinstance(r, dict) and str(r.get("물질명") or "").strip()]
        h2 = [r for r in (att1.get("위험물") or []) if isinstance(r, dict) and str(r.get("물질명") or "").strip()]
        fmt = lambda rows: ", ".join(f"{r.get('물질명')} {r.get('용량') or ''}".strip() for r in rows) or "없음"
        desc = f"허가서 {fmt(h1)} / 첨부1 {fmt(h2)}"
        if not h1 or not h2:
            empty = [nm for nm, h in (("허가서", h1), ("첨부1", h2)) if not h]
            results.append(make_result("위험물 현황", "NG", desc[:300], f"{', '.join(empty)} 위험물 현황이 비어 있음 — 1개 이상 작성 필요"))
        elif sorted(map(_hazard_key, h1)) != sorted(map(_hazard_key, h2)):
            results.append(make_result("위험물 현황", "NG", desc[:300], "허가서와 첨부1의 위험물 현황(물질명·용량)이 다름"))
        else:
            results.append(make_result("위험물 현황", "OK", desc[:300], "허가서·첨부1 위험물 현황 일치"))

    # 6. 첨부2 현장사진 — 필수 4종
    if has(att2):
        caps = [str(c) for c in (att2.get("사진_공정") or []) if str(c or "").strip()]
        joined = " ".join(caps)
        lack = [nm for nm, words in _FIRE_PHOTOS if not any(w in joined for w in words)]
        if lack:
            results.append(make_result("현장사진 확인", "NG", ", ".join(caps)[:300] or "-",
                                       "필수 사진 누락: " + ", ".join(lack) + " (신호수 배치는 선택)"))
        else:
            results.append(make_result("현장사진 확인", "OK", ", ".join(caps)[:300],
                                       "게시 안내·화재감시자·소화기·불티방지포 사진 확인 (신호수 배치는 선택)"))

    edu = [n for n in (p.get("교육명단") or []) if str(n or "").strip()]
    results[0][_EXTRACT_KEY] = {
        "작업일자": work_day.isoformat() if work_day else None,
        "교육인원": len(edu) if has(permit) else None,
        "교육명단": edu,
    }
    return results


# ── doc10. 자재성적서 ─────────────────────────────────────────
_CERT_KINDS = ("시험성적서", "자분탐상검사보고서")          # 판정·직인을 보는 성적서 종류
_PASS_WORDS = ("합격", "양호", "적합", "이상없음", "ACCEPT", "PASS", "NOINDICATION", "OK")
_BRANCH_TEE = "분기티(강관)"                                # 기존관 PLP — 자분탐상·도면·자격증 세트
_BRANCH_SET = ("자분탐상검사보고서", "분기티도면", "자격증")


def _review_doc10_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """자재성적서 — 하이브리드 (AI: 쪽별 추출 / Python: 판정).
    작업일보 자재 대조·착공일 대조는 apply_cross_checks 에서."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    prompt = _build_prompt("doc10", "자재성적서", project_info)
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    try:
        raw = _call_gemini_multifile(prompt, file_parts, company=company, doc_id="doc10")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
    results = [make_result("서류 첨부 여부", "OK", f"{len(files)}개 파일 첨부", "첨부 확인")]
    return results + _doc10_apply_rules(data, results[0])


def _cert_label(pg: dict) -> str:
    return (pg.get("자재분류") or pg.get("품명") or pg.get("종류") or "?").strip()


def _doc10_apply_rules(data: dict, head_card: dict) -> list[dict]:
    """자재성적서 판정 — 부정(문제) 데이터 찾기 위주.
    · 성적서 판정: 종합 판정이 합격·양호 등이 아니거나, 부적합 항목이 있으면 NG
    · 성적서 직인: 시험성적서·자분탐상 보고서에 직인·날인이 없으면 NG
    대조용 값(자재분류·날짜·분기티 세트 여부)은 head_card 의 _추출 에 붙인다.
    """
    pages = [p for p in (data.get("쪽") or []) if isinstance(p, dict)]
    certs = [p for p in pages if str(p.get("종류") or "").strip() in _CERT_KINDS]
    cards: list[dict] = []

    listing = ", ".join(
        f"{_cert_label(p)}({(p.get('제조사') or '?').strip()}, {_fmt_date(_date_2or4(p.get('날짜'))) if _date_2or4(p.get('날짜')) else '날짜 미확인'})"
        for p in certs) or "-"
    if certs:
        cards.append(make_result("성적서 목록", "OK", listing[:300], f"성적서 {len(certs)}장 확인"))
    else:
        cards.append(make_result("성적서 목록", "NG", "-", "시험성적서를 찾지 못함"))

    # 판정
    bad = []
    for p in certs:
        verdict = "".join(str(p.get("판정") or "").split()).upper()
        fails = [str(x) for x in (p.get("부적합_항목") or []) if str(x).strip()]
        if verdict and not any(w in verdict for w in _PASS_WORDS):
            bad.append(f"{_cert_label(p)}: 판정 '{p.get('판정')}'")
        if fails:
            bad.append(f"{_cert_label(p)}: " + ", ".join(fails))
    if certs:
        if bad:
            cards.append(make_result("성적서 판정", "NG", " / ".join(bad)[:300], "합격이 아닌 판정·항목이 있음"))
        else:
            cards.append(make_result("성적서 판정", "OK", "전부 합격", "불합격·부적합 항목 없음"))

    # 직인
    no_seal = [f"{_cert_label(p)}({(p.get('제조사') or '?').strip()})" for p in certs if not p.get("직인")]
    if certs:
        if no_seal:
            cards.append(make_result("성적서 직인", "NG", ", ".join(no_seal)[:300], "직인·날인이 보이지 않는 성적서가 있음"))
        else:
            cards.append(make_result("성적서 직인", "OK", f"{len(certs)}장 직인 확인", "모든 성적서에 직인·날인 있음"))

    kinds = {str(p.get("종류") or "").strip() for p in pages}
    head_card[_EXTRACT_KEY] = {
        "성적서": [{"분류": (p.get("자재분류") or "").strip(), "날짜": p.get("날짜"),
                  "이름": _cert_label(p)} for p in certs],
        "분기티세트": {k: (k in kinds) for k in _BRANCH_SET},
    }
    return cards


def _classify_material(name: str, weld: int | None = None) -> str | None:
    """작업일보 자재 품명 → 성적서 자재분류. None = 성적서 대상 아님(보호판·보호포 등).
    weld: 작업일보 용접 개소. 'S/T' 는 E/F·mm 표기가 없어도 용접이 0이면 PE 새들로 본다
          (강관 분기티는 용접으로 붙이므로). None(못 읽음)이면 이름만으로 판단."""
    n = "".join(str(name or "").split()).upper()
    if not n:
        return None
    if any(w in n for w in ("보호판", "보호포", "표지", "경고", "모래", "레미콘", "아스콘")):
        return None
    if "T/F" in n or "트랜지션" in n or "이종관" in n or "TRANSITION" in n:
        return "T/F(이종관 이음)"
    if "ELBOW" in n or "엘보" in n:
        return "엘보"
    if "SOCKET" in n or "소켓" in n or "COUPLER" in n or "커플러" in n:
        return "소켓(커플러)"
    if "S/T" in n or "SADDLE" in n or "새들" in n or "분기티" in n:
        if "E/F" in n or "MM" in n or weld == 0:
            return "새들(E/F S/T)"
        return _BRANCH_TEE
    if "REDUC" in n or "레듀" in n:
        return "레듀샤"
    if "TEE" in n or n.endswith("티"):
        return "티"
    if "VALVE" in n or "밸브" in n:
        return "밸브"
    if "PIPE" in n or "관" in n:
        return "강관" if re.search(r"\d+A", n) else "PE관"
    return "미분류"


def _material_cross_cards(work_mats: list, certs: list, branch_set: dict,
                          weld: int | None = None) -> tuple[dict, dict]:
    """작업일보 자재 ↔ 자재성적서 대조 → (자재성적서 카드, 작업일보 카드). 빠지면 양쪽 NG."""
    have = {c.get("분류") for c in certs if c.get("분류")}
    need: dict[str, list[str]] = {}
    unknown = []
    for m in work_mats or []:
        cat = _classify_material(m.get("구분"), weld)
        if cat is None:
            continue
        if cat == "미분류":
            unknown.append(str(m.get("구분")))
            continue
        need.setdefault(cat, []).append(str(m.get("구분")))
    missing = []
    for cat, names in need.items():
        if cat == _BRANCH_TEE:
            lack = [k for k in _BRANCH_SET if not (branch_set or {}).get(k)]
            if lack:
                missing.append(f"{'/'.join(names)} → 분기티 세트 중 {', '.join(lack)} 없음")
        elif cat not in have:
            missing.append(f"{'/'.join(names)} → {cat} 성적서 없음")
    need_txt = ", ".join(need) or "-"
    if missing:
        msg = "작업일보 자재 중 성적서가 없는 것: " + " / ".join(missing)
        return (make_result("작업일보 자재 대조", "NG", need_txt, msg + _AI_READ_NOTE_DOC),
                make_result("자재성적서 대조", "NG", need_txt, msg + _AI_READ_NOTE_DOC))
    if unknown:
        msg = "성적서 대상인지 분류하지 못한 자재: " + ", ".join(unknown) + " — 직접 확인 필요"
        return (make_result("작업일보 자재 대조", "WARN", need_txt, msg),
                make_result("자재성적서 대조", "WARN", need_txt, msg))
    msg = f"작업일보 자재({need_txt})의 성적서 모두 있음" if need else "성적서 대상 자재 없음(보호판·보호포 등만 기재)"
    return (make_result("작업일보 자재 대조", "OK", need_txt, msg),
            make_result("자재성적서 대조", "OK", need_txt, msg))


_AIRTIGHT_MIN_KPA = 8.4        # 기준 시험압력 하한 (표 표기값이 이 이상이어야 함)
_AIRTIGHT_RISE_WARN = 0.05     # 시작 대비 이만큼 이상 오르면 경고 (kPa)
_AIRTIGHT_MIN_SEC = 4 * 60     # 기록지 시작~종료 최소 시험 시간 (4분)


_EXTRACT_KEY = "_추출"   # 결과 카드에 잠시 붙여 두는 서류 간 대조용 값 (화면·저장 전 제거)


def apply_cross_checks(all_results: dict, project_info: dict | None = None) -> dict:
    """모든 서류 검토가 끝난 뒤 서류끼리 값을 대조해 카드 추가 (all_results 를 직접 수정).

    · 기밀시험 시험일자 ↔ 작업일보 마지막 날 / 준공계 착공일자 ↔ 작업일보 첫날: 같은 날이어야 함
      → 다르면 양쪽 서류 모두 NG (서류끼리 안 맞으면 양쪽 NG 원칙)
    대조용 값(_추출)은 확인 후 모든 카드에서 제거한다.
    반환: 서류별 대조용 값 {서류명: {...}} (예: 준공계 착공일자 → QR 공사정보 표시용)
    """
    extracted: dict[str, dict] = {}
    for name, cards in (all_results or {}).items():
        for c in cards or []:
            if isinstance(c, dict) and _EXTRACT_KEY in c:
                extracted.setdefault(name, {}).update(c.pop(_EXTRACT_KEY) or {})

    WORK = "교육일지/작업일보/스케치도면"
    work_days = [_date_2or4(d) for d in ((extracted.get(WORK) or {}).get("작업일보_일자") or [])]
    work_days = sorted(d for d in work_days if d)

    def _pair(doc_a: str, item_a: str, doc_b: str, item_b: str,
              val_a, val_b, name_a: str, name_b: str) -> None:
        """두 서류의 날짜가 같아야 함 → 같으면 양쪽 OK, 다르면 양쪽 NG. 하나라도 못 읽으면 doc_a 에 SKIP."""
        cards_a, cards_b = all_results.get(doc_a), all_results.get(doc_b)
        if not cards_a:
            return
        if not val_a or not val_b:
            miss = name_a if not val_a else name_b
            cards_a.append(make_result(item_a, "SKIP", _fmt_date(val_a) if val_a else "-",
                                       f"{miss}을(를) 읽지 못함(미첨부·해당없음 포함) — 대조 생략"))
            return
        if val_a == val_b:
            cards_a.append(make_result(item_a, "OK", _fmt_date(val_a), f"{name_b} {_fmt_date(val_b)}와 같음"))
            if cards_b:
                cards_b.append(make_result(item_b, "OK", _fmt_date(val_b), f"{name_a} {_fmt_date(val_a)}와 같음"))
            return
        msg = f"{name_a} {_fmt_date(val_a)} ≠ {name_b} {_fmt_date(val_b)}" + _AI_READ_NOTE_DOC
        cards_a.append(make_result(item_a, "NG", _fmt_date(val_a), msg))
        if cards_b:
            cards_b.append(make_result(item_b, "NG", _fmt_date(val_b), msg))

    # 기밀시험 시험일자 ↔ 작업일보 마지막 날 (공사가 이틀 이상이면 마지막 날 기밀시험)
    if "기밀시험 데이터" in extracted:
        _pair("기밀시험 데이터", "작업일보 마지막날 대조", WORK, "기밀시험 시험일자 대조",
              _date_2or4(extracted["기밀시험 데이터"].get("시험일자")),
              work_days[-1] if work_days else None,
              "기밀시험 시험일자", "작업일보 마지막 날")
    # 준공계 착공일자 ↔ 작업일보 첫날 (터파기 시작일)
    if "준공계" in extracted:
        _pair("준공계", "작업일보 첫날 대조", WORK, "준공계 착공일자 대조",
              _date_2or4(extracted["준공계"].get("착공일자")),
              work_days[0] if work_days else None,
              "준공계 착공일자", "작업일보 첫날")

    # 준공계 준공일자 ≥ 작업일보 마지막 날 (작업이 준공일 뒤에 있으면 안 됨)
    if "준공계" in extracted and all_results.get("준공계"):
        done = _date_2or4(extracted["준공계"].get("준공일자"))
        cards_d, cards_w = all_results.get("준공계"), all_results.get(WORK)
        last = work_days[-1] if work_days else None
        if not done or not last:
            miss = "준공계 준공일자" if not done else "작업일보 작업일"
            cards_d.append(make_result("작업일보 마지막날 대조", "SKIP", _fmt_date(done) if done else "-",
                                       f"{miss}을(를) 읽지 못함(미첨부·해당없음 포함) — 대조 생략"))
        elif last <= done:
            cards_d.append(make_result("작업일보 마지막날 대조", "OK", _fmt_date(done),
                                       f"작업일보 마지막 날 {_fmt_date(last)}이 준공일 이전"))
            if cards_w:
                cards_w.append(make_result("준공계 준공일자 대조", "OK", _fmt_date(last),
                                           f"준공계 준공일자 {_fmt_date(done)} 이전"))
        else:
            msg = f"작업일보 마지막 날 {_fmt_date(last)}이 준공계 준공일자 {_fmt_date(done)}보다 늦음" + _AI_READ_NOTE_DOC
            cards_d.append(make_result("작업일보 마지막날 대조", "NG", _fmt_date(done), msg))
            if cards_w:
                cards_w.append(make_result("준공계 준공일자 대조", "NG", _fmt_date(last), msg))

    # 산안비 사용내역서 공사기간·공사금액 ↔ 준공계 착공·준공일자·준공금액 (다르면 양쪽 NG)
    SAFE = "산업안전보건관리비 내역서"
    if SAFE in extracted and "준공계" in extracted:
        sx, dx = extracted[SAFE], extracted["준공계"]
        s_cards, d_cards = all_results.get(SAFE), all_results.get("준공계")
        # 산안비 칸이 비어 있으면 NG (기재 누락), 준공계 값을 못 읽은 경우만 SKIP
        for item, key, d_key, s_name, d_name in (
                ("준공계 착공일자 대조", "공사기간_시작", "착공일자", "산안비 공사기간 시작", "준공계 착공일자"),
                ("준공계 준공일자 대조", "공사기간_끝", "준공일자", "산안비 공사기간 끝", "준공계 준공일자")):
            sv = _date_2or4(sx.get(key))
            if not sv and s_cards:
                s_cards.append(make_result(item, "NG", "-", "사용내역서 '공사기간' 칸이 비어 있음 — 기재 필요"
                                           + _AI_READ_NOTE_DOC))
                continue
            _pair(SAFE, item, "준공계", "산안비 공사기간(시작) 대조" if key.endswith("시작") else "산안비 공사기간(끝) 대조",
                  sv, _date_2or4(dx.get(d_key)), s_name, d_name)
        s_amt, d_amt = sx.get("공사금액"), dx.get("준공금액")
        if s_cards:
            if s_amt is None:
                s_cards.append(make_result("준공계 준공금액 대조", "NG", "-",
                                           "사용내역서 '공사금액' 칸이 비어 있음 — 기재 필요" + _AI_READ_NOTE_DOC))
            elif d_amt is None:
                s_cards.append(make_result("준공계 준공금액 대조", "SKIP", _won(s_amt),
                                           "준공계 준공금액을 읽지 못함 — 대조 생략"))
            elif s_amt == d_amt:
                s_cards.append(make_result("준공계 준공금액 대조", "OK", _won(s_amt), f"준공계 준공금액 {_won(d_amt)}와 같음"))
                if d_cards:
                    d_cards.append(make_result("산안비 공사금액 대조", "OK", _won(d_amt), f"산안비 공사금액 {_won(s_amt)}와 같음"))
            else:
                msg = f"산안비 공사금액 {_won(s_amt)} ≠ 준공계 준공금액 {_won(d_amt)}" + _AI_READ_NOTE_DOC
                s_cards.append(make_result("준공계 준공금액 대조", "NG", _won(s_amt), msg))
                if d_cards:
                    d_cards.append(make_result("산안비 공사금액 대조", "NG", _won(d_amt), msg))

    # 융착 결과표 작업일자 ⊂ 작업일보 작업일 (작업일보에 없는 날 융착했으면 양쪽 NG)
    f_cards, w_cards = all_results.get("융착 데이터"), all_results.get(WORK)
    if f_cards and "융착 데이터" in extracted:
        f_days = [_date_2or4(d) for d in (extracted["융착 데이터"].get("융착_일자") or [])]
        f_days = sorted(d for d in f_days if d)
        f_txt = ", ".join(_fmt_date(d) for d in f_days) or "-"
        if not f_days or not work_days:
            miss = "융착 결과표 작업일자" if not f_days else "작업일보 작업일"
            f_cards.append(make_result("작업일보 작업일 대조", "SKIP", f_txt,
                                       f"{miss}을(를) 읽지 못함(미첨부·해당없음 포함) — 대조 생략"))
        else:
            w_txt = ", ".join(_fmt_date(d) for d in work_days)
            out_days = [d for d in f_days if d not in set(work_days)]
            if out_days:
                msg = (f"융착 작업일 {', '.join(_fmt_date(d) for d in out_days)}이 작업일보 작업일({w_txt})에 없음"
                       + _AI_READ_NOTE_DOC)
                f_cards.append(make_result("작업일보 작업일 대조", "NG", f_txt, msg))
                if w_cards:
                    w_cards.append(make_result("융착 일자 대조", "NG", w_txt, msg))
            else:
                f_cards.append(make_result("작업일보 작업일 대조", "OK", f_txt, f"작업일보 작업일({w_txt}) 안에 있음"))
                if w_cards:
                    w_cards.append(make_result("융착 일자 대조", "OK", w_txt, f"융착 작업일 {f_txt}가 작업일보에 있음"))

    # 융착 데이터 '공정 완료' 결과표 장수 ↔ 작업일보 융착 개소 합계 → 다르면 양쪽 NG
    FUSE = "융착 데이터"
    fuse_cards, work_cards = all_results.get(FUSE), all_results.get(WORK)
    if (fuse_cards and work_cards and FUSE in extracted
            and not all(c.get("결과") == "SKIP" for c in work_cards)):
        slips_n = extracted[FUSE].get("공정완료_장수")
        work_n = (extracted.get(WORK) or {}).get("작업일보_융착")
        if work_n is None:
            msg = "작업일보 '용접/융착 개소'의 융착 수를 읽지 못해 대조할 수 없음 — 작업일보 기재 확인 필요" + _AI_READ_NOTE_DOC
            fuse_cards.append(make_result("작업일보 융착 개소 대조", "NG", f"공정 완료 {slips_n}장", msg))
            work_cards.append(make_result("융착 데이터 대조", "NG", "-", msg))
        elif slips_n == work_n:
            fuse_cards.append(make_result("작업일보 융착 개소 대조", "OK", f"공정 완료 {slips_n}장",
                                          f"작업일보 융착 {work_n}개소와 같음"))
            work_cards.append(make_result("융착 데이터 대조", "OK", f"융착 {work_n}개소",
                                          f"융착 데이터 '공정 완료' 결과표 {slips_n}장과 같음"))
        else:
            msg = (f"융착 데이터 '공정 완료' 결과표 {slips_n}장 ≠ 작업일보 융착 {work_n}개소"
                   + _AI_READ_NOTE_DOC)
            fuse_cards.append(make_result("작업일보 융착 개소 대조", "NG", f"공정 완료 {slips_n}장", msg))
            work_cards.append(make_result("융착 데이터 대조", "NG", f"융착 {work_n}개소", msg))

    # 화재위험작업허가서 ↔ 작업일보 — ① 작업일자가 작업일보 날짜에 있음 ② 교육 인원수 = 그날 작업일보 투입인원
    #   → 어긋나면 양쪽 서류 모두 NG
    fire_cards = all_results.get(_FIRE_DOC)
    if fire_cards and _FIRE_DOC in extracted:
        fe = extracted[_FIRE_DOC]
        fday = _date_2or4(fe.get("작업일자"))
        wk = extracted.get(WORK) or {}
        wcards = all_results.get(WORK)

        def _both(item_f: str, item_w: str, status: str, val_f: str, val_w: str, memo: str) -> None:
            fire_cards.append(make_result(item_f, status, val_f, memo))
            if wcards:
                wcards.append(make_result(item_w, status, val_w, memo))

        if not fday:
            fire_cards.append(make_result("작업일보 작업일자 대조", "SKIP", "-", "허가서 작업일시를 읽지 못해 대조 생략"))
        elif not work_days:
            fire_cards.append(make_result("작업일보 작업일자 대조", "SKIP", _fmt_date(fday),
                                          "작업일보 날짜를 읽지 못함(미첨부·해당없음 포함) — 대조 생략"))
        elif fday not in work_days:
            _both("작업일보 작업일자 대조", "화재위험작업 작업일자 대조", "NG", _fmt_date(fday),
                  ", ".join(_fmt_date(d) for d in work_days),
                  f"화재위험작업 작업일 {_fmt_date(fday)}이(가) 작업일보 날짜"
                  f"({', '.join(_fmt_date(d) for d in work_days)})에 없음" + _AI_READ_NOTE_DOC)
        else:
            _both("작업일보 작업일자 대조", "화재위험작업 작업일자 대조", "OK", _fmt_date(fday), _fmt_date(fday),
                  f"작업일보 {_fmt_date(fday)}와 같은 날")
            edu_n = fe.get("교육인원")
            day_n = (wk.get("작업일보_일별인원") or {}).get(fday.isoformat())
            names = ", ".join(fe.get("교육명단") or [])
            if day_n is None or not edu_n:
                miss = "작업일보 그날 투입인원(금일)" if day_n is None else "허가서 현장 안전교육 명단"
                _both("작업일보 인원수 대조", "화재위험작업 교육 인원수 대조", "NG",
                      f"교육 {edu_n or 0}명", f"투입 {day_n if day_n is not None else '-'}명",
                      f"{miss}을(를) 읽지 못해 대조할 수 없음 — 기재 확인 필요" + _AI_READ_NOTE_DOC)
            elif edu_n == day_n:
                _both("작업일보 인원수 대조", "화재위험작업 교육 인원수 대조", "OK",
                      f"교육 {edu_n}명", f"투입 {day_n}명",
                      f"현장 안전교육 {edu_n}명 = 작업일보 {_fmt_date(fday)} 투입인원 {day_n}명 (명단: {names})"[:300])
            elif day_n > _FIRE_EDU_SLOTS and edu_n >= _FIRE_EDU_SLOTS:
                # 허가서 교육 서명란은 6칸뿐 — 작업자가 7명 이상이면 6칸을 다 채운 것으로 충분
                _both("작업일보 인원수 대조", "화재위험작업 교육 인원수 대조", "OK",
                      f"교육 {edu_n}명", f"투입 {day_n}명",
                      (f"작업일보 {_fmt_date(fday)} 투입인원 {day_n}명 — 허가서 교육 서명란 "
                       f"{_FIRE_EDU_SLOTS}칸을 모두 채움 (명단: {names})")[:300])
            else:
                _both("작업일보 인원수 대조", "화재위험작업 교육 인원수 대조", "NG",
                      f"교육 {edu_n}명", f"투입 {day_n}명",
                      (f"현장 안전교육 {edu_n}명 ≠ 작업일보 {_fmt_date(fday)} 투입인원 {day_n}명 (교육 명단: {names})"
                       + _AI_READ_NOTE_DOC))

    # 자재성적서 — ① 성적서 날짜가 착공일(준공계) 이전 ② 작업일보 자재의 성적서가 모두 있음
    #             → 어긋나면 양쪽 서류 모두 NG
    cert = all_results.get("자재성적서")
    if cert and "자재성적서" in extracted:
        ce = extracted["자재성적서"]
        start = _date_2or4((extracted.get("준공계") or {}).get("착공일자"))
        certs = ce.get("성적서") or []
        if certs and start:
            late = [f"{c.get('이름')} {_fmt_date(_date_2or4(c.get('날짜')))}" for c in certs
                    if _date_2or4(c.get("날짜")) and _date_2or4(c.get("날짜")) > start]
            if late:
                msg = f"착공일자 {_fmt_date(start)}보다 늦은 성적서: " + ", ".join(late) + _AI_READ_NOTE_DOC
                cert.append(make_result("성적서 날짜(착공일 대조)", "NG", ", ".join(late)[:200], msg))
                if all_results.get("준공계"):
                    all_results["준공계"].append(make_result("자재성적서 날짜 대조", "NG", _fmt_date(start), msg))
            else:
                cert.append(make_result("성적서 날짜(착공일 대조)", "OK", f"착공일 {_fmt_date(start)}",
                                        "모든 성적서 날짜가 착공일 이전"))
        elif certs:
            cert.append(make_result("성적서 날짜(착공일 대조)", "SKIP", "-",
                                    "준공계에서 착공일자를 읽지 못함(미첨부·해당없음 포함) — 대조 생략"))
        work = extracted.get("교육일지/작업일보/스케치도면") or {}
        if "작업일보_자재" in work:
            c_card, w_card = _material_cross_cards(work.get("작업일보_자재") or [], certs,
                                                   ce.get("분기티세트") or {},
                                                   work.get("작업일보_용접"))
            cert.append(c_card)
            if all_results.get("교육일지/작업일보/스케치도면"):
                all_results["교육일지/작업일보/스케치도면"].append(w_card)
        else:
            cert.append(make_result("작업일보 자재 대조", "SKIP", "-",
                                    "작업일보 자재내역을 읽지 못함(미첨부·해당없음 포함) — 대조 생략"))

    # 하도급 작업내역서 날짜 — 착공일(준공계) 이후 ~ 준공일 이전
    # → 벗어나면 하도급·준공계 양쪽 NG
    sub = all_results.get("하도급 공종별 작업내역서")
    if sub and "하도급 공종별 작업내역서" in extracted:
        card = _doc02_date_card(extracted["하도급 공종별 작업내역서"].get("작업날짜") or [],
                                _date_2or4((extracted.get("준공계") or {}).get("착공일자")),
                                _date_2or4((project_info or {}).get("date")))
        sub.append(card)
        if card["결과"] in ("OK", "NG") and all_results.get("준공계"):
            all_results["준공계"].append(make_result(
                "하도급 작업 날짜 대조", card["결과"], card["추출값"],
                "하도급 공종별 작업내역서 작업 날짜 — " + card["비고"]))

    # ── 준공도면(PDF) 대조 — 다르면 양쪽 서류 모두 NG ──────────────────
    dwg_cards = all_results.get(_DRAWING_DOC)
    dwg = extracted.get(_DRAWING_DOC)
    if dwg_cards and dwg is not None:
        d_n, basis = dwg.get("융착_수"), dwg.get("융착_기준")
        # 1) 융착 데이터 '공정 완료' 장수·융착번호
        fuse_cards = all_results.get(FUSE)
        if fuse_cards and not all(c.get("결과") == "SKIP" for c in fuse_cards):
            fx = extracted.get(FUSE) or {}
            slips_n, slip_nos = fx.get("공정완료_장수"), fx.get("공정완료_번호")
            lab_nos = dwg.get("라벨_번호")
            if slips_n is None:
                msg = "융착 데이터 '공정 완료' 결과표를 읽지 못해 대조할 수 없음" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("융착 데이터 대조", "NG", f"{basis} {d_n}개", msg))
                fuse_cards.append(make_result("준공도면 융착 대조", "NG", "-", msg))
            elif slips_n != d_n:
                msg = f"준공도면 융착 {d_n}개({basis}) ≠ 융착 데이터 '공정 완료' 결과표 {slips_n}장" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("융착 데이터 대조", "NG", f"{basis} {d_n}개", msg))
                fuse_cards.append(make_result("준공도면 융착 대조", "NG", f"공정 완료 {slips_n}장", msg))
            elif lab_nos is not None and slip_nos and None not in slip_nos and None not in lab_nos \
                    and sorted(lab_nos) != sorted(slip_nos):
                # 번호 대조 — 도면 라벨을 글자층에서 직접 읽은 경우만 (D05 → 5 ↔ 결과표 0005 → 5)
                only_d = sorted((Counter(lab_nos) - Counter(slip_nos)).elements())
                only_s = sorted((Counter(slip_nos) - Counter(lab_nos)).elements())
                msg = (f"융착번호 불일치 — 도면에만 있는 번호 {only_d or '-'} / 결과표에만 있는 번호 {only_s or '-'}"
                       " (도면 라벨 숫자 ↔ 결과표 융착번호)" + _AI_READ_NOTE_DOC)
                dwg_cards.append(make_result("융착 데이터 대조", "NG", f"{basis} {d_n}개", msg))
                fuse_cards.append(make_result("준공도면 융착 대조", "NG", f"공정 완료 {slips_n}장", msg))
            else:
                extra = " · 융착번호도 일치" if lab_nos is not None and slip_nos and None not in slip_nos else ""
                dwg_cards.append(make_result("융착 데이터 대조", "OK", f"{basis} {d_n}개",
                                             f"융착 데이터 '공정 완료' 결과표 {slips_n}장과 같음{extra}"))
                fuse_cards.append(make_result("준공도면 융착 대조", "OK", f"공정 완료 {slips_n}장",
                                              f"준공도면 융착 {d_n}개와 같음{extra}"))
        # 2) 작업일보 융착 개소 합계
        work_cards = all_results.get(WORK)
        if work_cards and not all(c.get("결과") == "SKIP" for c in work_cards):
            work_n = (extracted.get(WORK) or {}).get("작업일보_융착")
            if work_n is None:
                msg = "작업일보 '용접/융착 개소'의 융착 수를 읽지 못해 대조할 수 없음" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("작업일보 융착 대조", "NG", f"{basis} {d_n}개", msg))
                work_cards.append(make_result("준공도면 융착 대조", "NG", "-", msg))
            elif work_n == d_n:
                dwg_cards.append(make_result("작업일보 융착 대조", "OK", f"{basis} {d_n}개",
                                             f"작업일보 융착 {work_n}개소와 같음"))
                work_cards.append(make_result("준공도면 융착 대조", "OK", f"융착 {work_n}개소",
                                              f"준공도면 융착 {d_n}개({basis})와 같음"))
            else:
                msg = f"준공도면 융착 {d_n}개({basis}) ≠ 작업일보 융착 {work_n}개소" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("작업일보 융착 대조", "NG", f"{basis} {d_n}개", msg))
                work_cards.append(make_result("준공도면 융착 대조", "NG", f"융착 {work_n}개소", msg))
            wx = extracted.get(WORK) or {}
            # 2-1) 공사번호 — 준공도면 표제란 ↔ 작업일보 상단 공사번호
            d_no, w_nos = dwg.get("공사번호"), wx.get("작업일보_공사번호") or []
            if not d_no or not w_nos:
                miss = ("준공도면 공사번호를 읽지 못함 — 대조 생략" if not d_no
                        else "작업일보 공사번호가 비어 있어 대조 생략 (작업일보 '공사번호 확인' NG 참고)")
                dwg_cards.append(make_result("작업일보 공사번호 대조", "SKIP", d_no or "-", miss))
            elif all(w == d_no for w in w_nos):
                dwg_cards.append(make_result("작업일보 공사번호 대조", "OK", d_no, "작업일보 공사번호와 같음"))
                work_cards.append(make_result("준공도면 공사번호 대조", "OK", ", ".join(w_nos), "준공도면 공사번호와 같음"))
            else:
                msg = f"준공도면 공사번호 {d_no} ≠ 작업일보 공사번호 {', '.join(w_nos)}" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("작업일보 공사번호 대조", "NG", d_no, msg))
                work_cards.append(make_result("준공도면 공사번호 대조", "NG", ", ".join(w_nos), msg))
            # 2-2) 연장 — 준공도면 연장표 합계 ↔ 작업일보 배관공사 소계(금일, 날짜별 합) — 0.1m 단위까지
            d_len, w_len = dwg.get("연장_합계"), wx.get("작업일보_배관연장")
            if d_len is None or w_len is None:
                miss = ("준공도면 연장 합계를 읽지 못함 — 대조 생략" if d_len is None
                        else "작업일보 배관공사 소계가 비어 있어 대조 생략 (작업일보 '배관 연장 확인' NG 참고)")
                dwg_cards.append(make_result("작업일보 연장 대조", "SKIP",
                                             f"{d_len:g}m" if d_len is not None else "-", miss))
            elif abs(d_len - w_len) < 0.05:
                dwg_cards.append(make_result("작업일보 연장 대조", "OK", f"{d_len:g}m", f"작업일보 배관 연장 {w_len:g}m와 같음"))
                work_cards.append(make_result("준공도면 연장 대조", "OK", f"{w_len:g}m", f"준공도면 연장 합계 {d_len:g}m와 같음"))
            else:
                msg = f"준공도면 연장 합계 {d_len:g}m ≠ 작업일보 배관공사 소계 {w_len:g}m" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("작업일보 연장 대조", "NG", f"{d_len:g}m", msg))
                work_cards.append(make_result("준공도면 연장 대조", "NG", f"{w_len:g}m", msg))
            # 3) 시공일자 — 작업일보 작업일 범위(첫날~마지막날) 안이면 OK
            sday = _date_2or4(dwg.get("시공일자"))
            if not sday or not work_days:
                miss = "준공도면 시공일자" if not sday else "작업일보 작업일"
                dwg_cards.append(make_result("작업일보 시공일자 대조", "SKIP", _fmt_date(sday),
                                             f"{miss}을(를) 읽지 못함 — 대조 생략"))
            elif work_days[0] <= sday <= work_days[-1]:
                rng = f"{_fmt_date(work_days[0])}~{_fmt_date(work_days[-1])}"
                dwg_cards.append(make_result("작업일보 시공일자 대조", "OK", _fmt_date(sday), f"작업일보 작업일 {rng} 안"))
                work_cards.append(make_result("준공도면 시공일자 대조", "OK", rng,
                                              f"준공도면 시공일자 {_fmt_date(sday)}가 작업일 범위 안"))
            else:
                rng = f"{_fmt_date(work_days[0])}~{_fmt_date(work_days[-1])}"
                msg = f"준공도면 시공일자 {_fmt_date(sday)}가 작업일보 작업일 {rng} 밖" + _AI_READ_NOTE_DOC
                dwg_cards.append(make_result("작업일보 시공일자 대조", "NG", _fmt_date(sday), msg))
                work_cards.append(make_result("준공도면 시공일자 대조", "NG", rng, msg))
        # 4) 저심도 → 저심도배관현황 첨부 필요 (해당없음·미첨부면 NG)
        shallow = dwg.get("저심도")
        if shallow:
            low_cards = all_results.get("저심도배관현황") or []
            attached = any(c.get("항목") == "서류 첨부 여부" and c.get("결과") in ("OK", "WARN") for c in low_cards)
            depth_txt = ", ".join(f"{x:g}m" for x in shallow)
            for c in dwg_cards:
                if c.get("항목") == "심도 확인":
                    if attached:
                        c["결과"] = "OK"
                        c["비고"] = f"저심도 {depth_txt} — 저심도배관현황 첨부 확인 (공사지원담당자 별도 검토)"
                    else:
                        c["결과"] = "NG"
                        c["비고"] = (f"저심도 {depth_txt} (0.6m 미만) — 저심도배관현황을 첨부하세요"
                                    " (현재 해당없음 또는 미첨부)" + _AI_READ_NOTE_DOC)

        # 5) 저심도배관현황을 '해당없음'으로 둔 경우 — 사용자 체크 대신 도면 심도로 대상 여부를 표시
        low_cards = all_results.get("저심도배관현황") or []
        if any(c.get("항목") == "해당없음 처리" for c in low_cards):
            all_depths = dwg.get("심도") or []
            if shallow:
                all_results["저심도배관현황"] = [make_result(
                    "저심도 구간 확인", "NG", ", ".join(f"{x:g}m" for x in shallow),
                    f"도면에 저심도 {', '.join(f'{x:g}m' for x in shallow)}(0.6m 미만) — 저심도배관현황을 첨부하세요"
                    + _AI_READ_NOTE_DWG)]
            elif shallow == [] and all_depths:
                dtxt_all = ", ".join(f"{x:g}m" for x in all_depths)
                all_results["저심도배관현황"] = [make_result(
                    "저심도 구간 확인", "SKIP", dtxt_all,
                    f"도면 심도 {dtxt_all}(모두 0.6m 이상) — 이 공사는 저심도 구간이 없습니다"
                    + _AI_READ_NOTE_DWG)]
            else:
                for c in low_cards:
                    if c.get("항목") == "해당없음 처리":
                        c["비고"] = f"{c.get('비고') or ''} (도면 심도를 읽지 못해 저심도 여부 미확인)".strip()

    # 보호구 지급현황 작업자 ↔ 작업일보 투입인원 명단
    SAFE_DOC = "산업안전보건관리비 내역서"
    ppe_workers = (extracted.get(SAFE_DOC) or {}).get("지급현황_작업자")
    s_cards = all_results.get(SAFE_DOC)
    if s_cards and ppe_workers:
        work_names = set((extracted.get(WORK) or {}).get("작업일보_인원") or [])
        if not work_names:
            s_cards.append(make_result("지급현황 작업자 대조", "SKIP", ", ".join(ppe_workers)[:200],
                                       "작업일보 명단을 읽지 못함(미첨부 포함) — 대조 생략"))
        else:
            miss = [w for w in ppe_workers if "".join(w.split()) not in {"".join(n.split()) for n in work_names}]
            s_cards.append(make_result("지급현황 작업자 대조", "NG" if miss else "OK", ", ".join(ppe_workers)[:200],
                                       ("작업일보 명단에 없는 작업자: " + ", ".join(miss) + _AI_READ_NOTE_DOC) if miss
                                       else f"지급받은 {len(ppe_workers)}명 모두 작업일보 명단에 있음"))

    return extracted


def _review_doc02_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """하도급 공종별 작업내역서 — 하이브리드 (AI 추출 + Python 룰 _doc02_apply_rules).
    작업 날짜(착공일~준공일)는 준공계 착공일이 필요하므로 apply_cross_checks 에서 판정."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    prompt = _build_prompt("doc02", "하도급 공종별 작업내역서", project_info)
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    try:
        raw = _call_gemini_multifile(prompt, file_parts, company=company, doc_id="doc02")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
    results = [make_result("서류 첨부 여부", "OK", f"{len(files)}개 파일 첨부", "첨부 확인")]
    cards, survey_dates = _doc02_apply_rules(data, project_info)
    results[0][_EXTRACT_KEY] = {"작업날짜": survey_dates}
    return results + cards


# 공공측량 행 품명에 들어가면 '아예 다른 공종'으로 보는 말 (측량이 같이 있으면 측량으로 봄)
_OTHER_SERVICE_WORDS = ("비파괴", "천공", "차단", "활관", "용접", "방식")


def _doc02_apply_rules(data: dict, project_info: dict | None) -> tuple[list[dict], list[str]]:
    """하도급 공종별 작업내역서 판정 — (카드 목록, 공공측량 행 날짜 원문 목록) 반환.

    · 공공측량 품명: 비어 있거나 다른 공종 이름(비파괴·천공 등)만 아니면 OK
      (업체가 고정 양식을 재사용하므로 글자 오인식으로 NG 내지 않음)
    · 단위·수량: 식 / 1
    · 공공측량 단가: '계'(요율 10% 적용 후 금액)가 단가표 '공공측량 1식 단가'와 같을 것
    · 다른 용역 표(활관차단·비파괴 등): 내용이 없을 것 (표 자체가 없어도 OK)
    """
    import unit_prices_store
    pi = project_info or {}
    tables = [t for t in (data.get("표") or []) if isinstance(t, dict)]
    survey_rows, other_filled = [], []
    for t in tables:
        title = "".join(str(t.get("용역명") or "").split())
        rows = [r for r in (t.get("행") or []) if isinstance(r, dict)]
        if "공공측량" in title:
            survey_rows.extend(rows)
        else:
            filled = [r for r in rows if (r.get("품명") or "").strip() or _to_int(r.get("계"))]
            if filled:
                other_filled.append((t.get("용역명") or "?", filled))
    cards: list[dict] = []

    # 1. 공공측량 품명 — 비었거나 다른 공종 이름일 때만 NG
    def _name(r):
        return "".join(str(r.get("품명") or "").split())

    def _name_ok(r):
        n = _name(r)
        return bool(n) and ("측량" in n or not any(w in n for w in _OTHER_SERVICE_WORDS))

    hits = [r for r in survey_rows if _name_ok(r)]
    names = " / ".join(str(r.get("품명") or "-") for r in survey_rows) or "-"
    if hits:
        cards.append(make_result("공공측량 품명", "OK", names, "공공측량 품명 기재 확인"))
    elif any(_name(r) for r in survey_rows):
        cards.append(make_result("공공측량 품명", "NG", names,
                                 "공공측량 용역 칸에 다른 공종 이름이 적혀 있음" + _AI_READ_NOTE_DOC))
    else:
        cards.append(make_result("공공측량 품명", "NG", "-", "공공측량 용역 칸에 품명이 없음" + _AI_READ_NOTE_DOC))
    row = hits[0] if hits else (survey_rows[0] if survey_rows else None)

    if row is not None:
        # 2. 단위·수량
        unit = "".join(str(row.get("단위") or "").split())
        try:
            qty = float(row.get("수량")) if row.get("수량") is not None else None
        except (TypeError, ValueError):
            qty = None
        ext = f"{unit or '-'} / {('%g' % qty) if qty is not None else '-'}"
        if unit == "식" and qty == 1:
            cards.append(make_result("단위·수량", "OK", ext, "1식 확인"))
        else:
            cards.append(make_result("단위·수량", "NG", ext, "단위 '식', 수량 1 이어야 함"))

        # 3. 공공측량 단가 — '계'(요율 10% 적용 후) = 단가표 '공공측량 1식 단가'
        year = pi.get("year") or str(unit_prices_store.default_applicable_year())
        std = unit_prices_store.subcontract_survey_price(year)
        total = _to_int(row.get("계"))
        if not std:
            cards.append(make_result("공공측량 단가", "SKIP", _won(total) if total else "-",
                                     f"{year}년 단가표에 공공측량 단가 미등록 — 연간단가표 › 공공측량 1식 단가 입력 필요"))
        elif total == std:
            cards.append(make_result("공공측량 단가", "OK", _won(total),
                                     f"{year}년 단가표 공공측량 1식 단가 {_won(std)}과 일치(요율 10% 적용 후 금액)"))
        else:
            cards.append(make_result("공공측량 단가", "NG", _won(total) if total else "-",
                                     f"'계'가 {year}년 단가표 공공측량 1식 단가 {_won(std)}과 다름" + _AI_READ_NOTE_DOC))

    # 5. 다른 용역 표
    if other_filled:
        desc = ", ".join(f"{n}({len(rs)}행)" for n, rs in other_filled)
        cards.append(make_result("타 용역 기재 여부", "NG", desc,
                                 "63A 인입은 공공측량 용역만 해당 — 다른 용역 표에 내용이 있음"))
    else:
        cards.append(make_result("타 용역 기재 여부", "OK", "없음", "공공측량 외 용역 기재 없음"))

    dates = [str(r.get("날짜")) for r in ([row] if row is not None else []) if r.get("날짜")]
    return cards, dates


def _doc02_date_card(raw_dates: list, start: datetime.date | None,
                     done: datetime.date | None) -> dict:
    """하도급 작업 날짜 — 착공일 이후 ~ 준공일 이전. 연도 없는 표기('7월 1일')는 준공일 연도 사용."""
    default_year = (done or start or datetime.date.today()).year
    days = []
    for s in raw_dates:
        d = _date_2or4(s) or _parse_date(s, default_year)
        if d:
            days.append(d)
    if not raw_dates:
        return make_result("작업 날짜", "SKIP", "-", "공공측량 행에 날짜가 없음 — 직접 확인 필요")
    if not days:
        return make_result("작업 날짜", "SKIP", " / ".join(raw_dates), "날짜를 읽지 못함 — 직접 확인 필요")
    d = days[0]
    probs = []
    if start and d < start:
        probs.append(f"착공일 {_fmt_date(start)}보다 이름")
    if done and d > done:
        probs.append(f"준공일 {_fmt_date(done)}보다 늦음")
    if probs:
        return make_result("작업 날짜", "NG", _fmt_date(d), " / ".join(probs) + _AI_READ_NOTE_DOC)
    rng = f"{_fmt_date(start) if start else '(착공일 미확인)'} ~ {_fmt_date(done) if done else '(준공일 미입력)'}"
    return make_result("작업 날짜", "OK", _fmt_date(d), f"착공~준공 기간 {rng} 안")


def _review_doc03_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """기밀시험 데이터 — 하이브리드 (AI 추출 + Python 룰 _doc03_apply_rules)."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    prompt = _build_prompt("doc03", "기밀시험 데이터", project_info)
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    try:
        raw = _call_gemini_multifile(prompt, file_parts, company=company, doc_id="doc03")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
    results = [make_result("서류 첨부 여부", "OK", f"{len(files)}개 파일 첨부", "첨부 확인")]
    results[0][_EXTRACT_KEY] = {"시험일자": data.get("시험일자")}
    return results + _doc03_apply_rules(data, project_info)


def _to_cent(v) -> int | None:
    """kPa 값을 0.01 단위 정수로 (9.71 → 971). 부동소수 오차 없이 비교하기 위함."""
    try:
        return int(round(float(str(v).replace(",", "")) * 100))
    except (TypeError, ValueError):
        return None


def _parse_dt(s) -> datetime.datetime | None:
    nums = re.findall(r"\d+", str(s or ""))
    if len(nums) >= 6:
        if len(nums[0]) == 2:
            nums[0] = "20" + nums[0]
        try:
            return datetime.datetime(*[int(n) for n in nums[:6]])
        except ValueError:
            return None
    return None


def _doc03_apply_rules(data: dict, project_info: dict | None) -> list[dict]:
    """기밀시험 판정 — 공사명 / 기준 시험압력 / 시험일자 / 압력 유지 / 시험 시간."""
    pi = project_info or {}
    out: list[dict] = []

    # 1. 공사명 (띄어쓰기 차이만 허용)
    nm = (data.get("공사명") or "").strip()
    if not nm:
        out.append(make_result("공사명 확인", "SKIP", "-", "표에서 공사명을 찾지 못함 — 직접 확인 필요"))
    else:
        st, note = _project_name_match(pi.get("name") or "", nm)
        out.append(make_result("공사명 확인", st, nm, note))

    # 2. 기준 시험압력 (표 표기 ≥ 8.4 kPa)
    std = _to_cent(data.get("기준_시험압력_kPa")) if data.get("기준_시험압력_kPa") is not None else None
    if std is None:
        out.append(make_result("기준 시험압력", "NG", "-",
                               f"표에 시험압력 표기가 없음 — '{_AIRTIGHT_MIN_KPA} kPa 이상' 표기 필요"))
    elif std >= _to_cent(_AIRTIGHT_MIN_KPA):
        out.append(make_result("기준 시험압력", "OK", f"{std / 100:g} kPa 이상",
                               f"기준 {_AIRTIGHT_MIN_KPA} kPa 이상 충족"))
    else:
        out.append(make_result("기준 시험압력", "NG", f"{std / 100:g} kPa",
                               f"표기된 시험압력 {std / 100:g} kPa 이 기준 {_AIRTIGHT_MIN_KPA} kPa 보다 낮음"
                               + _AI_READ_NOTE))

    recs = []
    for r in (data.get("기록") or []):
        if isinstance(r, dict):
            recs.append((_parse_dt(r.get("일시")), _to_cent(r.get("압력_kPa")), r))

    # 3. 시험일자 — 표 시험일자 = 기록지 날짜, 준공일 이전
    #    기록지 날짜는 여러 줄 중 가장 많은 날짜 하나로 본다 — 1분 간격 4분 시험이라 줄마다 날짜가
    #    다를 수 없으므로, 한두 줄만 다른 날짜는 흐린 인쇄를 AI가 잘못 읽은 것으로 보고 무시
    #    (2026-12 45번: 첫 줄만 07/12, 나머지 07/13 → 07/13)
    tdate = _date_2or4(data.get("시험일자"))
    done = _date_2or4(pi.get("date"))
    day_count = Counter(dt.date() for dt, _, _ in recs if dt)
    rec_day = day_count.most_common(1)[0][0] if day_count else None
    probs = []
    if not tdate:
        probs.append("표에서 시험일자를 찾지 못함")
    else:
        if rec_day and rec_day != tdate:
            probs.append(f"기록지 날짜 {_fmt_date(rec_day)} ≠ 표 시험일자 {_fmt_date(tdate)}")
        if done and tdate > done:
            probs.append(f"시험일자 {_fmt_date(tdate)}이 준공일 {_fmt_date(done)}보다 늦음")
    if probs:
        out.append(make_result("시험일자 확인", "NG", _fmt_date(tdate) if tdate else "-",
                               " / ".join(probs) + _AI_READ_NOTE))
    else:
        out.append(make_result("시험일자 확인", "OK", _fmt_date(tdate),
                               "기록지 날짜와 일치, 준공일 이전"
                               + ("" if done else " (입력 준공일자 없음 — 준공일 비교 생략)")))

    # 4. 압력 유지 — 종료 < 시작 이면 NG(0.01 이라도), 시작 대비 +0.05 이상이면 경고
    vals = [(dt, p) for dt, p, _ in recs if p is not None]
    if len(vals) < 2:
        out.append(make_result("압력 유지 확인", "NG", f"기록 {len(vals)}건",
                               "기록지에서 압력을 2건 이상 읽지 못함 — 기록지 첨부 확인" + _AI_READ_NOTE))
    else:
        p0, p1 = vals[0][1], vals[-1][1]
        ext = f"시작 {p0 / 100:.2f} → 종료 {p1 / 100:.2f} kPa"
        diff = p1 - p0
        if diff < 0:
            out.append(make_result("압력 유지 확인", "NG", ext,
                                   f"종료 압력이 시작보다 {-diff / 100:.2f} kPa 떨어짐 — 누설 의심" + _AI_READ_NOTE))
        elif diff >= _to_cent(_AIRTIGHT_RISE_WARN):
            out.append(make_result("압력 유지 확인", "WARN", ext,
                                   f"종료 압력이 시작보다 {diff / 100:.2f} kPa 올라감(기준 {_AIRTIGHT_RISE_WARN} 이상) "
                                   "— 비정상 상승, 시험 상태 확인 필요" + _AI_READ_NOTE))
        else:
            out.append(make_result("압력 유지 확인", "OK", ext,
                                   "압력 유지" + (f" (+{diff / 100:.2f} kPa)" if diff else " (변화 없음)")))

    # 5. 시험 시간 — 기록지 첫 시각 ~ 마지막 시각 ≥ 4분
    times = [dt for dt, _, _ in recs if dt]
    if len(times) < 2:
        out.append(make_result("시험 시간 확인", "NG", "-",
                               "기록지에서 측정 시각을 2건 이상 읽지 못함" + _AI_READ_NOTE))
    else:
        t0, t1 = times[0], times[-1]
        # 날짜는 빼고 시각 차이만 계산 — 날짜 한 줄 오독으로 '1444분' 같은 값이 나오지 않게
        tod = lambda t: t.hour * 3600 + t.minute * 60 + t.second
        sec = (tod(t1) - tod(t0)) % 86400
        ext = f"{t0.strftime('%H:%M:%S')} ~ {t1.strftime('%H:%M:%S')} ({sec // 60}분 {sec % 60}초)"
        if sec < _AIRTIGHT_MIN_SEC:
            out.append(make_result("시험 시간 확인", "NG", ext,
                                   f"시험 시간 {sec // 60}분 {sec % 60}초 — 4분 미만" + _AI_READ_NOTE))
        else:
            out.append(make_result("시험 시간 확인", "OK", ext, "4분 이상 시험 확인"))
    return out


def _review_doc04_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """융착 데이터 — 하이브리드 (AI 추출 + Python 룰 _doc04_apply_rules)."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    prompt = _build_prompt("doc04", "융착 데이터", project_info)
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    try:
        raw = _call_gemini_multifile(prompt, file_parts, company=company, doc_id="doc04")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
    results = [make_result("서류 첨부 여부", "OK", f"{len(files)}개 파일 첨부", "첨부 확인")]
    return results + _doc04_apply_rules(data, project_info)


def _date_2or4(s) -> datetime.date | None:
    """'2026-07-13' / '26-07-13' / '2026년 07월 13일' → date (두 자리 연도는 2000년대)."""
    nums = re.findall(r"\d+", str(s or ""))
    if len(nums) >= 3 and len(nums[0]) == 2:
        nums[0] = "20" + nums[0]
    try:
        if len(nums) >= 3 and len(nums[0]) == 4:
            return datetime.date(int(nums[0]), int(nums[1]), int(nums[2]))
    except ValueError:
        return None
    return None


_AI_READ_NOTE = (" ※ AI가 읽은 값입니다. 기록지 인쇄가 흐리거나 스캔 상태가 좋지 않으면 "
                 "숫자·글자를 잘못 읽을 수 있습니다. 서류와 다르면 '시공관리자 확인(OK 처리)'으로 처리하세요.")
# 기록지가 없는 일반 서류용 (준공계·산안비·AI 직접 판정 서류, 서류 간 대조)
_AI_READ_NOTE_DOC = (" ※ AI가 읽은 값입니다. 서류 인쇄가 흐리거나 스캔 상태가 좋지 않으면 "
                     "숫자·글자를 잘못 읽을 수 있습니다. 서류와 다르면 '시공관리자 확인(OK 처리)'으로 처리하세요.")


def _doc04_apply_rules(data: dict, project_info: dict | None) -> list[dict]:
    """융착 데이터 판정 — 공사명 / 융착 일자 / 작업결과 / 융착시간 4개 카드.

    · 공사명: 표지 공사명 = 입력(발주서) 공사명 (띄어쓰기 차이만 허용)
    · 융착 일자: 결과표 작업일자가 표지 시공일자와 같고, 준공일보다 늦지 않을 것
    · 작업결과: '공정 완료'가 아니면 공사지원담당자 서명이 있어야 OK, 없으면 NG(서명 필요 안내)
    · 융착시간: 실제 융착시간 ≥ 규정 융착시간
    """
    pi = project_info or {}
    covers = [c for c in (data.get("표지") or []) if isinstance(c, dict)]
    slips = [r for r in (data.get("결과표") or []) if isinstance(r, dict)]
    out: list[dict] = []

    def tag(r, i):
        return f"융착번호 {r.get('융착번호') or '?'}" if r.get("융착번호") else f"결과표 {i}번째"

    # 1. 공사명
    if not covers:
        out.append(make_result("공사명 확인", "SKIP", "-", "표지(공사명 칸)를 찾지 못함 — 직접 확인 필요"))
    else:
        bad, names = [], []
        for c in covers:
            nm = (c.get("공사명") or "").strip()
            names.append(nm or "-")
            st, note = _project_name_match(pi.get("name") or "", nm)
            if st != "OK":
                bad.append((st, note))
        uniq = " / ".join(dict.fromkeys(names))
        if not bad:
            out.append(make_result("공사명 확인", "OK", uniq, "표지 공사명이 입력 공사명과 일치"))
        else:
            st = "NG" if any(b[0] == "NG" for b in bad) else "SKIP"
            out.append(make_result("공사명 확인", st, uniq, bad[0][1]))

    # 2. 융착 일자
    cover_dates = {d for d in (_date_2or4(c.get("시공일자")) for c in covers) if d}
    done = _date_2or4(pi.get("date"))
    if not slips:
        out.append(make_result("융착 일자 확인", "NG", "-", "융착결과표를 찾지 못함 — 첨부 파일 확인 필요"))
    else:
        probs, days = [], []
        for i, r in enumerate(slips, 1):
            d = _date_2or4(r.get("작업일자"))
            if not d:
                probs.append(f"{tag(r, i)} 작업일자 판독 불가")
                continue
            days.append(d)
            if cover_dates and d not in cover_dates:
                probs.append(f"{tag(r, i)} 작업일 {_fmt_date(d)} ≠ 표지 시공일자 "
                             + ", ".join(_fmt_date(x) for x in sorted(cover_dates)))
            if done and d > done:
                probs.append(f"{tag(r, i)} 작업일 {_fmt_date(d)}이 준공일 {_fmt_date(done)}보다 늦음")
        ext = ", ".join(_fmt_date(x) for x in sorted(set(days))) or "-"
        if probs:
            out.append(make_result("융착 일자 확인", "NG", ext, " / ".join(probs)))
        else:
            extra = "" if cover_dates else " (표지 시공일자 없음 — 준공일 기준만 확인)"
            if not done:
                extra += " (입력 준공일자 없음 — 준공일 비교 생략)"
            out.append(make_result("융착 일자 확인", "OK", ext,
                                   f"결과표 {len(slips)}장 작업일이 시공일자와 일치, 준공일 이전{extra}"))

    # 작업일보 융착 개소 대조용 — '공정 완료' 결과표 장수 (apply_cross_checks)
    if slips and out:
        done_slips = [r for r in slips if "공정완료" in "".join(str(r.get("작업결과") or "").split())]
        nums = []   # 준공도면 융착번호 대조용 — '공정 완료' 결과표의 융착번호 숫자 (0005 → 5)
        for r in done_slips:
            m = re.search(r"\d+", str(r.get("융착번호") or ""))
            nums.append(int(m.group(0)) if m else None)
        out[0][_EXTRACT_KEY] = {"공정완료_장수": len(done_slips), "공정완료_번호": nums,
                                # 작업일보 작업일 대조용 — 결과표 작업일자(서로 다른 날짜)
                                "융착_일자": sorted({d.isoformat() for d in days})}

    # 3. 작업결과
    if slips:
        need_sign, signed = [], []
        for i, r in enumerate(slips, 1):
            res = (r.get("작업결과") or "").strip()
            if "공정완료" in "".join(res.split()):
                continue
            label = f"{tag(r, i)} '{res or '판독 불가'}'"
            if r.get("담당자_서명") is True:
                basis = (r.get("서명_근거") or "").strip()
                signed.append(label + (f" — 서명 확인(AI 판독: {basis})" if basis else " — 서명 확인"))
            else:
                need_sign.append(label)
        if need_sign:
            out.append(make_result("작업결과 확인", "NG",
                                   f"전체 {len(slips)}장 중 공정 완료 아님 {len(need_sign) + len(signed)}장",
                                   "공정 완료가 아닌 융착이 있습니다: " + ", ".join(need_sign)
                                   + " → 공사지원담당자(도시가스) 확인 서명이 필요합니다."
                                   + (" / 서명 확인: " + ", ".join(signed) if signed else "")
                                   + _AI_READ_NOTE))
        elif signed:
            out.append(make_result("작업결과 확인", "OK",
                                   f"전체 {len(slips)}장 중 공정 완료 아님 {len(signed)}장(서명 확인)",
                                   "공정 완료가 아닌 융착에 담당자 서명 있음: " + ", ".join(signed)))
        else:
            out.append(make_result("작업결과 확인", "OK", f"결과표 {len(slips)}장",
                                   f"결과표 {len(slips)}장 모두 '공정 완료'"))

    # 4. 융착시간
    if slips:
        short, unread = [], []
        for i, r in enumerate(slips, 1):
            req, act = _to_int(r.get("규정융착시간_초")), _to_int(r.get("융착시간_초"))
            if req is None or act is None:
                unread.append(tag(r, i))
            elif act < req:
                short.append(f"{tag(r, i)} 융착 {act}초 < 규정 {req}초")
        if short:
            out.append(make_result("융착시간 확인", "NG",
                                   f"전체 {len(slips)}장 중 시간 부족 {len(short)}장",
                                   " / ".join(short) + _AI_READ_NOTE))
        elif unread and len(unread) == len(slips):
            out.append(make_result("융착시간 확인", "SKIP", "-", "융착시간 판독 불가 — 직접 확인 필요"))
        else:
            note = f"결과표 {len(slips) - len(unread)}장 모두 융착시간 ≥ 규정시간"
            if unread:
                note += f" (판독 불가: {', '.join(unread)})"
            out.append(make_result("융착시간 확인", "OK", f"{len(slips)}장", note))
    return out


def _normalize_date_for_match(s) -> str:
    """일자 정규화 — MM/DD, YYYY-MM-DD, YYYY.MM.DD 등 → MMDD 4자리.
    매칭 비교용. 형식 차이 흡수.
    """
    s = (s or "").strip()
    nums = re.findall(r"\d+", s)
    if len(nums) >= 2:
        return nums[-2].zfill(2) + nums[-1].zfill(2)
    return s


def _normalize_item_for_match(s) -> str:
    """품목명 정규화 — 대괄호/괄호 안 규격 제거 + 공백 제거.
    예: "안전화 [6인치]" → "안전화"
    """
    s = (s or "").strip()
    s = re.sub(r"\s*\[.*?\]\s*", "", s)   # [규격] 제거
    s = re.sub(r"\s*\(.*?\)\s*", "", s)   # (규격) 제거
    return "".join(s.split())


def _items_match(a: str, b: str) -> bool:
    """품목 매칭 — 정규화 후 정확 일치 또는 포함 관계.
    "안전화 [6인치]" ↔ "안전화" 매칭 OK.
    """
    na, nb = _normalize_item_for_match(a), _normalize_item_for_match(b)
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


def _won(n) -> str:
    """숫자를 원 단위 문자열로 (예: 95000 → '95,000원')."""
    try:
        return f"{int(n):,}원"
    except (TypeError, ValueError):
        return str(n) if n is not None else "-"


def _addr_token(name: str) -> str | None:
    """공사명에서 지번 토큰 추출 — 예: '172-159번지' → '172-159'."""
    if not name:
        return None
    m = re.search(r"\d+-\d+(?=\s*번지)", name)
    if m:
        return m.group(0)
    m = re.search(r"\d+-\d+", name)
    return m.group(0) if m else None


def _name_loose_match(name_a: str, name_b: str) -> tuple[bool, str]:
    """공사명 관대 매칭 — 완전 일치 > 부분 포함 > 지번 일치 순으로 검사.
    번지·지번이 같으면 뒤에 붙는 '인입공급관'/'일원' 등 표기 차이는 허용.
    반환: (일치 여부, 매칭 사유)
    """
    a = (name_a or "").strip()
    b = (name_b or "").strip()
    if not a or not b:
        return (False, "")
    if a == b:
        return (True, "완전 일치")
    if a in b or b in a:
        return (True, "부분 포함")
    addr_a = _addr_token(a)
    addr_b = _addr_token(b)
    if addr_a and addr_b and addr_a == addr_b:
        return (True, f"지번 {addr_a} 일치")
    return (False, "")


# 서류 번호는 documents.py 에서 가져옴 (서류가 추가돼 번호가 밀려도 안내문이 자동으로 맞음)
_DOC06_NUM = next((d["num"] for d in DOCUMENTS if d["id"] == "doc06"), "")
_DOC06_FORM_GUIDE = (f"현행 양식이 아닙니다. 업로드 화면 › {_DOC06_NUM}. 산업안전보건관리비 내역서 › "
                     "[양식(HWP)]에서 내려받아 작성하세요.")


def _to_int(v) -> int | None:
    """AI 추출 금액 → 정수 (콤마·원·₩ 문자열도 허용). 변환 불가면 None."""
    if v is None:
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(round(v))
    digits = re.sub(r"[^\d.\-]", "", str(v))
    try:
        return int(round(float(digits))) if digits else None
    except ValueError:
        return None


def _parse_date(s, default_year: int | None = None) -> datetime.date | None:
    """'2026-07-13', '2026.07.13', '2026/07/06', '07/06'(연도 없음) → date. 실패 시 None."""
    nums = re.findall(r"\d+", str(s or ""))
    try:
        if len(nums) >= 3 and len(nums[0]) == 4:
            return datetime.date(int(nums[0]), int(nums[1]), int(nums[2]))
        if len(nums) == 2 and default_year:
            return datetime.date(default_year, int(nums[0]), int(nums[1]))
    except ValueError:
        return None
    return None


def _fmt_date(d: datetime.date | None) -> str:
    return d.strftime("%Y.%m.%d") if d else "-"


def _site_match(name_a: str, name_b: str) -> tuple[bool, str]:
    """공사명 느슨한 비교 — 지번(예: 159-5)이 둘 다 있으면 지번으로 판단.
    '춘천시'·'번지'·'인입공급관' 같은 앞뒤 표기 차이는 문제 삼지 않는다."""
    a, b = (name_a or "").strip(), (name_b or "").strip()
    if not a or not b:
        return (True, "비교 대상 없음")
    ta, tb = _addr_token(a), _addr_token(b)
    if ta and tb:
        return (ta == tb, f"지번 {ta} vs {tb}")
    ok, reason = _name_loose_match(a, b)
    if ok:
        return (True, reason)
    # 지번이 한쪽에만 있거나 없음 → 공백 제거 후 짧은 쪽이 긴 쪽에 포함되면 일치
    na, nb = "".join(a.split()), "".join(b.split())
    return ((na in nb) or (nb in na), "표기 비교")


def _sum_by_item(rows: list, name_key: str, amount_key: str) -> dict:
    """품명별 금액 합계 {정규화 품명: [원래 품명, 합계]}."""
    out: dict = {}
    for r in rows or []:
        name = (r.get(name_key) or "").strip()
        amt = _to_int(r.get(amount_key)) or 0
        key = _normalize_item_for_match(name)
        if not key:
            continue
        if key not in out:
            out[key] = [name, 0]
        out[key][1] += amt
    return out


def _find_item(key: str, table: dict) -> str | None:
    """정규화 품명 key 와 같은(또는 포함 관계인) 품명을 table 에서 찾는다."""
    if key in table:
        return key
    for k in table:
        if _items_match(key, k):
            return k
    return None


def _doc06_apply_rules(data: dict, project_info: dict | None = None, ppe: dict | None = None) -> list[dict]:
    """추출된 구조화 데이터에 검증 룰 적용 → 서류별 통합 결과 카드 반환.

    카드: (미첨부) X / 1) 사용내역서 / 2) 항목별 사용내역 / 3) 사진대지 /
          4) 세금계산서 / 5) 거래명세서 / 6) 지급대장
    금액은 모두 공급가액(부가세 제외) 기준.
    날짜: 구매·사용·지급일은 서로 달라도 되지만 준공일 이후는 NG.
    """
    info = project_info or {}
    order = info.get("order") if isinstance(info.get("order"), dict) else {}
    done_date = _parse_date(info.get("date"))
    year = done_date.year if done_date else None
    results: list[dict] = []

    사용내역서 = data.get("사용내역서") or None
    항목별 = data.get("항목별_사용내역") or None
    사진대지 = data.get("사진대지") or None
    세금계산서들 = data.get("세금계산서") or []
    거래명세서들 = data.get("거래명세서") or []
    지급대장 = data.get("지급대장") or []
    식별_요약 = data.get("식별_요약") or []

    합계 = _to_int(사용내역서.get("합계금액")) if 사용내역서 else None
    if 합계 is None and 사용내역서:
        금액들 = [_to_int(x) or 0 for x in (사용내역서.get("항목금액") or [])]
        합계 = sum(금액들) if 금액들 else None
    전액_미사용 = (합계 == 0)

    # ── 누락 유형 ─────────────────────────────────────────────
    # 전액 미사용이면 사용내역서 한 장만 있으면 된다.
    found_types = {e.get("유형") for e in 식별_요약 if e.get("유형") in _DOC06_REQUIRED_TYPES}
    if 사용내역서:
        found_types.add("산업안전보건관리비 사용내역서")
    required = (["산업안전보건관리비 사용내역서"] if 전액_미사용 else _DOC06_REQUIRED_TYPES)
    for req in required:
        if req not in found_types:
            results.append(make_result(f"(미첨부) {req}", "NG", "",
                                       f"'{req}' 유형 파일이 식별되지 않음"))

    # 구매일(세금계산서·거래명세서) — 작성일 검사·준공일 검사 공용
    buy_dates = [d for d in (_parse_date(t.get("작성일자"), year) for t in 세금계산서들) if d]
    buy_dates += [d for d in (_parse_date(t.get("일자"), year) for t in 거래명세서들) if d]
    last_buy = max(buy_dates) if buy_dates else None

    # ── 카드 1: 사용내역서 ─────────────────────────────────────
    if 사용내역서:
        subs: list[str] = []
        ngs: list[str] = []
        warns: list[str] = []

        # (1) 현행 양식 — 9개 항목(8·9번 포함) + 합계금액 행 + 작성자·확인자 란
        names = [str(x or "") for x in (사용내역서.get("항목명") or [])]
        joined = "".join("".join(names).split())
        lacks = []
        if len(names) < 9:
            lacks.append(f"항목 {len(names)}개(현행 9개)")
        if "본사전담조직" not in joined:
            lacks.append("8. 본사 전담조직 근로자 임금 등 없음")
        if "위험성평가" not in joined:
            lacks.append("9. 위험성평가 등에 따른 소요비용 없음")
        if not 사용내역서.get("합계금액_행"):
            lacks.append("합계금액 행 없음")
        if not 사용내역서.get("작성자_확인자_란"):
            lacks.append("작성자·확인자 란 없음")
        if lacks:
            ngs.insert(0, _DOC06_FORM_GUIDE + " (" + ", ".join(lacks) + ")")
            subs.append("양식 ✗")
        else:
            subs.append("현행 양식 ✓")

        # (2) 계상액 = 발주서 산안비
        계상 = _to_int(사용내역서.get("계상액"))
        발주_계상 = order.get("safety_fee") if isinstance(order.get("safety_fee"), int) else None
        if 발주_계상 is None:
            warns.append("발주서 미첨부 — 계상액 대조 못 함")
            subs.append(f"계상 {_won(계상)}")
        elif 계상 is None:
            ngs.append("사용내역서의 계상된 산업안전보건관리비를 읽지 못함")
        elif 계상 != 발주_계상:
            ngs.append(f"계상액 불일치: 사용내역서 {_won(계상)} ≠ 발주서 {_won(발주_계상)} "
                       f"(차이 {_won(abs(계상 - 발주_계상))})")
            subs.append(f"계상 {_won(계상)} ✗")
        else:
            subs.append(f"계상 {_won(계상)} = 발주서 ✓")

        # (3) 합계금액 = 준공정보 산안비 입력칸 (빈칸 = 0원)
        raw_in = (info.get("safety_fee") or "").strip()
        입력 = _to_int(raw_in) if raw_in else 0
        if 합계 is None:
            ngs.append("사용내역서 합계금액을 읽지 못함")
        elif 입력 != 합계:
            칸 = f"{_won(입력)}" + ("(빈칸 → 0원 처리)" if not raw_in else "")
            ngs.append(f"산안비 금액 불일치: 준공정보 입력칸 {칸} ≠ 사용내역서 합계금액 {_won(합계)} "
                       f"(차이 {_won(abs(입력 - 합계))}) — 입력칸 또는 사용내역서를 확인하세요")
            subs.append(f"합계 {_won(합계)} ✗")
        else:
            subs.append(f"합계 {_won(합계)} = 입력칸 ✓")

        # (4) 작성자·확인자 서명 (란 자체가 없으면 위 양식 NG 로 안내되므로 생략)
        for who, key in ((("작성자", "작성자_서명"), ("확인자", "확인자_서명"))
                         if 사용내역서.get("작성자_확인자_란") else ()):
            if 사용내역서.get(key):
                subs.append(f"{who} 서명 ✓")
            else:
                subs.append(f"{who} 서명 ✗")
                ngs.append(f"{who} 서명(또는 인) 없음")

        # (5) 작성일 ≥ 최종 구입일
        작성일 = _parse_date(사용내역서.get("작성일"), year)
        if 작성일 and last_buy and 작성일 < last_buy:
            ngs.append(f"작성일 {_fmt_date(작성일)}이 최종 구입일 {_fmt_date(last_buy)}보다 앞섬")
        elif not 작성일 and not 전액_미사용:
            warns.append("작성일 확인 불가")

        # (6) 공사명 ≈ 발주서 공사명
        doc_name = (사용내역서.get("공사명") or "").strip()
        ord_name = (order.get("project_name") or info.get("name") or "").strip()
        ok, why = _site_match(doc_name, ord_name)
        if not ok:
            ngs.append(f"공사명 불일치: 사용내역서 '{doc_name}' vs 발주서 '{ord_name}' ({why})")

        # (7) 건설업체명 ≈ 발주서 업체명 (핵심 두 글자 포함, 준공계·준공도면과 같은 기준)
        vendor = (사용내역서.get("건설업체명") or "").strip()
        core = _company_core(order.get("company") or "")
        if not core:
            warns.append("발주서 업체명 없음 — 건설업체명 비교 생략")
        elif not vendor:
            ngs.append("건설업체명 칸을 읽지 못함(빈칸 포함) — 기재 확인 필요")
        elif core not in "".join(vendor.split()):
            ngs.append(f"건설업체명 불일치: 사용내역서 '{vendor}' vs 발주서 '{order.get('company')}'")
        else:
            subs.append(f"업체 {vendor} ✓")

        status = "NG" if ngs else ("WARN" if warns else "OK")
        note = " · ".join(ngs + warns) if (ngs or warns) else "모든 항목 일치"
        if 전액_미사용 and not ngs:
            note = "전액 미사용 (인정금액 0원) — " + note
        results.append(make_result("산안비 사용내역서", status, " / ".join(subs), note))
    else:
        results.append(make_result("산안비 사용내역서", "NG", "", "사용내역서 미첨부"))

    # 준공계 대조용 (apply_cross_checks) — 사용내역서 공사금액·공사기간
    if results and 사용내역서:
        results[0][_EXTRACT_KEY] = {"공사금액": _to_int(사용내역서.get("공사금액")),
                                    "공사기간_시작": 사용내역서.get("공사기간_시작"),
                                    "공사기간_끝": 사용내역서.get("공사기간_끝")}

    if 전액_미사용:
        return results   # 나머지 증빙 불필요

    # ── 카드 2: 항목별 사용내역 ───────────────────────────────
    #   제목 '계획' NG / 합계 = 사용내역서 합계 / 품목별 금액 = 세금계산서 공급가액 / 사용일 ≤ 준공일
    if 항목별:
        ngs = []
        subs = []
        제목 = (항목별.get("제목") or "").strip()
        if "계획" in 제목:
            ngs.append(f"제목 '{제목}' — 사용계획이 아닌 '항목별 사용내역'으로 작성하세요")
        rows = 항목별.get("품목") or []
        h_total = _to_int(항목별.get("합계"))
        if h_total is None:
            h_total = sum(_to_int(r.get("금액")) or 0 for r in rows)
        if 합계 is not None and h_total != 합계:
            ngs.append(f"합계 불일치: 항목별 {_won(h_total)} ≠ 사용내역서 합계금액 {_won(합계)}")
        else:
            subs.append(f"합계 {_won(h_total)} ✓")

        use_by = _sum_by_item(rows, "품명", "금액")
        tax_by = _sum_by_item(세금계산서들, "품목", "공급가액")
        for key, (name, amt) in use_by.items():
            tk = _find_item(key, tax_by)
            if tk is None:
                ngs.append(f"'{name}' {_won(amt)} — 세금계산서 없음")
            elif tax_by[tk][1] != amt:
                ngs.append(f"'{name}' 금액 불일치: 항목별 {_won(amt)} ≠ 세금계산서 공급가액 {_won(tax_by[tk][1])}")
            else:
                subs.append(f"{name} {_won(amt)} = 세금계산서 ✓")
        for tk, (name, amt) in tax_by.items():
            if _find_item(tk, use_by) is None:
                ngs.append(f"세금계산서의 '{name}' {_won(amt)}이 항목별 사용내역에 없음")

        if done_date:
            for r in rows:
                d = _parse_date(r.get("사용일자"), year)
                if d and d > done_date:
                    ngs.append(f"'{r.get('품명')}' 사용일 {_fmt_date(d)}이 준공일 {_fmt_date(done_date)} 이후")

        results.append(make_result("항목별 사용내역", "NG" if ngs else "OK",
                                   " / ".join(subs) or f"{len(rows)}건",
                                   " · ".join(ngs) if ngs else "합계·품목별 금액 모두 일치"))
    else:
        results.append(make_result("항목별 사용내역", "SKIP", "", "항목별 사용내역 미첨부"))

    # ── 카드 3: 사진대지 — 공사명(사용내역서·발주서와 느슨 비교) + 품목 ──────
    if 사진대지:
        ph_name = (사진대지.get("공사명_표기") or "").strip()
        refs = [("사용내역서", (사용내역서 or {}).get("공사명") or ""),
                ("발주서", order.get("project_name") or info.get("name") or "")]
        reasons = []
        for label, ref in refs:
            ok, why = _site_match(ph_name, ref)
            if not ok:
                reasons.append(f"공사명 불일치: 사진대지 '{ph_name}' vs {label} '{ref.strip()}' ({why})")
        ph_items = [s.strip() for s in (사진대지.get("품목_표기") or []) if s and s.strip()]
        used_names = [v[0] for v in _sum_by_item((항목별 or {}).get("품목") or [], "품명", "금액").values()]
        if ph_items and used_names and not any(_items_match(p, u) for p in ph_items for u in used_names):
            reasons.append(f"품목 매칭 실패 (사진 {ph_items} / 항목별 {used_names})")
        ext = f"공사명 '{ph_name}' / 품목 {', '.join(ph_items) if ph_items else '(없음)'}"
        results.append(make_result("사진대지", "NG" if reasons else "OK", ext,
                                   " · ".join(reasons) if reasons else "공사명·품목 일치"))
    else:
        results.append(make_result("사진대지", "SKIP", "", "사진대지 미첨부"))

    # ── 카드 3-2: 사진 수량 대조 — 사진 속 물품 개수 ↔ 거래명세서(없으면 항목별) 수량, OK·WARN 만 ──
    results.append(_photo_count_card(사진대지, 거래명세서들, 항목별))

    # ── 카드 4: 세금계산서 — 준공일 이후 구매 NG (품목·금액 대조는 카드 2) ──
    if 세금계산서들:
        ngs = []
        for t in 세금계산서들:
            d = _parse_date(t.get("작성일자"), year)
            if done_date and d and d > done_date:
                ngs.append(f"'{t.get('품목')}' 작성일 {_fmt_date(d)}이 준공일 {_fmt_date(done_date)} 이후")
        total = sum(_to_int(t.get("공급가액")) or 0 for t in 세금계산서들)
        results.append(make_result("세금계산서", "NG" if ngs else "OK",
                                   f"{len(세금계산서들)}건 / 공급가액 합계 {_won(total)}",
                                   " · ".join(ngs) if ngs else "구매일 준공일 이내"))
    else:
        results.append(make_result("세금계산서", "SKIP", "", "세금계산서 미첨부 (사용한 만큼 증빙 필요 — 항목별 사용내역 카드 참조)"))

    # ── 카드 5: 거래명세서 — 세금계산서와 일치(기존) + 준공일 이후 NG ──
    if 거래명세서들:
        ngs = []
        for tm in 거래명세서들:
            tm_d = _normalize_date_for_match(tm.get("일자"))
            tm_amt = _to_int(tm.get("공급가액"))
            tm_item = tm.get("품목") or ""
            if 세금계산서들 and not any(
                    _normalize_date_for_match(sx.get("작성일자")) == tm_d
                    and _to_int(sx.get("공급가액")) == tm_amt
                    and _items_match(tm_item, sx.get("품목") or "")
                    for sx in 세금계산서들):
                ngs.append(f"'{tm_item.strip()}' ({(tm.get('일자') or '').strip()}, {_won(tm_amt)}) — 세금계산서와 매칭 X")
            d = _parse_date(tm.get("일자"), year)
            if done_date and d and d > done_date:
                ngs.append(f"'{tm_item.strip()}' 일자 {_fmt_date(d)}이 준공일 {_fmt_date(done_date)} 이후")
        results.append(make_result("거래명세서", "NG" if ngs else "OK",
                                   f"{len(거래명세서들)}건",
                                   " · ".join(ngs) if ngs else "세금계산서와 일치"))
    else:
        results.append(make_result("거래명세서", "SKIP", "", "거래명세서 미첨부"))

    # ── 카드 6: 지급대장 — 수량 일치(기존) + 지급일 준공일 이후 NG ──
    # 지급 대상은 '3. 보호구 등' 항목의 품목만 (소화기 등 시설물은 지급대장 대상 아님)
    qty_rows = [r for r in ((항목별 or {}).get("품목") or [])
                if _to_int(r.get("수량")) and _to_int(r.get("항목번호")) == 3]
    if not qty_rows:
        results.append(make_result("지급대장", "SKIP", "", "항목별 사용내역에 보호구 품목 없음"))
    elif not 지급대장:
        results.append(make_result("지급대장", "NG", "", "보호구 등 구입했는데 지급대장 미첨부"))
    else:
        use_qty: dict = {}
        for r in qty_rows:
            k = _normalize_item_for_match(r.get("품명") or "")
            use_qty.setdefault(k, [(r.get("품명") or "").strip(), 0])
            use_qty[k][1] += _to_int(r.get("수량")) or 0
        ledger = {_normalize_item_for_match(x.get("품명") or ""): x for x in 지급대장}
        ngs, oks = [], []
        for k, (name, q) in use_qty.items():
            lk = _find_item(k, ledger)
            pq = _to_int(ledger[lk].get("수량")) if lk else None
            if pq is None:
                ngs.append(f"{name} 사용내역 {q}개 vs 지급대장 (해당 품명 없음)")
            elif pq != q:
                ngs.append(f"{name} 사용내역 {q}개 vs 지급대장 {pq}개")
            else:
                oks.append(f"{name} {q}/{pq}")
        if done_date:
            for x in 지급대장:
                for ds in x.get("지급일자") or []:
                    d = _parse_date(ds, year)
                    if d and d > done_date:
                        ngs.append(f"{x.get('품명')} 지급일 {_fmt_date(d)}이 준공일 {_fmt_date(done_date)} 이후")
        results.append(make_result("지급대장", "NG" if ngs else "OK", ", ".join(oks),
                                   " · ".join(ngs) if ngs else "전 품목 수량 일치"))

    # ── 카드 7~: 회사 사용기준(단가·수량 한도, 목록 외·사용불가 품목) ──
    results.extend(_usage_rule_cards(항목별))

    # ── 카드: 보호구 지급현황(엑셀) ──
    ppe_cards, ppe_workers = _ppe_status_cards(ppe, qty_rows, 지급대장, info, done_date)
    results.extend(ppe_cards)
    if results and ppe_workers is not None:
        results[0].setdefault(_EXTRACT_KEY, {})["지급현황_작업자"] = ppe_workers

    return results


_STACK_MSG = "수량을 셀 수 있도록 겹쳐 쌓지 말고 한 개씩 나란히 놓고 촬영하세요."
_FOLD_OK = " (접힌 상태는 괜찮습니다)"


def _photo_count_card(사진대지, 거래명세서들, 항목별) -> dict:
    """사진대지 사진 속 물품 개수(AI 판독) ↔ 거래명세서 수량 (거래명세서 수량이 없으면 항목별 사용내역 수량).
    AI 개수 판독은 오차가 있어(포갠 안전모 6회 중 1회 정답) NG 없이 OK·WARN 만 쓴다.
    AI 가 적는 '확신도'는 자기 평가라 판정에 쓰지 않는다."""
    name = "사진 수량 대조"
    rows = [r for r in ((사진대지 or {}).get("사진별_물품") or []) if isinstance(r, dict)]
    if not 사진대지:
        return make_result(name, "SKIP", "", "사진대지 미첨부")
    if not rows:
        return make_result(name, "SKIP", "", "사진 속 물품을 읽지 못함")

    # 사진 쪽: 종류별 합계 (안전화는 상자·켤레 짝 확인)
    warns: list[str] = []
    photo: dict = {}          # 정규화 종류 → [표시명, 개수 합 | None]
    for r in rows:
        kind = (r.get("종류") or r.get("품목_표기") or "").strip()
        key = _normalize_item_for_match(kind)
        if not key:
            continue
        cnt = _to_int(r.get("개수"))
        if r.get("겹쳐쌓음"):
            warns.append(f"{kind} 겹쳐 쌓음 — " + _STACK_MSG + (_FOLD_OK if "조끼" in kind else ""))
            cnt = None
        elif "안전화" in kind:
            box = _to_int(r.get("상자수"))
            if box and not cnt:
                warns.append(f"안전화 상자 {box}개만 보임 — 상자만으로는 내용물을 확인할 수 없습니다. 신발을 함께 놓고 촬영하세요.")
                cnt = None
            elif box and cnt and box != cnt:
                warns.append(f"안전화 상자 {box}개·신발 {cnt}켤레로 세트가 맞지 않습니다. 상자마다 해당 신발을 함께 놓고 촬영하세요.")
                cnt = None
        ent = photo.setdefault(key, [kind, 0])
        ent[1] = None if (cnt is None or ent[1] is None) else ent[1] + cnt

    # 비교 기준: 거래명세서 수량 → 없으면 항목별 사용내역 수량 (인건비 제외)
    def _ref(rs, nk, src):
        out: dict = {}
        for x in rs or []:
            q = _to_int(x.get("수량"))
            nm = (x.get(nk) or "").strip()
            lim = safety_rules.match_limit(nm)
            if not q or not nm or (lim and lim[0] == "인건비"):
                continue
            e = out.setdefault(_normalize_item_for_match(nm), [nm, 0, src])
            e[1] += q
        return out
    ref = _ref(거래명세서들, "품목", "거래명세서") or _ref((항목별 or {}).get("품목"), "품명", "항목별 사용내역")
    if not ref:
        warns.append("대조할 수량 없음 (거래명세서·항목별 사용내역에 수량 미기재)")

    oks = []
    used = set()
    for pk, (kind, cnt) in photo.items():
        rk = _find_item(pk, ref) if ref else None
        if not rk:
            if ref:
                warns.append(f"사진에 {kind}{f' {cnt}개' if cnt else ''} 보임 — {next(iter(ref.values()))[2]}에 없는 품목")
            continue
        used.add(rk)
        rname, rq, src = ref[rk]
        if cnt is None:
            continue    # 겹쳐 쌓음·세트 불일치는 위에서 안내
        if cnt != rq:
            warns.append(f"{rname} 사진 {cnt}개 vs {src} {rq}개")
        else:
            oks.append(f"{rname} {cnt}/{rq}")
    for rk, (rname, rq, src) in ref.items():
        if rk not in used:
            warns.append(f"{rname} {src} {rq}개 — 사진에서 확인 안 됨")

    ext = ", ".join(f"{k} {'?' if c is None else c}" for k, c in photo.values())
    return make_result(name, "WARN" if warns else "OK", ext,
                       " · ".join(warns) if warns else "사진 속 물품 개수 일치 (" + ", ".join(oks) + ")")


def _usage_rule_cards(항목별) -> list[dict]:
    """항목별 사용내역 품목 ↔ 회사 산안비 사용기준(safety_rules)."""
    rows = [r for r in ((항목별 or {}).get("품목") or []) if (r.get("품명") or "").strip()]
    if not rows:
        return [make_result("사용기준 단가·수량 한도", "SKIP", "-", "항목별 사용내역 품목을 읽지 못함")]
    out = []
    # 단가(1개당)·공구별 수량 한도
    over, ok, qty_sum = [], [], {}
    for r in rows:
        name = (r.get("품명") or "").strip()
        lim = safety_rules.match_limit(name)
        if not lim:
            continue
        label, price, qmax = lim
        q, amt = _to_int(r.get("수량")), _to_int(r.get("금액"))
        if q and amt:
            unit = amt // q if amt % q == 0 else round(amt / q)
            if unit > price:
                over.append(f"{name} {safety_rules.UNIT_WORD.get(label, '1개')} {unit:,}원 > 한도 {price:,}원"
                            + safety_rules.ref(safety_rules.LIMIT_REF.get(label, label)))
            else:
                ok.append(f"{name} {unit:,}원")
        if qmax and q:
            qty_sum.setdefault(label, [0, qmax])[0] += q
    for label, (q, qmax) in qty_sum.items():
        if q > qmax:
            over.append(f"{label} {q}개 > 공구별 한도 {qmax}개" + safety_rules.ref(safety_rules.LIMIT_REF.get(label, label)))
    if over:
        out.append(make_result("사용기준 단가·수량 한도", "NG", ", ".join(ok)[:200],
                               "한도 초과: " + " / ".join(over)))
    elif ok or qty_sum:
        out.append(make_result("사용기준 단가·수량 한도", "OK", ", ".join(ok)[:200], "주요 품목 단가·수량 한도 이내"))
    else:
        out.append(make_result("사용기준 단가·수량 한도", "SKIP", "-", "한도가 정해진 주요 품목 없음"))
    # 사용불가·근거 확인·목록 외 품목
    ng, warn = [], []
    for r in rows:
        name = (r.get("품명") or "").strip()
        why = safety_rules.not_allowed(name)
        if why:
            ng.append(f"{name}: {why}")
            continue
        why = safety_rules.need_basis(name)
        if why:
            warn.append(f"{name}: {why}")
        elif not safety_rules.is_listed(name):
            warn.append(f"{name}: 사용기준 목록 외 — 동일·유사 모델 온라인 판매가격 비교 증빙 필요"
                        + safety_rules.ref(safety_rules.GENERAL_REF))
    if ng:
        out.append(make_result("사용기준 품목 확인", "NG", "-", " / ".join(ng + warn)[:400]))
    elif warn:
        out.append(make_result("사용기준 품목 확인", "WARN", "-", " / ".join(warn)[:400]))
    else:
        out.append(make_result("사용기준 품목 확인", "OK", "-", "모든 품목이 사용기준 목록 안"))
    return out


def _ppe_status_cards(ppe, qty_rows, 지급대장, info, done_date):
    """보호구 지급현황(엑셀) 카드들 + 이 공사에서 지급받은 작업자 목록(작업일보 대조용, 없으면 None)."""
    PPE = "보호구 지급현황"
    if not ppe:
        if qty_rows:
            return [make_result(PPE, "NG", "미첨부",
                                "개인보호구를 구입했는데 보호구 지급현황(엑셀) 미첨부")], None
        return [make_result(PPE, "SKIP", "-", "개인보호구 구입 없음 — 제출 불필요")], None
    if ppe.get("오류"):
        return [make_result(PPE, "NG", ppe.get("파일") or "-", f"엑셀을 읽지 못함: {ppe['오류']}")], None
    out = [make_result(PPE, "OK", ppe.get("파일") or "-",
                       f"'{ppe.get('시트')}' 시트 — 작업자 {len({k['작업자'] for k in ppe['작업자열']})}명, "
                       f"공사 {len(ppe['행'])}건")]
    # 1. 이 공사 행
    pname = (info.get("name") or "").strip()
    mine = None
    for row in ppe["행"]:
        st, _note = _project_name_match(pname, row["공사명"]) if pname else ("SKIP", "")
        if st == "OK":
            mine = row
            break
    if not pname:
        out.append(make_result("지급현황 공사 행", "SKIP", "-", "입력 공사명이 없어 대조 생략"))
        return out, None
    if not mine:
        names = ", ".join(r["공사명"] for r in ppe["행"] if r["공사명"])[:200] or "-"
        out.append(make_result("지급현황 공사 행", "NG", "-", f"이 공사명의 행이 없음 (지급현황 공사: {names})"))
        return out, None
    out.append(make_result("지급현황 공사 행", "OK", mine["공사명"], f"{mine['업체명'] or '업체명 없음'} · {mine['row']}행"))
    col_info = {k["col"]: k for k in ppe["작업자열"]}
    # 2. 품목별 지급 인원 ↔ 사용내역 수량 · 지급대장 수량
    cnt: dict[str, list] = {}
    for col, d in mine["지급"].items():
        k = col_info[col]
        key = _normalize_item_for_match(k["품목"])
        cnt.setdefault(key, [k["품목"], 0])[1] += 1
    use_qty: dict = {}
    for r in qty_rows:
        key = _normalize_item_for_match(r.get("품명") or "")
        use_qty.setdefault(key, [(r.get("품명") or "").strip(), 0])[1] += _to_int(r.get("수량")) or 0
    ledger = {_normalize_item_for_match(x.get("품명") or ""): x for x in (지급대장 or [])}
    ppe_items = {_normalize_item_for_match(k["품목"]): k["품목"] for k in ppe["작업자열"]}
    ngs, oks = [], []
    for key, label in ppe_items.items():
        n = cnt.get(key, [label, 0])[1]
        uk = _find_item(key, use_qty)
        uq = use_qty[uk][1] if uk else 0
        if n != uq:
            ngs.append(f"{label} 지급현황 {n}명 vs 사용내역 {uq}개")
        if ledger:
            lk = _find_item(key, ledger)
            lq = _to_int(ledger[lk].get("수량")) if lk else 0
            if (lq or 0) != n:
                ngs.append(f"{label} 지급현황 {n}명 vs 지급대장 {lq or 0}개")
        if n or uq:
            oks.append(f"{label} {n}")
    extra = [use_qty[k][0] for k in use_qty if not _find_item(k, ppe_items)]
    note = (" (지급현황 표에 없는 사용내역 보호구: " + ", ".join(extra) + ")") if extra else ""
    out.append(make_result("지급현황 수량 대조", "NG" if ngs else "OK", ", ".join(oks) or "-",
                           (" · ".join(ngs) if ngs else "사용내역·지급대장 수량과 일치") + note))
    # 3. 지급일 ≤ 준공일
    late = sorted({d for d in mine["지급"].values() if done_date and d > done_date})
    if not done_date:
        out.append(make_result("지급현황 지급일", "SKIP", "-", "준공일자 미입력 — 대조 생략"))
    elif late:
        out.append(make_result("지급현황 지급일", "NG", ", ".join(_fmt_date(d) for d in late),
                               f"지급일이 준공일 {_fmt_date(done_date)} 이후"))
    else:
        out.append(make_result("지급현황 지급일", "OK", "-", f"모두 준공일 {_fmt_date(done_date)} 이전"))
    # 4. 재지급 주기 — 같은 작업자·같은 품목을 다른 공사에서 30일 안에 먼저(또는 같은 날) 받았는지
    dup = []
    for col, d in mine["지급"].items():
        k = col_info[col]
        prev = [r for r in ppe["행"] if r is not mine and col in r["지급"]
                and r["지급"][col] <= d and (d - r["지급"][col]).days < safety_rules.REISSUE_DAYS]
        for r in prev:
            dup.append(f"{k['작업자']} {k['품목']} {_fmt_date(d)} — '{r['공사명']}' {_fmt_date(r['지급'][col])} 지급 후 "
                       f"{(d - r['지급'][col]).days}일")
    if dup:
        out.append(make_result(f"보호구 재지급 주기({safety_rules.REISSUE_DAYS}일)", "WARN", f"{len(dup)}건",
                               "마지막 지급일로부터 30일 이내 재지급 — 파손·분실 등 사유 증빙 확인 필요: "
                               + " / ".join(dup)[:350]))
    else:
        out.append(make_result(f"보호구 재지급 주기({safety_rules.REISSUE_DAYS}일)", "OK", "-",
                               "30일 이내 재지급 없음"))
    workers = sorted({col_info[c]["작업자"] for c in mine["지급"]})
    return out, workers


def _call_gemini_multifile(prompt: str, file_parts: list[dict],
                            max_retries: int = 1,
                            company: str | None = None,
                            doc_id: str | None = None) -> str:
    """다중 파일을 한 번에 보내는 Gemini 호출. 429 시 재시도."""
    import google.generativeai as genai
    genai.configure(api_key=config.GEMINI_API_KEY)
    model_name = config.model_for(doc_id)
    model = genai.GenerativeModel(model_name)
    content = [prompt] + file_parts

    for attempt in range(max_retries + 1):
        try:
            response = model.generate_content(content)
            _record_usage(response, company, doc_id, model_name)
            return response.text
        except Exception as e:
            error_msg = str(e)
            if "429" in error_msg and attempt < max_retries:
                m = re.search(r"retry_delay\s*\{?\s*seconds:\s*(\d+)", error_msg)
                wait_sec = (int(m.group(1)) + 2) if m else 60
                time.sleep(min(wait_sec, 90))
                continue
            raise


_OAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"


def _call_gemini_oai(prompt: str, file_parts: list[dict], effort: str | None,
                     model_name: str, max_retries: int = 1, timeout: int = 110,
                     company: str | None = None, doc_id: str | None = None) -> str:
    """Gemini 'OpenAI 호환' 주소로 호출 — 생각 수준(reasoning_effort)을 정할 수 있는 경로.

    지금 쓰는 google-generativeai 0.8.6 에는 생각 수준 설정 항목이 없어(설정 항목 목록 확인),
    생각 수준을 바꿔야 하는 호출만 이 함수로 보낸다. effort=None 이면 모델 기본 생각.
    · 파일은 data URL(base64)로 함께 보냄 (PDF 도 같은 방식 — 2026-12 시험으로 동작 확인)
    · 429(쿼터 초과)면 1회 재시도, 그 밖의 오류는 그대로 올려 보냄
    · 토큰 기록: OpenAI 호환 응답의 completion_tokens 에는 생각 토큰이 빠져 있어
      (total - prompt) 를 출력 토큰으로 기록 (2026-12 응답 숫자로 확인)
    """
    import base64
    import urllib.error
    import urllib.request

    parts: list[dict] = [{"type": "text", "text": prompt}]
    for p in file_parts:
        b64 = base64.b64encode(p["data"]).decode()
        parts.append({"type": "image_url",
                      "image_url": {"url": f"data:{p['mime_type']};base64,{b64}"}})
    body = {"model": model_name, "messages": [{"role": "user", "content": parts}]}
    if effort:
        body["reasoning_effort"] = effort
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {config.GEMINI_API_KEY}"}

    for attempt in range(max_retries + 1):
        try:
            req = urllib.request.Request(_OAI_URL, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                r = json.load(resp)
            break
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            if e.code == 429 and attempt < max_retries:
                m = re.search(r"retry.{0,20}?(\d+)\s*s", detail)
                wait_sec = (int(m.group(1)) + 2) if m else 60
                log.warning("Gemini 429(%s) — %s초 뒤 재시도", doc_id, wait_sec)
                time.sleep(min(wait_sec, 90))
                continue
            raise RuntimeError(f"Gemini 오류 {e.code}: {detail}") from e

    if company and doc_id:
        try:
            u = r.get("usage") or {}
            pt = int(u.get("prompt_tokens") or 0)
            ct = max(int(u.get("total_tokens") or 0) - pt, int(u.get("completion_tokens") or 0))
            usage_store.record(company, doc_id, pt, ct, model=model_name)
        except Exception as e:
            log.warning("사용량 기록 실패(%s): %s", doc_id, e)
    try:
        return r["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"Gemini 응답 형식 이상: {str(r)[:200]}") from e


# ── 서류 전체 검토 (여러 파일) ────────────────────────────────────
# AI 판독 안내를 붙이지 않는 카드 — 서류를 '읽은 값'과 무관한 결과
_NO_READ_NOTE_ITEMS = ("서류 첨부 여부", "AI 데이터 추출 오류", "AI 검토 오류", "해당없음 처리")
# 기록지 문구(_AI_READ_NOTE)를 이미 자체적으로 붙이는 서류
_OWN_READ_NOTE_DOCS = ("doc03", "doc04", "doc11")


def _add_read_note(cards: list, note: str) -> list:
    """NG·WARN 카드 비고 끝에 AI 판독 안내를 붙인다 (중복·무관 카드 제외)."""
    for c in cards or []:
        if not isinstance(c, dict) or c.get("결과") not in ("NG", "WARN"):
            continue
        item = str(c.get("항목") or "")
        if any(x in item for x in _NO_READ_NOTE_ITEMS):
            continue
        memo = str(c.get("비고") or "")
        if "AI가 읽은 값입니다" in memo:
            continue
        c["비고"] = (memo + note) if memo else note.strip()
    return cards


# ── doc11. 준공도면(PDF) ──────────────────────────────────────────
_DRAWING_DOC = "준공도면(PDF)"
_SHALLOW_M = 0.6        # 이 깊이 미만이면 저심도 → 저심도배관현황 필요
_AI_READ_NOTE_DWG = (" ※ AI가 도면에서 읽은 값입니다. 도면과 다르면 '시공관리자 확인(OK 처리)'으로 처리하세요.")


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").replace("m", "").strip())
    except (TypeError, ValueError):
        return None


def _review_doc11_combined(files: list, project_info: dict | None,
                           company: str | None = None) -> list[dict]:
    """준공도면(PDF) — 하이브리드. 도면 파일마다 AI 추출(Flash·최소 생각)을 동시에 호출하고,
    융착번호 라벨은 PDF 글자층·주석에서 직접 읽어(drawing_pdf) 우선 사용. 판정은 _doc11_apply_rules."""
    import drawing_pdf
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "준공도면은 필수 서류 — PDF 를 첨부하세요")]
    prompt = _build_prompt("doc11", _DRAWING_DOC, project_info)
    model = config.model_for("doc11")

    def _one(fn_fb):
        fn, fb = fn_fb
        raw = _call_gemini_oai(prompt, [{"mime_type": "application/pdf", "data": fb}], "minimal",
                               model, company=company, doc_id="doc11")
        return _parse_json_object(raw)

    def _plan(fb):
        try:
            return drawing_pdf.plan_length(fb)
        except Exception as e:
            log.warning("준공도면 평면연장 계산 실패: %s", e)
            return None

    per_file = []
    # AI 추출과 평면연장 계산(AI 없음, 1장 0.5~4초)을 동시에 — 검토 시간이 늘지 않게
    with ThreadPoolExecutor(max_workers=min(len(files) * 2, 8)) as ex:
        futs = [(fn, fb, ex.submit(_one, (fn, fb)), ex.submit(_plan, fb)) for fn, fb in files]
        for fn, fb, fut, plan_fut in futs:
            try:
                data = fut.result()
            except Exception as e:
                log.warning("준공도면 AI 추출 실패(%s): %s", fn, e)
                return [make_result("AI 데이터 추출 오류", "WARN", fn, str(e)[:300])]
            per_file.append({"파일": fn, "data": data,
                             "라벨_직접": drawing_pdf.extract_labels(fb),
                             "평면연장": plan_fut.result(),
                             "쪽수": _pdf_page_count(fb)})
    return _doc11_apply_rules(per_file, project_info)


def _pdf_page_count(b: bytes) -> int | None:
    try:
        from pypdf import PdfReader
        return len(PdfReader(io.BytesIO(b)).pages)
    except Exception as e:
        log.warning("PDF 쪽수 확인 실패: %s", e)
        return None


def _doc11_apply_rules(per_file: list, project_info: dict | None) -> list[dict]:
    """준공도면 판정. per_file = [{"파일", "data"(AI 추출), "라벨_직접"(list|None),
    "평면연장"(drawing_pdf.plan_length 결과|None), "쪽수"}].
    여러 파일이면 표제란은 첫 파일 기준(파일끼리 다르면 함께 표시), 연장·심도·라벨·개수표는 합침.
    서류 간 대조(융착 데이터·작업일보·저심도배관현황)는 apply_cross_checks 에서."""
    pi = project_info or {}
    order = pi.get("order") or {}
    out: list[dict] = []

    pages = sum(f["쪽수"] or 0 for f in per_file)
    names = ", ".join(f["파일"] for f in per_file)
    out.append(make_result("서류 첨부 여부", "OK", f"{len(per_file)}개 파일 · {pages}쪽"[:300], names[:300]))

    heads = [(f["data"].get("표제란") or {}) for f in per_file]
    head = heads[0] if heads else {}

    # 공사명
    st, note = _project_name_match(pi.get("name") or "", head.get("공사명") or "")
    out.append(make_result("공사명 확인", st, (head.get("공사명") or "-").strip(),
                           note + (_AI_READ_NOTE_DWG if st == "NG" else "")))

    # 업체명 — 발주서 업체 핵심 두 글자(예: '국도')가 표제란 시공업체에 있어야 함
    vendor = (head.get("시공업체") or "").strip()
    core = _company_core(order.get("company") or "")
    if not core:
        out.append(make_result("업체명 확인", "SKIP", vendor or "-", "발주서 업체명 없음 — 비교 생략"))
    elif not vendor or vendor == "기타":
        out.append(make_result("업체명 확인", "NG", vendor or "-",
                               f"표제란 시공업체를 확인할 수 없음 (발주서 '{order.get('company')}')" + _AI_READ_NOTE_DWG))
    elif core in "".join(vendor.split()):
        out.append(make_result("업체명 확인", "OK", vendor, f"발주서 업체 '{order.get('company')}'와 일치"))
    else:
        out.append(make_result("업체명 확인", "NG", vendor,
                               f"업체 불일치: 발주서 '{order.get('company')}' / 도면 '{vendor}'" + _AI_READ_NOTE_DWG))

    # 공사번호 — 표제란 ↔ 발주서
    def _pno(v):
        return re.sub(r"\s+", "", str(v or "")).upper()
    d_no, o_no = _pno(head.get("공사번호")), _pno(order.get("project_no"))
    if not o_no:
        out.append(make_result("공사번호 확인", "SKIP", d_no or "-", "발주서 공사번호 없음 — 비교 생략"))
    elif not d_no:
        out.append(make_result("공사번호 확인", "NG", "-", "표제란 공사번호를 읽지 못함" + _AI_READ_NOTE_DWG))
    elif d_no == o_no:
        out.append(make_result("공사번호 확인", "OK", d_no, "발주서 공사번호와 같음"))
    else:
        out.append(make_result("공사번호 확인", "NG", d_no,
                               f"표제란 공사번호 {d_no} ≠ 발주서 공사번호 {o_no} — 도면 표제란 수정 필요"
                               + _AI_READ_NOTE_DWG))

    # 준공연장(평면연장 기준) — 입체도 수평 구간 합 ↔ 입력 준공연장 (0.1m 단위까지 같으면 OK)
    #   수직 구간은 빼고 비교 (정산 대상 판별이 평면연장 기준). 강관 구간도 수평이면 포함.
    #   평면연장 = drawing_pdf.plan_length (AI 없음) — 수평+수직 이 연장표 합계와 같을 때만 믿는다.
    tab_ai = []
    for f in per_file:
        d = f["data"]
        t = _num(d.get("연장_합계_m"))
        if t is None:
            rows = [_num(r.get("연장_m")) for r in (d.get("연장표") or []) if isinstance(r, dict)]
            rows = [x for x in rows if x is not None]
            t = sum(rows) if rows else None
        if t is not None:
            tab_ai.append(t)
    inp = _num(pi.get("extension"))
    plans = [f.get("평면연장") for f in per_file]
    if plans and all(p and p.get("일치") for p in plans):
        hor = round(sum(p["수평"] for p in plans), 1)
        ver = round(sum(p["수직"] for p in plans), 1)
        tab = round(sum(p["연장표"] for p in plans), 1)
        basis = f"입체도 수평 {hor:g}m (수직 {ver:g}m 제외, 연장표 합계 {tab:g}m)"
        if inp is None:
            out.append(make_result("준공연장 확인", "SKIP", f"{hor:g}m", f"준공연장 미입력 — 비교 생략 ({basis})"))
        elif abs(hor - inp) < 0.05:
            out.append(make_result("준공연장 확인", "OK", f"{hor:g}m", f"입력 준공연장 {inp:g}m와 같음 — {basis}"))
        else:
            out.append(make_result("준공연장 확인", "NG", f"{hor:g}m",
                                   f"도면 평면연장 {hor:g}m ≠ 입력 준공연장 {inp:g}m — {basis}"))
    else:
        bad = [f["파일"] for f, p in zip(per_file, plans) if not (p and p.get("일치"))]
        why = ("연장표를 찾지 못함" if any(p is None for p in plans)
               else "입체도 숫자 합이 연장표 합계와 다름")
        tab_txt = f"연장표 합계 {round(sum(tab_ai), 2):g}m" if tab_ai else "연장표 합계 읽지 못함"
        out.append(make_result("준공연장 확인", "NG", tab_txt,
                               f"도면에서 평면연장(수평 구간)을 계산하지 못함({why}: {', '.join(bad)}) — "
                               f"도면 입체도의 수평 구간 합과 입력 준공연장을 직접 확인하세요"))

    # 심도 — 0.6m 미만이면 저심도 (저심도배관현황 첨부 여부는 서류 간 대조에서 최종 판정)
    depths = [x for f in per_file for x in (_num(v) for v in (f["data"].get("심도") or [])) if x is not None]
    shallow = sorted(x for x in depths if x < _SHALLOW_M)
    dtxt = ", ".join(f"{x:g}m" for x in depths) or "-"
    if not depths:
        out.append(make_result("심도 확인", "NG", "-", "입체도 심도(G.L→배관 깊이)를 읽지 못함" + _AI_READ_NOTE_DWG))
        shallow_info = None
    elif shallow:
        out.append(make_result("심도 확인", "WARN", dtxt,
                               f"저심도 {', '.join(f'{x:g}m' for x in shallow)} (0.6m 미만) — 저심도배관현황 필요"))
        shallow_info = shallow
    else:
        out.append(make_result("심도 확인", "OK", dtxt, "모두 0.6m 이상"))
        shallow_info = []

    # 융착번호 — 글자층에서 직접 읽은 값 우선 (모든 파일에서 읽혔을 때만), 아니면 AI 값
    direct = all(f["라벨_직접"] is not None for f in per_file)
    if direct:
        labels = [x for f in per_file for x in f["라벨_직접"]]
        src = "도면 글자 직접 판독"
    else:
        labels = [re.sub(r"^E\s*/\s*F\s*", "", str(x)).strip()
                  for f in per_file for x in (f["data"].get("융착점") or [])]
        labels = [x for x in labels if x]
        src = "AI 판독"
    cnt = {}
    for x in labels:
        cnt[x] = cnt.get(x, 0) + 1
    dups = [f"{k} ×{v}" for k, v in cnt.items() if v > 1]
    lab_txt = ", ".join(labels) or "-"
    if dups:
        out.append(make_result("융착번호 확인", "NG", lab_txt[:300],
                               f"[준공도면] 융착번호 중복 — 입체도의 융착점 번호가 중복되어 있습니다 ({', '.join(dups)}). "
                               "융착점마다 서로 다른 번호(예: EA1, EA2, EA3…)를 붙이고, "
                               "융착 데이터 결과표 순서와 맞게 다시 작성해 첨부하세요."))
    elif labels:
        out.append(make_result("융착번호 확인", "OK", lab_txt[:300], f"융착점 {len(labels)}개, 중복 없음 ({src})"))
    else:
        # 융착이 없는 공사는 없음(사용자 확인) → 번호를 못 찾으면 NG
        out.append(make_result("융착번호 확인", "NG", "-",
                               "[준공도면] 입체도에서 융착번호(예: EA1, EA2…)를 찾지 못했습니다. "
                               "입체도의 융착점마다 번호를 표기해 다시 작성해 첨부하세요." + _AI_READ_NOTE_DWG))

    # 개수표 — EF 행 합계 = 소계, 입체도 융착번호 수 = 개수표 EF
    tables = [f["data"].get("개수표") for f in per_file if isinstance(f["data"].get("개수표"), dict)]
    ef_total = None
    if not tables:
        out.append(make_result("개수표 확인", "OK", "개수표 없음",
                               f"개수표 없는 도면 — 융착 수는 입체도 융착번호 {len(labels)}개 기준"))
    else:
        rows_sum, sub_sum, probs = 0, 0, []
        sub_ok = True
        for t in tables:
            rs = sum(int(_num(r.get("EF")) or 0) for r in (t.get("행") or []) if isinstance(r, dict))
            sv = _num((t.get("소계") or {}).get("EF"))
            rows_sum += rs
            if sv is None:
                sub_ok = False
            else:
                sub_sum += int(sv)
                if int(sv) != rs:
                    probs.append(f"EF 행 합계 {rs} ≠ 소계 {int(sv)}")
        ef_total = rows_sum
        ext = f"EF {rows_sum}" + (f" (소계 {sub_sum})" if sub_ok else "")
        if probs:
            out.append(make_result("개수표 확인", "NG", ext,
                                   "개수표 " + " / ".join(probs) + " — 도면 개수표 수정 필요" + _AI_READ_NOTE_DWG))
        elif labels and rows_sum != len(labels):
            out.append(make_result("개수표 확인", "NG", ext,
                                   f"개수표 EF {rows_sum}개 ≠ 입체도 융착번호 {len(labels)}개 — 도면 수정 필요"
                                   + _AI_READ_NOTE_DWG))
        else:
            out.append(make_result("개수표 확인", "OK", ext, "EF 행 합계·소계·입체도 융착번호 수 일치"))

    fuse_n = ef_total if ef_total is not None else len(labels)
    out[0][_EXTRACT_KEY] = {
        "융착_수": fuse_n,
        "융착_기준": "개수표 EF" if ef_total is not None else "입체도 융착번호",
        "라벨_번호": [drawing_pdf_label_no(x) for x in labels] if direct else None,
        "시공일자": head.get("시공일자"),
        "저심도": shallow_info,
        "심도": depths,
        "공사번호": d_no or None,
        "연장_합계": round(sum(tab_ai), 2) if tab_ai else None,
    }
    return out


def drawing_pdf_label_no(label: str) -> int | None:
    m = re.search(r"(\d+)$", label or "")
    return int(m.group(1)) if m else None


def review_document(doc_id: str, doc_name: str, files: list,
                    project_info: dict | None = None,
                    company: str | None = None,
                    final_cost: int | None = None,
                    final_cost_meta: str | None = None) -> list[dict]:
    """서류 검토 진입점 — 실제 검토(_review_document_inner) 후,
    스캔 서류를 AI가 읽어 낸 NG·WARN 에 '잘못 읽었을 수 있음' 안내를 붙인다."""
    cards = _review_document_inner(doc_id, doc_name, files, project_info, company,
                                   final_cost, final_cost_meta)
    if doc_id in _OWN_READ_NOTE_DOCS or _is_attachment_only(doc_id):
        return cards
    return _add_read_note(cards, _AI_READ_NOTE_DOC)


def _review_document_inner(doc_id: str, doc_name: str, files: list,
                    project_info: dict | None = None,
                    company: str | None = None,
                    final_cost: int | None = None,
                    final_cost_meta: str | None = None) -> list[dict]:
    """
    files: list of (filename, bytes) tuples
    project_info: {"name": ..., "date": ..., "amount": ...}
    final_cost / final_cost_meta: doc01 준공금액 검증용 (단가표 기반 계산값)
    """
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]

    # doc08 기타서류 — 무엇이 들어올지 몰라 내용은 자동 검토하지 않음 (AI 호출 없음).
    # 첨부되면 WARN → 시공관리자가 직접 보고 '확인' 처리 → QR 페이지에 '확인 필요'로 남아
    # 공사지원담당자가 별도 확인하는 구조
    if doc_id == "doc08":
        names = ", ".join(fn for fn, _b in files)
        return [make_result(
            "서류 첨부 여부", "WARN", f"{len(files)}개 파일: {names}"[:300],
            "기타서류는 종류가 정해져 있지 않아 내용을 자동 검토하지 않습니다. "
            "시공관리자가 첨부 내용을 직접 확인한 뒤 '시공관리자 확인'으로 처리하세요 "
            "(공사지원담당자가 별도 확인)."
        )]

    # doc07 저심도배관현황 — 실제 작성 샘플이 없어 검토 로직 보완 전까지 기타서류처럼 처리 (AI 호출 없음).
    # 필요서류(참고): 보호조치 사진, 위치 확인 전경 사진, 이격/심도 표기 도면
    if doc_id == "doc07":
        names = ", ".join(fn for fn, _b in files)
        return [make_result(
            "서류 첨부 여부", "WARN", f"{len(files)}개 파일: {names}"[:300],
            "\"저심도배관현황\"은 현재 검토로직 보완 중이므로 '시공관리자 확인'으로 처리 후 "
            "공사지원담당자가 별도 검토 예정"
        )]

    # attachment_only 서류 — AI 호출 생략, 첨부만 확인
    if _is_attachment_only(doc_id):
        return [make_result(
            "서류 첨부 여부", "OK", f"{len(files)}개 파일 첨부",
            "첨부 확인 (AI 검토 생략 — 첨부만 확인하는 서류)"
        )]

    # doc01 — 하이브리드 (AI 추출 + Python 룰)
    if doc_id == "doc01":
        return _review_doc01_combined(
            files, project_info, final_cost, final_cost_meta, company=company
        )

    # doc02 — 하도급 공종별 작업내역서 하이브리드 (AI 추출 + Python 룰)
    if doc_id == "doc02":
        return _review_doc02_combined(files, project_info, company=company)

    # doc03 — 기밀시험 하이브리드 (AI 추출 + Python 룰)
    if doc_id == "doc03":
        return _review_doc03_combined(files, project_info, company=company)

    # doc04 — 융착 데이터 하이브리드 (AI 추출 + Python 룰)
    if doc_id == "doc04":
        return _review_doc04_combined(files, project_info, company=company)

    # doc10 — 자재성적서 하이브리드 (멀티파일 1회 호출)
    if doc_id == "doc10":
        return _review_doc10_combined(files, project_info, company=company)

    # doc09 — 화재위험작업허가서 하이브리드 (멀티파일 1회 호출)
    if doc_id == "doc11":
        return _review_doc11_combined(files, project_info, company)
    if doc_id == "doc09":
        return _review_doc09_combined(files, project_info, company=company)

    # doc05 — 유형 식별 + 작업일보 추출 하이브리드 (멀티파일 1회 호출)
    if doc_id == "doc05":
        return _review_doc05_combined(files, project_info, company=company)

    # doc06 — 6개 파일 멀티파일 통합 호출 (특수 처리)
    if doc_id == "doc06":
        return _review_doc06_combined(files, project_info, company=company)

    # doc05: 서류 첨부 여부 행 제외 (각 파일 유형 식별로 갈음)
    is_type_id_doc = doc_id in _TYPE_ID_DOCS
    if is_type_id_doc:
        results = []
    else:
        results = [make_result("서류 첨부 여부", "OK", f"{len(files)}개 파일 첨부", "첨부 확인")]

    # 파일별 검토 — 다중 파일은 병렬 처리 (단일 파일은 그대로)
    per_file_results: list[list[dict]] = []
    if len(files) == 1:
        filename, file_bytes = files[0]
        per_file_results.append(
            review_file(doc_id, doc_name, file_bytes, filename, project_info, company=company)
        )
    else:
        with ThreadPoolExecutor(max_workers=len(files)) as executor:
            future_to_idx = {
                executor.submit(review_file, doc_id, doc_name, fb, fn, project_info, company): idx
                for idx, (fn, fb) in enumerate(files)
            }
            # 순서 보존 — 인덱스로 정렬
            indexed = [(future_to_idx[f], f.result()) for f in future_to_idx]
            indexed.sort(key=lambda x: x[0])
            per_file_results = [r for _, r in indexed]

    # 누락 유형 집계 — 라벨 변경 전 원본 추출값을 사용해야 매칭 가능
    missing_rows: list[dict] = []
    if is_type_id_doc:
        missing_rows = _aggregate_missing_types(
            per_file_results, _required_types_for(doc_id)
        )

    # 라벨 처리 + 결과 통합
    if is_type_id_doc:
        # 유형 식별 행 → 식별된 유형명을 카드 제목으로 사용, 추출값은 비움.
        # 한 파일(병합 PDF)이 여러 유형을 반환할 수 있고, 낱개 파일들이 같은 유형일
        # 수도 있으므로 같은 유형은 한 번만 표시 (중복 카드 제거).
        norm_to_canonical = {
            _normalize_text(t): t for t in _required_types_for(doc_id)
        }
        seen_types: set[str] = set()
        for file_results in per_file_results:
            for r in file_results:
                item = (r.get("항목") or "").strip()
                if "유형 식별" not in item:
                    results.append(r)
                    continue
                extracted = (r.get("추출값") or "").strip()
                canonical = norm_to_canonical.get(_normalize_text(extracted))
                if canonical is None:
                    # 4유형 어디에도 해당 안 됨 (WARN 등) — 그대로 표시
                    results.append(r)
                    continue
                if canonical in seen_types:
                    continue  # 이미 표시된 유형 — 중복 카드 제거
                seen_types.add(canonical)
                r["항목"] = canonical
                r["추출값"] = ""
                results.append(r)
        # 빠진 유형이 있으면 NG로 표시
        results.extend(missing_rows)
        return results

    # 일반 다중 파일: [파일 N] prefix
    if len(files) > 1:
        for i, file_results in enumerate(per_file_results):
            for r in file_results:
                r["항목"] = f"[파일 {i+1}] {r['항목']}"

    # 결과 통합
    for file_results in per_file_results:
        results.extend(file_results)
    # 빠진 유형이 있으면 NG로 표시
    results.extend(missing_rows)

    return results
