"""
준공서류 검토 로직 — Gemini AI 기반 (PDF/이미지 파일 직접 검토)
"""
import io
import json
import datetime
import re
import time
from concurrent.futures import ThreadPoolExecutor

import config
import prompts_store
import usage_store
from documents import DOCUMENTS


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
    model = genai.GenerativeModel(config.GEMINI_MODEL)
    file_part = {"mime_type": mime_type, "data": file_bytes}

    for attempt in range(max_retries + 1):
        try:
            response = model.generate_content([prompt, file_part])
            _record_usage(response, company, doc_id)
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


def _record_usage(response, company: str | None, doc_id: str | None) -> None:
    """Gemini response 의 usage_metadata 를 usage_store 에 기록."""
    if not company or not doc_id:
        return
    try:
        meta = getattr(response, "usage_metadata", None)
        if not meta:
            return
        pt = getattr(meta, "prompt_token_count", 0) or 0
        ct = getattr(meta, "candidates_token_count", 0) or 0
        usage_store.record(company, doc_id, pt, ct)
    except Exception:
        # usage 기록 실패가 검토를 막으면 안 됨
        pass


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
        return template.replace("{project_info}", info_block)
    # placeholder 없는 옛 프롬프트는 그대로 사용
    return template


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
        results[0][_EXTRACT_KEY] = {"착공일자": data.get("착공일자")}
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

    # Step 1: 멀티파일 호출 — 프롬프트 + 모든 파일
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
    return _doc06_apply_rules(data, project_info)


def _review_doc05_combined(files: list, project_info: dict | None,
                            company: str | None = None) -> list[dict]:
    """교육일지/작업일보/스케치도면 — 하이브리드 (AI: 유형 식별 + 작업일보 추출 / Python: 판정).
    작업일보 값(융착·용접 개소, 자재, 인원 명단)은 서류 간 대조용으로 _추출 에 붙여 둔다."""
    if config.USE_MOCK:
        return MOCK_RESULT
    if not files:
        return [make_result("서류 첨부 여부", "NG", "미첨부", "파일이 업로드되지 않음")]
    prompt = _build_prompt("doc05", "교육일지/작업일보/스케치도면", project_info)
    file_parts = [{"mime_type": _get_mime(fn), "data": fb} for fn, fb in files]
    try:
        raw = _call_gemini_multifile(prompt, file_parts, company=company, doc_id="doc05")
        data = _parse_json_object(raw)
    except Exception as e:
        return [make_result("AI 데이터 추출 오류", "WARN", "-", str(e)[:300])]
    return _doc05_apply_rules(data)


_NAME_ABBR_RE = re.compile(r"외\s*\d+|외\s*[0-9]*\s*(명|인)|등\s*\d+\s*(명|인)")


def _split_names(text: str) -> list[str]:
    """명단 칸 글자 → 이름 목록 (쉼표·가운뎃점·슬래시·공백 구분)."""
    return [n for n in re.split(r"[,，·/\s]+", text or "") if n]


def _count_pair(raw, diameter: str) -> tuple[int, int] | None:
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
        steel = bool(re.search(r"\d\s*A\b", str(diameter or ""), re.I))
        return (n, 0) if steel else (0, n)
    return None


