"""
발주서(공사 발주서 내역) PDF → 발주정보(dict) 추출.

발주 프로그램(SAP ZREC0208)이 만든 텍스트 PDF 를 pypdf 로 글자만 뽑은 뒤,
"라벨 옆 값" 규칙(정규식)으로 필요한 값을 읽는다. AI 를 쓰지 않으므로
같은 PDF 는 항상 같은 결과가 나온다.

읽는 값 (없으면 None):
    doc_no        발주 문서 번호        예: "J202620083"
    project_name  발주 구간 명(공사명)  예: "춘천시 동면 장학리 220-5번지 인입공급관"
    company       업체 명
    order_type    발주 구분             예: "소규모"
    order_date    일자                  "YYYY-MM-DD"
    order_seq     발주차수              예: "83"
    project_no    공사번호              예: "2026A0091"
    summary       공사 개요 원문        예: "PE 63A 9M 인입공급관(기존관 PLP)"
    length_m      발주 연장(정수 m)     예: 9
    amount        토목배관공사비(원)    예: 5586160
    work_start    공사 기간(착공일)     "YYYY-MM-DD"  ※ PDF 에는 시작일만 표기됨
    safety_fee    산업안전보건관리비 한도(원)  예: 144000
  ── 발주 프로그램 v1.2.0 이후 발주서에만 있는 값 ──
    old_pipe      기존관 재질   "PLP" / "PE"
    road          도로재질      "ASP" / "ASP 外"  (발주서 표기 "ASP 外"·"ASP외"·이전 "CONC" 모두 "ASP 外"로 통일)
    occupancy     점용료 구분   "부과" / "면제" / "사유지"
    occupancy_fee 점용료 금액(원)  발주 프로그램이 계산한 값. 면제·사유지는 0
                  (발주서 표기: "20,250원" / "0원(면제)" / "0원(사유지)".
                   v1.2.0~1.2.1 발주서는 "부과/면제/사유지" 글자만 있어 금액 None)
    permit_fee    신청수수료    "포함" / "미포함"

※ SAP 는 영어 소문자를 대문자로 바꿔 출력하므로(예: 5ton → 5TON) 대소문자 무시로 찾는다.
"""
import io
import logging
import re

log = logging.getLogger(__name__)

_DATE = r"(\d{4}-\d{2}-\d{2})"

# (키, 정규식) — 첫 번째 괄호 값을 읽는다
_PATTERNS = [
    ("doc_no",       r"발주\s*문서\s*번호\s+(\S+)"),
    ("project_name", r"발주\s*구간\s*명\s+(.+)"),
    ("company",      r"업체\s*명\s+(.+)"),
    ("order_type",   r"발주\s*구분\s+(\S+)"),
    ("order_date",   r"일자\s+" + _DATE),
    ("summary",      r"공사\s개요\s+(.+?)\s+발주차수"),
    ("order_seq",    r"발주차수\s+(\d+)"),
    ("project_no",   r"\b(\d{4}[A-Z]\d{4})\b"),
    ("amount",       r"년간\s*단가계약\s+([\d,]+)"),
    ("work_start",   r"공사\s*기간\s+" + _DATE),
    ("safety_fee",   r"산업안전보건관리비\s*:\s*([\d,]+)\s*원"),
    ("old_pipe",     r"기존관\s*(PLP|PE)\b"),
    ("road",         r"도로재질\s*:\s*(ASP\s*外|ASP\s*외|CONC|ASP)"),
    ("permit_fee",   r"신청수수료\s*:\s*(포함|미포함)"),
]

# 이 값이 하나도 없으면 발주서가 아니라고 판단
_REQUIRED = ("project_no", "project_name", "length_m")

# v1.2.0 이후 발주서에만 있는 값
NEW_FORMAT_KEYS = ("old_pipe", "road", "occupancy", "permit_fee")


class OrderParseError(Exception):
    """발주서로 읽을 수 없는 파일."""


def _to_int(s):
    try:
        return int(str(s).replace(",", "").strip())
    except (TypeError, ValueError):
        log.warning("발주서 숫자 변환 실패: %r", s)
        return None


def extract_text(pdf_bytes: bytes) -> str:
    """PDF bytes → 전체 텍스트. 읽기 실패 시 OrderParseError."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    except Exception as e:  # pypdf 내부 오류 종류가 다양함 → 사유를 남기고 통일된 오류로
        log.warning("발주서 PDF 텍스트 추출 실패: %s", e)
        raise OrderParseError("PDF 글자를 읽지 못했습니다. (스캔 이미지 PDF 는 지원하지 않음)")


def parse_text(text: str) -> dict:
    """발주서 텍스트 → 발주정보 dict."""
    out = {}
    for key, rx in _PATTERNS:
        m = re.search(rx, text, re.IGNORECASE)
        out[key] = m.group(1).strip() if m else None

    # 대문자 통일 (SAP 출력 대문자화 대응)
    if out.get("old_pipe"):
        out["old_pipe"] = out["old_pipe"].upper()
    if out.get("road"):
        out["road"] = "ASP" if out["road"].upper() == "ASP" else "ASP 外"

    # 숫자형
    out["amount"] = _to_int(out["amount"]) if out.get("amount") else None
    out["safety_fee"] = _to_int(out["safety_fee"]) if out.get("safety_fee") else None

    # 점용료 — 새 형식("20,250원", "0원(면제)") 우선, 없으면 이전 형식("부과/면제/사유지")
    out["occupancy"], out["occupancy_fee"] = None, None
    m = re.search(r"점용료\s*:\s*([\d,]+)\s*원\s*(?:\(\s*(면제|사유지)\s*\))?", text)
    if m:
        out["occupancy_fee"] = _to_int(m.group(1))
        out["occupancy"] = m.group(2) or ("부과" if out["occupancy_fee"] else "면제")
    else:
        m = re.search(r"점용료\s*:\s*(부과|면제|사유지)", text)
        if m:
            out["occupancy"] = m.group(1)
            if m.group(1) in ("면제", "사유지"):
                out["occupancy_fee"] = 0

    # 공사개요에서 발주 연장(m) — "PE 63A 9M ..."
    out["length_m"] = None
    if out.get("summary"):
        m = re.search(r"PE\s*\d+A\s*(\d+)\s*M", out["summary"], re.IGNORECASE)
        if m:
            out["length_m"] = int(m.group(1))

    missing = [k for k in _REQUIRED if not out.get(k)]
    if missing:
        log.warning("발주서 필수값 누락: %s", missing)
        raise OrderParseError("발주서 양식이 아니거나 필수 항목(%s)을 찾지 못했습니다."
                              % ", ".join(missing))

    out["new_format"] = any(out.get(k) for k in NEW_FORMAT_KEYS)
    return out


def parse_pdf(pdf_bytes: bytes) -> dict:
    """발주서 PDF bytes → 발주정보 dict. 실패 시 OrderParseError."""
    return parse_text(extract_text(pdf_bytes))