def _doc05_apply_rules(data: dict) -> list[dict]:
    """6번 서류 판정 — 유형 카드(기존과 같은 모양) + 작업일보 카드 3개.
    · 작업일보 인원 명단: '외N' 같은 이름 생략, 명단 비어 있음, 이름 수 < 금일 인원 → NG
    · 작업일보 융착 개소 / 자재내역(배관 칸의 관 포함): 읽은 값 표시 (다음 단계 서류 간 대조의 기준값)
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
    if not reports:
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
            pair = _count_pair(r.get("금일"), r.get("관경"))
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

    # 3. 자재내역 (배관 칸의 관 + 자재내역 칸)
    mats: list[dict] = []
    for rep in reports:
        # 자재내역 칸에 같은 관경의 관(PIPE)이 이미 적혀 있으면 배관 칸 행은 중복이므로 제외
        pipe_sizes = {d for m in (rep.get("자재") or []) if isinstance(m, dict)
                      and re.search(r"PIPE|관", str(m.get("구분") or ""), re.I)
                      for d in re.findall(r"\d+", str(m.get("구분") or ""))}
        for r in rep.get("배관") or []:
            size = "".join(re.findall(r"\d+", str((r or {}).get("관경") or ""))[:1]) if isinstance(r, dict) else ""
            if size and size in pipe_sizes:
                continue
            if isinstance(r, dict) and str(r.get("관경") or "").strip() and r.get("금일") not in (None, 0, "", "0"):
                mats.append({"구분": "배관 " + " ".join(str(r.get("관경")).split()), "금일": r.get("금일"), "단위": "M"})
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

    results[0][_EXTRACT_KEY] = {
        "작업일보_융착": fuse if read_ok else None,
        "작업일보_용접": weld if read_ok else None,
        "작업일보_자재": mats,
        "작업일보_인원": names_all,
    }
    return results


_AIRTIGHT_MIN_KPA = 8.4        # 기준 시험압력 하한 (표 표기값이 이 이상이어야 함)
_AIRTIGHT_RISE_WARN = 0.05     # 시작 대비 이만큼 이상 오르면 경고 (kPa)
_AIRTIGHT_MIN_SEC = 4 * 60     # 기록지 시작~종료 최소 시험 시간 (4분)


_EXTRACT_KEY = "_추출"   # 결과 카드에 잠시 붙여 두는 서류 간 대조용 값 (화면·저장 전 제거)


def apply_cross_checks(all_results: dict, project_info: dict | None = None) -> None:
    """모든 서류 검토가 끝난 뒤 서류끼리 값을 대조해 카드 추가 (all_results 를 직접 수정).

    · 기밀시험 시험일자 ↔ 준공계 착공일자: 같은 날이어야 함
      → 다르면 기밀시험·준공계 양쪽 모두 NG (서류끼리 안 맞으면 양쪽 NG 원칙)
    대조용 값(_추출)은 확인 후 모든 카드에서 제거한다.
    """
    extracted: dict[str, dict] = {}
    for name, cards in (all_results or {}).items():
        for c in cards or []:
            if isinstance(c, dict) and _EXTRACT_KEY in c:
                extracted.setdefault(name, {}).update(c.pop(_EXTRACT_KEY) or {})

    airtight = all_results.get("기밀시험 데이터")
    if airtight and "기밀시험 데이터" in extracted:
        tdate = _date_2or4(extracted["기밀시험 데이터"].get("시험일자"))
        start = _date_2or4((extracted.get("준공계") or {}).get("착공일자"))
        done_card = None    # 준공계 쪽에 붙일 대조 카드 (두 날짜를 모두 읽었을 때만)
        if not tdate:
            card = make_result("착공일 대조", "SKIP", "-", "기밀시험 시험일자를 읽지 못해 착공일 대조 생략")
        elif not start:
            card = make_result("착공일 대조", "SKIP", _fmt_date(tdate),
                               "준공계에서 착공일자를 읽지 못함(미첨부·해당없음 포함) — 대조 생략")
        elif tdate == start:
            card = make_result("착공일 대조", "OK", _fmt_date(tdate),
                               f"시험일자가 준공계 착공일자 {_fmt_date(start)}와 같음")
            done_card = make_result("기밀시험 시험일자 대조", "OK", _fmt_date(start),
                                    f"착공일자가 기밀시험 시험일자 {_fmt_date(tdate)}와 같음")
        else:
            card = make_result("착공일 대조", "NG", _fmt_date(tdate),
                               f"시험일자 {_fmt_date(tdate)} ≠ 준공계 착공일자 {_fmt_date(start)}" + _AI_READ_NOTE_DOC)
            done_card = make_result("기밀시험 시험일자 대조", "NG", _fmt_date(start),
                                    f"착공일자 {_fmt_date(start)} ≠ 기밀시험 시험일자 {_fmt_date(tdate)}" + _AI_READ_NOTE_DOC)
        airtight.append(card)
        if done_card is not None and all_results.get("준공계"):
            all_results["준공계"].append(done_card)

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
    tdate = _date_2or4(data.get("시험일자"))
    done = _date_2or4(pi.get("date"))
    rec_days = sorted({dt.date() for dt, _, _ in recs if dt})
    probs = []
    if not tdate:
        probs.append("표에서 시험일자를 찾지 못함")
    else:
        other = [d for d in rec_days if d != tdate]
        if other:
            probs.append("기록지 날짜 " + ", ".join(_fmt_date(d) for d in other)
                         + f" ≠ 표 시험일자 {_fmt_date(tdate)}")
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
        sec = int((t1 - t0).total_seconds())
        ext = f"{t0.strftime('%H:%M:%S')} ~ {t1.strftime('%H:%M:%S')} ({sec // 60}분 {sec % 60}초)"
        if sec < _AIRTIGHT_MIN_SEC:
            out.append(make_result("시험 시간 확인", "NG", ext,
                                   f"시험 시간 {sec // 60}분 {sec % 60}초 — 4분 미만" + _AI_READ_NOTE))
        elif sec > 60 * 60:
            out.append(make_result("시험 시간 확인", "WARN", ext,
                                   "시작~종료 간격이 1시간을 넘음 — 날짜·시각 확인 필요" + _AI_READ_NOTE))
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


_DOC06_FORM_GUIDE = ("현행 양식이 아닙니다. 업로드 화면 › 7. 산업안전보건관리비 내역서 › "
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


def _doc06_apply_rules(data: dict, project_info: dict | None = None) -> list[dict]:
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

        status = "NG" if ngs else ("WARN" if warns else "OK")
        note = " · ".join(ngs + warns) if (ngs or warns) else "모든 항목 일치"
        if 전액_미사용 and not ngs:
            note = "전액 미사용 (인정금액 0원) — " + note
        results.append(make_result("산업안전보건관리비 사용내역서", status, " / ".join(subs), note))
    else:
        results.append(make_result("산업안전보건관리비 사용내역서", "NG", "", "사용내역서 미첨부"))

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

    return results


def _call_gemini_multifile(prompt: str, file_parts: list[dict],
                            max_retries: int = 1,
                            company: str | None = None,
                            doc_id: str | None = None) -> str:
    """다중 파일을 한 번에 보내는 Gemini 호출. 429 시 재시도."""
    import google.generativeai as genai
    genai.configure(api_key=config.GEMINI_API_KEY)
    model = genai.GenerativeModel(config.GEMINI_MODEL)
    content = [prompt] + file_parts

    for attempt in range(max_retries + 1):
        try:
            response = model.generate_content(content)
            _record_usage(response, company, doc_id)
            return response.text
        except Exception as e:
            error_msg = str(e)
            if "429" in error_msg and attempt < max_retries:
                m = re.search(r"retry_delay\s*\{?\s*seconds:\s*(\d+)", error_msg)
                wait_sec = (int(m.group(1)) + 2) if m else 60
                time.sleep(min(wait_sec, 90))
                continue
            raise


# ── 서류 전체 검토 (여러 파일) ────────────────────────────────────
# AI 판독 안내를 붙이지 않는 카드 — 서류를 '읽은 값'과 무관한 결과
_NO_READ_NOTE_ITEMS = ("서류 첨부 여부", "AI 데이터 추출 오류", "AI 검토 오류", "해당없음 처리")
# 기록지 문구(_AI_READ_NOTE)를 이미 자체적으로 붙이는 서류
_OWN_READ_NOTE_DOCS = ("doc03", "doc04")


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
